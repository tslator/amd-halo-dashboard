"""CPU utilization collector (bead ahd-kx5.1).

Sources:

- ``/proc/stat`` — the aggregate ``cpu`` line plus per-core ``cpuN`` lines
  (user nice system idle iowait irq softirq steal, proc(5)). Counters are
  jiffies since boot, so utilization is only meaningful as a *delta*
  between two sampler ticks; the tick interval and USER_HZ cancel out in
  the ratio, so absolute jiffy values are never reported.
  ``busy = user + nice + system + irq + softirq + steal`` and
  ``idle = idle + iowait``; the two sum to the total delta by
  construction. ``guest``/``guest_nice`` are ignored: on Linux they are
  already counted inside ``user``/``nice`` (proc(5)).
- ``/proc/loadavg`` — the 1/5/15-minute run-queue averages.
- ``/sys/devices/system/cpu/cpu*/cpufreq/scaling_cur_freq`` — current
  governor-selected frequency per core (kHz).

The first poll has no baseline, so every ``*_pct`` field is null with
``ok=true`` — a valid warm-up state, not an error (same fail-soft idiom
as the memory collector). A change in core count (CPU hotplug, or a
container with a changing cpuset) invalidates the stored deltas, so the
baseline resets and the next poll reports nulls again.

``loadavg`` and cpufreq are best-effort: absent or unreadable files (non-
Halo host, governor without hardware states) yield nulls without
degrading the source. Only ``/proc/stat`` itself failing to read or parse
degrades it to the last-good/stale envelope.
"""

from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path
from typing import Any

from .base import LastGoodMixin, utc_now_iso

# The eight counter fields after the "cpu"/"cpuN" label (proc(5)).
_FIELD_COUNT = 8
_USER, _NICE, _SYSTEM, _IDLE, _IOWAIT, _IRQ, _SOFTIRQ, _STEAL = range(_FIELD_COUNT)

# Every percentage field; all null until a baseline exists.
_PCT_FIELDS = (
    "total_pct",
    "core_avg_pct",
    "core_min_pct",
    "core_max_pct",
    "user_pct",
    "system_pct",
    "iowait_pct",
    "steal_pct",
)

_KHZ_PER_MHZ = 1000


def _parse_cpu_fields(rest: str) -> tuple[int, ...] | None:
    parts = rest.split()
    if len(parts) < _FIELD_COUNT:
        return None
    try:
        return tuple(int(value) for value in parts[:_FIELD_COUNT])  # type: ignore[return-value]
    except ValueError:
        return None


def parse_proc_stat(
    text: str,
) -> tuple[tuple[int, ...] | None, dict[str, tuple[int, ...]]]:
    """Return (aggregate cpu line, {cpuN label: counters}) from /proc/stat."""
    aggregate: tuple[int, ...] | None = None
    cores: dict[str, tuple[int, ...]] = {}
    for line in text.splitlines():
        label, _, rest = line.partition(" ")
        if label == "cpu":
            aggregate = _parse_cpu_fields(rest)
        elif label.startswith("cpu") and label[3:].isdigit():
            values = _parse_cpu_fields(rest)
            if values is not None:
                cores[label] = values
    return aggregate, cores


def _pct(part: int, total: int) -> float:
    return round(100.0 * part / total, 2) if total else 0.0


def utilization(prev: tuple[int, ...], cur: tuple[int, ...]) -> dict[str, float]:
    """Percentage breakdown of one cpu line from the delta between ticks.

    Counter wrap/reset (delta < 0) is clamped to 0 so a reboot mid-sampling
    degrades to "no work seen" rather than negative percentages.
    """
    d = [max(0, c - p) for p, c in zip(prev, cur, strict=True)]
    total = sum(d)
    busy = d[_USER] + d[_NICE] + d[_SYSTEM] + d[_IRQ] + d[_SOFTIRQ] + d[_STEAL]
    return {
        "total_pct": _pct(busy, total),
        "user_pct": _pct(d[_USER] + d[_NICE], total),
        "system_pct": _pct(d[_SYSTEM] + d[_IRQ] + d[_SOFTIRQ], total),
        "iowait_pct": _pct(d[_IOWAIT], total),
        "steal_pct": _pct(d[_STEAL], total),
    }


def parse_loadavg(text: str) -> tuple[float, float, float]:
    """First three whitespace-separated fields of /proc/loadavg."""
    parts = text.split()
    if len(parts) < 3:
        raise ValueError(f"unexpected /proc/loadavg content: {text!r}")
    return float(parts[0]), float(parts[1]), float(parts[2])


class CpuCollector(LastGoodMixin):
    name = "cpu"

    def __init__(
        self,
        stat_path: str | Path = "/proc/stat",
        loadavg_path: str | Path = "/proc/loadavg",
        sysfs_cpu_root: str | Path = "/sys/devices/system/cpu",
    ) -> None:
        super().__init__()
        self.stat_path = Path(stat_path)
        self.loadavg_path = Path(loadavg_path)
        self.sysfs_cpu_root = Path(sysfs_cpu_root)
        self._prev_agg: tuple[int, ...] | None = None
        self._prev_cores: dict[str, tuple[int, ...]] = {}

    def reset(self) -> None:
        super().reset()
        self._prev_agg = None
        self._prev_cores = {}

    # -- blocking work (runs in a thread) --------------------------------

    def _read_sync(self) -> dict[str, Any]:
        aggregate, cores = parse_proc_stat(self.stat_path.read_text())
        if aggregate is None or not cores:
            raise ValueError("no usable cpu/cpuN lines in /proc/stat")
        core_count = len(cores)

        if self._prev_agg is None or len(self._prev_cores) != core_count:
            # First poll, or core count changed: baseline resets, pct null.
            self._prev_agg, self._prev_cores = aggregate, cores
            data: dict[str, Any] = dict.fromkeys(_PCT_FIELDS)
            data["per_core_pct"] = None
        else:
            agg = utilization(self._prev_agg, aggregate)
            per_core = [
                utilization(self._prev_cores[label], values)["total_pct"]
                for label, values in cores.items()
            ]
            data = {
                "total_pct": agg["total_pct"],
                "core_avg_pct": round(sum(per_core) / len(per_core), 2),
                "core_min_pct": min(per_core),
                "core_max_pct": max(per_core),
                "user_pct": agg["user_pct"],
                "system_pct": agg["system_pct"],
                "iowait_pct": agg["iowait_pct"],
                "steal_pct": agg["steal_pct"],
                "per_core_pct": per_core,
            }
            self._prev_agg, self._prev_cores = aggregate, cores
        data["core_count"] = core_count
        data.update(self._read_best_effort())
        return data

    def _read_best_effort(self) -> dict[str, Any]:
        """loadavg + cpufreq readings; absent files give nulls, never raise."""
        try:
            load1, load5, load15 = parse_loadavg(self.loadavg_path.read_text())
        except (OSError, ValueError):
            load1 = load5 = load15 = None
        freqs = self._read_scaling_freqs()
        return {
            "loadavg_1m": load1,
            "loadavg_5m": load5,
            "loadavg_15m": load15,
            "freq_avg_mhz": (
                round(sum(freqs) / len(freqs) / _KHZ_PER_MHZ, 1) if freqs else None
            ),
            "freq_max_mhz": round(max(freqs) / _KHZ_PER_MHZ, 1) if freqs else None,
            "freq_min_mhz": round(min(freqs) / _KHZ_PER_MHZ, 1) if freqs else None,
        }

    def _read_scaling_freqs(self) -> list[float]:
        """scaling_cur_freq (kHz) over every core that exposes it.

        ``cpu[0-9]*`` skips the pseudo-directories (cpufreq, cpuidle, ...).
        Cores whose file is missing or unparsable are simply left out.
        """
        freqs: list[float] = []
        paths: list[Path] = []
        with contextlib.suppress(OSError):
            paths = sorted(
                self.sysfs_cpu_root.glob("cpu[0-9]*/cpufreq/scaling_cur_freq")
            )
        for path in paths:
            try:
                freqs.append(float(path.read_text().strip()))
            except (OSError, ValueError):
                continue
        return freqs

    # -- collector interface ----------------------------------------------

    async def collect(self) -> dict[str, Any]:
        try:
            data = await asyncio.to_thread(self._read_sync)
        except Exception as exc:  # /proc/stat unreadable or unparseable
            return self._failure(f"cpu collector failed: {exc}")
        return self._success(data, utc_now_iso())
