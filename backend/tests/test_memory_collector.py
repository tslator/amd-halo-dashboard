"""Unit tests for the unified-memory collector (bead ahd-l35, ahd-5c1)."""

import asyncio
import json
from pathlib import Path

from conftest import FIXTURES

from halo_dashboard.collectors.memory import MemoryCollector, parse_meminfo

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
    "Rss:            86434516 kB\n"
    "Shared_Clean:       10840 kB\n"
    "Private_Clean:   81977580 kB\n"
    "Private_Dirty:    4446096 kB\n"
    "Anonymous:        3456404 kB\n"
)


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
    assert data["model_file_backed_bytes"] == 81977580 * 1024
    assert data["model_anonymous_bytes"] == (4446096 + 3456404) * 1024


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
