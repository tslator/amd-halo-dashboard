"""Unit tests for the disk collector (bead ahd-zn1.1).

Fake sysfs trees under tmp_path + diskstats/mounts fixture files; the
delta clock is injected so no test sleeps.
"""

import asyncio
import os
from pathlib import Path

import halo_dashboard.collectors.disk as disk_mod
from halo_dashboard.collectors.disk import (
    DiskCollector,
    attach_mounts,
    disk_inventory,
    disk_io,
    parse_diskstats,
    parse_mounts,
)

from conftest import FIXTURES

DISKSTATS_1 = (FIXTURES / "diskstats.txt").read_text()
DISKSTATS_2 = (FIXTURES / "diskstats2.txt").read_text()
MOUNTS_TEXT = (FIXTURES / "mounts.txt").read_text()


def run(coro):
    return asyncio.run(coro)


# ── fake sysfs tree ────────────────────────────────────────────────────────────

SDA_SIZE_SECTORS = 1953525168
SDB_SIZE_SECTORS = 3907029168


def make_sysfs(tmp_path: Path) -> Path:
    """Fake /sys/class/block: sda (2 parts), sdb (bare), plus skipped devices."""
    root = tmp_path / "sysfs-block"

    def disk(name, size, model, rotational, removable):
        d = root / name
        (d / "device").mkdir(parents=True)
        (d / "queue").mkdir()
        (d / "size").write_text(f"{size}\n")
        (d / "device" / "model").write_text(model)
        (d / "queue" / "rotational").write_text(f"{rotational}\n")
        (d / "removable").write_text(f"{removable}\n")
        return d

    sda = disk("sda", SDA_SIZE_SECTORS, "  Samsung SSD 870 EVO 1TB \n", 0, 0)
    sda1 = sda / "sda1"
    sda1.mkdir()
    (sda1 / "start").write_text("2048\n")
    (sda1 / "size").write_text("419430400\n")
    sda2 = sda / "sda2"
    sda2.mkdir()
    (sda2 / "start").write_text("419432448\n")
    (sda2 / "size").write_text("1534058352\n")
    disk("sdb", SDB_SIZE_SECTORS, "WDC WD20EARX\n", 1, 1)
    # Never physical disks: must not appear in the inventory.
    for junk in ("loop0", "ram0", "zram0"):
        (root / junk).mkdir()
        (root / junk / "size").write_text("32768\n")
    (root / "notablock").mkdir()  # no size file -> skipped too
    return root


class FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t


def disk_collector(tmp_path, clock=None):
    stats = tmp_path / "diskstats"
    stats.write_text(DISKSTATS_1)
    mounts = tmp_path / "mounts"
    mounts.write_text(MOUNTS_TEXT)
    return DiskCollector(
        sysfs_block_path=make_sysfs(tmp_path),
        mounts_path=mounts,
        diskstats_path=stats,
        clock=clock or FakeClock(),
    )


# Synthetic statvfs: 4 KiB frags, 100k blocks (30k avail), 65536 inodes (536 used).
def fake_statvfs(_path: str):
    return os.statvfs_result(
        (4096, 4096, 100000, 40000, 30000, 65536, 65000, 65000, 0, 0, 255)
    )


# ── parse_diskstats ────────────────────────────────────────────────────────────


def test_parse_diskstats_maps_fields():
    stats = parse_diskstats(DISKSTATS_1)
    assert stats["sda"] == disk_mod.DiskCounters(
        reads=1000,
        sectors_read=20000,
        writes=800,
        sectors_written=16000,
        inflight=3,
        io_ticks=1500,
        read_ms=500,
        write_ms=900,
    )
    assert "sda1" in stats and "loop0" in stats  # filtering happens later


def test_parse_diskstats_skips_malformed_rows():
    stats = parse_diskstats("8 0 sda 1 2 3\nbogus line here now\n\n")
    assert stats == {}


# ── parse_mounts / filtering ───────────────────────────────────────────────────


def test_parse_mounts_unescapes_octal():
    mounts = parse_mounts("/dev/sda2 /mnt/with\\040space ext4 rw 0 0\n")
    assert mounts[0].mountpoint == "/mnt/with space"
    assert mounts[0].device == "/dev/sda2"
    assert mounts[0].fstype == "ext4"


def test_mount_filtering_keeps_only_real_block_devices(tmp_path, monkeypatch):
    monkeypatch.setattr(disk_mod.os, "statvfs", fake_statvfs)
    disks = disk_inventory(make_sysfs(tmp_path))
    attach_mounts(disks, parse_mounts(MOUNTS_TEXT))
    mounted = {
        p["device"]: p
        for d in disks
        for p in d["partitions"]
        if p["mountpoints"]
    }
    # tmpfs/proc/overlay/squashfs-on-loop/nfs entries left no trace.
    assert set(mounted) == {"sda1", "sda2", "sdb"}
    assert mounted["sda1"]["mountpoints"] == ["/boot/efi"]
    assert mounted["sda1"]["fstype"] == "vfat"
    # Multiple mountpoints of one partition; fstype/statvfs from the first.
    assert mounted["sda2"]["mountpoints"] == ["/", "/home", "/mnt/with space"]
    assert mounted["sda2"]["fstype"] == "ext4"
    # Whole-disk filesystem: unknown-partition entry with null offsets.
    assert mounted["sdb"]["start_bytes"] is None
    assert mounted["sdb"]["size_bytes"] is None
    assert mounted["sdb"]["mountpoints"] == ["/mnt/data"]


def test_statvfs_math(tmp_path, monkeypatch):
    monkeypatch.setattr(disk_mod.os, "statvfs", fake_statvfs)
    disks = disk_inventory(make_sysfs(tmp_path))
    attach_mounts(disks, parse_mounts(MOUNTS_TEXT))
    root_part = next(
        p for d in disks for p in d["partitions"] if "/" in p["mountpoints"]
    )
    assert root_part["total_bytes"] == 100000 * 4096
    assert root_part["avail_bytes"] == 30000 * 4096
    assert root_part["used_bytes"] == root_part["total_bytes"] - root_part["avail_bytes"]
    assert root_part["inodes_total"] == 65536
    assert root_part["inodes_used"] == 65536 - 65000


def test_statvfs_failure_leaves_mount_listed_with_nulls(tmp_path, monkeypatch):
    def boom(_path):
        raise OSError("stale NFS handle")

    monkeypatch.setattr(disk_mod.os, "statvfs", boom)
    disks = disk_inventory(make_sysfs(tmp_path))
    attach_mounts(disks, parse_mounts(MOUNTS_TEXT))
    root_part = next(
        p for d in disks for p in d["partitions"] if "/" in p["mountpoints"]
    )
    assert root_part["fstype"] == "ext4"
    assert root_part["total_bytes"] is None
    assert root_part["inodes_used"] is None


# ── inventory ──────────────────────────────────────────────────────────────────


def test_inventory_physical_only_with_model_and_rotation(tmp_path):
    disks = disk_inventory(make_sysfs(tmp_path))
    assert [d["device"] for d in disks] == ["sda", "sdb"]  # loop/ram/zram skipped
    sda, sdb = disks
    assert sda["model"] == "Samsung SSD 870 EVO 1TB"  # stripped
    assert sda["size_bytes"] == SDA_SIZE_SECTORS * 512
    assert sda["rotational"] is False
    assert sda["removable"] is False
    assert sdb["model"] == "WDC WD20EARX"
    assert sdb["rotational"] is True
    assert sdb["removable"] is True


def test_partition_offsets(tmp_path):
    sda = disk_inventory(make_sysfs(tmp_path))[0]
    assert [p["device"] for p in sda["partitions"]] == ["sda1", "sda2"]
    assert sda["partitions"][0]["start_bytes"] == 2048 * 512
    assert sda["partitions"][0]["size_bytes"] == 419430400 * 512
    assert sda["partitions"][1]["start_bytes"] == 419432448 * 512


# ── I/O deltas ─────────────────────────────────────────────────────────────────


def test_first_poll_io_nulls_ok_true(tmp_path):
    result = run(disk_collector(tmp_path).collect())
    assert result["ok"] is True and result["stale"] is False
    for field in disk_mod._IO_FIELDS:
        assert result["data"][field] is None


def test_delta_math_between_polls(tmp_path):
    clock = FakeClock()
    collector = disk_collector(tmp_path, clock=clock)
    run(collector.collect())  # first poll: baseline only
    collector.diskstats_path.write_text(DISKSTATS_2)
    clock.t += 2.0
    data = run(collector.collect())["data"]

    # Physical rows only: the sda1 partition row (which would double-count),
    # loop0, and nvme0n1 (absent from the fake inventory) are all excluded.
    # Deltas over sda+sdb: reads 1100, writes 850, sectors r/w 44000/17000,
    # io_ticks 1800, r/w ms 1100/850, over dt=2.0 s.
    assert data["read_bytes_per_s"] == 44000 * 512 / 2.0
    assert data["write_bytes_per_s"] == 17000 * 512 / 2.0
    assert data["read_iops"] == 550.0
    assert data["write_iops"] == 425.0
    assert data["util_pct"] == 90.0  # 1800 ms busy / 2000 ms elapsed
    assert data["inflight"] == 5 + 1  # current, sda+sdb only
    assert data["await_read_ms"] == 1100 / 1100
    assert data["await_write_ms"] == 850 / 850


def test_disk_io_nulls_without_baseline_or_bad_clock():
    cur = parse_diskstats(DISKSTATS_1)
    assert all(v is None for v in disk_io(None, cur, 1.0).values())
    assert all(v is None for v in disk_io(cur, cur, 0.0).values())


def test_disk_io_counter_regression_yields_nulls():
    prev = parse_diskstats(DISKSTATS_2)
    cur = parse_diskstats(DISKSTATS_1)  # counters went backwards (device reset)
    assert all(v is None for v in disk_io(prev, cur, 1.0).values())


def test_disk_io_zero_ops_nulls_await_not_rates():
    prev = parse_diskstats(DISKSTATS_1)
    cur = parse_diskstats(DISKSTATS_1)
    io = disk_io(prev, cur, 5.0)
    assert io["read_iops"] == 0.0
    assert io["await_read_ms"] is None  # no ops: await undefined, not 0
    # A draining queue (inflight drops) is normal, not a counter regression.
    drained = {k: c._replace(inflight=0) for k, c in cur.items()}
    assert disk_io(prev, drained, 5.0)["util_pct"] == 0.0


# ── envelope / contract ────────────────────────────────────────────────────────


def test_payload_matches_api_contract_keys(tmp_path, monkeypatch):
    monkeypatch.setattr(disk_mod.os, "statvfs", fake_statvfs)
    data = run(disk_collector(tmp_path).collect())["data"]
    assert set(data) == {"disks", *disk_mod._IO_FIELDS}
    for disk in data["disks"]:
        assert set(disk) == {
            "device", "model", "size_bytes", "rotational", "removable", "partitions",
        }
        for part in disk["partitions"]:
            assert set(part) == {
                "device", "start_bytes", "size_bytes", "mountpoints", "fstype",
                "total_bytes", "used_bytes", "avail_bytes", "inodes_total",
                "inodes_used",
            }


def test_unreadable_sysfs_degrades_then_serves_last_good(tmp_path):
    collector = disk_collector(tmp_path)
    good_path = collector.sysfs_block_path

    collector.sysfs_block_path = tmp_path / "no-sysfs"
    bad = run(collector.collect())
    assert bad["ok"] is False and bad["stale"] is True and bad["data"] is None

    collector.sysfs_block_path = good_path
    good = run(collector.collect())
    assert good["ok"] is True

    collector.sysfs_block_path = tmp_path / "no-sysfs"
    stale = run(collector.collect())
    assert stale["ok"] is False and stale["stale"] is True
    assert stale["data"] == good["data"]
    assert stale["timestamp"] == good["timestamp"]


def test_unreadable_diskstats_is_null_io_not_failure(tmp_path):
    collector = disk_collector(tmp_path)
    collector.diskstats_path.unlink()
    result = run(collector.collect())
    assert result["ok"] is True
    assert all(result["data"][f] is None for f in disk_mod._IO_FIELDS)
    assert result["data"]["disks"]  # inventory unaffected
