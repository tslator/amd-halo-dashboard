"""Unit tests for the unified-memory collector (bead ahd-l35, ahd-5c1, ahd-krq)."""

import asyncio
import json
import os
import struct
from pathlib import Path

import pytest
from conftest import FIXTURES

from halo_dashboard.collectors.memory import (
    MemoryCollector,
    _parse_smaps_rollup,
    parse_meminfo,
)

MEMINFO_TEXT = (FIXTURES / "spike1-meminfo.txt").read_text()

# Values from docs/evidence/spike1-meminfo.txt (kB).
MEM_TOTAL_KB = 131166072
MEM_FREE_KB = 2561808
MEM_AVAILABLE_KB = 93025200


def run(coro):
    return asyncio.run(coro)


def make_proc(tmp_path: Path, pids: dict[int, dict[str, str]]) -> Path:
    """Build a fake /proc tree: pids -> {filename: content}."""
    root = tmp_path / "proc"
    for pid, files in pids.items():
        d = root / str(pid)
        d.mkdir(parents=True, exist_ok=True)
        for name, content in files.items():
            (d / name).write_text(content)
    return root


def status_text(vmrss_kb: int) -> str:
    return (
        "Name:   flash_serve\n"
        "State:  S (sleeping)\n"
        f"VmRSS:   {vmrss_kb} kB\n"
        "VmData:  100 kB\n"
    )


SMAPS_TEXT = (
    "Rss:            86446861 kB\n"
    "Shared_Clean:       10840 kB\n"
    "Shared_Dirty:       12345 kB\n"
    "Private_Clean:   81977580 kB\n"
    "Private_Dirty:    4446096 kB\n"
    "Anonymous:        3456404 kB\n"
)

# Live smaps_rollup from the loaded engine, 2026-11-11 (ahd-3uj). Anonymous
# (3,239,456 kB) is a subset of Private_Dirty, so adding it inflates the
# KV/runtime row by ~3 GiB.
SMAPS_LIVE = (
    "Rss:            88843776 kB\n"
    "Shared_Clean:      10840 kB\n"
    "Shared_Dirty:          0 kB\n"
    "Private_Clean:  84603788 kB\n"
    "Private_Dirty:   4229148 kB\n"
    "Anonymous:       3239456 kB\n"
)


def test_split_rows_sum_to_rss():
    """Clean (file-backed) + dirty (KV/runtime) == Rss, no double count."""
    fb, anon = _parse_smaps_rollup(SMAPS_LIVE)
    assert fb + anon == 88843776 * 1024
    assert fb == (84603788 + 10840) * 1024
    assert anon == 4229148 * 1024  # NOT 4229148 + 3239456 (ahd-3uj)


def test_parse_meminfo_kb_to_bytes():
    parsed = parse_meminfo(MEMINFO_TEXT)
    assert parsed["MemTotal"] == MEM_TOTAL_KB * 1024
    assert parsed["MemAvailable"] == MEM_AVAILABLE_KB * 1024
    assert parsed["MemFree"] == MEM_FREE_KB * 1024


def test_success_envelope_and_used_semantics(tmp_path):
    """used = MemTotal - MemAvailable, NEVER MemTotal - MemFree (spike 1 §1)."""
    meminfo = tmp_path / "meminfo"
    meminfo.write_text(MEMINFO_TEXT)
    collector = MemoryCollector(meminfo_path=meminfo, pid_finder=lambda: [])
    result = run(collector.collect())

    assert result["source"] == "memory"
    assert result["ok"] is True
    assert result["stale"] is False
    assert result["error"] is None
    assert result["timestamp"].endswith("Z")

    data = result["data"]
    total = MEM_TOTAL_KB * 1024
    available = MEM_AVAILABLE_KB * 1024
    assert data["total_bytes"] == total
    assert data["available_bytes"] == available
    assert data["used_bytes"] == total - available
    # The MemFree-based number would be ~123 GB ("98% full") — wrong.
    assert data["used_bytes"] != total - MEM_FREE_KB * 1024


def test_engine_absent_is_valid_idle_state(tmp_path):
    """flash_serve not running: model_* null, ok stays true."""
    meminfo = tmp_path / "meminfo"
    meminfo.write_text(MEMINFO_TEXT)
    collector = MemoryCollector(meminfo_path=meminfo, pid_finder=lambda: [])
    result = run(collector.collect())

    assert result["ok"] is True
    assert result["stale"] is False
    data = result["data"]
    assert data["model_allocated_bytes"] is None
    assert data["model_file_backed_bytes"] is None
    assert data["model_anonymous_bytes"] is None
    assert data["model_split_error"] is None  # idle, not a failure to explain


def test_model_allocation_sums_vm_rss_over_pids(tmp_path):
    meminfo = tmp_path / "meminfo"
    meminfo.write_text(MEMINFO_TEXT)
    proc = make_proc(tmp_path, {
        111: {"status": status_text(1000), "smaps_rollup": SMAPS_TEXT},
        222: {"status": status_text(500)},  # no smaps_rollup -> split unavailable
    })
    collector = MemoryCollector(
        meminfo_path=meminfo, proc_root=proc, pid_finder=lambda: [111, 222]
    )
    data = run(collector.collect())["data"]

    assert data["model_allocated_bytes"] == (1000 + 500) * 1024
    # smaps seen on at least one pid -> split reported (only pid 111 had it)
    assert data["model_file_backed_bytes"] == (81977580 + 10840) * 1024
    # Private_Dirty + Shared_Dirty; Anonymous (3456404) is already inside
    # Private_Dirty and must not be added again (ahd-3uj).
    assert data["model_anonymous_bytes"] == (4446096 + 12345) * 1024


def test_dead_pid_between_pgrep_and_read_is_skipped(tmp_path):
    meminfo = tmp_path / "meminfo"
    meminfo.write_text(MEMINFO_TEXT)
    proc = make_proc(tmp_path, {111: {"status": status_text(700)}})
    collector = MemoryCollector(
        meminfo_path=meminfo, proc_root=proc, pid_finder=lambda: [111, 999]
    )
    result = run(collector.collect())
    assert result["ok"] is True
    assert result["data"]["model_allocated_bytes"] == 700 * 1024


# ── split-failure diagnostics (bead ahd-4ug) ─────────────────────────────────


def split_collector(tmp_path, pids):
    meminfo = tmp_path / "meminfo"
    meminfo.write_text(MEMINFO_TEXT)
    proc = make_proc(tmp_path, pids)
    return MemoryCollector(
        meminfo_path=meminfo, proc_root=proc, pid_finder=lambda: list(pids)
    )


@pytest.mark.skipif(os.geteuid() == 0, reason="root bypasses file permissions")
def test_smaps_permission_denied_names_the_reason(tmp_path):
    """EPERM/EACCES on smaps_rollup: split null, reason surfaced, ok stays true.

    This is the live failure mode: the backend runs as its own uid while
    flash_serve runs as the operator, and the open needs ptrace-read access.
    """
    pids = {111: {"status": status_text(700), "smaps_rollup": SMAPS_TEXT}}
    collector = split_collector(tmp_path, pids)
    (collector.proc_root / "111" / "smaps_rollup").chmod(0o000)
    result = run(collector.collect())

    assert result["ok"] is True and result["stale"] is False
    data = result["data"]
    assert data["model_allocated_bytes"] == 700 * 1024  # status is world-readable
    assert data["model_file_backed_bytes"] is None
    assert data["model_anonymous_bytes"] is None
    assert "permission denied" in data["model_split_error"]
    assert "CAP_SYS_PTRACE" in data["model_split_error"]


def test_partial_split_is_flagged_as_partial(tmp_path):
    pids = {
        111: {"status": status_text(700), "smaps_rollup": SMAPS_TEXT},
        222: {"status": status_text(100), "smaps_rollup": SMAPS_TEXT},
    }
    collector = split_collector(tmp_path, pids)
    (collector.proc_root / "222" / "smaps_rollup").chmod(0o000)
    if os.access(collector.proc_root / "222" / "smaps_rollup", os.R_OK):
        pytest.skip("file permissions not enforced for this user")
    data = run(collector.collect())["data"]

    assert data["model_file_backed_bytes"] == (81977580 + 10840) * 1024  # pid 111 only
    assert data["model_split_error"].startswith("partial:")


def test_missing_smaps_file_while_engine_live_is_explained(tmp_path):
    """No smaps_rollup at all (kernel without CONFIG_SMAPS): reason, not a bare dash."""
    collector = split_collector(tmp_path, {111: {"status": status_text(700)}})
    data = run(collector.collect())["data"]
    assert data["model_file_backed_bytes"] is None
    assert "smaps_rollup unavailable" in data["model_split_error"]


def test_complete_split_has_no_error(tmp_path):
    collector = split_collector(
        tmp_path, {111: {"status": status_text(700), "smaps_rollup": SMAPS_TEXT}}
    )
    data = run(collector.collect())["data"]
    assert data["model_file_backed_bytes"] == (81977580 + 10840) * 1024
    assert data["model_split_error"] is None


def test_meminfo_failure_serves_last_good_then_null():
    collector = MemoryCollector(meminfo_path="/nonexistent/meminfo", pid_finder=lambda: [])

    # Never succeeded: data null, ok false, stale true, error present.
    bad = run(collector.collect())
    assert bad["ok"] is False and bad["stale"] is True
    assert bad["data"] is None
    assert isinstance(bad["error"], str) and bad["error"]

    # Recover: last good is now established.
    good_path = "/tmp/opencode/ahd-test-meminfo.txt"
    Path(good_path).write_text(MEMINFO_TEXT)
    collector.meminfo_path = Path(good_path)
    good = run(collector.collect())
    assert good["ok"] is True

    # Fail again: last good value served with stale:true, timestamp = last good.
    collector.meminfo_path = Path("/nonexistent/meminfo")
    stale = run(collector.collect())
    assert stale["ok"] is False and stale["stale"] is True
    assert stale["data"] == good["data"]
    assert stale["timestamp"] == good["timestamp"]
    assert stale["error"]


# ── GPU-side (GTT / kfd / gpu_metrics) fields — bead ahd-krq ─────────────────

# Live values from amd-halo.local, 2026-11-11.
GTT_USED = 30309634048
GTT_TOTAL = 133143986176
VRAM_USED = 225525760
VRAM_TOTAL = 536870912


def make_gpu_sysfs(tmp_path: Path, revision: tuple[int, int] = (3, 0),
                   dram: tuple[int, int] = (59258, 6658)) -> Path:
    """Fake /sys/class/drm/card0/device with live-validated values."""
    dev = tmp_path / "card0-device"
    dev.mkdir()
    (dev / "mem_info_gtt_used").write_text(f"{GTT_USED}\n")
    (dev / "mem_info_gtt_total").write_text(f"{GTT_TOTAL}\n")
    (dev / "mem_info_vram_used").write_text(f"{VRAM_USED}\n")
    (dev / "mem_info_vram_total").write_text(f"{VRAM_TOTAL}\n")
    blob = bytearray(264)
    struct.pack_into("<HBB", blob, 0, 264, revision[0], revision[1])
    struct.pack_into("<HH", blob, 94, *dram)
    (dev / "gpu_metrics").write_bytes(bytes(blob))
    return dev


def make_kfd(tmp_path: Path, pids: dict[int, dict[str, int]]) -> Path:
    """Fake /sys/class/kfd/kfd/proc: pid -> {vram_<node>: bytes}."""
    root = tmp_path / "kfd-proc"
    for pid, files in pids.items():
        d = root / str(pid)
        d.mkdir(parents=True)
        for name, value in files.items():
            (d / name).write_text(f"{value}\n")
    return root


def gpu_collector(tmp_path, pid_finder=lambda: [], kfd=None):
    meminfo = tmp_path / "meminfo"
    meminfo.write_text(MEMINFO_TEXT)
    return MemoryCollector(
        meminfo_path=meminfo,
        pid_finder=pid_finder,
        drm_device_path=make_gpu_sysfs(tmp_path),
        kfd_proc_path=kfd or (tmp_path / "kfd-missing"),
    )


def test_gpu_sysfs_fields_parsed(tmp_path):
    data = run(gpu_collector(tmp_path).collect())["data"]
    assert data["gtt_used_bytes"] == GTT_USED
    assert data["gtt_total_bytes"] == GTT_TOTAL
    assert data["vram_used_bytes"] == VRAM_USED
    assert data["vram_total_bytes"] == VRAM_TOTAL
    assert data["dram_read_mb_per_s"] == 59258
    assert data["dram_write_mb_per_s"] == 6658


def test_gpu_metrics_wrong_revision_yields_null_bandwidth(tmp_path):
    meminfo = tmp_path / "meminfo"
    meminfo.write_text(MEMINFO_TEXT)
    collector = MemoryCollector(
        meminfo_path=meminfo, pid_finder=lambda: [],
        drm_device_path=make_gpu_sysfs(tmp_path, revision=(2, 4)),
        kfd_proc_path=tmp_path / "kfd-missing",
    )
    data = run(collector.collect())["data"]
    assert data["dram_read_mb_per_s"] is None
    assert data["dram_write_mb_per_s"] is None
    assert data["gtt_used_bytes"] == GTT_USED  # plain sysfs still parsed


def test_missing_gpu_sysfs_is_null_not_error(tmp_path):
    """Non-Halo host: GPU fields null, source still ok (meminfo defines it)."""
    meminfo = tmp_path / "meminfo"
    meminfo.write_text(MEMINFO_TEXT)
    collector = MemoryCollector(
        meminfo_path=meminfo, pid_finder=lambda: [],
        drm_device_path=tmp_path / "no-drm", kfd_proc_path=tmp_path / "no-kfd",
    )
    result = run(collector.collect())
    assert result["ok"] is True
    data = result["data"]
    assert data["gtt_used_bytes"] is None
    assert data["model_gpu_bytes"] is None
    assert data["dram_read_mb_per_s"] is None


def test_kfd_vram_sums_over_engine_pids(tmp_path):
    kfd = make_kfd(tmp_path, {
        111: {"vram_25586": 30288457728},
        222: {"vram_25586": 1000, "vram_9999": 2000},
    })
    collector = gpu_collector(tmp_path, pid_finder=lambda: [111, 222, 333], kfd=kfd)
    data = run(collector.collect())["data"]
    assert data["model_gpu_bytes"] == 30288457728 + 1000 + 2000  # 333 has no entry


def test_kfd_absent_for_all_pids_is_null(tmp_path):
    data = run(gpu_collector(tmp_path, pid_finder=lambda: [111]).collect())["data"]
    assert data["model_gpu_bytes"] is None
