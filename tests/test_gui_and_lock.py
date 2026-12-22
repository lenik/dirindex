# Copyright (C) 2026 Lenik <dirindex@bodz.net>
# SPDX-License-Identifier: AGPL-3.0-or-later

from __future__ import annotations

import contextlib
import io
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from dirindex.cli import main as cli_main
from dirindex.cli_update import auto_update_db, update_lock
from dirindex.db import DirIndexDB
from dirindex.gui_progress import GuiIndexProgressReporter, RoDbPlan, run_gui_prepare_db
from dirindex.indexer import DirectoryIndexer


class LockCleanupAndAutoProgressTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="dirindex_lock_gui_"))
        self.tree = self.tmp / "disk"
        (self.tree / "sub").mkdir(parents=True)
        (self.tree / "sub" / "hello.txt").write_text("hello world", encoding="utf-8")
        self.db_path = str(self.tmp / ".dirindex")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_update_lock_removes_lock_file_on_exit_and_on_error(self) -> None:
        lock_file = Path(self.db_path + ".lock")
        with update_lock(self.db_path):
            self.assertTrue(lock_file.exists())
            with self.assertRaises(BlockingIOError):
                with update_lock(self.db_path):
                    pass
        self.assertFalse(lock_file.exists())

        with self.assertRaises(RuntimeError):
            with update_lock(self.db_path):
                self.assertTrue(lock_file.exists())
                raise RuntimeError("boom")
        self.assertFalse(lock_file.exists())

    def test_auto_update_prints_indexing_status_and_removes_lock(self) -> None:
        err1 = io.StringIO()
        with contextlib.redirect_stderr(err1):
            ok1 = auto_update_db(self.db_path, [str(self.tree)], prog="dirindex gui")
        self.assertTrue(ok1)
        self.assertIn("indexing", err1.getvalue().lower())
        self.assertFalse(Path(self.db_path + ".lock").exists())

        # Second run on existing DB says "updating index for" and verbose prints summary
        err2 = io.StringIO()
        with contextlib.redirect_stderr(err2):
            ok2 = auto_update_db(
                self.db_path, [str(self.tree)], prog="dirindex gui", verbose=1
            )
        self.assertTrue(ok2)
        self.assertIn("updating index for", err2.getvalue().lower())
        self.assertIn("auto-updated", err2.getvalue().lower())
        self.assertFalse(Path(self.db_path + ".lock").exists())

        # Quiet mode stays silent
        err3 = io.StringIO()
        with contextlib.redirect_stderr(err3):
            ok3 = auto_update_db(
                self.db_path, [str(self.tree)], prog="dirindex gui", quiet=True
            )
        self.assertTrue(ok3)
        self.assertEqual(err3.getvalue(), "")

    def test_default_command_is_gui_for_path_and_bare_invocation(self) -> None:
        calls = []

        def _fake_cmd_gui(args, **kwargs):
            calls.append((list(args), kwargs))
            return 0

        with mock.patch("dirindex.gui.cmd_gui", side_effect=_fake_cmd_gui):
            self.assertEqual(cli_main(["dirindex", str(self.tree)]), 0)
            self.assertEqual(cli_main(["dirindex", "-v", "."]), 0)
            self.assertEqual(cli_main(["dirindex"]), 0)

        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[0][0], [str(self.tree)])
        self.assertEqual(calls[1][0], ["."])
        self.assertEqual(calls[1][1]["global_verbose"], 1)
        self.assertEqual(calls[2][0], [])

        # Unknown non-path command still returns error code 2
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = cli_main(["dirindex", "definitely_not_a_cmd_or_path_xyz"])
        self.assertEqual(rc, 2)
        self.assertIn("unknown command", err.getvalue())

    def test_gui_progress_reporter_cancel_rolls_back_and_cleans_lock(self) -> None:
        err = io.StringIO()
        rep = GuiIndexProgressReporter(prog="dirindex gui", verbose=1, err=err)
        rep.phase("indexing /test...")
        self.assertIn("indexing /test...", err.getvalue())
        self.assertEqual(rep.snapshot()[0], "indexing /test...")

        # Request cancel before indexing -> raises KeyboardInterrupt, rolls back, removes lock
        rep.request_cancel()
        with self.assertRaises(KeyboardInterrupt):
            auto_update_db(
                self.db_path,
                [str(self.tree)],
                prog="dirindex gui",
                progress_reporter=rep,
            )
        self.assertFalse(Path(self.db_path + ".lock").exists())

    def test_run_gui_prepare_db_shows_progress_dialog_and_returns_ro_db(self) -> None:
        dialog_shown = []

        class _FakeWidget:
            def __init__(self, *a, **kw):
                pass
            def GetFont(self):
                return self
            def SetWeight(self, _w):
                pass
            def SetFont(self, _f):
                pass
            def SetForegroundColour(self, _c):
                pass
            def SetLabel(self, _s):
                pass
            def SetSizer(self, _s):
                pass
            def SetMinSize(self, _s):
                pass
            def Centre(self):
                pass
            def Bind(self, *a, **kw):
                pass
            def Pulse(self):
                pass
            def Disable(self):
                pass

        class _FakeSizer:
            def __init__(self, *a, **kw):
                pass
            def Add(self, *a, **kw):
                pass
            def AddStretchSpacer(self):
                pass
            def Fit(self, _w):
                pass

        class _FakeTimer:
            def __init__(self, owner):
                self._owner = owner
                self._running = False
            def Start(self, _ms):
                self._running = True
            def IsRunning(self):
                return self._running
            def Stop(self):
                self._running = False

        class _FakeDialog(_FakeWidget):
            def __init__(self, *a, **kw):
                super().__init__(*a, **kw)
                self._modal = False
                self._tick_cb = None
            def Bind(self, evt, cb, *a, **kw):
                if evt == "EVT_TIMER":
                    self._tick_cb = cb
            def ShowModal(self):
                dialog_shown.append(True)
                self._modal = True
                # Pump timer ticks until worker completes and calls EndModal
                import time
                deadline = time.monotonic() + 10.0
                while self._modal and time.monotonic() < deadline:
                    if self._tick_cb is not None:
                        self._tick_cb(None)
                    if self._modal:
                        time.sleep(0.01)
                return 0
            def IsModal(self):
                return self._modal
            def EndModal(self, _code):
                self._modal = False
            def Destroy(self):
                pass

        class _FakeWx:
            Dialog = _FakeDialog
            Panel = _FakeWidget
            BoxSizer = _FakeSizer
            StaticText = _FakeWidget
            Gauge = _FakeWidget
            Button = _FakeWidget
            Timer = _FakeTimer
            Colour = lambda *a: a
            DEFAULT_DIALOG_STYLE = 0
            VERTICAL = 0
            HORIZONTAL = 0
            FONTWEIGHT_BOLD = 0
            ST_ELLIPSIZE_MIDDLE = 0
            ST_NO_AUTORESIZE = 0
            ID_CANCEL = 1
            ID_OK = 0
            EXPAND = 0
            ALL = 0
            LEFT = 0
            RIGHT = 0
            TOP = 0
            EVT_BUTTON = "EVT_BUTTON"
            EVT_CLOSE = "EVT_CLOSE"
            EVT_TIMER = "EVT_TIMER"
            OK = 0
            ICON_ERROR = 0
            ICON_WARNING = 0
            @staticmethod
            def MessageBox(*a, **kw):
                pass

        plan = RoDbPlan(
            db_path=self.db_path,
            is_removable=True,
            should_auto_update=True,
            update_targets=[str(self.tree)],
        )
        err = io.StringIO()
        db, rc = run_gui_prepare_db(
            _FakeWx, plan, prog="dirindex gui", verbose=1, err=err
        )
        self.assertEqual(rc, 0)
        self.assertIsNotNone(db)
        assert db is not None
        try:
            self.assertTrue(dialog_shown)
            ent = db.get_entry_by_path(os.path.realpath(self.tree))
            self.assertIsNotNone(ent)
            assert ent is not None
            self.assertEqual(ent.file_count, 1)
        finally:
            db.close()
        self.assertFalse(Path(self.db_path + ".lock").exists())
        self.assertIn("indexing", err.getvalue().lower())


if __name__ == "__main__":
    unittest.main()
