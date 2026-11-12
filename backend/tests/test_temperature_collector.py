"""Unit tests for the temperature collector (bead ahd-88y.1).

Fixture dirs mirror the real /sys/class/hwmon layout (hwmonN/name +
temp1_input) with the indices assigned by the helper, proving the
collector discovers sensors by name and never hardcodes hwmonN.
"""

import asyncio
from pathlib import Path

from halo_dashboard.collectors.temperature import (
    TempCollector,
    discover_hwmon_dirs,
    read_temp_c,
)


def run(coro):
    return asyncio.run(coro)


def make_hwmon(root: Path, sensors: dict[str, int | str]) -> Path:
    """Build <root>/hwmonN/{name,temp1_input} for each {driver: value}.

    Values are raw millidegree strings/ints; a dir index is allocated per
    entry in insertion order, so callers control nothing about ordering.
    """
    for i, (driver, value) in enumerate(sensors.items()):
        d = root / f"hwmon{i}"
        d.mkdir(parents=True, exist_ok=True)
        (d / "name").write_text(f"{driver}\n")
        (d / "temp1_input").write_text(f"{value}\n")
    return root


def make_collector(root: Path, sensors: dict[str, int | str]) -> TempCollector:
    make_hwmon(root, sensors)
    return TempCollector(hwmon_root=root)


ALL = {"k10temp": 45500, "amdgpu": 61000, "nvme": 39000}


def test_discover_hwmon_dirs_maps_names(tmp_path):
    root = tmp_path / "hwmon"
    make_hwmon(root, ALL)
    # A dir without a name file must be ignored.
    (root / "hwmon9").mkdir()
    dirs = discover_hwmon_dirs(root)
    assert set(dirs) == {"k10temp", "amdgpu", "nvme"}
    assert dirs["k10temp"] == root / "hwmon0"
    assert dirs["nvme"] == root / "hwmon2"


def test_discover_missing_root_is_empty(tmp_path):
    assert discover_hwmon_dirs(tmp_path / "nonexistent") == {}


def test_read_temp_c_converts_millidegrees(tmp_path):
    make_hwmon(tmp_path, {"k10temp": 45500})
    assert read_temp_c(tmp_path / "hwmon0") == 45.5


def test_all_sensors_parsed(tmp_path):
    collector = make_collector(tmp_path, ALL)
    result = run(collector.collect())

    assert result["source"] == "temperature"
    assert result["ok"] is True
    assert result["stale"] is False
    assert result["error"] is None
    assert result["timestamp"].endswith("Z")

    data = result["data"]
    assert data["cpu_temp_c"] == 45.5
    assert data["gpu_temp_c"] == 61.0
    assert data["ssd_temp_c"] == 39.0


def test_millidegrees_edge_values(tmp_path):
    collector = make_collector(
        tmp_path, {"k10temp": -500, "amdgpu": 0, "nvme": 23456}
    )
    data = run(collector.collect())["data"]
    assert data["cpu_temp_c"] == -0.5
    assert data["gpu_temp_c"] == 0.0
    assert data["ssd_temp_c"] == 23.5


def test_missing_nvme_is_null_field_only(tmp_path):
    collector = make_collector(tmp_path, {"k10temp": 45500, "amdgpu": 61000})
    result = run(collector.collect())
    assert result["ok"] is True
    assert result["data"]["ssd_temp_c"] is None


def test_single_primary_is_enough(tmp_path):
    only_gpu = make_collector(tmp_path, {"amdgpu": 61000})
    result = run(only_gpu.collect())
    assert result["ok"] is True
    assert result["data"]["cpu_temp_c"] is None
    assert result["data"]["gpu_temp_c"] == 61.0

    only_cpu = make_collector(tmp_path / "b", {"k10temp": 45500})
    result = run(only_cpu.collect())
    assert result["ok"] is True
    assert result["data"]["cpu_temp_c"] == 45.5
    assert result["data"]["gpu_temp_c"] is None


def test_both_primaries_missing_degrades_to_last_good(tmp_path):
    root = tmp_path / "hwmon"
    collector = make_collector(root, ALL)
    good = run(collector.collect())
    assert good["ok"] is True

    # Primaries become unreadable: last good served with stale:true.
    (root / "hwmon0" / "temp1_input").write_text("")  # k10temp
    (root / "hwmon1" / "temp1_input").write_text("")  # amdgpu
    stale = run(collector.collect())
    assert stale["ok"] is False and stale["stale"] is True
    assert stale["data"] == good["data"]
    assert stale["timestamp"] == good["timestamp"]
    assert stale["error"]

    # Recover: a fresh reading replaces the stale one.
    (root / "hwmon0" / "temp1_input").write_text("50000\n")
    recovered = run(collector.collect())
    assert recovered["ok"] is True
    assert recovered["data"]["cpu_temp_c"] == 50.0


def test_never_succeeded_yields_null_data(tmp_path):
    """Empty hwmon root: failure envelope with data null."""
    collector = TempCollector(hwmon_root=tmp_path / "nonexistent")
    result = run(collector.collect())
    assert result["ok"] is False and result["stale"] is True
    assert result["data"] is None
    assert isinstance(result["error"], str) and result["error"]


def test_unparsable_primary_is_a_failure(tmp_path):
    """Garbage in both primary temp1_input files degrades like absence."""
    collector = make_collector(
        tmp_path, {"k10temp": "not-a-number", "amdgpu": "junk", "nvme": 39000}
    )
    result = run(collector.collect())
    assert result["ok"] is False and result["stale"] is True
    assert result["data"] is None


def test_unparsable_nvme_is_null_field_only(tmp_path):
    collector = make_collector(tmp_path, {**ALL, "nvme": "junk"})
    result = run(collector.collect())
    assert result["ok"] is True
    assert result["data"]["ssd_temp_c"] is None
    assert result["data"]["cpu_temp_c"] == 45.5
