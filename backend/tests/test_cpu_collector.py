"""Unit tests for the CPU collector (bead ahd-kx5.1)."""

import asyncio
from pathlib import Path

from halo_dashboard.collectors.cpu import CpuCollector, parse_proc_stat


def run(coro):
    return asyncio.run(coro)


def stat_text(agg: list[int], cores: dict[str, list[int]]) -> str:
    """Build a /proc/stat body: agg/cores are the 8 counter fields."""
    lines = ["cpu " + " ".join(str(v) for v in agg)]
    for label, values in cores.items():
        lines.append(f"{label} " + " ".join(str(v) for v in values))
    return "\n".join(lines) + "\n"


# Tick 2 deltas (tick 1 is all zeros, so the values *are* the deltas).
# cpu0: busy 50/100 -> 50%; cpu1: busy 20/100 -> 20%.
# Aggregate = column sums: busy 70/200 -> 35%.
CPU0 = [50, 0, 0, 50, 0, 0, 0, 0]
CPU1 = [10, 0, 10, 70, 10, 0, 0, 0]
AGG = [60, 0, 10, 120, 10, 0, 0, 0]

TICK1 = stat_text([0] * 8, {"cpu0": [0] * 8, "cpu1": [0] * 8})
TICK2 = stat_text(AGG, {"cpu0": CPU0, "cpu1": CPU1})


def make_collector(tmp_path: Path, stat: str) -> CpuCollector:
    stat_file = tmp_path / "stat"
    stat_file.write_text(stat)
    return CpuCollector(
        stat_path=stat_file,
        loadavg_path=tmp_path / "loadavg-missing",
        sysfs_cpu_root=tmp_path / "cpu-missing",
    )


def test_parse_proc_stat_splits_aggregate_and_cores():
    text = (
        "cpu  60 0 10 120 10 0 0 0 0 0\n"
        "cpu0 50 0 0 50 0 0 0 0\n"
        "cpu1 10 0 10 70 10 0 0 0\n"
        "intr 12345 0 0\n"
        "ctxt 999\n"
    )
    agg, cores = parse_proc_stat(text)
    assert agg == (60, 0, 10, 120, 10, 0, 0, 0)  # extra guest fields ignored
    assert list(cores) == ["cpu0", "cpu1"]
    assert cores["cpu1"] == (10, 0, 10, 70, 10, 0, 0, 0)


def test_first_poll_has_null_pcts_but_is_ok(tmp_path):
    """No baseline yet: every pct field null, ok=true (fail-soft warm-up)."""
    collector = make_collector(tmp_path, TICK1)
    result = run(collector.collect())

    assert result["source"] == "cpu"
    assert result["ok"] is True
    assert result["stale"] is False
    assert result["error"] is None
    assert result["timestamp"].endswith("Z")

    data = result["data"]
    for field in (
        "total_pct", "core_avg_pct", "core_min_pct", "core_max_pct",
        "user_pct", "system_pct", "iowait_pct", "steal_pct", "per_core_pct",
    ):
        assert data[field] is None, field
    assert data["core_count"] == 2


def test_delta_math_between_ticks(tmp_path):
    """USER_HZ cancels in the ratio: pct comes purely from the deltas."""
    collector = make_collector(tmp_path, TICK1)
    run(collector.collect())  # establish baseline
    collector.stat_path.write_text(TICK2)
    data = run(collector.collect())["data"]

    assert data["total_pct"] == 35.0  # busy (60+10) / total 200
    assert data["user_pct"] == 30.0  # (60+0)/200
    assert data["system_pct"] == 5.0  # (10+0+0)/200
    assert data["iowait_pct"] == 5.0  # 10/200
    assert data["steal_pct"] == 0.0
    assert data["per_core_pct"] == [50.0, 20.0]
    assert data["core_avg_pct"] == 35.0
    assert data["core_min_pct"] == 20.0
    assert data["core_max_pct"] == 50.0
    assert data["core_count"] == 2


def test_second_tick_is_relative_not_absolute(tmp_path):
    """Counters keep running: pct uses only the newest delta, not since boot."""
    collector = make_collector(tmp_path, TICK1)
    run(collector.collect())
    collector.stat_path.write_text(TICK2)
    run(collector.collect())
    # Tick 3: cpu0 goes idle, cpu1 stays busy at 20/100.
    collector.stat_path.write_text(
        stat_text(
            [v + d for v, d in zip(AGG, [10, 0, 10, 170, 10, 0, 0, 0], strict=True)],
            {
                "cpu0": [v + d for v, d in zip(CPU0, [0, 0, 0, 100, 0, 0, 0, 0], strict=True)],
                "cpu1": [v + d for v, d in zip(CPU1, [10, 0, 10, 70, 10, 0, 0, 0], strict=True)],
            },
        )
    )
    data = run(collector.collect())["data"]
    # cpu0 delta: busy 0/200 -> 0%; cpu1 delta: busy 20/100 -> 20%.
    assert data["per_core_pct"] == [0.0, 20.0]
    assert data["total_pct"] == 10.0  # busy 20 / total 200


def test_core_count_change_resets_baseline(tmp_path):
    collector = make_collector(tmp_path, TICK1)
    run(collector.collect())
    collector.stat_path.write_text(TICK2)
    warmed = run(collector.collect())
    assert warmed["data"]["total_pct"] == 35.0

    # A core appears (hotplug): stored deltas are meaningless -> nulls again.
    collector.stat_path.write_text(
        stat_text(AGG, {"cpu0": CPU0, "cpu1": CPU1, "cpu2": [0] * 8})
    )
    result = run(collector.collect())
    assert result["ok"] is True
    data = result["data"]
    assert data["total_pct"] is None
    assert data["per_core_pct"] is None
    assert data["core_count"] == 3

    # And the *next* poll computes deltas against the new 3-core baseline.
    collector.stat_path.write_text(
        stat_text(
            [v + d for v, d in zip(AGG, [20, 0, 0, 20, 0, 0, 0, 0], strict=True)],
            {
                "cpu0": CPU0,
                "cpu1": CPU1,
                "cpu2": [20, 0, 0, 20, 0, 0, 0, 0],
            },
        )
    )
    data = run(collector.collect())["data"]
    assert data["per_core_pct"] == [0.0, 0.0, 50.0]


def test_missing_loadavg_and_cpufreq_are_nulls_not_errors(tmp_path):
    """make_collector points both at nonexistent paths."""
    collector = make_collector(tmp_path, TICK1)
    result = run(collector.collect())
    assert result["ok"] is True
    data = result["data"]
    assert data["loadavg_1m"] is None
    assert data["loadavg_5m"] is None
    assert data["loadavg_15m"] is None
    assert data["freq_avg_mhz"] is None
    assert data["freq_max_mhz"] is None
    assert data["freq_min_mhz"] is None


def test_loadavg_and_cpufreq_parsed(tmp_path):
    collector = make_collector(tmp_path, TICK1)
    (tmp_path / "loadavg-missing").write_text("0.52 0.58 0.59 2/1234 5678\n")
    for cpu, khz in (("cpu0", 2400000), ("cpu1", 1200000)):
        d = tmp_path / "cpu-missing" / cpu / "cpufreq"
        d.mkdir(parents=True)
        (d / "scaling_cur_freq").write_text(f"{khz}\n")
    # Pseudo-directories must not be picked up by the cpu[0-9]* glob.
    idle = tmp_path / "cpu-missing" / "cpuidle" / "cpu0"
    idle.mkdir(parents=True)

    data = run(collector.collect())["data"]
    assert data["loadavg_1m"] == 0.52
    assert data["loadavg_5m"] == 0.58
    assert data["loadavg_15m"] == 0.59
    assert data["freq_avg_mhz"] == 1800.0
    assert data["freq_max_mhz"] == 2400.0
    assert data["freq_min_mhz"] == 1200.0


def test_partial_cpufreq_only_counts_readable_cores(tmp_path):
    collector = make_collector(tmp_path, TICK1)
    d0 = tmp_path / "cpu-missing" / "cpu0" / "cpufreq"
    d0.mkdir(parents=True)
    (d0 / "scaling_cur_freq").write_text("1600000\n")
    # cpu1 directory exists but the file is absent.
    (tmp_path / "cpu-missing" / "cpu1" / "cpufreq").mkdir(parents=True)

    data = run(collector.collect())["data"]
    assert data["freq_avg_mhz"] == 1600.0
    assert data["freq_max_mhz"] == 1600.0
    assert data["freq_min_mhz"] == 1600.0


def test_stat_failure_serves_last_good_then_null(tmp_path):
    """Only /proc/stat defines ok/stale (mirrors the meminfo behavior)."""
    collector = CpuCollector(
        stat_path=tmp_path / "nonexistent-stat",
        loadavg_path=tmp_path / "loadavg-missing",
        sysfs_cpu_root=tmp_path / "cpu-missing",
    )

    # Never succeeded: data null, ok false, stale true, error present.
    bad = run(collector.collect())
    assert bad["ok"] is False and bad["stale"] is True
    assert bad["data"] is None
    assert isinstance(bad["error"], str) and bad["error"]

    # Recover: last good is now established.
    good = tmp_path / "stat"
    good.write_text(TICK1)
    collector.stat_path = good
    first = run(collector.collect())
    assert first["ok"] is True
    good.write_text(TICK2)
    good_result = run(collector.collect())
    assert good_result["ok"] is True
    assert good_result["data"]["total_pct"] == 35.0

    # Fail again: last good value served with stale:true, timestamp = last good.
    collector.stat_path = tmp_path / "nonexistent-stat"
    stale = run(collector.collect())
    assert stale["ok"] is False and stale["stale"] is True
    assert stale["data"] == good_result["data"]
    assert stale["timestamp"] == good_result["timestamp"]
    assert stale["error"]


def test_unparsable_stat_is_a_failure(tmp_path):
    """A stat file with no usable cpu lines degrades like an unreadable one."""
    collector = make_collector(tmp_path, "intr 1 2 3\nctxt 4\n")
    result = run(collector.collect())
    assert result["ok"] is False and result["stale"] is True
    assert result["data"] is None
