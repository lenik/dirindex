# Copyright (C) 2026 Lenik <dirindex@bodz.net>
# SPDX-License-Identifier: AGPL-3.0-or-later

import io
import json
import os
import shutil
import tempfile
import unittest
import xml.etree.ElementTree as ET
from contextlib import redirect_stderr, redirect_stdout

from dirindex.cli import main as cli_main
from dirindex.db import DirIndexDB
from dirindex.duc import (
    run_duc_graph,
    run_duc_info,
    run_duc_json,
    run_duc_ls,
    run_duc_xml,
)
from dirindex.dust import run_dust
from dirindex.gui import run_gui
from dirindex.gui_canvas import create_chart_panel_class
from dirindex.indexer import DirectoryIndexer
from dirindex.progress import ProgressReporter


class SurrogateFilenameResilienceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="dirindex_surr_")
        self.db_path = os.path.join(self.tmp, "index.db")
        self.tree = os.path.join(self.tmp, "tree")
        os.makedirs(os.path.join(self.tree, "good_sub"), exist_ok=True)
        with open(os.path.join(self.tree, "ok_root.txt"), "wb") as f:
            f.write(b"hello" * 100)
        with open(os.path.join(self.tree, "good_sub", "ok_nested.txt"), "wb") as f:
            f.write(b"nested" * 100)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_initial_and_incremental_index_skips_non_utf8_with_exact_path(self) -> None:
        tree_bytes = os.fsencode(self.tree)
        bad_file = os.path.join(tree_bytes, b"bad_\xc4\xe3\xba\xc3.bin")
        bad_dir = os.path.join(tree_bytes, b"bad_dir_\xff\xfe")
        try:
            with open(bad_file, "wb") as f:
                f.write(b"x" * 64)
            os.mkdir(bad_dir)
            with open(os.path.join(bad_dir, b"inside.txt"), "wb") as f:
                f.write(b"y" * 32)
        except OSError:
            self.skipTest("Filesystem does not allow raw non-UTF-8 filenames")

        err_buf = io.StringIO()
        prog_buf = io.StringIO()
        db = DirIndexDB(self.db_path, read_only=False)
        try:
            reporter = ProgressReporter(prog_buf, label="update", tty_interval=0.0, pipe_interval=0.0)
            idx = DirectoryIndexer(db, progress=reporter)
            with redirect_stderr(err_buf):
                st = idx.index_path(self.tree)
                reporter.finish()

            # Must NOT crash, must report exact paths in stderr, and must index valid siblings!
            self.assertEqual(st.errors, 2)
            warn_out = err_buf.getvalue()
            self.assertIn("invalid UTF-8 filename", warn_out)
            self.assertIn("bad_\\xc4\\xe3\\xba\\xc3.bin", warn_out)
            self.assertIn("bad_dir_\\xff\\xfe", warn_out)

            self.assertIsNotNone(db.get_entry_by_path(os.path.join(self.tree, "ok_root.txt")))
            self.assertIsNotNone(
                db.get_entry_by_path(os.path.join(self.tree, "good_sub", "ok_nested.txt"))
            )

            # Now test incremental update path (_update_existing_dir) with another new bad file!
            bad_file2 = os.path.join(tree_bytes, b"second_\x80\x81.dat")
            with open(bad_file2, "wb") as f:
                f.write(b"z" * 16)
            with open(os.path.join(self.tree, "ok_added.txt"), "wb") as f:
                f.write(b"newfile" * 10)

            err_buf2 = io.StringIO()
            idx2 = DirectoryIndexer(db, full_rescan=True)
            with redirect_stderr(err_buf2):
                st2 = idx2.index_path(self.tree)

            self.assertEqual(st2.errors, 3)
            self.assertIn("second_\\x80\\x81.dat", err_buf2.getvalue())
            self.assertIsNotNone(db.get_entry_by_path(os.path.join(self.tree, "ok_added.txt")))
        finally:
            db.close()

    def test_progress_reporter_handles_surrogate_paths(self) -> None:
        buf = io.StringIO()
        rep = ProgressReporter(buf, label="test", tty_interval=0.0, pipe_interval=0.0)

        class _Stats:
            added = 1
            updated = 0
            deleted = 0
            files_unchanged = 0
            errors = 0

        surr_path = os.fsdecode(b"/tmp/dir_\xc4\xe3")
        rep.tick(_Stats(), surr_path)
        rep.phase(f"scanning {surr_path}")
        out = buf.getvalue()
        self.assertIn("\\xc4\\xe3", out)


class DucDustGuiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="dirindex_cmds_")
        self.db_path = os.path.join(self.tmp, "index.db")
        self.proj = os.path.join(self.tmp, "proj")
        os.makedirs(os.path.join(self.proj, "media", "clips"), exist_ok=True)
        os.makedirs(os.path.join(self.proj, "src"), exist_ok=True)
        os.makedirs(os.path.join(self.proj, ".hidden"), exist_ok=True)
        with open(os.path.join(self.proj, "media", "clips", "big.mp4"), "wb") as f:
            f.write(b"v" * 40000)
        with open(os.path.join(self.proj, "src", "main.py"), "wb") as f:
            f.write(b"p" * 12000)
        with open(os.path.join(self.proj, "src", "util.py"), "wb") as f:
            f.write(b"u" * 6000)
        with open(os.path.join(self.proj, ".hidden", "secret.txt"), "wb") as f:
            f.write(b"s" * 2000)

        db = DirIndexDB(self.db_path, read_only=False)
        try:
            DirectoryIndexer(db).index_path(self.proj)
        finally:
            db.close()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_dust_tree_reverse_filetypes_onlyfiles_and_json(self) -> None:
        db = DirIndexDB(self.db_path, read_only=True)
        try:
            # Default bottom-up tree
            out = io.StringIO()
            rc = run_dust(db, [self.proj], no_colors=True, number_of_lines=20, out=out)
            self.assertEqual(rc, 0)
            lines = out.getvalue().strip().splitlines()
            self.assertTrue(lines[-1].find("proj") >= 0)
            self.assertIn("media", out.getvalue())
            self.assertIn("100%", lines[-1])

            # Top-down reverse tree + ignore-hidden + only-dir
            out_rev = io.StringIO()
            rc = run_dust(
                db, [self.proj], reverse=True, no_colors=True, ignore_hidden=True, only_dir=True, out=out_rev
            )
            self.assertEqual(rc, 0)
            rev_lines = out_rev.getvalue().strip().splitlines()
            self.assertIn("proj", rev_lines[0])
            self.assertNotIn(".hidden", out_rev.getvalue())
            self.assertNotIn("main.py", out_rev.getvalue())

            # File types aggregation (-t)
            out_ft = io.StringIO()
            rc = run_dust(db, [self.proj], file_types=True, no_colors=True, out=out_ft)
            self.assertEqual(rc, 0)
            self.assertIn(".mp4", out_ft.getvalue())
            self.assertIn(".py", out_ft.getvalue())

            # Only files (-F) + filter regex (-e)
            out_f = io.StringIO()
            rc = run_dust(
                db, [self.proj], only_file=True, filter_regex=r"\.py$", no_colors=True, out=out_f
            )
            self.assertEqual(rc, 0)
            self.assertIn("main.py", out_f.getvalue())
            self.assertNotIn("big.mp4", out_f.getvalue())

            # JSON output (-j)
            out_j = io.StringIO()
            rc = run_dust(db, [self.proj], output_json=True, out=out_j)
            self.assertEqual(rc, 0)
            data = json.loads(out_j.getvalue())
            self.assertEqual(data["name"], self.proj)
            self.assertTrue(len(data["children"]) >= 2)
        finally:
            db.close()

    def test_duc_info_ls_xml_json_graph(self) -> None:
        db = DirIndexDB(self.db_path, read_only=True)
        try:
            # duc info
            out = io.StringIO()
            self.assertEqual(run_duc_info(db, out=out), 0)
            self.assertIn(self.proj, out.getvalue())

            # duc ls -R -g -F
            out_ls = io.StringIO()
            self.assertEqual(
                run_duc_ls(db, [self.proj], recursive=True, graph=True, classify=True, ascii_tree=True, out=out_ls),
                0,
            )
            ls_txt = out_ls.getvalue()
            self.assertIn("media/", ls_txt)
            self.assertIn("big.mp4", ls_txt)
            self.assertIn("[+", ls_txt)

            # duc json
            out_j = io.StringIO()
            self.assertEqual(run_duc_json(db, self.proj, exclude_files=True, out=out_j), 0)
            jdata = json.loads(out_j.getvalue())
            names = [c["name"] for c in jdata["children"]]
            self.assertIn("media", names)
            self.assertIn("src", names)

            # duc xml
            out_x = io.StringIO()
            self.assertEqual(run_duc_xml(db, self.proj, out=out_x), 0)
            root_el = ET.fromstring(out_x.getvalue())
            self.assertEqual(root_el.tag, "duc")
            self.assertEqual(root_el.attrib["root"], self.proj)

            # duc graph svg & html
            out_svg = io.StringIO()
            self.assertEqual(run_duc_graph(db, self.proj, output="-", fmt="svg", out=out_svg), 0)
            self.assertIn("<svg", out_svg.getvalue())
            self.assertIn("media", out_svg.getvalue())

            html_file = os.path.join(self.tmp, "sunburst.html")
            self.assertEqual(run_duc_graph(db, self.proj, output=html_file, fmt="html"), 0)
            with open(html_file, encoding="utf-8") as fh:
                self.assertIn("<!DOCTYPE html>", fh.read())
        finally:
            db.close()

    def test_cli_dispatch_dust_duc_and_gui_headless(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(["dirindex", "-f", self.db_path, "dust", "-c", "-r", self.proj])
        self.assertEqual(rc, 0)
        self.assertIn("media", buf.getvalue())

        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            rc2 = cli_main(["dirindex", "-f", self.db_path, "duc", "ls", "-F", self.proj])
        self.assertEqual(rc2, 0)
        self.assertIn("media/", buf2.getvalue())

        # Verify wx canvas class factory succeeds if wx is installed, and headless check works cleanly
        try:
            import wx  # noqa: F401
        except ImportError:
            pass
        else:
            cls = create_chart_panel_class()
            self.assertEqual(cls.__name__, "UsageChartPanel")

        # Simulate headless environment -> run_gui returns 1 with clear message
        saved_disp = os.environ.pop("DISPLAY", None)
        saved_wl = os.environ.pop("WAYLAND_DISPLAY", None)
        err = io.StringIO()
        db = DirIndexDB(self.db_path, read_only=True)
        try:
            rc_gui = run_gui(db, self.proj, err=err)
            self.assertEqual(rc_gui, 1)
            self.assertIn("no graphical display", err.getvalue())
        finally:
            db.close()
            if saved_disp is not None:
                os.environ["DISPLAY"] = saved_disp
            if saved_wl is not None:
                os.environ["WAYLAND_DISPLAY"] = saved_wl


if __name__ == "__main__":
    unittest.main()
