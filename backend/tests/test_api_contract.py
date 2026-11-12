"""API contract tests against docs/openapi.yaml (bead ahd-l35).

Every endpoint is hit with fake collectors covering the three envelope
states: fresh success, degraded (last good + stale), and never-succeeded.
"""

import time

from fastapi.testclient import TestClient
from halo_dashboard.config import Settings
from halo_dashboard.main import create_app
from halo_dashboard.store import HistoryStore
from halo_dashboard.timeutils import utc_now_iso

MEM_DATA = {
    "total_bytes": 134314057728,
    "used_bytes": 39054655488,
    "available_bytes": 95259402240,
    "model_allocated_bytes": 88508941312,
    "model_file_backed_bytes": None,
    "model_anonymous_bytes": None,
    "model_split_error": "permission denied reading /proc/<pid>/smaps_rollup (EPERM): the "
    "backend uid must match the engine uid or hold CAP_SYS_PTRACE",
    "gtt_used_bytes": 30309634048,
    "gtt_total_bytes": 133143986176,
    "vram_used_bytes": 225525760,
    "vram_total_bytes": 536870912,
    "model_gpu_bytes": 30288457728,
    "dram_read_mb_per_s": 59258,
    "dram_write_mb_per_s": 6658,
}
INF_DATA = {
    "status": "idle", "model": "halogen-qwen3.8-flash-next",
    "version_api": "0.20.1", "version_engine": "0.20.1",
    "slots": 4, "in_flight": 0, "queued": 0,
    "prompt_tokens_per_s": 1832.7, "generated_tokens_per_s": 78.3,
    "prompt_tokens_total": 261227, "tokens_predicted_total": 141858,
    "requests_total": 197, "kv_cache_tokens": 487680,
    "kv_cache_total_tokens": 524288, "kv_cache_usage_ratio": 0.93,
    "prompt_cache_bytes": 3258910256,
}
CPU_DATA = {
    "core_count": 8,
    "total_pct": 12.5, "core_avg_pct": 12.5, "core_min_pct": 0.0, "core_max_pct": 41.2,
    "user_pct": 8.1, "system_pct": 3.4, "iowait_pct": 0.6, "steal_pct": 0.4,
    "loadavg_1m": 1.25, "loadavg_5m": 1.1, "loadavg_15m": 0.95,
    "freq_avg_mhz": 2750.0, "freq_max_mhz": 4100.0, "freq_min_mhz": 1500.0,
    "per_core_pct": [10.0, 41.2, 0.0, 12.5, 8.0, 15.3, 5.5, 7.5],
}
TEMP_DATA = {"cpu_temp_c": 45.5, "gpu_temp_c": 61.0, "ssd_temp_c": 39.0}
POWER_DATA = {"power_w": 75.3, "power_source": "power1_average"}
DISK_DATA = {
    "disks": [
        {
            "device": "nvme0n1",
            "model": "Samsung SSD 990 PRO 1TB",
            "size_bytes": 1000204886016,
            "rotational": False,
            "removable": False,
            "partitions": [
                {
                    "device": "nvme0n1p3",
                    "start_bytes": 2147585536,
                    "size_bytes": 997946098176,
                    "mountpoints": ["/"],
                    "fstype": "ext4",
                    "total_bytes": 982_000_000_000,
                    "used_bytes": 410_000_000_000,
                    "avail_bytes": 522_000_000_000,
                    "inodes_total": 61_000_000,
                    "inodes_used": 1_850_000,
                },
            ],
        },
    ],
    "read_bytes_per_s": 40960.0,
    "write_bytes_per_s": 204800.0,
    "read_iops": 3.2,
    "write_iops": 18.5,
    "util_pct": 4.5,
    "inflight": 0,
    "await_read_ms": 0.3,
    "await_write_ms": 1.2,
}


class FakeCollector:
    """Configurable collector: 'ok', 'stale' (last good) or 'never'."""

    def __init__(self, name: str, mode: str, data: dict | None) -> None:
        self.name = name
        self.mode = mode
        self.data = data

    async def collect(self) -> dict:
        ts = utc_now_iso()
        if self.mode == "ok":
            return {"source": self.name, "ok": True, "stale": False,
                    "error": None, "timestamp": ts, "data": self.data}
        if self.mode == "stale":
            # Last good reading was 10 min ago: realistic for a degraded
            # source, and the sampler persists rows at this timestamp.
            return {"source": self.name, "ok": False, "stale": True,
                    "error": "boom", "timestamp": utc_now_iso(-600), "data": self.data}
        return {"source": self.name, "ok": False, "stale": True,
                "error": "no collection has completed yet",
                "timestamp": ts, "data": None}


def make_client(tmp_path, mem_mode="ok", inf_mode="ok", cpu_mode="ok",
                temp_mode="ok", power_mode="ok", disk_mode="ok", store=None) -> TestClient:
    store = store or HistoryStore(tmp_path / "test.db")
    app = create_app(
        settings=Settings(db_path=str(tmp_path / "test.db"), sample_interval_s=3600),
        store=store,
        collectors=[
            FakeCollector("memory", mem_mode, MEM_DATA if mem_mode != "never" else None),
            FakeCollector("inference", inf_mode, INF_DATA if inf_mode != "never" else None),
            FakeCollector("cpu", cpu_mode, CPU_DATA if cpu_mode != "never" else None),
            FakeCollector("temperature", temp_mode,
                          TEMP_DATA if temp_mode != "never" else None),
            FakeCollector("power", power_mode, POWER_DATA if power_mode != "never" else None),
            FakeCollector("disk", disk_mode, DISK_DATA if disk_mode != "never" else None),
        ],
    )
    return TestClient(app)


def check_envelope(body: dict, source: str) -> None:
    """SourceStatus required fields + types."""
    assert body["source"] == source
    assert isinstance(body["ok"], bool)
    assert isinstance(body["stale"], bool)
    assert "error" in body and (body["error"] is None or isinstance(body["error"], str))
    assert isinstance(body["timestamp"], str) and body["timestamp"].endswith("Z")


# -- /api/v1/health ----------------------------------------------------------

def test_health_ok(tmp_path):
    with make_client(tmp_path) as client:
        resp = client.get("/api/v1/health")
        assert resp.status_code == 200
        body = resp.json()
        assert set(body) == {"status", "time", "sampler", "sources"}
        assert body["status"] == "ok"
        assert body["time"].endswith("Z")
        # Sampler liveness (ahd-2zr.1): ok means a tick actually completed.
        assert body["sampler"]["ticks"] >= 1
        assert body["sampler"]["errors"] == 0
        assert body["sampler"]["last_tick_age_s"] is not None
        assert [s["source"] for s in body["sources"]] == [
            "memory", "inference", "cpu", "temperature", "power", "disk",
        ]
        for s in body["sources"]:
            assert set(s) == {"source", "ok", "stale", "error", "age_s", "consecutive_failures"}
            assert s["ok"] is True and s["stale"] is False
            assert s["error"] is None
            assert s["consecutive_failures"] == 0
            assert s["age_s"] is not None and s["age_s"] >= 0


def test_health_degraded_when_one_source_bad(tmp_path):
    with make_client(tmp_path, mem_mode="stale") as client:
        body = client.get("/api/v1/health").json()
        assert body["status"] == "degraded"
        mem = next(s for s in body["sources"] if s["source"] == "memory")
        assert mem["ok"] is False and mem["stale"] is True and mem["error"] == "boom"
        assert mem["consecutive_failures"] == 1


def test_health_degraded_when_sampler_stops_ticking(tmp_path):
    """A dead sampler task must not keep reporting ok from cached envelopes."""
    with make_client(tmp_path) as client:
        client.app.state.sampler._last_tick = time.monotonic() - 10 * 3600
        body = client.get("/api/v1/health").json()
        assert body["status"] == "degraded"
        assert body["sampler"]["last_tick_age_s"] > 3 * 3600


# -- /api/v1/memory and /api/v1/inference -------------------------------------

def test_memory_snapshot_shape(tmp_path):
    with make_client(tmp_path) as client:
        body = client.get("/api/v1/memory").json()
        check_envelope(body, "memory")
        assert body["ok"] is True and body["stale"] is False
        data = body["data"]
        assert set(data) == {
            "total_bytes", "used_bytes", "available_bytes",
            "model_allocated_bytes", "model_file_backed_bytes", "model_anonymous_bytes",
            "model_split_error",
            "gtt_used_bytes", "gtt_total_bytes", "vram_used_bytes", "vram_total_bytes",
            "model_gpu_bytes", "dram_read_mb_per_s", "dram_write_mb_per_s",
        }
        assert isinstance(data["total_bytes"], int)
        assert isinstance(data["used_bytes"], int)
        assert isinstance(data["available_bytes"], int)
        assert data["model_file_backed_bytes"] is None  # nullable per contract
        assert data["model_split_error"] is None or isinstance(data["model_split_error"], str)


def test_inference_snapshot_shape(tmp_path):
    with make_client(tmp_path) as client:
        body = client.get("/api/v1/inference").json()
        check_envelope(body, "inference")
        data = body["data"]
        assert data["status"] in ("idle", "busy")
        for field in ("model", "version_api", "version_engine"):
            assert data[field] is None or isinstance(data[field], str)
        for field in ("slots", "in_flight", "queued", "prompt_tokens_total",
                      "tokens_predicted_total", "requests_total", "kv_cache_tokens",
                      "kv_cache_total_tokens", "prompt_cache_bytes"):
            assert data[field] is None or isinstance(data[field], int), field
        for field in ("prompt_tokens_per_s", "generated_tokens_per_s",
                      "kv_cache_usage_ratio"):
            assert data[field] is None or isinstance(data[field], (int, float)), field


def test_cpu_snapshot_shape(tmp_path):
    with make_client(tmp_path) as client:
        body = client.get("/api/v1/cpu").json()
        check_envelope(body, "cpu")
        assert body["ok"] is True and body["stale"] is False
        data = body["data"]
        assert set(data) == {
            "core_count", "total_pct", "core_avg_pct", "core_min_pct", "core_max_pct",
            "user_pct", "system_pct", "iowait_pct", "steal_pct",
            "loadavg_1m", "loadavg_5m", "loadavg_15m",
            "freq_avg_mhz", "freq_max_mhz", "freq_min_mhz", "per_core_pct",
        }
        assert isinstance(data["core_count"], int)
        for field in ("total_pct", "core_avg_pct", "core_min_pct", "core_max_pct",
                      "user_pct", "system_pct", "iowait_pct", "steal_pct",
                      "loadavg_1m", "loadavg_5m", "loadavg_15m",
                      "freq_avg_mhz", "freq_max_mhz", "freq_min_mhz"):
            assert data[field] is None or isinstance(data[field], (int, float)), field
        assert data["per_core_pct"] is None or (
            isinstance(data["per_core_pct"], list)
            and len(data["per_core_pct"]) == data["core_count"]
        )


def test_temp_snapshot_shape(tmp_path):
    with make_client(tmp_path) as client:
        body = client.get("/api/v1/temp").json()
        check_envelope(body, "temperature")
        assert body["ok"] is True and body["stale"] is False
        data = body["data"]
        assert set(data) == {"cpu_temp_c", "gpu_temp_c", "ssd_temp_c"}
        for field in ("cpu_temp_c", "gpu_temp_c", "ssd_temp_c"):
            assert data[field] is None or isinstance(data[field], float), field


def test_power_snapshot_shape(tmp_path):
    with make_client(tmp_path) as client:
        body = client.get("/api/v1/power").json()
        check_envelope(body, "power")
        assert body["ok"] is True and body["stale"] is False
        data = body["data"]
        assert set(data) == {"power_w", "power_source"}
        assert isinstance(data["power_w"], float)
        assert data["power_source"] in ("power1_average", "power1_input")


def test_disk_snapshot_shape(tmp_path):
    with make_client(tmp_path) as client:
        body = client.get("/api/v1/disk").json()
        check_envelope(body, "disk")
        assert body["ok"] is True and body["stale"] is False
        data = body["data"]
        assert set(data) == {
            "disks", "read_bytes_per_s", "write_bytes_per_s", "read_iops",
            "write_iops", "util_pct", "inflight", "await_read_ms", "await_write_ms",
        }
        for field in ("read_bytes_per_s", "write_bytes_per_s", "read_iops",
                      "write_iops", "util_pct", "await_read_ms", "await_write_ms"):
            assert data[field] is None or isinstance(data[field], float), field
        assert data["inflight"] is None or isinstance(data["inflight"], int)
        for disk in data["disks"]:
            assert set(disk) == {
                "device", "model", "size_bytes", "rotational", "removable", "partitions",
            }
            assert isinstance(disk["size_bytes"], int)
            assert isinstance(disk["rotational"], bool)
            assert isinstance(disk["removable"], bool)
            for part in disk["partitions"]:
                assert set(part) == {
                    "device", "start_bytes", "size_bytes", "mountpoints", "fstype",
                    "total_bytes", "used_bytes", "avail_bytes",
                    "inodes_total", "inodes_used",
                }
                assert isinstance(part["mountpoints"], list)


def test_degraded_serves_last_good_with_http_200(tmp_path):
    """Decision 5.4: degradation lives in the body; HTTP stays 200."""
    with make_client(tmp_path, mem_mode="stale", inf_mode="stale",
                     temp_mode="stale", power_mode="stale") as client:
        for path, source, data in (
            ("/api/v1/memory", "memory", MEM_DATA),
            ("/api/v1/inference", "inference", INF_DATA),
            ("/api/v1/temp", "temperature", TEMP_DATA),
            ("/api/v1/power", "power", POWER_DATA),
        ):
            resp = client.get(path)
            assert resp.status_code == 200
            body = resp.json()
            check_envelope(body, source)
            assert body["ok"] is False and body["stale"] is True
            assert body["error"] == "boom"
            assert body["data"] == data  # last good value


def test_never_succeeded_has_null_data(tmp_path):
    with make_client(tmp_path, mem_mode="never", inf_mode="never",
                     temp_mode="never", power_mode="never") as client:
        for path, source in (("/api/v1/memory", "memory"), ("/api/v1/inference", "inference"),
                             ("/api/v1/temp", "temperature"), ("/api/v1/power", "power")):
            resp = client.get(path)
            assert resp.status_code == 200
            body = resp.json()
            check_envelope(body, source)
            assert body["ok"] is False and body["stale"] is True
            assert body["data"] is None


# -- history endpoints ---------------------------------------------------------

def seed_store(tmp_path) -> HistoryStore:
    store = HistoryStore(tmp_path / "seeded.db")
    now = int(time.time())
    # 90 raw samples at 5 s intervals ~2 h ago, aligned to a minute boundary
    # (all older than 1 h -> downsampled to 8 one-minute buckets)
    base = (now // 60) * 60 - 2 * 3600
    for i in range(90):
        store.insert("memory", base + i * 5, {
            "used_bytes": 40_000_000_000 + i, "total_bytes": 134_314_057_728,
            "model_allocated_bytes": 88_000_000_000,
            "gtt_used_bytes": 30_000_000_000 + i, "model_gpu_bytes": 29_000_000_000,
            "dram_read_mb_per_s": 59000 + i, "dram_write_mb_per_s": 6600,
        })
        store.insert("inference", base + i * 5, {
            "prompt_tokens_per_s": 100.0 + i, "generated_tokens_per_s": 50.0,
            "kv_cache_usage_ratio": 0.5, "in_flight": 1,
        })
        store.insert("cpu", base + i * 5, {
            "total_pct": 10.0 + i, "core_avg_pct": 10.0 + i,
            "core_min_pct": 0.0, "core_max_pct": 40.0 + i,
        })
        store.insert("temperature", base + i * 5, {
            "cpu_temp_c": 40.0 + i, "gpu_temp_c": 55.0 + i, "ssd_temp_c": 35.0,
        })
        store.insert("power", base + i * 5, {"power_w": 10.0 + i})
        store.insert("disk", base + i * 5, {
            "read_bytes_per_s": 1000.0 + i, "write_bytes_per_s": 5000.0 + i,
            "util_pct": 2.0, "read_iops": 1.0, "write_iops": 5.0,
        })
    # a few fresh samples inside the last hour
    for i in range(5):
        store.insert("memory", now - i * 5, {"used_bytes": 41_000_000_000,
                                             "total_bytes": 134_314_057_728})
        store.insert("inference", now - i * 5, {"prompt_tokens_per_s": 200.0,
                                                "generated_tokens_per_s": 60.0,
                                                "kv_cache_usage_ratio": 0.6,
                                                "in_flight": 0})
        store.insert("cpu", now - i * 5, {"total_pct": 20.0, "core_avg_pct": 20.0,
                                          "core_min_pct": 1.0, "core_max_pct": 55.0})
        store.insert("temperature", now - i * 5, {"cpu_temp_c": 45.0, "gpu_temp_c": 60.0,
                                                  "ssd_temp_c": None})
        store.insert("power", now - i * 5, {"power_w": 30.0})
        store.insert("disk", now - i * 5, {
            "read_bytes_per_s": 2000.0, "write_bytes_per_s": 8000.0,
            "util_pct": 4.0, "read_iops": 2.0, "write_iops": 9.0,
        })
    return store


def test_memory_history_shape_and_downsampling(tmp_path):
    store = seed_store(tmp_path)
    with make_client(tmp_path, store=store) as client:
        body = client.get("/api/v1/memory/history", params={"window": "6h"}).json()
        check_envelope(body, "memory")
        assert body["window"] == "6h"
        points = body["points"]
        assert len(points) > 0
        # chronological (oldest first)
        assert [p["t"] for p in points] == sorted(p["t"] for p in points)
        # 90 samples over 450 s older than 1 h -> 8 one-minute buckets,
        # + 5 seeded fresh points + 1 written by the app's first collection
        assert len(points) == 8 + 5 + 1
        for p in points:
            assert set(p) == {"t", "used_bytes", "model_allocated_bytes",
                              "gtt_used_bytes", "model_gpu_bytes",
                              "dram_read_mb_per_s", "dram_write_mb_per_s"}
            assert p["t"].endswith("Z")
            assert p["used_bytes"] is None or isinstance(p["used_bytes"], int)
            assert p["model_allocated_bytes"] is None or isinstance(p["model_allocated_bytes"], int)
            assert p["gtt_used_bytes"] is None or isinstance(p["gtt_used_bytes"], int)
            assert p["dram_read_mb_per_s"] is None or isinstance(p["dram_read_mb_per_s"], int)


def test_inference_history_shape(tmp_path):
    store = seed_store(tmp_path)
    with make_client(tmp_path, store=store) as client:
        body = client.get("/api/v1/inference/history", params={"window": "1h"}).json()
        check_envelope(body, "inference")
        assert body["window"] == "1h"
        for p in body["points"]:
            assert set(p) == {"t", "prompt_tokens_per_s", "generated_tokens_per_s",
                              "kv_cache_usage_ratio", "in_flight"}
            assert p["in_flight"] is None or isinstance(p["in_flight"], int)


def test_cpu_history_shape(tmp_path):
    store = seed_store(tmp_path)
    with make_client(tmp_path, store=store) as client:
        body = client.get("/api/v1/cpu/history", params={"window": "6h"}).json()
        check_envelope(body, "cpu")
        assert body["window"] == "6h"
        points = body["points"]
        assert len(points) > 0
        # chronological (oldest first)
        assert [p["t"] for p in points] == sorted(p["t"] for p in points)
        # same seeding as memory: 8 one-minute buckets + 5 fresh + 1 from
        # the app's first collection
        assert len(points) == 8 + 5 + 1
        for p in points:
            assert set(p) == {"t", "total_pct", "core_avg_pct",
                              "core_min_pct", "core_max_pct"}
            assert p["t"].endswith("Z")
            for field in ("total_pct", "core_avg_pct", "core_min_pct", "core_max_pct"):
                assert p[field] is None or isinstance(p[field], float), field


def test_temp_history_shape(tmp_path):
    store = seed_store(tmp_path)
    with make_client(tmp_path, store=store) as client:
        body = client.get("/api/v1/temp/history", params={"window": "6h"}).json()
        check_envelope(body, "temperature")
        assert body["window"] == "6h"
        points = body["points"]
        assert len(points) > 0
        # chronological (oldest first)
        assert [p["t"] for p in points] == sorted(p["t"] for p in points)
        # same seeding as memory: 8 one-minute buckets + 5 fresh + 1 from
        # the app's first collection
        assert len(points) == 8 + 5 + 1
        for p in points:
            assert set(p) == {"t", "cpu_c", "gpu_c", "ssd_c"}
            assert p["t"].endswith("Z")
            for field in ("cpu_c", "gpu_c", "ssd_c"):
                assert p[field] is None or isinstance(p[field], float), field


def test_power_history_shape(tmp_path):
    store = seed_store(tmp_path)
    with make_client(tmp_path, store=store) as client:
        body = client.get("/api/v1/power/history", params={"window": "6h"}).json()
        check_envelope(body, "power")
        assert body["window"] == "6h"
        points = body["points"]
        assert len(points) > 0
        assert [p["t"] for p in points] == sorted(p["t"] for p in points)
        assert len(points) == 8 + 5 + 1
        for p in points:
            assert set(p) == {"t", "package_w"}
            assert p["package_w"] is None or isinstance(p["package_w"], float)


def test_disk_history_shape(tmp_path):
    store = seed_store(tmp_path)
    with make_client(tmp_path, store=store) as client:
        body = client.get("/api/v1/disk/history", params={"window": "6h"}).json()
        check_envelope(body, "disk")
        assert body["window"] == "6h"
        points = body["points"]
        assert len(points) > 0
        assert [p["t"] for p in points] == sorted(p["t"] for p in points)
        assert len(points) == 8 + 5 + 1
        for p in points:
            assert set(p) == {"t", "read_bytes_per_s", "write_bytes_per_s", "util_pct"}
            for field in ("read_bytes_per_s", "write_bytes_per_s", "util_pct"):
                assert p[field] is None or isinstance(p[field], float), field


def test_history_window_default_and_all_values(tmp_path):
    store = seed_store(tmp_path)
    with make_client(tmp_path, store=store) as client:
        assert client.get("/api/v1/memory/history").json()["window"] == "1h"
        for window in ("1h", "6h", "24h", "7d"):
            for path in ("/api/v1/memory/history", "/api/v1/inference/history",
                         "/api/v1/cpu/history", "/api/v1/temp/history",
                         "/api/v1/power/history", "/api/v1/disk/history"):
                resp = client.get(path, params={"window": window})
                assert resp.status_code == 200, (path, window)
                assert resp.json()["window"] == window


def test_history_bad_window_is_422(tmp_path):
    with make_client(tmp_path) as client:
        for path in ("/api/v1/memory/history", "/api/v1/inference/history",
                     "/api/v1/cpu/history", "/api/v1/temp/history",
                     "/api/v1/power/history", "/api/v1/disk/history"):
            assert client.get(path, params={"window": "bad"}).status_code == 422


# -- health robustness (ahd-2zr.16) ------------------------------------------


def test_health_survives_a_malformed_envelope(tmp_path):
    """The monitoring endpoint must not 500 because of a bad envelope.

    A half-written envelope (missing ok/stale/timestamp) degrades the
    response instead of raising KeyError through the response model.
    """
    with make_client(tmp_path) as client:
        client.app.state.sampler.latest["memory"] = {"source": "memory"}
        body = client.get("/api/v1/health").json()
        assert body["status"] == "degraded"
        mem = next(s for s in body["sources"] if s["source"] == "memory")
        assert mem["ok"] is False and mem["age_s"] is None
        assert mem["consecutive_failures"] == 0


def test_health_degraded_with_no_collectors(tmp_path):
    """`all([])` is vacuously true: a mis-wired app must not report ok."""
    store = HistoryStore(tmp_path / "none.db")
    app = create_app(
        settings=Settings(db_path=str(tmp_path / "none.db"), sample_interval_s=3600),
        store=store,
        collectors=[],
    )
    with TestClient(app) as client:
        body = client.get("/api/v1/health").json()
        assert body["status"] == "degraded"
        # The sampler is alive but has nothing to poll, so every source is
        # still in its never-collected state; that must read as degraded.
        assert all(s["ok"] is False for s in body["sources"])
        assert all("no collection has completed yet" in (s["error"] or "")
                   for s in body["sources"])
