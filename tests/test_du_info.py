# Copyright (C) 2026 Lenik <dirindex@bodz.net>
# SPDX-License-Identifier: AGPL-3.0-or-later

from __future__ import annotations

import io
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from dirindex.db import DirIndexDB
from dirindex.du import run_du
from dirindex.indexer import DirectoryIndexer
from dirindex.info import run_info


class DuAndInfoTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="dirindex_du_"))
        self.tree = self.tmp / "data"
        self.tree.mkdir()
        self.db_path = str(self.tmp / "du.db")

        (self.tree / "big").mkdir()
        (self.tree / "small").mkdir()
        (self.tree / "big" / "nested").mkdir()

        f1 = self.tree / "big" / "one.bin"
        f1.write_bytes(b"1" * 10_000)
        os.utime(f1, (1_700_000_000, 1_700_000_000))

        f2 = self.tree / "big" / "nested" / "two.bin"
        f2.write_bytes(b"2" * 20_000)
        os.utime(f2, (1_720_000_000, 1_720_000_000))

        f3 = self.tree / "small" / "tiny.txt"
        f3.write_bytes(b"3" * 500)
        os.utime(f3, (1_710_000_000, 1_710_000_000))

        with DirIndexDB(self.db_path) as db:
            DirectoryIndexer(db).index_path(str(self.tree))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_du_summarize_depth_and_apparent_bytes(self) -> None:
        with DirIndexDB(self.db_path, read_only=True) as db:
            buf = io.StringIO()
            rc = run_du(db, [str(self.tree)], summarize=True, apparent_size=True, block_size=1, out=buf)
            self.assertEqual(rc, 0)
            lines = buf.getvalue().strip().splitlines()
            self.assertEqual(len(lines), 1)
            size_val, path_str = lines[0].split("\t")
            self.assertEqual(path_str, str(self.tree))
            self.assertGreaterEqual(int(size_val), 30_500)

            # max-depth=1 lists big, small, and data (3 lines)
            buf2 = io.StringIO()
            rc2 = run_du(db, [str(self.tree)], max_depth=1, human_readable=True, out=buf2)
            self.assertEqual(rc2, 0)
            lines2 = buf2.getvalue().strip().splitlines()
            self.assertEqual(len(lines2), 3)

            # --all includes files too
            buf3 = io.StringIO()
            rc3 = run_du(db, [str(self.tree)], show_all=True, out=buf3)
            self.assertEqual(rc3, 0)
            self.assertIn("tiny.txt", buf3.getvalue())
            self.assertIn("two.bin", buf3.getvalue())

    def test_du_time_files_separate_dirs_total_and_threshold(self) -> None:
        with DirIndexDB(self.db_path, read_only=True) as db:
            buf = io.StringIO()
            rc = run_du(
                db,
                [str(self.tree / "big"), str(self.tree / "small")],
                summarize=True,
                grand_total=True,
                show_time=True,
                time_style="iso",
                show_files=True,
                out=buf,
            )
            self.assertEqual(rc, 0)
            lines = buf.getvalue().strip().splitlines()
            self.assertEqual(len(lines), 3)
            self.assertTrue(lines[-1].endswith("\ttotal"))
            # Check file counts column (col index 1): big has 2 files, small has 1, total has 3
            self.assertEqual(lines[0].split("\t")[1], "2")
            self.assertEqual(lines[1].split("\t")[1], "1")
            self.assertEqual(lines[2].split("\t")[1], "3")

            # -S separate dirs: big excludes big/nested's 20_000 bytes
            buf_s = io.StringIO()
            run_du(
                db,
                [str(self.tree / "big")],
                separate_dirs=True,
                apparent_size=True,
                block_size=1,
                out=buf_s,
            )
            by_path = {}
            for line in buf_s.getvalue().strip().splitlines():
                sz, p = line.split("\t")
                by_path[p] = int(sz)
            big_sep = by_path[str(self.tree / "big")]
            nested_sep = by_path[str(self.tree / "big" / "nested")]
            self.assertLess(big_sep, nested_sep)

            # Threshold filter: exclude small (< 5000 bytes apparent)
            buf_t = io.StringIO()
            run_du(
                db,
                [str(self.tree)],
                max_depth=1,
                apparent_size=True,
                block_size=1,
                threshold=5000,
                out=buf_t,
            )
            self.assertIn("big", buf_t.getvalue())
            self.assertNotIn("small", buf_t.getvalue())

    def test_info_text_and_json(self) -> None:
        with DirIndexDB(self.db_path, read_only=True) as db:
            buf_txt = io.StringIO()
            self.assertEqual(run_info(db, out=buf_txt), 0)
            txt = buf_txt.getvalue()
            self.assertIn("FTS5 trigram: enabled", txt)
            self.assertIn(os.path.realpath(self.tree), txt)

            buf_json = io.StringIO()
            self.assertEqual(run_info(db, as_json=True, out=buf_json), 0)
            data = json.loads(buf_json.getvalue())
            self.assertTrue(data["fts5_trigram"])
            self.assertEqual(data["total_files"], 3)
            self.assertEqual(data["total_dirs"], 4)
            self.assertEqual(len(data["roots"]), 1)
            self.assertEqual(data["roots"][0]["file_count"], 3)


if __name__ == "__main__":
    unittest.main()
