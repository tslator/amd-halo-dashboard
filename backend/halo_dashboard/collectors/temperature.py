"""Temperature collector (bead ahd-88y.1).

Sources, all under ``/sys/class/hwmon`` and discovered by reading each
``hwmonN/name`` file — the directory index is *never* hardcoded because it
changes with module load order (k10temp, amdgpu and nvme register in an
unpredictable sequence at boot):

- ``k10temp`` ``temp1_input`` — Tctl, the CPU package temperature (degC).
- ``amdgpu`` ``temp1_input`` — the GPU edge temperature (degC).
- ``nvme`` ``temp1_input`` — the NVMe drive Composite temperature (degC),
  reported as ``ssd_temp_c``; best-effort: absence is a null field, never
  a degraded source.

Raw sysfs values are millidegrees; they are reported as rounded degC
floats. A sensor whose file is missing or unparsable counts as absent.

The source is *defined* by the two primary sensors (k10temp, amdgpu): if
at least one yields a reading the poll succeeds and the missing ones are
null fields. Only when both primaries are missing/unreadable does the
collector degrade to the last-good/stale envelope — and ``data`` is null
only if it has never succeeded (same fail-soft idiom as the CPU
collector).
"""

from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path
from typing import Any

from .base import LastGoodMixin, utc_now_iso

_MILLIDEG_PER_DEG = 1000.0

# hwmon driver name -> data field, for the sensors that define ``ok``.
_PRIMARY_SENSORS = {"k10temp": "cpu_temp_c", "amdgpu": "gpu_temp_c"}

# Best-effort: absence is a null field, never a degraded source.
_BEST_EFFORT_SENSORS = {"nvme": "ssd_temp_c"}


def discover_hwmon_dirs(hwmon_root: Path) -> dict[str, Path]:
    """Map hwmon driver name -> its directory, by reading ``*/name`` files.

    Directories without a readable ``name`` are skipped; a missing or
    unreadable root yields an empty mapping. On duplicate names (e.g. two
    NVMe drives) the first in sorted order wins.
    """
    dirs: dict[str, Path] = {}
    with contextlib.suppress(OSError):
        for name_file in sorted(hwmon_root.glob("*/name")):
            try:
                driver = name_file.read_text().strip()
            except OSError:
                continue
            if driver and driver not in dirs:
                dirs[driver] = name_file.parent
    return dirs


def read_temp_c(sensor_dir: Path) -> float:
    """Read ``temp1_input`` (millidegrees) and return degC.

    Raises ``OSError``/``ValueError`` when the file is unreadable or
    unparsable; callers treat that as "sensor absent".
    """
    raw = int((sensor_dir / "temp1_input").read_text().strip())
    return round(raw / _MILLIDEG_PER_DEG, 1)


class TempCollector(LastGoodMixin):
    name = "temperature"

    def __init__(self, hwmon_root: str | Path = "/sys/class/hwmon") -> None:
        super().__init__()
        self.hwmon_root = Path(hwmon_root)

    # -- blocking work (runs in a thread) --------------------------------

    def _read_sync(self) -> dict[str, Any]:
        dirs = discover_hwmon_dirs(self.hwmon_root)
        data: dict[str, Any] = {}
        for driver, field in _PRIMARY_SENSORS.items():
            data[field] = self._read_or_none(driver, dirs)
        for driver, field in _BEST_EFFORT_SENSORS.items():
            data[field] = self._read_or_none(driver, dirs)
        if data["cpu_temp_c"] is None and data["gpu_temp_c"] is None:
            raise ValueError(
                "no readable primary temperature sensor "
                f"under {self.hwmon_root} (need k10temp or amdgpu)"
            )
        return data

    @staticmethod
    def _read_or_none(driver: str, dirs: dict[str, Path]) -> float | None:
        sensor_dir = dirs.get(driver)
        if sensor_dir is None:
            return None
        try:
            return read_temp_c(sensor_dir)
        except (OSError, ValueError):
            return None

    # -- collector interface ----------------------------------------------

    async def collect(self) -> dict[str, Any]:
        try:
            data = await asyncio.to_thread(self._read_sync)
        except Exception as exc:  # both primary sensors unreadable
            return self._failure(f"temperature collector failed: {exc}")
        return self._success(data, utc_now_iso())
