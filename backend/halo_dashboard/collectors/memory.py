"""Unified-memory collector (bead ahd-5c1, docs/spike-1-memory-split.md).

Sources, both validated on live hardware in spike 1:

- Unified total: ``/proc/meminfo`` — ``used = MemTotal - MemAvailable``.
  ``MemFree`` is *never* used: ~92 GB of reclaimable page cache (the mmap'd
  model files) sits between MemFree and MemAvailable, so MemFree-based
  "used" would read ~98% full on an essentially idle machine.
- Model allocation: summed ``VmRSS`` of every host-visible ``flash_serve``
  engine process (``pgrep -x flash_serve``, re-resolved every poll because
  the PID changes on container restart). An optional ``smaps_rollup`` split
  separates the clean file-backed weight pages (``Private_Clean`` +
  ``Shared_Clean``) from the dirty remainder (``Private_Dirty`` +
  ``Shared_Dirty``: KV pool + prompt cache + runtime). The two rows sum to
  RSS by construction; ``Anonymous`` is not added on top because it is a
  subset of ``Private_Dirty`` (ahd-3uj).
- GPU-side footprint (bead ahd-krq): on this APU "GPU memory" is system
  RAM the driver maps for GPU use — GTT (GART window). ``mem_info_gtt_*``
  gives the driver-wide totals (~29 GB with a loaded model: KV pool +
  runtime buffers), ``/sys/class/kfd/kfd/proc/<pid>/vram_*`` the per-engine
  share. GTT and RSS are *complementary* slices of the same RAM — plot
  separately, never sum. The 512 MB ``mem_info_vram_*`` carve-out is a
  vestigial BAR window (nvtop shows only this) and is reported for
  completeness only.
- DRAM bandwidth: the ``gpu_metrics`` sysfs blob (SMU v13.0.6,
  format_revision 3, 264 bytes) carries ``average_dram_reads/_writes``
  (MB/s). Decoded in-process — no subprocess. Other revisions → null.

When ``flash_serve`` is not running the ``model_*`` fields are null — a
valid idle state, not an error (``ok`` stays true). GPU-side fields are
likewise null when the sysfs files are absent (non-Halo host) without
degrading the source. Only a meminfo read/parse failure degrades it.

A *null split* is ambiguous on its own (engine down? unreadable?), so
``model_split_error`` carries the reason whenever the split is missing or
partial while an engine is live (ahd-4ug). The common case is ``EPERM``:
opening ``smaps_rollup`` requires ``PTRACE_MODE_READ_FSCS`` (proc(5)), so a
backend running under its own uid (the systemd unit's ``User=``) cannot
read an engine owned by the operator unless it holds ``CAP_SYS_PTRACE``.
The split stays best-effort: a split failure never degrades ``ok``/``stale``.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import struct
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .base import LastGoodMixin, utc_now_iso

_KB = 1024

# SMU v13.0.6 gpu_metrics layout (Strix Halo), validated byte-for-byte
# against the live board 2026-11-11 (ahd-krq): classic header
# {u16 structure_size 264, u8 format_revision 3, u8 content_revision 0};
# average_dram_reads/_writes are u16 MB/s at 94/96.
_GPU_METRICS_SIZE_V3 = 264


def parse_gpu_metrics(raw: bytes) -> tuple[int, int] | None:
    """Return (dram_read_mb_per_s, dram_write_mb_per_s) or None if unsupported."""
    if len(raw) < _GPU_METRICS_SIZE_V3:
        return None
    size, format_rev, content_rev = struct.unpack_from("<HBB", raw, 0)
    if (format_rev, content_rev, size) != (3, 0, _GPU_METRICS_SIZE_V3):
        return None
    return struct.unpack_from("<HH", raw, 94)


def _read_int_file(path: Path) -> int | None:
    """Read a sysfs-style file holding one integer; None if absent/unparsable."""
    try:
        text = path.read_text().strip()
    except OSError:
        return None
    return int(text) if text.isdigit() else None


def _default_pid_finder() -> list[int]:
    """Host-visible engine PIDs via ``pgrep -x flash_serve`` (spike 1 §2)."""
    proc = subprocess.run(
        ["pgrep", "-x", "flash_serve"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode not in (0, 1):  # 1 = no processes matched
        raise RuntimeError(f"pgrep failed ({proc.returncode}): {proc.stderr.strip()}")
    return [int(line) for line in proc.stdout.split() if line.strip()]


def parse_meminfo(text: str) -> dict[str, int]:
    """Parse /proc/meminfo into {field: bytes}. Values are kB in the file."""
    out: dict[str, int] = {}
    for line in text.splitlines():
        key, _, rest = line.partition(":")
        parts = rest.split()
        if parts and parts[0].isdigit():
            out[key.strip()] = int(parts[0]) * _KB
    return out


def _parse_status_vmrss(text: str) -> int | None:
    for line in text.splitlines():
        if line.startswith("VmRSS:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                return int(parts[1]) * _KB
    return None


def _describe_smaps_error(exc: OSError) -> str:
    """Human-readable reason a ``smaps_rollup`` read failed (ahd-4ug).

    ``EPERM``/``EACCES`` almost always means the backend uid differs from the
    engine uid: the open needs ptrace-read access, so the service needs
    ``CAP_SYS_PTRACE`` (or to run as the engine's uid).
    """
    if exc.errno in (errno.EPERM, errno.EACCES):
        return (
            "permission denied reading /proc/<pid>/smaps_rollup (EPERM): the "
            "backend uid must match the engine uid or hold CAP_SYS_PTRACE"
        )
    reason = exc.strerror or str(exc)
    return f"cannot read /proc/<pid>/smaps_rollup: {reason}"


def _parse_smaps_rollup(text: str) -> tuple[int, int]:
    """Return (file_backed, anonymous) bytes from an smaps_rollup dump.

    RSS decomposes exactly as ``Private_Clean + Private_Dirty + Shared_Clean
    + Shared_Dirty`` (proc(5)), so the two rows are clean-vs-dirty across
    both and always sum to RSS. ``Anonymous`` is deliberately *not* added:
    those pages are private and dirty, so they are already inside
    ``Private_Dirty`` — summing both double-counts them (ahd-3uj: live
    engine showed Private_Dirty 4.1 GiB of which Anonymous 3.2 GiB).
    """
    fields: dict[str, int] = {}
    for line in text.splitlines():
        key, _, rest = line.partition(":")
        parts = rest.split()
        if parts and parts[0].isdigit():
            fields[key.strip()] = int(parts[0]) * _KB
    file_backed = fields.get("Private_Clean", 0) + fields.get("Shared_Clean", 0)
    anonymous = fields.get("Private_Dirty", 0) + fields.get("Shared_Dirty", 0)
    return file_backed, anonymous


class MemoryCollector(LastGoodMixin):
    name = "memory"

    def __init__(
        self,
        meminfo_path: str | Path = "/proc/meminfo",
        proc_root: str | Path = "/proc",
        pid_finder: Callable[[], list[int]] | None = None,
        drm_device_path: str | Path = "/sys/class/drm/card0/device",
        kfd_proc_path: str | Path = "/sys/class/kfd/kfd/proc",
    ) -> None:
        super().__init__()
        self.meminfo_path = Path(meminfo_path)
        self.proc_root = Path(proc_root)
        self.pid_finder = pid_finder or _default_pid_finder
        self.drm_device_path = Path(drm_device_path)
        self.kfd_proc_path = Path(kfd_proc_path)

    # -- blocking work (runs in a thread) --------------------------------

    def _read_sync(self) -> dict[str, Any]:
        meminfo = parse_meminfo(self.meminfo_path.read_text())
        total = meminfo["MemTotal"]
        available = meminfo["MemAvailable"]
        pids = self.pid_finder()
        data: dict[str, Any] = {
            "total_bytes": total,
            "used_bytes": total - available,  # never MemTotal - MemFree
            "available_bytes": available,
            "model_allocated_bytes": None,
            "model_file_backed_bytes": None,
            "model_anonymous_bytes": None,
            "model_split_error": None,
        }
        data.update(self._read_gpu_fields(pids))
        rss_total = 0
        file_backed_total = 0
        anonymous_total = 0
        saw_rss = False
        saw_smaps = False
        split_failures: list[str] = []
        for pid in pids:
            # PIDs can vanish between pgrep and the read (container restart);
            # skip those, they are not a collector failure.
            try:
                status = (self.proc_root / str(pid) / "status").read_text()
            except OSError:
                continue
            vmrss = _parse_status_vmrss(status)
            if vmrss is not None:
                rss_total += vmrss
                saw_rss = True
            try:
                rollup = (self.proc_root / str(pid) / "smaps_rollup").read_text()
            except (FileNotFoundError, ProcessLookupError):
                continue  # vanished mid-poll; split stays optional
            except OSError as exc:
                split_failures.append(_describe_smaps_error(exc))
                continue  # split is optional (spike 1: "optionally split")
            fb, anon = _parse_smaps_rollup(rollup)
            file_backed_total += fb
            anonymous_total += anon
            saw_smaps = True

        if saw_rss:
            data["model_allocated_bytes"] = rss_total
        if saw_smaps:
            data["model_file_backed_bytes"] = file_backed_total
            data["model_anonymous_bytes"] = anonymous_total
        # Explain a missing/partial split so the UI can say *why* instead of
        # showing an em-dash that looks like "engine not running" (ahd-4ug).
        if split_failures:
            reason = "; ".join(dict.fromkeys(split_failures))
            data["model_split_error"] = f"partial: {reason}" if saw_smaps else reason
        elif saw_rss and not saw_smaps:
            data["model_split_error"] = "smaps_rollup unavailable for the engine process"
        return data

    # -- GPU-side (unified memory) readings --------------------------------

    def _read_gpu_fields(self, pids: list[int]) -> dict[str, Any]:
        """GTT totals, per-engine GPU buffers, DRAM bandwidth counters.

        All best-effort: absent or unreadable sysfs files (non-Halo host,
        older driver) yield nulls without degrading the source — the
        meminfo half defines ok/stale.
        """
        dram: tuple[int, int] | None = None
        with contextlib.suppress(OSError):
            dram = parse_gpu_metrics(
                (self.drm_device_path / "gpu_metrics").read_bytes()
            )
        read_mbps, write_mbps = dram if dram is not None else (None, None)
        return {
            "gtt_used_bytes": _read_int_file(self.drm_device_path / "mem_info_gtt_used"),
            "gtt_total_bytes": _read_int_file(self.drm_device_path / "mem_info_gtt_total"),
            "vram_used_bytes": _read_int_file(self.drm_device_path / "mem_info_vram_used"),
            "vram_total_bytes": _read_int_file(self.drm_device_path / "mem_info_vram_total"),
            "model_gpu_bytes": self._kfd_process_bytes(pids),
            "dram_read_mb_per_s": read_mbps,
            "dram_write_mb_per_s": write_mbps,
        }

    def _kfd_process_bytes(self, pids: list[int]) -> int | None:
        """Sum of kfd ``vram_*`` counters over engine PIDs (ahd-krq).

        On this APU the per-process ``vram_<node>`` counter reports the
        GPU-mapped buffer footprint (≈ the GTT total when the engine is
        the only GPU client); null when no engine PID has a kfd entry.
        """
        total = 0
        saw_any = False
        for pid in pids:
            try:
                entries = sorted((self.kfd_proc_path / str(pid)).glob("vram_*"))
            except OSError:
                continue
            for entry in entries:
                value = _read_int_file(entry)
                if value is not None:
                    total += value
                    saw_any = True
        return total if saw_any else None

    # -- collector interface ----------------------------------------------

    async def collect(self) -> dict[str, Any]:
        try:
            data = await asyncio.to_thread(self._read_sync)
        except Exception as exc:  # meminfo unreadable/unparseable, pgrep error
            return self._failure(f"memory collector failed: {exc}")
        return self._success(data, utc_now_iso())
