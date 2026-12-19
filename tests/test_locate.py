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
from dirindex.indexer import DirectoryIndexer
from dirindex.locate import build_fts_query, locate_entries, run_locate


class LocateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="dirindex_locate_"))
        self.tree = self.tmp / "workspace"
        self.tree.mkdir()
        self.db_path = str(self.tmp / "locate.db")

        files = [
            "README.md",
            "src/HelloWorld.py",
            "src/helper_utils.py",
            "src/a.c",
            "docs/报告2026.pdf",
            "docs/中文.txt",
            "assets/my file (1).png",
        ]
        for rel in files:
            p = self.tree / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(f"content of {rel}\n", encoding="utf-8")
        os.symlink("README.md", self.tree / "readme_link")

        with DirIndexDB(self.db_path) as db:
            DirectoryIndexer(db).index_path(str(self.tree))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_fts5_trigram_query_plan_used(self) -> None:
        expr = build_fts_query(["HelloWorld"], basename=True)
        self.assertEqual(
            expr,
            '"Hel" "ell" "llo" "loW" "oWo" "Wor" "orl" "rld"',
        )

        with DirIndexDB(self.db_path, read_only=True) as db:
            plan = db.conn.execute(
                "EXPLAIN QUERY PLAN SELECT d.id FROM dirs d "
                "JOIN dirs_fts f ON f.rowid = d.id WHERE dirs_fts MATCH ?",
                (expr,),
            ).fetchall()
            plan_text = " ".join(str(row) for row in plan)
            self.assertIn("VIRTUAL TABLE INDEX", plan_text)

    def test_slash_spanning_path_queries(self) -> None:
        with DirIndexDB(self.db_path, read_only=True) as db:
            res = [e.name for e in locate_entries(db, ["src/HelloWorld.py"])]
            self.assertEqual(res, ["HelloWorld.py"])
            res2 = [e.name for e in locate_entries(db, ["docs/报告2026"])]
            self.assertEqual(res2, ["报告2026.pdf"])
            res3 = [e.name for e in locate_entries(db, ["src/a.c"])]
            self.assertEqual(res3, ["a.c"])

    def test_substring_case_sensitive_and_insensitive(self) -> None:
        with DirIndexDB(self.db_path, read_only=True) as db:
            # Case-sensitive default
            res = [e.name for e in locate_entries(db, ["HelloWorld"])]
            self.assertEqual(res, ["HelloWorld.py"])

            res_miss = list(locate_entries(db, ["helloworld"]))
            self.assertEqual(res_miss, [])

            # Case-insensitive
            res_ci = [e.name for e in locate_entries(db, ["helloworld"], ignore_case=True)]
            self.assertEqual(res_ci, ["HelloWorld.py"])

    def test_glob_regex_and_short_patterns(self) -> None:
        with DirIndexDB(self.db_path, read_only=True) as db:
            # Glob with >=3 char literal
            py_files = [e.name for e in locate_entries(db, ["*.py"], basename=True)]
            self.assertEqual(sorted(py_files), ["HelloWorld.py", "helper_utils.py"])

            # Short <3 char glob fallback
            c_files = [e.name for e in locate_entries(db, ["*.c"], basename=True)]
            self.assertEqual(c_files, ["a.c"])

            # Regex with literal pre-filter
            rx_res = [e.name for e in locate_entries(db, [r"src/.*\.py$"], regex=True)]
            self.assertEqual(sorted(rx_res), ["HelloWorld.py", "helper_utils.py"])

            # Regex with alternation (safe fallback, no false negatives)
            alt_res = [e.name for e in locate_entries(db, [r"README\.md|a\.c"], basename=True, regex=True)]
            self.assertEqual(sorted(alt_res), ["README.md", "a.c"])

    def test_unicode_cjk_and_punctuation(self) -> None:
        with DirIndexDB(self.db_path, read_only=True) as db:
            # 3+ codepoint trigram
            res1 = [e.name for e in locate_entries(db, ["报告2026"])]
            self.assertEqual(res1, ["报告2026.pdf"])

            # 2-codepoint CJK fallback (<3 chars)
            res2 = [e.name for e in locate_entries(db, ["中文"])]
            self.assertEqual(res2, ["中文.txt"])

            # Spaces & parentheses
            res3 = [e.name for e in locate_entries(db, ["file (1)"])]
            self.assertEqual(res3, ["my file (1).png"])

    def test_multiple_patterns_filters_and_output_modes(self) -> None:
        with DirIndexDB(self.db_path, read_only=True) as db:
            # Multiple patterns ANDed together
            res = [e.name for e in locate_entries(db, ["src", "helper"])]
            self.assertEqual(res, ["helper_utils.py"])

            # Type filters
            dirs = [e.name for e in locate_entries(db, ["workspace"], file_type="d")]
            self.assertIn("src", dirs)
            self.assertNotIn("README.md", dirs)

            links = [e.name for e in locate_entries(db, ["readme"], file_type="l")]
            self.assertEqual(links, ["readme_link"])

            # Prefix filter
            in_docs = [e.name for e in locate_entries(db, ["."], prefix=str(self.tree / "docs"))]
            self.assertEqual(sorted(in_docs), ["中文.txt", "报告2026.pdf"])

            # --count, --limit, --null, --long
            buf = io.StringIO()
            rc = run_locate(db, [".py"], count_only=True, out=buf)
            self.assertEqual(rc, 0)
            self.assertEqual(buf.getvalue().strip(), "2")

            buf2 = io.StringIO()
            rc2 = run_locate(db, [".py"], limit=1, null_delim=True, out=buf2)
            self.assertEqual(rc2, 0)
            parts = [p for p in buf2.getvalue().split("\0") if p]
            self.assertEqual(len(parts), 1)

            buf3 = io.StringIO()
            rc3 = run_locate(db, ["HelloWorld"], long_format=True, out=buf3)
            self.assertEqual(rc3, 0)
            self.assertIn("HelloWorld.py", buf3.getvalue())

            # --existing after deleting a file on disk without re-indexing
            (self.tree / "src" / "a.c").unlink()
            self.assertEqual(len(list(locate_entries(db, ["a.c"], basename=True))), 1)
            self.assertEqual(len(list(locate_entries(db, ["a.c"], basename=True, existing_only=True))), 0)


if __name__ == "__main__":
    unittest.main()
