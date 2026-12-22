# Copyright (C) 2026 Lenik <dirindex@bodz.net>
# SPDX-License-Identifier: AGPL-3.0-or-later

from __future__ import annotations

import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from dirindex.config import load_config
from dirindex.db import DirIndexDB
from dirindex.drives import (
    HARD_DEFAULT_MAX_JOBS,
    compute_default_jobs,
    detect_mount_drive_map,
    discover_drive_subtrees,
    get_available_memory_mib,
    resolve_drive_key,
)
from dirindex.indexer import DirectoryIndexer
from dirindex.locate import locate_entries


def _mk_sysfs_disk(sysfs: Path, name: str, maj: int, min_: int, rotational: int) -> Path:
    dev_dir = sysfs / "devices" / "block" / name
    (dev_dir / "queue").mkdir(parents=True, exist_ok=True)
    (dev_dir / "queue" / "rotational").write_text(f"{rotational}\n", encoding="utf-8")
    (dev_dir / "slaves").mkdir(exist_ok=True)
    link = sysfs / "dev" / "block" / f"{maj}:{min_}"
    link.parent.mkdir(parents=True, exist_ok=True)
    if link.exists() or link.is_symlink():
        link.unlink()
    link.symlink_to(dev_dir)
    return dev_dir


def _mk_sysfs_part(sysfs: Path, disk: Path, part_name: str, maj: int, min_: int) -> Path:
    part_dir = disk / part_name
    part_dir.mkdir(parents=True, exist_ok=True)
    (part_dir / "partition").write_text("1\n", encoding="utf-8")
    link = sysfs / "dev" / "block" / f"{maj}:{min_}"
    link.parent.mkdir(parents=True, exist_ok=True)
    if link.exists() or link.is_symlink():
        link.unlink()
    link.symlink_to(part_dir)
    return part_dir


class DriveGroupingAndSizingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="dirindex_par_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_resolve_drive_key_hdd_vs_ssd_and_lvm(self) -> None:
        sysfs = self.tmp / "sys"
        sda = _mk_sysfs_disk(sysfs, "sda", 8, 0, rotational=1)
        _mk_sysfs_part(sysfs, sda, "sda1", 8, 1)
        sda2 = _mk_sysfs_part(sysfs, sda, "sda2", 8, 2)

        sdb = _mk_sysfs_disk(sysfs, "sdb", 8, 16, rotational=1)
        sdb1 = _mk_sysfs_part(sysfs, sdb, "sdb1", 8, 17)

        nvme = _mk_sysfs_disk(sysfs, "nvme1n1", 259, 0, rotational=0)
        nvme_p2 = _mk_sysfs_part(sysfs, nvme, "nvme1n1p2", 259, 2)
        nvme_p3 = _mk_sysfs_part(sysfs, nvme, "nvme1n1p3", 259, 3)

        # LVM dm-0 over two rotational HDDs
        dm0 = _mk_sysfs_disk(sysfs, "dm-0", 254, 0, rotational=1)
        (dm0 / "slaves" / "sda2").symlink_to(sda2)
        (dm0 / "slaves" / "sdb1").symlink_to(sdb1)

        # Two LVM volumes dm-1 (/var) and dm-2 (/home) on NVMe partition nvme1n1p3
        dm1 = _mk_sysfs_disk(sysfs, "dm-1", 254, 1, rotational=0)
        (dm1 / "slaves" / "nvme1n1p3").symlink_to(nvme_p3)
        dm2 = _mk_sysfs_disk(sysfs, "dm-2", 254, 2, rotational=0)
        (dm2 / "slaves" / "nvme1n1p3").symlink_to(nvme_p3)

        # Partitions on same rotational HDD share the same drive key (serialized!)
        k_sda1, rot1 = resolve_drive_key(8, 1, sysfs_root=str(sysfs))
        k_sda2, rot2 = resolve_drive_key(8, 2, sysfs_root=str(sysfs))
        self.assertTrue(rot1 and rot2)
        self.assertEqual(k_sda1, "hdd:sda")
        self.assertEqual(k_sda1, k_sda2)

        # Separate HDD gets a distinct drive key (parallel!)
        k_sdb1, rot_b = resolve_drive_key(8, 17, sysfs_root=str(sysfs))
        self.assertTrue(rot_b)
        self.assertEqual(k_sdb1, "hdd:sdb")
        self.assertNotEqual(k_sda1, k_sdb1)

        # Multi-disk LVM over HDDs
        k_dm0, rot_dm0 = resolve_drive_key(254, 0, sysfs_root=str(sysfs))
        self.assertTrue(rot_dm0)
        self.assertEqual(k_dm0, "hdd:sda+sdb")

        # Separate LVs on non-rotational NVMe get distinct keys (parallel!)
        k_nvme_p2, rot_n2 = resolve_drive_key(259, 2, sysfs_root=str(sysfs))
        k_dm1, rot_d1 = resolve_drive_key(254, 1, sysfs_root=str(sysfs))
        k_dm2, rot_d2 = resolve_drive_key(254, 2, sysfs_root=str(sysfs))
        self.assertFalse(rot_n2 or rot_d1 or rot_d2)
        self.assertEqual(len({k_nvme_p2, k_dm1, k_dm2}), 3)

        # Mountinfo parsing maps mountpoints to drive keys
        mi = self.tmp / "mountinfo"
        mi.write_text(
            "20 1 259:2 / / rw - ext4 /dev/nvme1n1p2 rw\n"
            "21 20 254:1 / /var rw - ext4 /dev/mapper/vg1-var rw\n"
            "22 20 254:2 / /home rw - ext4 /dev/mapper/vg1-home rw\n"
            "23 20 8:1 / /mnt/hdd_a rw - ext4 /dev/sda1 rw\n"
            "24 20 8:2 / /mnt/hdd_a2 rw - ext4 /dev/sda2 rw\n",
            encoding="utf-8",
        )
        mmap = detect_mount_drive_map(mountinfo_path=str(mi), sysfs_root=str(sysfs))
        self.assertEqual(mmap["/mnt/hdd_a"], "hdd:sda")
        self.assertEqual(mmap["/mnt/hdd_a2"], "hdd:sda")
        self.assertNotEqual(mmap["/"], mmap["/var"])
        self.assertNotEqual(mmap["/var"], mmap["/home"])

    def test_compute_default_jobs_respects_ram_cpu_and_hard_cap(self) -> None:
        mem_low = self.tmp / "mem_low"
        mem_low.write_text("MemTotal:        1048576 kB\nMemAvailable:     524288 kB\n", encoding="utf-8")
        self.assertEqual(get_available_memory_mib(meminfo_path=str(mem_low)), 512)
        # 512 MiB / 256 MiB = 2 workers max
        self.assertEqual(
            compute_default_jobs(6, requested_jobs=0, meminfo_path=str(mem_low), cpu_count=16),
            2,
        )

        mem_high = self.tmp / "mem_high"
        mem_high.write_text("MemTotal:       134217728 kB\nMemAvailable:   83886080 kB\n", encoding="utf-8")
        # Capped at HARD_DEFAULT_MAX_JOBS (8) even with 16 drives & 80 CPUs
        self.assertEqual(
            compute_default_jobs(16, requested_jobs=0, meminfo_path=str(mem_high), cpu_count=80),
            HARD_DEFAULT_MAX_JOBS,
        )
        # Bounded by num_drive_groups
        self.assertEqual(
            compute_default_jobs(4, requested_jobs=0, meminfo_path=str(mem_high), cpu_count=80),
            4,
        )
        # Explicit -j 1 forces sequential; explicit -j N caps at drive groups
        self.assertEqual(compute_default_jobs(4, requested_jobs=1, meminfo_path=str(mem_high)), 1)
        self.assertEqual(compute_default_jobs(4, requested_jobs=12, meminfo_path=str(mem_high)), 4)
        self.assertEqual(compute_default_jobs(4, requested_jobs=2, meminfo_path=str(mem_high)), 2)

    def test_config_parses_jobs_setting(self) -> None:
        conf = self.tmp / "dirindex.conf"
        conf.write_text('DATADIR="/tmp/x"\nJOBS="3"\n', encoding="utf-8")
        cfg = load_config(str(conf))
        self.assertEqual(cfg.jobs, 3)


class MultiDriveParallelIndexTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="dirindex_par_idx_"))
        self.root = self.tmp / "root"
        (self.root / "local_dir").mkdir(parents=True)
        (self.root / "local_dir" / "root_note.txt").write_text("hello root")

        # Simulated mountpoint on drive A, with a nested mountpoint on drive C
        self.disk_a = self.root / "disk_a"
        (self.disk_a / "sub1").mkdir(parents=True)
        (self.disk_a / "sub1" / "alpha.log").write_text("a" * 500)
        (self.disk_a / "sub2").mkdir(parents=True)
        (self.disk_a / "sub2" / "beta.log").write_text("b" * 700)

        self.nested_c = self.disk_a / "nested_c"
        (self.nested_c / "deep").mkdir(parents=True)
        (self.nested_c / "deep" / "gamma.bin").write_bytes(b"\x00" * 1234)

        # Simulated mountpoint on drive B
        self.disk_b = self.root / "disk_b"
        (self.disk_b / "photos").mkdir(parents=True)
        for i in range(15):
            (self.disk_b / "photos" / f"img_{i:02d}.jpg").write_bytes(b"x" * (100 + i))

        # Two mountpoints sharing the same HDD key (must serialize within group!)
        self.disk_a_p2 = self.root / "disk_a_part2"
        self.disk_a_p2.mkdir()
        (self.disk_a_p2 / "part2.txt").write_text("same spindle")

        self.mount_map = {
            str(self.root): "ssd:nvme0n1:259:1",
            str(self.disk_a): "hdd:sda",
            str(self.disk_a_p2): "hdd:sda",
            str(self.disk_b): "hdd:sdb",
            str(self.nested_c): "ssd:nvme1n1:259:2",
        }

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _collect_tree_summary(self, db: DirIndexDB, root_path: str):
        rows = {}
        stack = [db.get_entry_by_path(root_path)]
        while stack:
            ent = stack.pop()
            assert ent is not None
            files = sorted(
                (f.name, f.size, f.apparent_size, f.mtime_ns)
                for f in db.get_children(ent.id)
                if not f.is_dir
            )
            rows[ent.path] = (
                ent.total_size,
                ent.total_apparent_size,
                ent.file_count,
                ent.dir_count,
                ent.deep_mtime_ns,
                files,
            )
            for child in db.get_children(ent.id):
                if child.is_dir:
                    stack.append(child)
        return rows

    def test_initial_parallel_matches_sequential_exactly(self) -> None:
        db_seq_path = str(self.tmp / "seq.db")
        db_par_path = str(self.tmp / "par.db")

        with mock.patch("dirindex.drives.detect_mount_drive_map", return_value=self.mount_map):
            with DirIndexDB(db_seq_path) as db_seq:
                st_seq = DirectoryIndexer(db_seq, default_prunes=False, jobs=1).index_path(
                    str(self.root)
                )
                summary_seq = self._collect_tree_summary(db_seq, str(self.root))
                loc_seq = sorted(
                    e.path
                    for pat in ("gamma.bin", "img_07.jpg", "part2.txt")
                    for e in locate_entries(db_seq, [pat])
                )

            with DirIndexDB(db_par_path) as db_par:
                st_par = DirectoryIndexer(db_par, default_prunes=False, jobs=4).index_path(
                    str(self.root)
                )
                summary_par = self._collect_tree_summary(db_par, str(self.root))
                loc_par = sorted(
                    e.path
                    for pat in ("gamma.bin", "img_07.jpg", "part2.txt")
                    for e in locate_entries(db_par, [pat])
                )

        self.assertEqual(summary_seq, summary_par)
        self.assertEqual(loc_seq, loc_par)
        self.assertEqual(st_seq.added, st_par.added)
        self.assertEqual(st_seq.dirs_scanned, st_par.dirs_scanned)
        self.assertEqual(len(loc_par), 3)

    def test_incremental_concurrent_fast_skip_and_mutations(self) -> None:
        db_path = str(self.tmp / "inc.db")
        db_ref_path = str(self.tmp / "ref.db")

        with mock.patch("dirindex.drives.detect_mount_drive_map", return_value=self.mount_map):
            with DirIndexDB(db_path) as db:
                DirectoryIndexer(db, default_prunes=False, jobs=4).index_path(str(self.root))
                # Advance last_scan_ns ahead of directory ctime/mtime to trigger fast-mtime-skip
                future_ns = time.time_ns() + 10_000_000_000
                db.conn.execute("UPDATE roots SET last_scan_ns = ?", (future_ns,))
                db.conn.commit()

                # Second run with no changes: fast-skips all directories across concurrent drives
                st_noop = DirectoryIndexer(db, default_prunes=False, jobs=4).index_path(
                    str(self.root)
                )
                self.assertEqual(st_noop.dirs_scanned, 0)
                self.assertGreater(st_noop.dirs_skipped_fast, 0)
                self.assertEqual(st_noop.added, 0)
                self.assertEqual(st_noop.updated, 0)
                self.assertEqual(st_noop.deleted, 0)

                # Mutate across 3 distinct drives:
                # 1) delete sub2 on disk_a (hdd:sda)
                shutil.rmtree(self.disk_a / "sub2")
                # 2) add new subdir + file on nested_c (ssd:nvme1n1)
                (self.nested_c / "fresh").mkdir()
                (self.nested_c / "fresh" / "delta_new.txt").write_text("brand new content!")
                # 3) modify + add file on disk_b (hdd:sdb)
                (self.disk_b / "photos" / "img_00.jpg").write_bytes(b"z" * 4096)
                (self.disk_b / "photos" / "extra.jpg").write_bytes(b"q" * 2048)

                st_mut = DirectoryIndexer(db, default_prunes=False, jobs=4).index_path(
                    str(self.root)
                )
                self.assertGreater(st_mut.added, 0)
                self.assertGreater(st_mut.deleted, 0)

                summary_inc = self._collect_tree_summary(db, str(self.root))
                loc_new = [e.path for e in locate_entries(db, ["delta_new"])]
                loc_old = [e.path for e in locate_entries(db, ["beta.log"])]
                self.assertEqual(loc_new, [str(self.nested_c / "fresh" / "delta_new.txt")])
                self.assertEqual(loc_old, [])

            # Compare updated DB against a fresh sequential ground-truth index!
            with DirIndexDB(db_ref_path) as db_ref:
                DirectoryIndexer(db_ref, default_prunes=False, jobs=1).index_path(str(self.root))
                summary_ref = self._collect_tree_summary(db_ref, str(self.root))

        self.assertEqual(summary_inc, summary_ref)

    def test_discover_drive_subtrees_honors_one_file_system(self) -> None:
        rk, mounts = discover_drive_subtrees(
            str(self.root),
            is_excluded_fn=lambda _n, _p: False,
            one_file_system=True,
            mount_drive_map=self.mount_map,
        )
        self.assertEqual(rk, "ssd:nvme0n1:259:1")
        self.assertEqual(mounts, [])

        rk2, mounts2 = discover_drive_subtrees(
            str(self.root),
            is_excluded_fn=lambda _n, p: p == str(self.disk_b),
            one_file_system=False,
            mount_drive_map=self.mount_map,
        )
        mp_set = {m for m, _k in mounts2}
        self.assertIn(str(self.disk_a), mp_set)
        self.assertIn(str(self.nested_c), mp_set)
        self.assertNotIn(str(self.disk_b), mp_set)


if __name__ == "__main__":
    unittest.main()
