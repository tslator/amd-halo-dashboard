"""Package-power collector (bead ahd-88y.2).

Source: ``/sys/class/hwmon/<hwmonN>/power1_average`` on the amdgpu hwmon
directory (label PPT on Strix Halo: SoC package power, world-readable
0444, ~75.3 W measured under load). The file holds microwatts; the
collector reports watts as a float. ``power1_input`` (instantaneous) is
used as a fallback when ``power1_average`` is absent. The hwmon directory
is discovered by reading each ``name`` file and matching ``amdgpu``.

The RAPL powercap interface (``/sys/class/powercap/intel-rapl*/energy_uj``)
is deliberately *out of scope*: it is 0400 root-only and the backend runs
as the unprivileged ``halo-dashboard`` user.

Any failure — no hwmon root, no amdgpu directory, missing or unparsable
power files — degrades to the last-good/stale envelope; the collector
never raises to its caller (same fail-soft idiom as the CPU collector).
"""

from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path
from typing import Any

from .base import LastGoodMixin, utc_now_iso

_MICROWATTS_PER_WATT = 1_000_000

# Preferred first, then the instantaneous fallback (amdgpu hwmon ABI).
_POWER_FILES = ("power1_average", "power1_input")


def find_amdgpu_hwmon_dir(hwmon_root: Path) -> Path | None:
    """First ``hwmon_root/hwmon*`` directory whose ``name`` file is amdgpu.

    Unreadable ``name`` files (other drivers, transient sysfs errors) are
    skipped so one decoy directory cannot break discovery.
    """
    with contextlib.suppress(OSError):
        for candidate in sorted(hwmon_root.glob("hwmon*")):
            try:
                name = (candidate / "name").read_text().strip()
            except OSError:
                continue
            if name == "amdgpu":
                return candidate
    return None


def read_power_watts(hwmon_dir: Path) -> tuple[float, str]:
    """Return (watts, source-file-name) from the hwmon directory.

    Raises OSError/ValueError on missing or unparsable files; the caller
    turns those into the degraded envelope.
    """
    last_error: Exception | None = None
    for filename in _POWER_FILES:
        try:
            microwatts = int((hwmon_dir / filename).read_text().strip())
        except FileNotFoundError as exc:
            last_error = exc
            continue
        except OSError as exc:
            last_error = exc
            break
        return round(microwatts / _MICROWATTS_PER_WATT, 3), filename
    raise ValueError(
        f"no readable power file in {hwmon_dir}"
        + (f" ({last_error})" if last_error else "")
    )


class PowerCollector(LastGoodMixin):
    name = "power"

    def __init__(self, hwmon_root: str | Path = "/sys/class/hwmon") -> None:
        super().__init__()
        self.hwmon_root = Path(hwmon_root)

    # -- blocking work (runs in a thread) --------------------------------

    def _read_sync(self) -> dict[str, Any]:
        hwmon_dir = find_amdgpu_hwmon_dir(self.hwmon_root)
        if hwmon_dir is None:
            raise ValueError(f"no amdgpu hwmon directory under {self.hwmon_root}")
        watts, source = read_power_watts(hwmon_dir)
        return {"power_w": watts, "power_source": source}

    # -- collector interface ----------------------------------------------

    async def collect(self) -> dict[str, Any]:
        try:
            data = await asyncio.to_thread(self._read_sync)
        except Exception as exc:  # hwmon dir or power file unreadable
            return self._failure(f"power collector failed: {exc}")
        return self._success(data, utc_now_iso())
