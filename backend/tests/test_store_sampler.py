"""Store + sampler tests (bead ahd-l35, ahd-efk): restart survival, pruning,
downsampling math, sampler persistence, ahd-krq column migration."""

import asyncio
import sqlite3
import time
from datetime import datetime, timezone

from halo_dashboard.sampler import Sampler
from halo_dashboard.store import HistoryStore


def now_epoch() -> int:
    return int(datetime.now(timezone.utc).timestamp())


class FakeCollector:
    def __init__(self, name, data, fail=False):
        self.name = name
        self.data = data
        self.fail = fail

    async def collect(self):
        if self.fail:
            raise RuntimeError("collector exploded")
        return {"source": self.name, "ok": True, "stale": False, "error": None,
                "timestamp": "2026-11-11T12:00:00Z", "data": self.data}


def test_store_reopen_survives_restart(tmp_path):
    path = tmp_path / "hist.db"
    store = HistoryStore(path)
    t = now_epoch()
    store.insert_memory(t, 100, 200, 50)
    store.insert_inference(t, 1.5, 2.5, 0.25, 3)
    del store  # "restart"

    reopened = HistoryStore(path)
    pts = reopened.memory_history("1h")
    assert len(pts) == 1
    assert pts[0]["used_bytes"] == 100
    assert pts[0]["model_allocated_bytes"] == 50
    ip = reopened.inference_history("1h")
    assert ip[0]["kv_cache_usage_ratio"] == 0.25
    assert ip[0]["in_flight"] == 3


def test_prune_removes_old_rows(tmp_path):
    store = HistoryStore(tmp_path / "p.db")
    now = now_epoch()
    store.insert_memory(now - 8 * 24 * 3600, 1, 2, 3)   # 8 days old
    store.insert_memory(now - 6 * 24 * 3600, 4, 5, 6)   # 6 days old
    store.prune(retention_days=7)
    assert store.memory_history("7d") and len(store.memory_history("7d")) == 1


def test_downsampling_averages_per_minute(tmp_path):
    store = HistoryStore(tmp_path / "d.db")
    now = now_epoch()
    # aligned to a minute boundary, 2 h ago: fully in the downsampled region
    base = (now // 60) * 60 - 2 * 3600
    # 12 samples within one minute bucket: used_bytes 0..11000
    for i in range(12):
        store.insert_memory(base + i * 5, i * 1000, 100_000, None)
    points = store.memory_history("6h")
    assert len(points) == 1
    assert points[0]["used_bytes"] == round(66000 / 12)  # mean of 0..11000
    assert points[0]["model_allocated_bytes"] is None


def test_sampler_persists_and_crash_guard(tmp_path):
    store = HistoryStore(tmp_path / "s.db")
    mem = FakeCollector("memory", {"used_bytes": 1, "total_bytes": 2,
                                   "model_allocated_bytes": None})
    bad = FakeCollector("inference", None, fail=True)
    sampler = Sampler([mem, bad], store, interval_s=0.01)

    asyncio.run(sampler.collect_once())

    assert sampler.latest["memory"]["ok"] is True
    assert len(store.memory_history("1h")) == 1
    # crashing collector is contained: envelope degraded, no sample written
    assert sampler.latest["inference"]["ok"] is False
    assert sampler.latest["inference"]["stale"] is True
    assert "crashed" in sampler.latest["inference"]["error"]
    assert store.inference_history("1h") == []


def test_sampler_persists_gpu_fields(tmp_path):
    store = HistoryStore(tmp_path / "gpu.db")
    mem = FakeCollector("memory", {
        "used_bytes": 40_000_000_000, "total_bytes": 134_314_057_728,
        "model_allocated_bytes": 88_000_000_000,
        "gtt_used_bytes": 30_309_634_048, "model_gpu_bytes": 30_288_457_728,
        "dram_read_mb_per_s": 59258, "dram_write_mb_per_s": 6658,
    })
    sampler = Sampler([mem], store, interval_s=0.01)
    asyncio.run(sampler.collect_once())

    pt = store.memory_history("1h")[0]
    assert pt["gtt_used_bytes"] == 30_309_634_048
    assert pt["model_gpu_bytes"] == 30_288_457_728
    assert pt["dram_read_mb_per_s"] == 59258
    assert pt["dram_write_mb_per_s"] == 6658


def test_migration_adds_gpu_columns_to_old_db(tmp_path):
    """A DB created before ahd-krq gains the new columns on reopen."""
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE memory_sample (t INTEGER NOT NULL, used_bytes INTEGER,"
        " total_bytes INTEGER, model_allocated_bytes INTEGER)"
    )
    t = now_epoch()
    conn.execute("INSERT INTO memory_sample VALUES (?, 10, 20, 30)", (t,))
    conn.commit()
    conn.close()

    store = HistoryStore(path)  # triggers ALTER TABLE migration
    pts = store.memory_history("1h")
    assert len(pts) == 1
    assert pts[0]["used_bytes"] == 10
    assert pts[0]["gtt_used_bytes"] is None  # old rows read back as null

    store.insert_memory(t + 1, 11, 21, 31, gtt_used_bytes=41,
                        dram_read_mb_per_s=100, dram_write_mb_per_s=20)
    pts = store.memory_history("1h")
    assert len(pts) == 2
    assert pts[1]["gtt_used_bytes"] == 41
    assert pts[1]["dram_read_mb_per_s"] == 100
