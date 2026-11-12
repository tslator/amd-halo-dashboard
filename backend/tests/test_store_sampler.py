"""Store + sampler tests (beads ahd-l35, ahd-efk, ahd-krq, ahd-2zr).

Covers restart survival, pruning, downsampling math, sampler persistence, the
column migration, and the SQLModel storage layer's own rules (implicit rowid on
a pre-existing table, registry-driven inserts).
"""

import asyncio
import contextlib
import logging
import sqlite3

import pytest
from halo_dashboard.sampler import Sampler
from halo_dashboard.store import HistoryStore
from halo_dashboard.tables import SOURCES
from halo_dashboard.timeutils import epoch_now as now_epoch
from halo_dashboard.timeutils import iso_to_epoch, utc_now_iso

MEM = {"used_bytes": 1000, "total_bytes": 2000, "model_allocated_bytes": 300}


class FakeCollector:
    def __init__(self, name, data, fail=False):
        self.name = name
        self.data = data
        self.fail = fail

    async def collect(self):
        if self.fail:
            raise RuntimeError("collector exploded")
        # Real collectors stamp the collection time (and the sampler persists
        # rows at that time), so the fake must too.
        return {"source": self.name, "ok": True, "stale": False, "error": None,
                "timestamp": utc_now_iso(), "data": self.data}


def test_store_reopen_survives_restart(tmp_path):
    path = tmp_path / "hist.db"
    store = HistoryStore(path)
    t = now_epoch()
    store.insert("memory", t, MEM)
    store.insert("inference", t, {"prompt_tokens_per_s": 1.5,
                                  "generated_tokens_per_s": 2.5,
                                  "kv_cache_usage_ratio": 0.25, "in_flight": 3})
    del store  # "restart"

    reopened = HistoryStore(path)
    pts = reopened.history("memory", "1h")
    assert len(pts) == 1
    assert pts[0]["used_bytes"] == 1000
    assert pts[0]["model_allocated_bytes"] == 300
    ip = reopened.history("inference", "1h")
    assert ip[0]["kv_cache_usage_ratio"] == 0.25
    assert ip[0]["in_flight"] == 3


def test_prune_removes_old_rows(tmp_path):
    store = HistoryStore(tmp_path / "p.db")
    now = now_epoch()
    store.insert("memory", now - 8 * 24 * 3600, {"used_bytes": 1})  # 8 days old
    store.insert("memory", now - 6 * 24 * 3600, {"used_bytes": 4})  # 6 days old
    store.prune(retention_days=7)
    assert len(store.history("memory", "7d")) == 1


def test_downsampling_averages_per_minute(tmp_path):
    store = HistoryStore(tmp_path / "d.db")
    now = now_epoch()
    # aligned to a minute boundary, 2 h ago: fully in the downsampled region
    base = (now // 60) * 60 - 2 * 3600
    # 12 samples within one minute bucket: used_bytes 0..11000
    for i in range(12):
        store.insert("memory", base + i * 5, {"used_bytes": i * 1000,
                                              "total_bytes": 100_000})
    points = store.history("memory", "6h")
    assert len(points) == 1
    assert points[0]["used_bytes"] == round(66000 / 12)  # mean of 0..11000
    assert points[0]["model_allocated_bytes"] is None


def test_history_excludes_columns_not_declared_for_history(tmp_path):
    """total_bytes is sampled but not charted (tables.SourceSpec.history)."""
    store = HistoryStore(tmp_path / "cols.db")
    store.insert("memory", now_epoch(), MEM)
    assert "total_bytes" not in store.history("memory", "1h")[0]


def test_sampler_persists_and_crash_guard(tmp_path):
    store = HistoryStore(tmp_path / "s.db")
    mem = FakeCollector("memory", {"used_bytes": 1, "total_bytes": 2,
                                   "model_allocated_bytes": None})
    bad = FakeCollector("inference", None, fail=True)
    sampler = Sampler([mem, bad], store, interval_s=0.01)

    asyncio.run(sampler.collect_once())

    assert sampler.latest["memory"]["ok"] is True
    assert len(store.history("memory", "1h")) == 1
    # crashing collector is contained: envelope degraded, no sample written
    assert sampler.latest["inference"]["ok"] is False
    assert sampler.latest["inference"]["stale"] is True
    assert "crashed" in sampler.latest["inference"]["error"]
    assert store.history("inference", "1h") == []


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

    pt = store.history("memory", "1h")[0]
    assert pt["gtt_used_bytes"] == 30_309_634_048
    assert pt["model_gpu_bytes"] == 30_288_457_728
    assert pt["dram_read_mb_per_s"] == 59258
    assert pt["dram_write_mb_per_s"] == 6658


def test_migration_adds_gpu_columns_to_old_db(tmp_path):
    """A DB created before ahd-krq gains the new columns on reopen.

    The table also predates the SQLModel mapping: it has no declared primary
    key, so this doubles as the test that the implicit rowid works on deployed
    databases (ahd-2zr.4).
    """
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

    store = HistoryStore(path)  # triggers the diff-based ALTER TABLE migration
    pts = store.history("memory", "1h")
    assert len(pts) == 1
    assert pts[0]["used_bytes"] == 10
    assert pts[0]["gtt_used_bytes"] is None  # old rows read back as null

    store.insert("memory", t + 1, {"used_bytes": 11, "total_bytes": 21,
                                   "model_allocated_bytes": 31, "gtt_used_bytes": 41,
                                   "dram_read_mb_per_s": 100, "dram_write_mb_per_s": 20})
    pts = store.history("memory", "1h")
    assert len(pts) == 2
    assert pts[1]["gtt_used_bytes"] == 41
    assert pts[1]["dram_read_mb_per_s"] == 100


def test_migration_is_idempotent(tmp_path):
    path = tmp_path / "idem.db"
    HistoryStore(path)
    before = _columns(path, "memory_sample")
    HistoryStore(path)  # reopening must not ALTER twice or fail
    HistoryStore(path)
    assert _columns(path, "memory_sample") == before


def _columns(path, table):
    conn = sqlite3.connect(path)
    try:
        return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    finally:
        conn.close()


def test_unknown_source_is_a_clear_error(tmp_path):
    store = HistoryStore(tmp_path / "u.db")
    with pytest.raises(KeyError, match="no history table for source 'gpu'"):
        store.insert("gpu", now_epoch(), {"busy_pct": 42})
    with pytest.raises(KeyError, match="no history table"):
        store.history("gpu", "1h")


# -- hardening (ahd-2zr.1, .10, .11, .12, .18) ---------------------------------


class BrokenStore:
    """Store stand-in whose writes and/or prune raise."""

    def __init__(self, fail_insert=False, fail_prune=False):
        self.inserts = 0
        self.prunes = 0
        self.fail_insert = fail_insert
        self.fail_prune = fail_prune

    def insert(self, source, t, payload):
        self.inserts += 1
        if self.fail_insert:
            raise RuntimeError("disk full")

    def prune(self, retention_days):
        self.prunes += 1
        if self.fail_prune:
            raise RuntimeError("prune boom")


class StampedCollector:
    """Collector whose envelope timestamp is a fixed age in the past."""

    def __init__(self, name, data, offset_s):
        self.name = name
        self.data = data
        self.offset_s = offset_s

    async def collect(self):
        return {"source": self.name, "ok": True, "stale": False, "error": None,
                "timestamp": utc_now_iso(self.offset_s), "data": self.data}


async def _tick_for(sampler, seconds):
    sampler.start()
    await asyncio.sleep(seconds)
    await sampler.stop()


def test_sampler_survives_store_write_error(tmp_path):
    """A persist failure must not end the loop and freeze the API on stale data."""
    store = BrokenStore(fail_insert=True)
    sampler = Sampler([FakeCollector("memory", MEM)], store, interval_s=0.01)

    asyncio.run(_tick_for(sampler, 0.12))

    assert store.inserts >= 3, "every tick must still attempt the write"
    assert sampler.errors >= 3, "each failure must be counted"
    assert sampler.ticks >= 3, "the loop must keep running"
    assert sampler.latest["memory"]["ok"] is True  # API still serves data


def test_sampler_survives_prune_error(tmp_path):
    store = BrokenStore(fail_prune=True)
    sampler = Sampler([FakeCollector("memory", MEM)], store, interval_s=0.01,
                      prune_interval_s=0.05)

    asyncio.run(_tick_for(sampler, 0.3))

    assert store.prunes >= 1
    assert sampler.errors >= 1
    assert sampler.ticks >= 12, "pruning must not take the loop down with it"


def test_start_restarts_a_finished_task(tmp_path):
    """If run() ever exits, start() must revive it rather than stay dead."""

    async def scenario():
        sampler = Sampler([FakeCollector("memory", MEM)],
                          HistoryStore(tmp_path / "r.db"), interval_s=0.01)
        sampler.start()
        first = sampler._task
        await asyncio.sleep(0.03)
        first.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await first
        sampler.start()
        assert sampler._task is not first
        await sampler.stop()

    asyncio.run(scenario())


def test_store_returns_every_connection(tmp_path):
    """NullPool must hand each connection back, not leak one per operation.

    Spied on the pool rather than ``sqlite3.connect`` because SQLAlchemy's
    pysqlite dialect goes through ``sqlite3.dbapi2``, and the invariant we care
    about is that the pool never keeps a connection alive (ahd-2zr.10).
    """
    store = HistoryStore(tmp_path / "c.db")
    opened = []
    real_connect = store.engine.pool.connect

    def spy(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        opened.append(conn)
        return conn

    store.engine.pool.connect = spy
    store.insert("memory", now_epoch(), MEM)
    store.history("memory", "1h")
    store.prune()

    assert len(opened) >= 3, "each operation should take its own connection"
    # A released pool wrapper holds no DBAPI connection; with NullPool that
    # means the sqlite3 handle was closed, not parked for reuse.
    assert all(getattr(conn, "dbapi_connection", None) is None for conn in opened), (
        "no connection may outlive its operation"
    )


def test_rows_are_stamped_with_the_collection_time(tmp_path):
    """History and the snapshot must agree on when a reading happened."""
    store = HistoryStore(tmp_path / "ts.db")
    sampler = Sampler([StampedCollector("memory", MEM, -600)], store, interval_s=0.01)

    asyncio.run(sampler.collect_once())

    pts = store.history("memory", "1h")
    assert len(pts) == 1
    age = now_epoch() - iso_to_epoch(pts[0]["t"])
    assert 595 <= age <= 605


def test_sparse_bucket_reports_null_not_false_confidence(tmp_path):
    """3 of 12 expected samples: AVG would happily return the mean of 3."""
    store = HistoryStore(tmp_path / "sparse.db")
    base = (now_epoch() // 60) * 60 - 2 * 3600
    for i in range(3):
        store.insert("memory", base + i * 5, MEM)

    pts = store.history("memory", "6h")

    assert len(pts) == 1, "the bucket still marks the minute"
    assert pts[0]["used_bytes"] is None
    assert pts[0]["model_allocated_bytes"] is None


def test_bucket_at_coverage_threshold_keeps_values(tmp_path):
    store = HistoryStore(tmp_path / "edge-cov.db")
    base = (now_epoch() // 60) * 60 - 2 * 3600
    for i in range(6):  # exactly 50% of the 12 expected samples
        store.insert("memory", base + i * 5, MEM)

    pts = store.history("memory", "6h")

    assert pts[0]["used_bytes"] == 1000


def test_points_unique_and_ordered_across_the_downsample_boundary(tmp_path):
    store = HistoryStore(tmp_path / "edge.db")
    now = now_epoch()
    store.insert("memory", now - 3600 - 30, {"used_bytes": 100})  # bucketed side
    store.insert("memory", now - 3600 + 30, {"used_bytes": 300})  # raw side

    pts = store.history("memory", "6h")
    stamps = [p["t"] for p in pts]

    assert len(stamps) == len(set(stamps)), "no duplicated timestamps at the seam"
    assert stamps == sorted(stamps)
    assert len(pts) == 2


def test_raw_region_keeps_same_second_samples(tmp_path):
    """Two samples in one recent second stay two points.

    This is why the window renders as two statements: collapsing the raw region
    by timestamp would average real samples the client asked for at full
    resolution.
    """
    store = HistoryStore(tmp_path / "dup.db")
    now = now_epoch()
    store.insert("memory", now - 30, {"used_bytes": 100})
    store.insert("memory", now - 30, {"used_bytes": 300})

    pts = store.history("memory", "1h")

    assert [p["used_bytes"] for p in pts] == [100, 300]


def test_unregistered_source_is_served_but_not_persisted(tmp_path, caplog):
    """A collector with no registry entry is a named gap, not silent data loss."""
    store = HistoryStore(tmp_path / "x.db")
    sampler = Sampler([FakeCollector("gpu", {"busy_pct": 42})], store, interval_s=0.01)

    with caplog.at_level(logging.WARNING, logger="halo_dashboard.sampler"):
        asyncio.run(sampler.collect_once())

    assert sampler.latest["gpu"]["ok"] is True
    assert sampler.errors == 0, "a missing registry entry is not a tick error"
    assert "no entry in tables.SOURCES" in caplog.text
    assert store.count("memory") == 0


def test_registry_drives_persistence_for_every_source(tmp_path):
    """Adding a source to tables.SOURCES is enough to get history (ahd-2zr.6)."""
    store = HistoryStore(tmp_path / "reg.db")
    for name, spec in SOURCES.items():
        # insert() takes collector-payload keys, which may differ from the
        # column names (temperature/power map through payload_keys).
        payload = {spec.payload_key(col): 1 for col in spec.persisted}
        store.insert(name, now_epoch(), payload)
        points = store.history(name, "1h")
        assert len(points) == 1
        assert set(points[0]) == {"t", *spec.history}
        assert all(points[0][col] == 1 for col in spec.history), name


def test_slow_tick_is_flagged(tmp_path, caplog):
    """A collection longer than the source's own interval must be visible.

    The loop is serial, so a slow upstream delays the next sub-tick instead
    of overlapping it; the duty-cycled cadence is the thing worth logging
    (ahd-2zr.13, re-scoped per-source by ahd-27i).
    """

    class SlowCollector:
        name = "memory"

        async def collect(self):
            await asyncio.sleep(0.05)
            return {"source": "memory", "ok": True, "stale": False, "error": None,
                    "timestamp": utc_now_iso(), "data": MEM}

    sampler = Sampler([SlowCollector()], HistoryStore(tmp_path / "slow.db"),
                      interval_s=0.01)

    with caplog.at_level(logging.WARNING, logger="halo_dashboard.sampler"):
        asyncio.run(_tick_for(sampler, 0.18))

    assert sampler.slow_ticks >= 1
    assert sampler.ticks >= 2, "a slow tick must not stop the loop"
    assert "duty-cycled" in caplog.text


# -- per-source cadence (ahd-27i) --------------------------------------------


class CadenceCollector:
    """Fake that counts its own collections and declares an interval."""

    def __init__(self, name, interval_s):
        self.name = name
        self.interval_s = interval_s
        self.calls = 0

    async def collect(self):
        self.calls += 1
        return {"source": self.name, "ok": True, "stale": False, "error": None,
                "timestamp": utc_now_iso(), "data": MEM}


def test_sampler_schedules_each_source_on_its_own_interval(tmp_path):
    """A 0.01 s source samples many times while a 0.1 s source lags behind."""
    fast = CadenceCollector("memory", 0.01)
    slow = CadenceCollector("inference", 0.1)
    sampler = Sampler([fast, slow], HistoryStore(tmp_path / "cad.db"),
                      interval_s=0.1)

    asyncio.run(_tick_for(sampler, 0.35))

    assert fast.calls >= 10, "the fast source must run at its own cadence"
    assert slow.calls <= 5, "the slow source must not run faster than its interval"
    assert fast.calls > slow.calls
    assert max(fast.calls, slow.calls) <= sampler.ticks <= fast.calls + slow.calls


def test_coverage_rule_uses_the_per_source_interval(tmp_path):
    """20 rows in a 60 s bucket: healthy at 5 s cadence, sparse at 1 s.

    The coverage floor must derive from the source's own interval, or a
    1 s source's buckets are judged against a 12-row expectation and the
    sparsity rule silently misjudges them (ahd-27i, ahd-2zr.11a).
    """
    path = tmp_path / "cov.db"
    base = (now_epoch() // 60) * 60 - 2 * 3600
    store = HistoryStore(path, source_intervals={"memory": 1.0})
    for i in range(20):  # one row per second, all inside one bucket
        store.insert("memory", base + i, MEM)

    # 1 s cadence: 60 expected, 30 required -> 20 rows are sparse
    assert store.history("memory", "6h")[0]["used_bytes"] is None
    # the same rows at the 5 s default: 12 expected, 6 required -> reported
    relaxed = HistoryStore(path)
    assert relaxed.history("memory", "6h")[0]["used_bytes"] == 1000
