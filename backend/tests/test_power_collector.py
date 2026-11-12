"""Unit tests for the package-power collector (bead ahd-88y.2)."""

import asyncio
from pathlib import Path

from halo_dashboard.collectors.power import PowerCollector


def run(coro):
    return asyncio.run(coro)


def make_hwmon(
    tmp_path: Path,
    dirs: dict[str, dict[str, str]],
) -> Path:
    """Build a fake /sys/class/hwmon tree: {hwmonN: {filename: content}}."""
    root = tmp_path / "hwmon"
    for name, files in dirs.items():
        d = root / name
        d.mkdir(parents=True)
        for filename, content in files.items():
            (d / filename).write_text(content)
    return root


def make_collector(tmp_path: Path) -> PowerCollector:
    """amdgpu in hwmon1 (hwmon0 is a decoy sensor), average = 75.3 W."""
    root = make_hwmon(
        tmp_path,
        {
            "hwmon0": {"name": "k10temp"},
            "hwmon1": {"name": "amdgpu", "power1_average": "75300000\n"},
        },
    )
    return PowerCollector(hwmon_root=root)


def test_discovers_amdgpu_dir_and_converts_microwatts(tmp_path):
    collector = make_collector(tmp_path)
    result = run(collector.collect())

    assert result["source"] == "power"
    assert result["ok"] is True
    assert result["stale"] is False
    assert result["error"] is None
    assert result["timestamp"].endswith("Z")

    data = result["data"]
    assert data["power_w"] == 75.3  # 75300000 uW -> W
    assert data["power_source"] == "power1_average"


def test_falls_back_to_power1_input(tmp_path):
    root = make_hwmon(
        tmp_path,
        {"hwmon0": {"name": "amdgpu", "power1_input": "42500000\n"}},
    )
    data = run(PowerCollector(hwmon_root=root).collect())["data"]
    assert data["power_w"] == 42.5
    assert data["power_source"] == "power1_input"


def test_average_preferred_when_both_present(tmp_path):
    root = make_hwmon(
        tmp_path,
        {
            "hwmon0": {
                "name": "amdgpu",
                "power1_average": "75300000",
                "power1_input": "99000000",
            },
        },
    )
    data = run(PowerCollector(hwmon_root=root).collect())["data"]
    assert data["power_w"] == 75.3
    assert data["power_source"] == "power1_average"


def test_missing_hwmon_root_is_a_failure(tmp_path):
    collector = PowerCollector(hwmon_root=tmp_path / "no-such-hwmon")
    result = run(collector.collect())
    assert result["ok"] is False and result["stale"] is True
    assert result["data"] is None
    assert isinstance(result["error"], str) and result["error"]


def test_no_amdgpu_directory_is_a_failure(tmp_path):
    root = make_hwmon(
        tmp_path,
        {"hwmon0": {"name": "k10temp"}, "hwmon1": {"name": "nvme"}},
    )
    result = run(PowerCollector(hwmon_root=root).collect())
    assert result["ok"] is False and result["stale"] is True
    assert result["data"] is None


def test_amdgpu_dir_without_power_files_is_a_failure(tmp_path):
    root = make_hwmon(tmp_path, {"hwmon0": {"name": "amdgpu"}})
    result = run(PowerCollector(hwmon_root=root).collect())
    assert result["ok"] is False and result["stale"] is True
    assert result["data"] is None


def test_unparsable_power_value_is_a_failure(tmp_path):
    root = make_hwmon(
        tmp_path,
        {"hwmon0": {"name": "amdgpu", "power1_average": "garbage\n"}},
    )
    result = run(PowerCollector(hwmon_root=root).collect())
    assert result["ok"] is False and result["stale"] is True
    assert result["data"] is None


def test_failure_serves_last_good_then_null(tmp_path):
    """Last-good/stale envelope, mirroring the CPU collector behavior."""
    collector = make_collector(tmp_path)
    good = run(collector.collect())
    assert good["ok"] is True
    assert good["data"]["power_w"] == 75.3

    # The power file vanishes (driver reload): stale envelope with last good.
    (collector.hwmon_root / "hwmon1" / "power1_average").unlink()
    stale = run(collector.collect())
    assert stale["ok"] is False and stale["stale"] is True
    assert stale["data"] == good["data"]
    assert stale["timestamp"] == good["timestamp"]
    assert stale["error"]

    # Recovery: fresh reading, ok=true again.
    (collector.hwmon_root / "hwmon1" / "power1_average").write_text("61000000\n")
    recovered = run(collector.collect())
    assert recovered["ok"] is True
    assert recovered["data"]["power_w"] == 61.0


def test_unreadable_name_file_does_not_break_discovery(tmp_path):
    """A hwmon dir whose name file cannot be read is skipped, not fatal."""
    root = make_hwmon(
        tmp_path,
        {
            "hwmon0": {"name": "amdgpu", "power1_average": "30000000"},
            "hwmon1": {},  # name file absent -> unreadable
        },
    )
    data = run(PowerCollector(hwmon_root=root).collect())["data"]
    assert data["power_w"] == 30.0
