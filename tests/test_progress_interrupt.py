# Copyright (C) 2026 Lenik <dirindex@bodz.net>
# SPDX-License-Identifier: AGPL-3.0-or-later

from __future__ import annotations

import io
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from dirindex.db import DirIndexDB
from dirindex.indexer import DirectoryIndexer, IndexStats
from dirindex.progress import ProgressReporter


class _TtyStream(io.StringIO):
    def isatty(self) -> bool:  # pretend to be a terminal
        return True


class _InterruptAfter:
    """Progress hook that simulates Ctrl+C after `n` visited directories."""

    def __init__(self, n: int) -> None:
        self.n = n
        self.calls = 0

    def tick(self, stats: IndexStats, path: str) -> None:
        self.calls += 1
        if self.calls >= self.n:
            raise KeyboardInterrupt


class ProgressReporterTests(unittest.TestCase):
    def test_tty_mode_overwrites_single_line(self) -> None:
        out = _TtyStream()
        rep = ProgressReporter(out, label="dirindex update", tty_interval=0.0)
        stats = IndexStats(root_path="/x")
        stats.added = 3
        rep.tick(stats, "/x/a")
        rep.tick(stats, "/x/b")
        self.assertIn("\r\033[K", out.getvalue())
        self.assertIn("2 dirs", out.getvalue())
        rep.finish()
        self.assertTrue(out.getvalue().endswith("\r\033[K"))
        self.assertFalse(rep.drawn)

    def test_pipe_mode_prints_plain_lines_without_escapes(self) -> None:
        out = io.StringIO()  # not a tty
        rep = ProgressReporter(out, label="dirindex update", pipe_interval=0.0)
        stats = IndexStats(root_path="/x")
        rep.tick(stats, "/x/a")
        rep.tick(stats, "/x/b")
        rep.finish()
        text = out.getvalue()
        self.assertNotIn("\033", text)
        self.assertNotIn("\r", text)
        self.assertEqual(text.count("\n"), 2)

    def test_throttling_skips_draws_inside_interval(self) -> None:
        out = _TtyStream()
        rep = ProgressReporter(out, tty_interval=3600.0)
        stats = IndexStats(root_path="/x")
        for i in range(1000):
            rep.tick(stats, f"/x/{i}")
        # First tick is drawn (last_draw starts at 0); the rest are throttled.
        self.assertEqual(out.getvalue().count("\r\033[K"), 1)
        self.assertEqual(rep.dirs, 1000)

    def test_indexer_reports_progress_for_every_visited_dir(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="dirindex_prog_"))
        try:
            tree = tmp / "t"
            (tree / "a" / "b").mkdir(parents=True)
            (tree / "c").mkdir()
            (tree / "a" / "f.txt").write_text("x")
            out = io.StringIO()
            rep = ProgressReporter(out, pipe_interval=0.0)
            with DirIndexDB(str(tmp / "db.db")) as db:
                DirectoryIndexer(db, progress=rep).index_path(str(tree))
                # Second run takes the "existing dir" path, which must also report.
                DirectoryIndexer(db, progress=rep).index_path(str(tree))
            self.assertEqual(rep.dirs, 8)  # 4 dirs (root, a, a/b, c) x 2 runs
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class InterruptSafetyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="dirindex_intr_"))
        self.tree = self.tmp / "tree"
        self.db_path = str(self.tmp / "db.db")
        for i in range(5):
            d = self.tree / f"d{i}"
            d.mkdir(parents=True)
            for j in range(4):
                (d / f"f{j}").write_text("x" * (j + 1))
        with DirIndexDB(self.db_path) as db:
            DirectoryIndexer(db).index_path(str(self.tree))

        # Grow the tree so the next update has real work to do.
        for i in range(5, 40):
            d = self.tree / f"d{i}"
            d.mkdir()
            for j in range(10):
                (d / f"g{j}").write_text("y")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _snapshot(self, db: DirIndexDB):
        dirs = db.conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(direct_file_count), 0), COALESCE(SUM(total_size), 0) FROM dirs"
        ).fetchone()
        root = db.conn.execute("SELECT last_scan_ns FROM roots").fetchone()
        return tuple(dirs), root[0]

    def test_interrupt_rolls_back_and_database_stays_consistent(self) -> None:
        with DirIndexDB(self.db_path) as db:
            before = self._snapshot(db)

        with DirIndexDB(self.db_path) as db:
            with self.assertRaises(KeyboardInterrupt):
                DirectoryIndexer(db, progress=_InterruptAfter(10)).index_path(str(self.tree))

        with DirIndexDB(self.db_path) as db:
            self.assertEqual(self._snapshot(db), before)
            self.assertEqual(db.conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            db.conn.execute("INSERT INTO dirs_fts(dirs_fts) VALUES('integrity-check')")

    def test_update_after_interrupt_completes_correctly(self) -> None:
        with DirIndexDB(self.db_path) as db:
            with self.assertRaises(KeyboardInterrupt):
                DirectoryIndexer(db, progress=_InterruptAfter(10)).index_path(str(self.tree))

        with DirIndexDB(self.db_path) as db:
            DirectoryIndexer(db).index_path(str(self.tree))
            root = db.get_entry_by_path(os.path.realpath(self.tree))
            assert root is not None
            # 5 original dirs * 4 files + 35 new dirs * 10 files
            self.assertEqual(root.file_count, 5 * 4 + 35 * 10)
            self.assertEqual(root.dir_count, 40)


if __name__ == "__main__":
    unittest.main()
