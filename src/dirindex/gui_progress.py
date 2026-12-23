# Copyright (C) 2026 Lenik <dirindex@bodz.net>
# SPDX-License-Identifier: AGPL-3.0-or-later

"""GUI progress dialog and thread-safe progress reporter for `dirindex gui`."""

from __future__ import annotations

import os
import sys
import threading
import time
from dataclasses import dataclass
from typing import Any, List, Optional, Sequence, TextIO, Tuple

from .cli_update import auto_update_db, update_lock
from .db import DirIndexDB, LegacySchemaError, UnsupportedSchemaError
from .migrate import migrate_database
from .progress import _fmt_elapsed, _safe_text


@dataclass
class RoDbPlan:
    """Resolved database path and auto-update plan for a read-only command."""

    db_path: str
    is_removable: bool
    should_auto_update: bool
    update_targets: List[str]
    root_dir: Optional[str] = None
    mount_point: Optional[str] = None


class GuiIndexProgressReporter:
    """Thread-safe progress hook passed to DirectoryIndexer from the GUI worker thread.

    Records latest scan state with minimal lock overhead on `tick()` and raises
    `KeyboardInterrupt` when the user cancels the dialog so SQLite rolls back cleanly.
    """

    def __init__(
        self,
        *,
        prog: str = "dirindex gui",
        verbose: int = 0,
        quiet: bool = False,
        err: Optional[TextIO] = None,
    ) -> None:
        self.prog = prog
        self.verbose = verbose
        self.quiet = quiet
        self.err = err or sys.stderr
        self.t0 = time.monotonic()
        self._lock = threading.Lock()
        self._cancel_event = threading.Event()
        self.dirs: int = 0
        self._added: int = 0
        self._updated: int = 0
        self._deleted: int = 0
        self._unchanged: int = 0
        self._errors: int = 0
        self._phase: str = "Preparing index..."
        self._path: str = ""
        self._last_sample: float = 0.0

    @property
    def cancelled(self) -> bool:
        return self._cancel_event.is_set()

    def request_cancel(self) -> None:
        self._cancel_event.set()
        with self._lock:
            self._phase = "Cancelling and rolling back..."

    def phase(self, message: str) -> None:
        if self._cancel_event.is_set():
            raise KeyboardInterrupt
        safe = _safe_text(message)
        with self._lock:
            self._phase = safe
        if self.verbose > 0 and not self.quiet:
            self.err.write(f"{self.prog}: {safe}\n")
            self.err.flush()

    def tick(self, stats: Any, path: str) -> None:
        if self._cancel_event.is_set():
            raise KeyboardInterrupt
        self.dirs += 1
        now = time.monotonic()
        if now - self._last_sample < 0.05:
            return
        self._last_sample = now
        with self._lock:
            self._added = int(getattr(stats, "added", 0))
            self._updated = int(getattr(stats, "updated", 0))
            self._deleted = int(getattr(stats, "deleted", 0))
            self._unchanged = int(getattr(stats, "files_unchanged", 0))
            self._errors = int(getattr(stats, "errors", 0))
            self._path = _safe_text(path)

    def finish(self) -> None:
        pass

    def snapshot(self) -> Tuple[str, int, int, int, int, int, int, str, float]:
        with self._lock:
            return (
                self._phase,
                self.dirs,
                self._added,
                self._updated,
                self._deleted,
                self._unchanged,
                self._errors,
                self._path,
                time.monotonic() - self.t0,
            )


def _run_worker_with_dialog(
    wx: Any,
    *,
    title: str,
    initial_phase: str,
    reporter: GuiIndexProgressReporter,
    work_fn: Any,
    grace_seconds: float = 0.0,
) -> Tuple[Any, Optional[BaseException]]:
    """Run `work_fn()` in a background thread, showing a modal wx.Dialog if it takes > grace_seconds."""
    result_box: List[Any] = [None]
    error_box: List[Optional[BaseException]] = [None]
    done_event = threading.Event()

    def _target() -> None:
        try:
            result_box[0] = work_fn()
        except BaseException as exc:  # noqa: BLE001
            error_box[0] = exc
        finally:
            done_event.set()

    worker = threading.Thread(target=_target, name="dirindex-gui-index", daemon=True)
    worker.start()

    if grace_seconds > 0.0 and done_event.wait(timeout=grace_seconds):
        worker.join()
        return result_box[0], error_box[0]

    class _IndexProgressDialog(wx.Dialog):
        def __init__(self) -> None:
            super().__init__(
                None,
                title=title,
                style=wx.DEFAULT_DIALOG_STYLE,
            )
            panel = wx.Panel(self)
            sizer = wx.BoxSizer(wx.VERTICAL)

            self.lbl_phase = wx.StaticText(panel, label=initial_phase)
            font = self.lbl_phase.GetFont()
            font.SetWeight(wx.FONTWEIGHT_BOLD)
            self.lbl_phase.SetFont(font)

            self.gauge = wx.Gauge(panel, range=100, size=(480, 18))
            self.gauge.Pulse()

            self.lbl_stats = wx.StaticText(panel, label="Starting...")
            self.lbl_path = wx.StaticText(
                panel,
                label="",
                size=(480, -1),
                style=wx.ST_ELLIPSIZE_MIDDLE | wx.ST_NO_AUTORESIZE,
            )
            self.lbl_path.SetForegroundColour(wx.Colour(110, 110, 110))

            btn_sizer = wx.BoxSizer(wx.HORIZONTAL)
            self.btn_cancel = wx.Button(panel, wx.ID_CANCEL, "Cancel")
            btn_sizer.AddStretchSpacer()
            btn_sizer.Add(self.btn_cancel, 0)

            sizer.Add(self.lbl_phase, 0, wx.EXPAND | wx.ALL, 12)
            sizer.Add(self.gauge, 0, wx.EXPAND | wx.LEFT | wx.RIGHT, 12)
            sizer.Add(self.lbl_stats, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.TOP, 12)
            sizer.Add(self.lbl_path, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.TOP, 6)
            sizer.Add(btn_sizer, 0, wx.EXPAND | wx.ALL, 12)

            panel.SetSizer(sizer)
            sizer.Fit(self)
            self.SetMinSize((520, -1))
            self.Centre()

            self.btn_cancel.Bind(wx.EVT_BUTTON, self._on_cancel)
            self.Bind(wx.EVT_CLOSE, self._on_cancel)

            self._timer = wx.Timer(self)
            self.Bind(wx.EVT_TIMER, self._on_tick, self._timer)
            self._timer.Start(60)

        def _on_cancel(self, _event: Any) -> None:
            if not reporter.cancelled:
                reporter.request_cancel()
                self.btn_cancel.Disable()
                self.lbl_phase.SetLabel("Cancelling and rolling back...")
            if done_event.is_set():
                self._finish()

        def _on_tick(self, _event: Any) -> None:
            if done_event.is_set():
                self._finish()
                return
            self.gauge.Pulse()
            phase_txt, dirs, added, updated, deleted, _unch, errs, path, elapsed = (
                reporter.snapshot()
            )
            self.lbl_phase.SetLabel(phase_txt)
            err_part = f"  |  {errs:,} errors" if errs else ""
            self.lbl_stats.SetLabel(
                f"Dirs: {dirs:,}   |   +{added:,}  ~{updated:,}  -{deleted:,}"
                f"{err_part}   |   {_fmt_elapsed(elapsed)}"
            )
            if path:
                self.lbl_path.SetLabel(path)

        def _finish(self) -> None:
            if self._timer.IsRunning():
                self._timer.Stop()
            if self.IsModal():
                self.EndModal(wx.ID_CANCEL if reporter.cancelled else wx.ID_OK)

    dlg = _IndexProgressDialog()
    try:
        dlg.ShowModal()
    finally:
        dlg.Destroy()
    worker.join()
    return result_box[0], error_box[0]


def run_gui_prepare_db(
    wx: Any,
    plan: RoDbPlan,
    *,
    config_path: Optional[str] = None,
    prog: str = "dirindex gui",
    verbose: int = 0,
    quiet: bool = False,
    err: Optional[TextIO] = None,
) -> Tuple[Optional[DirIndexDB], int]:
    """Perform any needed auto-update or schema migration with a GUI progress dialog,
    then open and return the read-only `DirIndexDB`.
    """
    err_stream = err or sys.stderr
    db_existed = os.path.exists(plan.db_path)

    if plan.should_auto_update:
        reporter = GuiIndexProgressReporter(
            prog=prog, verbose=verbose, quiet=quiet, err=err_stream
        )
        target_label = plan.update_targets[0] if plan.update_targets else plan.db_path
        initial_phase = (
            f"Updating index for {target_label}..."
            if db_existed
            else f"Indexing {target_label}..."
        )
        ok, exc = _run_worker_with_dialog(
            wx,
            title="dirindex — Updating Index" if db_existed else "dirindex — Indexing",
            initial_phase=initial_phase,
            reporter=reporter,
            work_fn=lambda: auto_update_db(
                plan.db_path,
                plan.update_targets,
                config_path=config_path,
                root_dir=plan.root_dir,
                mount_point=plan.mount_point,
                prog=prog,
                verbose=verbose,
                progress=False,
                quiet=quiet,
                progress_reporter=reporter,
            ),
            grace_seconds=0.12 if db_existed else 0.0,
        )
        if isinstance(exc, KeyboardInterrupt) or reporter.cancelled:
            if not quiet:
                err_stream.write(
                    f"{prog}: indexing cancelled; partial changes were rolled back.\n"
                )
            return None, 130
        if exc is not None:
            err_stream.write(f"{prog}: error while updating {plan.db_path}: {exc}\n")
            wx.MessageBox(
                f"Failed to update index:\n{exc}",
                "dirindex — Error",
                wx.OK | wx.ICON_ERROR,
            )
            return None, 1
        if not ok:
            return None, 1

    try:
        return DirIndexDB(plan.db_path, read_only=True), 0
    except FileNotFoundError:
        msg = (
            f"Database not found:\n{plan.db_path}\n\n"
            f"Run 'dirindex update <DIR>' to create the index first."
        )
        err_stream.write(f"{prog}: database not found: {plan.db_path}\n")
        wx.MessageBox(msg, "dirindex — Database Not Found", wx.OK | wx.ICON_WARNING)
        return None, 1
    except UnsupportedSchemaError as exc:
        err_stream.write(f"{prog}: {exc}\n")
        wx.MessageBox(str(exc), "dirindex — Unsupported Database", wx.OK | wx.ICON_ERROR)
        return None, 1
    except LegacySchemaError as exc:
        reporter = GuiIndexProgressReporter(
            prog=prog, verbose=verbose, quiet=quiet, err=err_stream
        )
        reporter.phase(f"Migrating database {plan.db_path}...")

        def _do_migrate() -> None:
            with update_lock(plan.db_path):
                migrate_database(
                    plan.db_path,
                    verbose=verbose,
                    show_progress=False,
                    quiet=quiet,
                )

        _res, mexc = _run_worker_with_dialog(
            wx,
            title="dirindex — Migrating Database",
            initial_phase=f"Migrating database {plan.db_path}...",
            reporter=reporter,
            work_fn=_do_migrate,
            grace_seconds=0.1,
        )
        if mexc is not None:
            err_stream.write(f"{prog}: {exc}\n{prog}: auto-migration failed ({mexc})\n")
            wx.MessageBox(
                f"Database migration failed:\n{mexc}",
                "dirindex — Migration Error",
                wx.OK | wx.ICON_ERROR,
            )
            return None, 1
        try:
            return DirIndexDB(plan.db_path, read_only=True), 0
        except OSError as oexc:
            err_stream.write(f"{prog}: cannot open database {plan.db_path}: {oexc}\n")
            return None, 1
    except OSError as exc:
        err_stream.write(f"{prog}: cannot open database {plan.db_path}: {exc}\n")
        wx.MessageBox(str(exc), "dirindex — Database Error", wx.OK | wx.ICON_ERROR)
        return None, 1
