# Copyright (C) 2026 Lenik <dirindex@bodz.net>
# SPDX-License-Identifier: AGPL-3.0-or-later

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from dirindex.baobab import compute_rings_layout, compute_treemap_layout
from dirindex.cli import main as cli_main
from dirindex.db import DirIndexDB
from dirindex.indexer import DirectoryIndexer
from dirindex.tui import TuiOptions, render_snapshot


class TuiBaobabAndCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="dirindex_ui_"))
        self.tree = self.tmp / "project"
        self.tree.mkdir()
        self.db_path = str(self.tmp / "ui.db")

        (self.tree / "videos").mkdir()
        (self.tree / "code").mkdir()
        (self.tree / "code" / "sub").mkdir()
        (self.tree / ".hidden_dir").mkdir()

        (self.tree / "videos" / "clip.mp4").write_bytes(b"V" * 40_000)
        (self.tree / "code" / "app.py").write_bytes(b"P" * 10_000)
        (self.tree / "code" / "sub" / "mod.py").write_bytes(b"M" * 5_000)
        (self.tree / ".hidden_dir" / "secret").write_bytes(b"S" * 1_000)

        with DirIndexDB(self.db_path) as db:
            DirectoryIndexer(db).index_path(str(self.tree))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_ncdu_snapshot_and_json_export(self) -> None:
        with DirIndexDB(self.db_path, read_only=True) as db:
            buf = io.StringIO()
            opts = TuiOptions(
                mode="ncdu",
                apparent_size=True,
                show_itemcount=True,
                show_mtime=True,
                show_percent=True,
                hide_hidden=True,
                color=False,
                non_interactive=True,
            )
            rc = render_snapshot(db, str(self.tree), opts, out=buf)
            self.assertEqual(rc, 0)
            out = buf.getvalue()
            self.assertIn("/videos", out)
            self.assertIn("/code", out)
            self.assertNotIn(".hidden_dir", out)
            self.assertIn("Total disk usage:", out)

            # ncdu 1.x JSON export
            export_file = str(self.tmp / "export.json")
            opts_exp = TuiOptions(mode="ncdu", export_json=export_file)
            self.assertEqual(render_snapshot(db, str(self.tree), opts_exp, out=io.StringIO()), 0)
            data = json.loads(Path(export_file).read_text(encoding="utf-8"))
            self.assertEqual(data[0], 1)
            self.assertEqual(data[1], 0)
            self.assertEqual(data[2]["progname"], "dirindex")
            self.assertIsInstance(data[3], list)

    def test_gdu_non_interactive_snapshot(self) -> None:
        with DirIndexDB(self.db_path, read_only=True) as db:
            buf = io.StringIO()
            opts = TuiOptions(
                mode="gdu",
                apparent_size=True,
                show_percent=True,
                color=False,
                non_interactive=True,
            )
            rc = render_snapshot(db, str(self.tree), opts, out=buf)
            self.assertEqual(rc, 0)
            lines = buf.getvalue().strip().splitlines()
            # Largest item (/videos) should be first
            self.assertIn("/videos", lines[0])

            # Summarize mode
            buf_s = io.StringIO()
            opts_s = TuiOptions(mode="gdu", summarize=True, no_prefix=True, apparent_size=True, color=False)
            self.assertEqual(render_snapshot(db, str(self.tree), opts_s, out=buf_s), 0)
            self.assertIn(os.path.realpath(self.tree), buf_s.getvalue())

    def test_baobab_rings_and_treemap_layouts(self) -> None:
        with DirIndexDB(self.db_path, read_only=True) as db:
            root_entry = db.get_entry_by_path(os.path.realpath(self.tree))
            assert root_entry is not None

            slices = compute_rings_layout(db, root_entry, apparent_size=True, max_depth=3)
            self.assertGreater(len(slices), 0)
            for sl in slices:
                self.assertGreater(sl.r_outer, sl.r_inner)
                self.assertGreater(sl.extent_deg, 0.0)
                self.assertGreater(sl.pct, 0.0)

            # Depth-1 slices should cover most of the circle (excluding root dir's own 4KB inode)
            depth1 = [s for s in slices if s.depth == 1]
            self.assertGreaterEqual(len(depth1), 2)
            self.assertGreater(sum(s.extent_deg for s in depth1), 300.0)

            # Squarified treemap
            kids = db.get_children(root_entry.id, sort_by="apparent", descending=True)
            rects = compute_treemap_layout(kids, 0.0, 0.0, 800.0, 600.0, apparent_size=True)
            self.assertEqual(len(rects), len(kids))
            total_area = sum(r.w * r.h for r in rects)
            self.assertAlmostEqual(total_area, 800.0 * 600.0, delta=1.0)
            for r in rects:
                self.assertGreaterEqual(r.x, -1e-6)
                self.assertGreaterEqual(r.y, -1e-6)
                self.assertLessEqual(r.x + r.w, 800.0 + 1e-6)
                self.assertLessEqual(r.y + r.h, 600.0 + 1e-6)

    def test_cli_end_to_end(self) -> None:
        cli_db = str(self.tmp / "cli.db")
        self.assertEqual(cli_main(["dirindex", "version"]), 0)
        self.assertEqual(cli_main(["dirindex", "--help"]), 0)
        self.assertEqual(cli_main(["dirindex", "-q", "-d", cli_db, "update", str(self.tree)]), 0)
        self.assertEqual(cli_main(["dirindex", "-d", cli_db, "locate", "-c", "clip.mp4"]), 0)
        self.assertEqual(cli_main(["dirindex", "-d", cli_db, "du", "-sh", str(self.tree)]), 0)
        self.assertEqual(cli_main(["dirindex", "-d", cli_db, "ncdu", "-n", str(self.tree)]), 0)
        self.assertEqual(cli_main(["dirindex", "-d", cli_db, "gdu", "-n", str(self.tree)]), 0)
        self.assertEqual(cli_main(["dirindex", "-d", cli_db, "info", "--json"]), 0)

        # Verify locate / dirindex-locate and updatedb argv0 compatibility
        self.assertEqual(cli_main(["dirindex-locate", "-d", cli_db, "-c", "clip.mp4"]), 0)
        self.assertEqual(cli_main(["locate", "-d", cli_db, "-c", "app.py"]), 0)
        self.assertEqual(cli_main(["locate", "--version"]), 0)
        alt_db = str(self.tmp / "alt.db")
        self.assertEqual(cli_main(["updatedb", "-q", "-o", alt_db, "-U", str(self.tree)]), 0)
        self.assertEqual(cli_main(["locate", "-d", alt_db, "-c", "mod.py"]), 0)

    def test_compiled_dirindex_update_binary(self) -> None:
        build_dir = os.environ.get("DIRINDEX_BUILD_DIR")
        if not build_dir:
            self.skipTest("DIRINDEX_BUILD_DIR not set")
        binary = Path(build_dir) / "dirindex-update"
        if not binary.is_file():
            self.skipTest(f"{binary} not built")

        bin_db = str(self.tmp / "bin.db")
        proc = subprocess.run(
            [str(binary), "-d", bin_db, str(self.tree)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertIn("Indexed", proc.stdout)

        with DirIndexDB(bin_db, read_only=True) as db:
            e = db.get_entry_by_path(os.path.realpath(self.tree))
            self.assertIsNotNone(e)
            assert e is not None
            self.assertEqual(e.file_count, 4)


if __name__ == "__main__":
    unittest.main()
