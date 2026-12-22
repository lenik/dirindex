# Copyright (C) 2026 Lenik <dirindex@bodz.net>
# SPDX-License-Identifier: AGPL-3.0-or-later

from __future__ import annotations

import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path

from dirindex.db import DirIndexDB
from dirindex.indexer import DirectoryIndexer


def _write_file(path: Path, data: bytes, mtime_sec: float) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    os.utime(path, (mtime_sec, mtime_sec))


class DbAndIndexerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="dirindex_test_"))
        self.tree = self.tmp / "tree"
        self.tree.mkdir()
        self.db_path = str(self.tmp / "index.db")

        # Build a known directory tree with controlled mtimes
        self.t_old = 1_700_000_000
        self.t_mid = 1_710_000_000
        self.t_new = 1_720_000_000

        _write_file(self.tree / "alpha.txt", b"A" * 1000, self.t_old)
        _write_file(self.tree / "sub1" / "beta.bin", b"B" * 5000, self.t_mid)
        _write_file(self.tree / "sub1" / "nested" / "deep.dat", b"D" * 2048, self.t_new)
        (self.tree / "empty_dir").mkdir()
        os.symlink("alpha.txt", self.tree / "link_alpha")
        os.utime(self.tree / "link_alpha", (self.t_old, self.t_old), follow_symlinks=False)

        # Set explicit older directory mtimes so deep_mtime strictly comes from deep.dat
        for d in (
            self.tree / "empty_dir",
            self.tree / "sub1" / "nested",
            self.tree / "sub1",
            self.tree,
        ):
            os.utime(d, (self.t_old, self.t_old))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_initial_index_aggregates_and_deep_mtime(self) -> None:
        with DirIndexDB(self.db_path) as db:
            stats = DirectoryIndexer(db).index_path(str(self.tree))
            self.assertEqual(stats.errors, 0)
            self.assertEqual(stats.deleted, 0)
            self.assertGreaterEqual(stats.added, 8)

            root_entry = db.get_entry_by_path(os.path.realpath(self.tree))
            self.assertIsNotNone(root_entry)
            assert root_entry is not None

            # Files: alpha.txt, link_alpha, sub1/beta.bin, sub1/nested/deep.dat = 4 non-dir items
            self.assertEqual(root_entry.file_count, 4)
            # Subdirs: sub1, sub1/nested, empty_dir = 3 dirs
            self.assertEqual(root_entry.dir_count, 3)

            # deep_mtime of root, sub1, and sub1/nested must equal deep.dat's mtime (self.t_new)
            expected_deep_ns = self.t_new * 1_000_000_000
            self.assertEqual(root_entry.deep_mtime_ns, expected_deep_ns)

            sub1 = db.get_entry_by_path(os.path.realpath(self.tree / "sub1"))
            assert sub1 is not None
            self.assertEqual(sub1.file_count, 2)
            self.assertEqual(sub1.dir_count, 1)
            self.assertEqual(sub1.deep_mtime_ns, expected_deep_ns)

            # Apparent size includes own dir st_size + descendants
            self.assertGreaterEqual(root_entry.total_apparent_size, 1000 + 5000 + 2048)
            self.assertGreater(root_entry.total_size, 0)

            # FTS5 integrity check passes
            db.conn.execute("INSERT INTO dirs_fts(dirs_fts) VALUES('integrity-check')")

    def test_incremental_update_add_modify_delete(self) -> None:
        with DirIndexDB(self.db_path) as db:
            indexer = DirectoryIndexer(db)
            indexer.index_path(str(self.tree))

            # 1. Re-run with no changes -> 0 added/updated/deleted
            s2 = indexer.index_path(str(self.tree))
            self.assertEqual(s2.added, 0)
            self.assertEqual(s2.updated, 0)
            self.assertEqual(s2.deleted, 0)
            self.assertGreater(s2.dirs_unchanged, 0)
            self.assertEqual(s2.files_unchanged, 4)

            # 2. Modify an existing file in place with a newer timestamp and larger size
            t_newer = 1_730_000_000
            _write_file(self.tree / "sub1" / "beta.bin", b"X" * 12000, t_newer)
            s3 = indexer.index_path(str(self.tree))
            self.assertEqual(s3.added, 0)
            self.assertEqual(s3.deleted, 0)
            self.assertGreaterEqual(s3.updated, 1)

            root_entry = db.get_entry_by_path(os.path.realpath(self.tree))
            assert root_entry is not None
            self.assertEqual(root_entry.deep_mtime_ns, t_newer * 1_000_000_000)

            # 3. Add a brand new file
            _write_file(self.tree / "empty_dir" / "new_file.txt", b"hello", self.t_mid)
            s4 = indexer.index_path(str(self.tree))
            self.assertEqual(s4.added, 1)
            root_entry = db.get_entry_by_path(os.path.realpath(self.tree))
            assert root_entry is not None
            self.assertEqual(root_entry.file_count, 5)

            # 4. Delete the newest file (beta.bin) and reset sub1 dir mtime to t_old -> deep_mtime falls back to t_new
            (self.tree / "sub1" / "beta.bin").unlink()
            os.utime(self.tree / "sub1", (self.t_old, self.t_old))
            s5 = indexer.index_path(str(self.tree))
            self.assertEqual(s5.deleted, 1)
            root_entry = db.get_entry_by_path(os.path.realpath(self.tree))
            assert root_entry is not None
            self.assertEqual(root_entry.file_count, 4)
            # sub1/empty_dir mtime may be newer than t_new (wall clock from step 3), so check sub1 directly:
            sub1 = db.get_entry_by_path(os.path.realpath(self.tree / "sub1"))
            assert sub1 is not None
            self.assertEqual(sub1.deep_mtime_ns, self.t_new * 1_000_000_000)

            # 5. Replace a file with a directory (type flip)
            (self.tree / "alpha.txt").unlink()
            (self.tree / "alpha.txt").mkdir()
            _write_file(self.tree / "alpha.txt" / "inside.txt", b"123", self.t_mid)
            s6 = indexer.index_path(str(self.tree))
            self.assertGreaterEqual(s6.deleted, 1)
            self.assertGreaterEqual(s6.added, 2)
            flipped = db.get_entry_by_path(os.path.realpath(self.tree / "alpha.txt"))
            assert flipped is not None
            self.assertTrue(flipped.is_dir)
            self.assertEqual(flipped.file_count, 1)

            db.conn.execute("INSERT INTO dirs_fts(dirs_fts) VALUES('integrity-check')")

    def test_fast_mtime_skip_mode(self) -> None:
        with DirIndexDB(self.db_path) as db:
            DirectoryIndexer(db).index_path(str(self.tree))
            # Force last_scan_ns far ahead of all directory mtimes/ctimes (simulating an older scan)
            future_ns = time.time_ns() + 10_000_000_000
            db.conn.execute("UPDATE roots SET last_scan_ns = ?", (future_ns,))
            db.conn.commit()

            s_fast = DirectoryIndexer(db, fast_mtime_skip=True).index_path(str(self.tree))
            self.assertEqual(s_fast.dirs_scanned, 0)
            self.assertGreaterEqual(s_fast.dirs_skipped_fast, 4)
            self.assertEqual(s_fast.added, 0)
            self.assertEqual(s_fast.updated, 0)
            self.assertEqual(s_fast.deleted, 0)

    def test_subtree_update_rolls_up_to_enclosing_root(self) -> None:
        with DirIndexDB(self.db_path) as db:
            indexer = DirectoryIndexer(db)
            indexer.index_path(str(self.tree))

            # Add file under sub1/nested and update ONLY sub1
            t_future = 1_750_000_000
            _write_file(self.tree / "sub1" / "nested" / "extra.txt", b"Z" * 4096, t_future)
            os.utime(self.tree / "sub1" / "nested", (self.t_old, self.t_old))
            indexer.index_path(str(self.tree / "sub1"))

            # Only 1 root should remain (the enclosing root), and its stats must reflect extra.txt!
            roots = db.get_roots()
            self.assertEqual(len(roots), 1)
            root_entry = db.get_entry_by_path(os.path.realpath(self.tree))
            assert root_entry is not None
            self.assertEqual(root_entry.file_count, 5)
            self.assertEqual(root_entry.deep_mtime_ns, t_future * 1_000_000_000)

    def test_exclude_prune_and_remove_root(self) -> None:
        with DirIndexDB(self.db_path) as db:
            indexer = DirectoryIndexer(
                db,
                exclude_patterns=["*.bin"],
                prune_paths=[str(self.tree / "empty_dir")],
            )
            indexer.index_path(str(self.tree))

            self.assertIsNone(db.get_entry_by_path(os.path.realpath(self.tree / "sub1" / "beta.bin")))
            self.assertIsNone(db.get_entry_by_path(os.path.realpath(self.tree / "empty_dir")))
            self.assertIsNotNone(db.get_entry_by_path(os.path.realpath(self.tree / "alpha.txt")))

            roots = db.get_roots()
            self.assertEqual(len(roots), 1)
            with db.conn:
                deleted = db.delete_root(roots[0].id)
            self.assertGreater(deleted, 0)
            self.assertEqual(len(db.get_roots()), 0)
            db.optimize_and_vacuum()
            db.conn.execute("INSERT INTO dirs_fts(dirs_fts) VALUES('integrity-check')")

    def test_adopt_descendant_root_preserves_entries_without_deleting(self) -> None:
        with DirIndexDB(self.db_path) as db:
            # First index only sub1 (simulating `dirindex update ~`)
            DirectoryIndexer(db).index_path(str(self.tree / "sub1"))
            future_ns = time.time_ns() + 10_000_000_000
            db.conn.execute("UPDATE roots SET last_scan_ns = ?", (future_ns,))
            db.conn.commit()

            sub1_before = db.get_entry_by_path(os.path.realpath(self.tree / "sub1"))
            assert sub1_before is not None

            # Now index parent tree (simulating `dirindex update /home/`)
            stats = DirectoryIndexer(db).index_path(str(self.tree))
            self.assertEqual(stats.deleted, 0)
            self.assertGreaterEqual(stats.dirs_skipped_fast, 2)  # sub1 and sub1/nested skipped!

            # Only 1 root now, sub1 kept its exact entry id, and siblings were indexed
            roots = db.get_roots()
            self.assertEqual(len(roots), 1)
            self.assertEqual(roots[0].path, os.path.realpath(self.tree))

            sub1_after = db.get_entry_by_path(os.path.realpath(self.tree / "sub1"))
            assert sub1_after is not None
            self.assertEqual(sub1_after.id, sub1_before.id)

            root_entry = db.get_entry_by_path(os.path.realpath(self.tree))
            assert root_entry is not None
            self.assertEqual(root_entry.file_count, 4)
            self.assertEqual(root_entry.dir_count, 3)
            self.assertEqual(root_entry.deep_mtime_ns, self.t_new * 1_000_000_000)

            db.conn.execute("INSERT INTO dirs_fts(dirs_fts) VALUES('integrity-check')")

    def test_int64_overflow_timestamps_and_incremental_update(self) -> None:
        """Files/dirs with timestamps outside signed 64-bit ns (1677..2262) must not raise OverflowError."""
        from dirindex.indexer_ops import SQLITE_INT64_MAX, SQLITE_INT64_MIN

        far_future = self.tree / "far_future.txt"
        far_future.write_text("future", encoding="utf-8")
        far_past = self.tree / "far_past.txt"
        far_past.write_text("past", encoding="utf-8")
        future_dir = self.tree / "future_dir"
        future_dir.mkdir()
        (future_dir / "child.txt").write_text("ok", encoding="utf-8")

        # 10**10 s = year 2286 (~1e19 ns > 2**63 - 1); -10**10 s = year 1653 (~-1e19 ns < -2**63)
        try:
            os.utime(far_future, (10_000_000_000, 10_000_000_000))
            os.utime(far_past, (-10_000_000_000, -10_000_000_000))
            os.utime(future_dir, (10_000_000_000, 10_000_000_000))
        except (OSError, OverflowError):
            self.skipTest("Filesystem does not support 64-bit timestamps outside 1677..2262")

        with DirIndexDB(self.db_path) as db:
            indexer = DirectoryIndexer(db)
            st1 = indexer.index_path(str(self.tree))
            self.assertEqual(st1.errors, 0)

            root_entry = db.get_entry_by_path(os.path.realpath(self.tree))
            assert root_entry is not None
            self.assertEqual(root_entry.deep_mtime_ns, SQLITE_INT64_MAX)

            ff_entry = db.get_entry_by_path(os.path.realpath(far_future))
            assert ff_entry is not None
            self.assertEqual(ff_entry.mtime_ns, SQLITE_INT64_MAX)

            fp_entry = db.get_entry_by_path(os.path.realpath(far_past))
            assert fp_entry is not None
            self.assertEqual(fp_entry.mtime_ns, SQLITE_INT64_MIN)

            fdir_entry = db.get_entry_by_path(os.path.realpath(future_dir))
            assert fdir_entry is not None
            self.assertEqual(fdir_entry.mtime_ns, SQLITE_INT64_MAX)

            # Child file inside future_dir must decode with its real mtime (delta seed matches!)
            child_entry = db.get_entry_by_path(os.path.realpath(future_dir / "child.txt"))
            assert child_entry is not None
            self.assertEqual(child_entry.mtime_ns, os.lstat(future_dir / "child.txt").st_mtime_ns)

            # Incremental re-index must succeed with zero spurious updates
            st2 = indexer.index_path(str(self.tree))
            self.assertEqual(st2.errors, 0)
            self.assertEqual(st2.added, 0)
            self.assertEqual(st2.updated, 0)
            self.assertEqual(st2.deleted, 0)

    def test_int64_overflow_helpers_and_unsigned_ino(self) -> None:
        """Unsigned 64-bit st_ino/st_dev and extreme sizes/timestamps map safely into SQLite int64."""
        from types import SimpleNamespace
        from dirindex.indexer_ops import (
            SQLITE_INT64_MAX,
            SQLITE_INT64_MIN,
            _clamp_i64,
            _dir_stat_fields,
            _file_record_from_stat,
            _to_i64_id,
        )

        self.assertEqual(_clamp_i64(SQLITE_INT64_MAX + 999), SQLITE_INT64_MAX)
        self.assertEqual(_clamp_i64(SQLITE_INT64_MIN - 999), SQLITE_INT64_MIN)
        self.assertEqual(_clamp_i64(42), 42)

        # Unsigned 64-bit inodes with bit 63 set map bijectively without collision
        ino_a = (1 << 63) + 1
        ino_b = (1 << 63) + 2
        ino_max = (1 << 64) - 1
        mapped_a = _to_i64_id(ino_a)
        mapped_b = _to_i64_id(ino_b)
        mapped_max = _to_i64_id(ino_max)
        for m in (mapped_a, mapped_b, mapped_max):
            self.assertGreaterEqual(m, SQLITE_INT64_MIN)
            self.assertLessEqual(m, SQLITE_INT64_MAX)
        self.assertEqual(len({mapped_a, mapped_b, mapped_max}), 3)

        fake_st = SimpleNamespace(
            st_mode=0o100644,
            st_uid=1000,
            st_gid=1000,
            st_dev=(1 << 64) - 7,
            st_ino=(1 << 63) + 12345,
            st_nlink=1,
            st_blocks=1 << 60,
            st_size=(1 << 63) + 99,
            st_mtime_ns=10**20,
            st_ctime_ns=-(10**20),
        )
        fields = _dir_stat_fields(fake_st)  # type: ignore[arg-type]
        for v in fields:
            self.assertGreaterEqual(v, SQLITE_INT64_MIN)
            self.assertLessEqual(v, SQLITE_INT64_MAX)
        self.assertEqual(fields[6], SQLITE_INT64_MAX)
        self.assertEqual(fields[7], SQLITE_INT64_MAX)
        self.assertEqual(fields[8], SQLITE_INT64_MAX)
        self.assertEqual(fields[9], SQLITE_INT64_MIN)

        rec = _file_record_from_stat("huge.bin", fake_st)  # type: ignore[arg-type]
        self.assertEqual(rec.ino, _to_i64_id((1 << 63) + 12345))
        self.assertEqual(rec.dev, _to_i64_id((1 << 64) - 7))
        self.assertEqual(rec.size, SQLITE_INT64_MAX)
        self.assertEqual(rec.apparent_size, SQLITE_INT64_MAX)
        self.assertEqual(rec.mtime_ns, SQLITE_INT64_MAX)
        self.assertEqual(rec.ctime_ns, SQLITE_INT64_MIN)


if __name__ == "__main__":
    unittest.main()
