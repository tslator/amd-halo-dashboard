"""Unified-memory collector (bead ahd-5c1, docs/spike-1-memory-split.md).

Sources, both validated on live hardware in spike 1:

- Unified total: ``/proc/meminfo`` — ``used = MemTotal - MemAvailable``.
  ``MemFree`` is *never* used: ~92 GB of reclaimable page cache (the mmap'd
  model files) sits between MemFree and MemAvailable, so MemFree-based
  "used" would read ~98% full on an essentially idle machine.
- Model allocation: summed ``VmRSS`` of every host-visible ``flash_serve``
  engine process (``pgrep -x flash_serve``, re-resolved every poll because
  the PID changes on container restart). An optional ``smaps_rollup`` split
  separates file-backed weight pages (``Private_Clean``) from anonymous
  pages (``Private_Dirty`` + ``Anonymous``: KV pool + prompt cache + runtime).

When ``flash_serve`` is not running the ``model_*`` fields are null — a
valid idle state, not an error (``ok`` stays true). Only a meminfo
read/parse failure degrades the source.
"""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from typing import Any, Callable

from .base import LastGoodMixin, utc_now_iso

_KB = 1024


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


def _parse_smaps_rollup(text: str) -> tuple[int, int]:
    """Return (file_backed, anonymous) bytes from an smaps_rollup dump."""
    fields: dict[str, int] = {}
    for line in text.splitlines():
        key, _, rest = line.partition(":")
        parts = rest.split()
        if parts and parts[0].isdigit():
            fields[key.strip()] = int(parts[0]) * _KB
    file_backed = fields.get("Private_Clean", 0)
    anonymous = fields.get("Private_Dirty", 0) + fields.get("Anonymous", 0)
    return file_backed, anonymous


class MemoryCollector(LastGoodMixin):
    name = "memory"

    def __init__(
        self,
        meminfo_path: str | Path = "/proc/meminfo",
        proc_root: str | Path = "/proc",
        pid_finder: Callable[[], list[int]] | None = None,
    ) -> None:
        self.meminfo_path = Path(meminfo_path)
        self.proc_root = Path(proc_root)
        self.pid_finder = pid_finder or _default_pid_finder

    # -- blocking work (runs in a thread) --------------------------------

    def _read_sync(self) -> dict[str, Any]:
        meminfo = parse_meminfo(self.meminfo_path.read_text())
        total = meminfo["MemTotal"]
        available = meminfo["MemAvailable"]
        data: dict[str, Any] = {
            "total_bytes": total,
            "used_bytes": total - available,  # never MemTotal - MemFree
            "available_bytes": available,
            "model_allocated_bytes": None,
            "model_file_backed_bytes": None,
            "model_anonymous_bytes": None,
        }

        pids = self.pid_finder()
        rss_total = 0
        file_backed_total = 0
        anonymous_total = 0
        saw_rss = False
        saw_smaps = False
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
            except OSError:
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
        return data

    # -- collector interface ----------------------------------------------

    async def collect(self) -> dict[str, Any]:
        try:
            data = await asyncio.to_thread(self._read_sync)
        except Exception as exc:  # meminfo unreadable/unparseable, pgrep error
            return self._failure(f"memory collector failed: {exc}")
        return self._success(data, utc_now_iso())
