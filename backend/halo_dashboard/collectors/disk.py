"""Disk collector (bead ahd-zn1.1).

Sources, all plain procfs/sysfs reads — no new dependencies:

- ``/sys/class/block`` — physical-disk inventory: ``size`` (512-byte
  sectors), ``device/model``, ``queue/rotational``, ``removable``, and
  partition subdirectories (``<dev>N`` / ``<dev>pN``, ``start`` in
  512-byte sectors). ``loop*``/``ram*``/``zram*`` are not disks and are
  skipped. The inventory is snapshot-only, never persisted.
- ``/proc/self/mounts`` — a mount is kept only when its device resolves
  to a device in the inventory above, which drops tmpfs/overlay/squashfs/
  nfs/fuse/pseudo entries (and loop-mounted snaps) in one rule without a
  filesystem-type denylist. Per mount, ``os.statvfs`` gives byte and
  inode usage; mountpoints attach to the matching partition entry (a
  whole-disk filesystem gets an "unknown partition" entry with null
  offsets).
- ``/proc/diskstats`` — I/O counters since boot, so rates are *deltas*
  between two sampler ticks. Only PHYSICAL disk rows are summed:
  partition rows count the same sectors again (double counting). The
  first poll has no baseline, so every ``*_per_s``/``*_iops``/``util_pct``/
  ``inflight``/``await_*`` field is null with ``ok=true`` — the same
  warm-up idiom as the CPU collector. A counter regression (device
  removed, counter reset) resets the baseline the same way.

The inventory read defines ``ok``/``stale``: an unreadable
``/sys/class/block`` degrades to the last-good envelope. Missing mounts
or diskstats are best-effort nulls, not failures (containers may mask
either; a null I/O row is also what the first poll looks like).

All paths and the delta clock are injectable for fixture tests; blocking
file work runs in ``asyncio.to_thread`` and ``collect()`` never raises.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, NamedTuple

from .base import LastGoodMixin, utc_now_iso

#: diskstats/sysfs sector unit (always 512 B, regardless of logical size).
_SECTOR = 512

#: Device prefixes that are never physical disks.
_SKIP_PREFIXES = ("loop", "ram", "zram")

#: Every derived I/O field; all null until a diskstats baseline exists.
_IO_FIELDS = (
    "read_bytes_per_s",
    "write_bytes_per_s",
    "read_iops",
    "write_iops",
    "util_pct",
    "inflight",
    "await_read_ms",
    "await_write_ms",
)


class DiskCounters(NamedTuple):
    """The eight diskstats fields we use, per device (proc(5) fields 4-14)."""

    reads: int
    sectors_read: int
    writes: int
    sectors_written: int
    inflight: int  # io_in_progress: I/Os queued right now
    io_ticks: int  # ms with at least one I/O in flight
    read_ms: int
    write_ms: int


class Mount(NamedTuple):
    device: str
    mountpoint: str
    fstype: str


def _unescape_mount_field(text: str) -> str:
    """Undo the octal escapes mount tables use for space/tab/newline/backslash."""
    return re.sub(
        r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), text
    )


def parse_diskstats(text: str) -> dict[str, DiskCounters]:
    """Parse /proc/diskstats into {device: counters}. Short/malformed rows skip."""
    out: dict[str, DiskCounters] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 14:
            continue
        try:
            n = [int(p) for p in parts[3:14]]
        except ValueError:
            continue
        out[parts[2]] = DiskCounters(
            reads=n[0],
            sectors_read=n[2],
            writes=n[4],
            sectors_written=n[6],
            inflight=n[8],
            io_ticks=n[9],
            read_ms=n[3],
            write_ms=n[7],
        )
    return out


def parse_mounts(text: str) -> list[Mount]:
    """Parse /proc/self/mounts (device mountpoint fstype options dump pass)."""
    out: list[Mount] = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 3:
            continue
        out.append(
            Mount(
                _unescape_mount_field(parts[0]),
                _unescape_mount_field(parts[1]),
                parts[2],
            )
        )
    return out


def _read_int_file(path: Path) -> int | None:
    """Read a sysfs-style file holding one integer; None if absent/unparsable."""
    try:
        text = path.read_text().strip()
    except OSError:
        return None
    return int(text) if text.isdigit() else None


def _empty_partition(name: str) -> dict[str, Any]:
    return {
        "device": name,
        "start_bytes": None,
        "size_bytes": None,
        "mountpoints": [],
        "fstype": None,
        "total_bytes": None,
        "used_bytes": None,
        "avail_bytes": None,
        "inodes_total": None,
        "inodes_used": None,
    }


def disk_inventory(block_root: Path) -> list[dict[str, Any]]:
    """Physical disks under /sys/class/block with their partition entries.

    On real hardware the entries (and partition subdirs reached through
    the disk's symlink, i.e. ``/sys/block/<dev>/<part>``) are sysfs dirs;
    tests build the same shape with plain directories.
    """
    disks: list[dict[str, Any]] = []
    for entry in sorted(block_root.iterdir()):
        name = entry.name
        if not entry.is_dir() or name.startswith(_SKIP_PREFIXES):
            continue
        size = _read_int_file(entry / "size")
        if size is None:
            continue  # not a block device, or vanished mid-walk
        model: str | None = None
        with contextlib.suppress(OSError):
            model = (entry / "device" / "model").read_text().strip() or None
        part_re = re.compile(rf"{re.escape(name)}p?\d+")
        partitions: list[dict[str, Any]] = []
        try:
            subs = sorted(entry.iterdir())
        except OSError:
            subs = []
        for sub in subs:
            if not sub.is_dir() or not part_re.fullmatch(sub.name):
                continue
            start = _read_int_file(sub / "start")
            psize = _read_int_file(sub / "size")
            part = _empty_partition(sub.name)
            part["start_bytes"] = None if start is None else start * _SECTOR
            part["size_bytes"] = None if psize is None else psize * _SECTOR
            partitions.append(part)
        disks.append(
            {
                "device": name,
                "model": model,
                "size_bytes": size * _SECTOR,
                "rotational": _read_int_file(entry / "queue" / "rotational") == 1,
                "removable": _read_int_file(entry / "removable") == 1,
                "partitions": partitions,
            }
        )
    return disks


def attach_mounts(disks: list[dict[str, Any]], mounts: list[Mount]) -> None:
    """Attach mountpoints/fstype/statvfs usage to inventory entries, in place.

    A mount is kept only when ``basename(realpath(device))`` names a disk
    or partition in ``disks`` — the single rule that drops pseudo/tmpfs/
    squashfs-on-loop/nfs/fuse entries without a type denylist. Whole-disk
    filesystems get an "unknown partition" entry (null offsets). statvfs
    failure on one mount leaves that mount listed with null usage.
    """
    by_name: dict[str, dict[str, Any]] = {}
    for disk in disks:
        by_name[disk["device"]] = disk
        for part in disk["partitions"]:
            by_name[part["device"]] = part
    for mount in mounts:
        name = os.path.basename(os.path.realpath(mount.device))
        target = by_name.get(name)
        if target is None:
            continue
        if "partitions" in target:
            # Mounted whole disk: reuse or add an unknown-partition entry.
            part = next(
                (
                    p
                    for p in target["partitions"]
                    if p["device"] == name and p["start_bytes"] is None
                ),
                None,
            )
            if part is None:
                part = _empty_partition(name)
                target["partitions"].append(part)
            target = part
        if mount.mountpoint in target["mountpoints"]:
            continue  # repeated mount of the same device+point (bind)
        target["mountpoints"].append(mount.mountpoint)
        if target["fstype"] is not None:
            continue  # usage already taken from the first mount
        target["fstype"] = mount.fstype
        try:
            st = os.statvfs(mount.mountpoint)
        except OSError:
            continue
        total = st.f_blocks * st.f_frsize
        avail = st.f_bavail * st.f_frsize
        target["total_bytes"] = total
        target["avail_bytes"] = avail
        target["used_bytes"] = total - avail
        target["inodes_total"] = st.f_files
        target["inodes_used"] = st.f_files - st.f_ffree


def disk_io(
    prev: dict[str, DiskCounters] | None,
    cur: dict[str, DiskCounters],
    dt: float,
) -> dict[str, Any]:
    """Aggregate per-disk deltas into the eight derived I/O fields.

    ``cur`` must already hold physical-disk rows only. Nulls (with the
    caller keeping ``ok=true``) when there is no baseline yet, the clock
    did not advance, or any counter regressed (device removed / counters
    reset) — devices new since ``prev`` are skipped rather than counted
    from their since-boot absolute values.
    """
    nulls: dict[str, Any] = dict.fromkeys(_IO_FIELDS)
    if prev is None or dt <= 0:
        return nulls
    common = {k: v for k, v in cur.items() if k in prev}
    # inflight is a gauge (drains as queues empty), not a monotonic counter:
    # only the cumulative fields get deltas and the regression check.
    counter_fields = tuple(f for f in DiskCounters._fields if f != "inflight")
    deltas = {
        field: sum(
            getattr(cur_dev, field) - getattr(prev[k], field)
            for k, cur_dev in common.items()
        )
        for field in counter_fields
    }
    if min(deltas.values()) < 0:
        return nulls  # counter regression: baseline is meaningless now
    return {
        "read_bytes_per_s": deltas["sectors_read"] * _SECTOR / dt,
        "write_bytes_per_s": deltas["sectors_written"] * _SECTOR / dt,
        "read_iops": deltas["reads"] / dt,
        "write_iops": deltas["writes"] / dt,
        # io_ticks is ms with >=1 I/O in flight; dt*1000 ms elapsed.
        "util_pct": deltas["io_ticks"] / (dt * 1000.0) * 100.0,
        "inflight": sum(dev.inflight for dev in cur.values()),
        "await_read_ms": (
            deltas["read_ms"] / deltas["reads"] if deltas["reads"] > 0 else None
        ),
        "await_write_ms": (
            deltas["write_ms"] / deltas["writes"] if deltas["writes"] > 0 else None
        ),
    }


class DiskCollector(LastGoodMixin):
    name = "disk"

    def __init__(
        self,
        sysfs_block_path: str | Path = "/sys/class/block",
        mounts_path: str | Path = "/proc/self/mounts",
        diskstats_path: str | Path = "/proc/diskstats",
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__()
        self.sysfs_block_path = Path(sysfs_block_path)
        self.mounts_path = Path(mounts_path)
        self.diskstats_path = Path(diskstats_path)
        self.clock = clock
        self._prev_counters: dict[str, DiskCounters] | None = None
        self._prev_ts: float | None = None

    def reset(self) -> None:
        super().reset()
        self._prev_counters = None
        self._prev_ts = None

    # -- blocking work (runs in a thread) --------------------------------

    def _read_sync(self) -> dict[str, Any]:
        # Inventory defines ok/stale: iterdir raises if sysfs is unreadable.
        disks = disk_inventory(self.sysfs_block_path)
        try:
            mounts = parse_mounts(self.mounts_path.read_text())
        except OSError:
            mounts = []  # masked in some containers: mounts are best-effort
        attach_mounts(disks, mounts)

        try:
            stats = parse_diskstats(self.diskstats_path.read_text())
        except OSError:
            stats = {}  # unreadable: I/O fields go null, baseline untouched
        names = {d["device"] for d in disks}
        cur = {k: v for k, v in stats.items() if k in names}
        dt = 0.0 if self._prev_ts is None else self.clock() - self._prev_ts
        io = disk_io(self._prev_counters, cur, dt)
        if stats:
            self._prev_counters = cur
            self._prev_ts = self.clock()
        return {"disks": disks, **io}

    # -- collector interface ----------------------------------------------

    async def collect(self) -> dict[str, Any]:
        try:
            data = await asyncio.to_thread(self._read_sync)
        except Exception as exc:  # sysfs unreadable
            return self._failure(f"disk collector failed: {exc}")
        return self._success(data, utc_now_iso())
