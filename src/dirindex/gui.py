# Copyright (C) 2026 Lenik <dirindex@bodz.net>
# SPDX-License-Identifier: AGPL-3.0-or-later

"""`dirindex gui`: wxWidgets (wxPython) graphical disk usage analyzer (Baobab-style)."""

from __future__ import annotations

import argparse
import os
import sys
from typing import Any, Callable, List, Optional, Sequence, TextIO

from . import __version__
from .db import DirIndexDB, Entry
from .formatters import format_count, format_mtime_ns, format_size, normalize_path
from .gui_canvas import create_chart_panel_class
from .gui_progress import run_gui_prepare_db
from .removable import add_auto_update_args, validate_paths_within_root


def _check_wx_and_display(err_stream: TextIO) -> Optional[Any]:
    """Import wxPython and ensure a graphical display is available."""
    try:
        import wx
    except ImportError:
        err_stream.write(
            "dirindex gui: wxPython is not installed. Install python3-wxgtk4.0 "
            "(or use 'dirindex baobab' / 'dirindex ncdu').\n"
        )
        return None

    if sys.platform.startswith("linux") and not (
        os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
    ):
        err_stream.write(
            "dirindex gui: no graphical display ($DISPLAY/$WAYLAND_DISPLAY not set). "
            "Use 'dirindex ncdu', 'dirindex gdu', or 'dirindex dust' in a terminal.\n"
        )
        return None

    return wx


def _resolve_initial_entry(db: DirIndexDB, raw_dir: Optional[str]) -> Optional[Entry]:
    if raw_dir:
        norm = normalize_path(raw_dir)
        return db.get_entry_by_path(norm)
    cwd = normalize_path(os.getcwd())
    ent = db.get_entry_by_path(cwd)
    if ent is not None:
        return ent
    roots = db.get_roots()
    for r in roots:
        if r.entry_id is not None:
            e = db.get_entry_by_id(r.entry_id)
            if e is not None:
                return e
    return None


def run_gui(
    db: DirIndexDB,
    raw_dir: Optional[str] = None,
    *,
    apparent_size: bool = False,
    si: bool = False,
    chart_mode: str = "rings",
    max_depth: int = 4,
    dark: bool = False,
    err: Optional[TextIO] = None,
    app: Optional[Any] = None,
) -> int:
    """Launch the wxWidgets graphical disk usage analyzer."""
    err_stream = err or sys.stderr
    wx = _check_wx_and_display(err_stream)
    if wx is None:
        return 1

    start_entry = _resolve_initial_entry(db, raw_dir)
    if start_entry is None:
        disp = normalize_path(raw_dir) if raw_dir else normalize_path(os.getcwd())
        err_stream.write(f"dirindex gui: path not indexed: {disp}\n")
        roots = db.get_roots()
        if roots:
            err_stream.write("  Indexed roots: " + ", ".join(r.path for r in roots) + "\n")
        else:
            err_stream.write("  Database is empty. Run 'dirindex update <DIR>' first.\n")
        return 1

    UsageChartPanel = create_chart_panel_class()

    class DirIndexGuiFrame(wx.Frame):
        def __init__(self) -> None:
            super().__init__(None, title=f"dirindex {__version__} — Disk Usage Analyzer", size=(1160, 740))
            self.db = db
            self.current: Entry = start_entry
            self.history: List[Entry] = []
            self.children: List[Entry] = []
            self.apparent: bool = apparent_size
            self.si: bool = si
            self.chart_mode: str = chart_mode
            self.max_depth: int = max(2, min(6, max_depth))
            self.dark: bool = dark
            self.sort_col: int = 2  # Size
            self.sort_desc: bool = True
            self.filter_text: str = ""

            self._build_ui()
            self._bind_shortcuts()
            self._load_directory(self.current, push_history=False)
            self.Centre()

        def _build_ui(self) -> None:
            root_panel = wx.Panel(self)
            vbox = wx.BoxSizer(wx.VERTICAL)

            # Top toolbar bar
            top = wx.BoxSizer(wx.HORIZONTAL)
            self.btn_back = wx.Button(root_panel, label="◀ Back", size=(76, -1))
            self.btn_up = wx.Button(root_panel, label="▲ Up", size=(64, -1))
            self.btn_roots = wx.Button(root_panel, label="Roots", size=(66, -1))
            self.path_ctrl = wx.TextCtrl(root_panel, style=wx.TE_PROCESS_ENTER)
            self.filter_ctrl = wx.SearchCtrl(root_panel, size=(160, -1))
            self.filter_ctrl.SetDescriptiveText("Filter...")

            self.chart_choice = wx.Choice(root_panel, choices=["Rings", "Treemap"])
            self.chart_choice.SetSelection(0 if self.chart_mode == "rings" else 1)

            self.chk_apparent = wx.CheckBox(root_panel, label="Apparent")
            self.chk_apparent.SetValue(self.apparent)
            self.chk_si = wx.CheckBox(root_panel, label="SI")
            self.chk_si.SetValue(self.si)
            self.chk_dark = wx.CheckBox(root_panel, label="Dark")
            self.chk_dark.SetValue(self.dark)

            self.spin_depth = wx.SpinCtrl(root_panel, min=2, max=6, initial=self.max_depth, size=(56, -1))

            top.Add(self.btn_back, 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 3)
            top.Add(self.btn_up, 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 3)
            top.Add(self.btn_roots, 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 3)
            top.Add(self.path_ctrl, 1, wx.ALL | wx.EXPAND, 3)
            top.Add(self.filter_ctrl, 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 3)
            top.Add(self.chart_choice, 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 3)
            top.Add(wx.StaticText(root_panel, label="Depth:"), 0, wx.LEFT | wx.ALIGN_CENTER_VERTICAL, 6)
            top.Add(self.spin_depth, 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 3)
            top.Add(self.chk_apparent, 0, wx.LEFT | wx.ALIGN_CENTER_VERTICAL, 6)
            top.Add(self.chk_si, 0, wx.LEFT | wx.ALIGN_CENTER_VERTICAL, 6)
            top.Add(self.chk_dark, 0, wx.LEFT | wx.RIGHT | wx.ALIGN_CENTER_VERTICAL, 6)
            vbox.Add(top, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.TOP, 4)

            # Breadcrumb bar
            self.crumb_sizer = wx.BoxSizer(wx.HORIZONTAL)
            self.crumb_panel = wx.Panel(root_panel)
            self.crumb_panel.SetSizer(self.crumb_sizer)
            vbox.Add(self.crumb_panel, 0, wx.EXPAND | wx.LEFT | wx.RIGHT, 6)

            # Splitter: ListCtrl left, UsageChartPanel right
            self.splitter = wx.SplitterWindow(root_panel, style=wx.SP_LIVE_UPDATE | wx.SP_3D)
            self.list_ctrl = wx.ListCtrl(self.splitter, style=wx.LC_REPORT | wx.LC_SINGLE_SEL | wx.BORDER_SUNKEN)
            self.list_ctrl.InsertColumn(0, "Folder / File", width=220)
            self.list_ctrl.InsertColumn(1, "Usage", wx.LIST_FORMAT_RIGHT, width=68)
            self.list_ctrl.InsertColumn(2, "Size", wx.LIST_FORMAT_RIGHT, width=96)
            self.list_ctrl.InsertColumn(3, "Items", wx.LIST_FORMAT_RIGHT, width=78)
            self.list_ctrl.InsertColumn(4, "Modified", width=136)

            self.canvas = UsageChartPanel(
                self.splitter,
                self.db,
                on_navigate=self._navigate_to,
                on_up=self._go_up,
                on_hover=self._on_chart_hover,
                dark=self.dark,
            )

            self.splitter.SplitVertically(self.list_ctrl, self.canvas, sashPosition=540)
            self.splitter.SetMinimumPaneSize(260)
            vbox.Add(self.splitter, 1, wx.EXPAND | wx.ALL, 4)

            root_panel.SetSizer(vbox)

            self.CreateStatusBar(2)
            self.SetStatusWidths([-2, -3])

            # Events
            self.btn_back.Bind(wx.EVT_BUTTON, lambda _e: self._go_back())
            self.btn_up.Bind(wx.EVT_BUTTON, lambda _e: self._go_up())
            self.btn_roots.Bind(wx.EVT_BUTTON, self._on_pick_root)
            self.path_ctrl.Bind(wx.EVT_TEXT_ENTER, self._on_path_enter)
            self.filter_ctrl.Bind(wx.EVT_TEXT, self._on_filter_change)
            self.chart_choice.Bind(wx.EVT_CHOICE, self._on_chart_mode)
            self.chk_apparent.Bind(wx.EVT_CHECKBOX, self._on_toggle_opts)
            self.chk_si.Bind(wx.EVT_CHECKBOX, self._on_toggle_opts)
            self.chk_dark.Bind(wx.EVT_CHECKBOX, self._on_toggle_opts)
            self.spin_depth.Bind(wx.EVT_SPINCTRL, self._on_toggle_opts)
            self.list_ctrl.Bind(wx.EVT_LIST_ITEM_ACTIVATED, self._on_item_activated)
            self.list_ctrl.Bind(wx.EVT_LIST_ITEM_SELECTED, self._on_item_selected)
            self.list_ctrl.Bind(wx.EVT_LIST_COL_CLICK, self._on_col_click)

        def _bind_shortcuts(self) -> None:
            id_quit = wx.NewIdRef()
            id_up = wx.NewIdRef()
            id_back = wx.NewIdRef()
            self.Bind(wx.EVT_MENU, lambda _e: self.Close(), id=id_quit)
            self.Bind(wx.EVT_MENU, lambda _e: self._go_up(), id=id_up)
            self.Bind(wx.EVT_MENU, lambda _e: self._go_back(), id=id_back)
            accel = wx.AcceleratorTable(
                [
                    (wx.ACCEL_CTRL, ord("Q"), id_quit),
                    (wx.ACCEL_ALT, wx.WXK_UP, id_up),
                    (wx.ACCEL_ALT, wx.WXK_LEFT, id_back),
                ]
            )
            self.SetAcceleratorTable(accel)

        def _metric(self, e: Entry) -> int:
            return e.total_apparent_size if self.apparent else e.total_size

        def _rebuild_breadcrumbs(self) -> None:
            self.crumb_sizer.Clear(delete_windows=True)
            path = self.current.path
            segs: List[str] = ["/"] if path == "/" else []
            if path != "/":
                parts = path.strip("/").split("/")
                acc = ""
                if path.startswith("/"):
                    segs.append("/")
                for part in parts:
                    acc = f"{acc}/{part}"
                    segs.append(acc)

            # Show at most the last 7 segments
            shown = segs[-7:]
            for idx, spath in enumerate(shown):
                label = "/" if spath == "/" else os.path.basename(spath)
                btn = wx.Button(self.crumb_panel, label=label, style=wx.BU_EXACTFIT)
                btn.Bind(wx.EVT_BUTTON, lambda _e, p=spath: wx.CallAfter(self._open_path, p))
                self.crumb_sizer.Add(btn, 0, wx.RIGHT | wx.TOP | wx.BOTTOM, 2)
                if idx < len(shown) - 1:
                    self.crumb_sizer.Add(
                        wx.StaticText(self.crumb_panel, label="›"),
                        0,
                        wx.ALIGN_CENTER_VERTICAL | wx.RIGHT,
                        2,
                    )
            self.crumb_panel.Layout()
            self.Layout()

        def _load_directory(self, entry: Entry, *, push_history: bool = True) -> None:
            if push_history and entry.id != self.current.id:
                self.history.append(self.current)
            self.current = entry
            self.path_ctrl.ChangeValue(entry.path)
            self.btn_back.Enable(bool(self.history))
            self.btn_up.Enable(entry.parent_id is not None)
            self._rebuild_breadcrumbs()
            self._refresh_view()

        def _refresh_view(self) -> None:
            raw_kids = (
                self.db.get_children(
                    self.current.id,
                    sort_by="apparent" if self.apparent else "size",
                    descending=True,
                )
                if self.current.is_dir
                else []
            )
            ft = self.filter_text.strip().lower()
            kids = [k for k in raw_kids if not ft or ft in k.name.lower()]

            key_map = {
                0: lambda e: e.name.lower(),
                1: lambda e: self._metric(e),
                2: lambda e: self._metric(e),
                3: lambda e: e.item_count if e.is_dir else 1,
                4: lambda e: e.deep_mtime_ns,
            }
            kids.sort(key=key_map.get(self.sort_col, key_map[2]), reverse=self.sort_desc)
            self.children = kids

            total = max(self._metric(self.current), 1)
            self.list_ctrl.Freeze()
            self.list_ctrl.DeleteAllItems()
            for idx, child in enumerate(self.children):
                val = self._metric(child)
                pct = (val * 100.0) / total
                name_lbl = ("📁 " if child.is_dir else "📄 ") + child.name
                row = self.list_ctrl.InsertItem(idx, name_lbl)
                self.list_ctrl.SetItem(row, 1, f"{pct:5.1f}%")
                self.list_ctrl.SetItem(row, 2, format_size(val, si=self.si))
                self.list_ctrl.SetItem(row, 3, format_count(child.item_count if child.is_dir else 1))
                self.list_ctrl.SetItem(row, 4, format_mtime_ns(child.deep_mtime_ns, "long-iso"))
            self.list_ctrl.Thaw()

            self.canvas.set_data(
                self.current,
                self.children,
                chart_mode=self.chart_mode,
                apparent_size=self.apparent,
                si=self.si,
                max_depth=self.max_depth,
                dark=self.dark,
            )
            self.SetStatusText(
                f"{self.current.path}  |  Disk: {format_size(self.current.total_size, si=self.si)}  "
                f"Apparent: {format_size(self.current.total_apparent_size, si=self.si)}  "
                f"({format_count(self.current.file_count)} files, {format_count(self.current.dir_count)} dirs)",
                0,
            )
            self.SetStatusText("", 1)

        def _navigate_to(self, entry: Entry) -> None:
            if entry.is_dir:
                self._load_directory(entry, push_history=True)

        def _open_path(self, path: str) -> None:
            ent = self.db.get_entry_by_path(normalize_path(path))
            if ent is not None and ent.is_dir:
                self._load_directory(ent, push_history=True)
            else:
                self.SetStatusText(f"Path not indexed: {path}", 1)

        def _go_up(self) -> None:
            if self.current.parent_id is not None:
                parent = self.db.get_entry_by_id(self.current.parent_id)
                if parent is not None:
                    self._load_directory(parent, push_history=True)

        def _go_back(self) -> None:
            if self.history:
                prev = self.history.pop()
                self._load_directory(prev, push_history=False)

        def _on_pick_root(self, _event: wx.CommandEvent) -> None:
            roots = self.db.get_roots()
            if not roots:
                return
            menu = wx.Menu()
            for r in roots:
                mid = wx.NewIdRef()
                menu.Append(mid, r.path)
                self.Bind(wx.EVT_MENU, lambda _e, p=r.path: self._open_path(p), id=mid)
            self.PopupMenu(menu)
            menu.Destroy()

        def _on_path_enter(self, _event: wx.CommandEvent) -> None:
            self._open_path(self.path_ctrl.GetValue().strip())

        def _on_filter_change(self, _event: wx.CommandEvent) -> None:
            self.filter_text = self.filter_ctrl.GetValue()
            self._refresh_view()

        def _on_chart_mode(self, _event: wx.CommandEvent) -> None:
            self.chart_mode = "rings" if self.chart_choice.GetSelection() == 0 else "treemap"
            self._refresh_view()

        def _on_toggle_opts(self, _event: wx.CommandEvent) -> None:
            self.apparent = self.chk_apparent.GetValue()
            self.si = self.chk_si.GetValue()
            self.dark = self.chk_dark.GetValue()
            self.max_depth = self.spin_depth.GetValue()
            self._refresh_view()

        def _on_item_activated(self, event: wx.ListEvent) -> None:
            idx = event.GetIndex()
            if 0 <= idx < len(self.children):
                ent = self.children[idx]
                if ent.is_dir:
                    self._load_directory(ent, push_history=True)

        def _on_item_selected(self, event: wx.ListEvent) -> None:
            idx = event.GetIndex()
            if 0 <= idx < len(self.children):
                ent = self.children[idx]
                self.canvas.set_selected_entry(ent.id)
                self._on_chart_hover(ent)

        def _on_col_click(self, event: wx.ListEvent) -> None:
            col = event.GetColumn()
            if col == self.sort_col:
                self.sort_desc = not self.sort_desc
            else:
                self.sort_col = col
                self.sort_desc = col != 0
            self._refresh_view()

        def _on_chart_hover(self, entry: Optional[Entry]) -> None:
            if entry is None:
                self.SetStatusText("", 1)
                return
            val = self._metric(entry)
            total = max(self._metric(self.current), 1)
            pct = (val * 100.0) / total
            self.SetStatusText(
                f"{entry.path}  —  {format_size(val, si=self.si)} ({pct:.1f}%)",
                1,
            )

    wx_app = app if app is not None else wx.App(False)
    frame = DirIndexGuiFrame()
    frame.Show()
    wx_app.MainLoop()
    return 0


def cmd_gui(
    args: Sequence[str],
    *,
    global_db: Optional[str],
    global_root_dir: Optional[str] = None,
    global_conf: Optional[str] = None,
    global_auto: Optional[bool] = None,
    global_verbose: int = 0,
    global_progress: bool = False,
    global_quiet: bool = False,
    open_ro_db: Optional[Callable] = None,
    plan_ro_db: Optional[Callable] = None,
) -> int:
    p = argparse.ArgumentParser(
        prog="dirindex gui",
        description="wxWidgets graphical disk usage analyzer (Rings + Treemap) backed by dirindex DB.",
    )
    p.add_argument("dir", nargs="?", metavar="DIR", help="Directory to visualize")
    p.add_argument("-f", "--db-file", dest="db", metavar="PATH", help="SQLite database path")
    p.add_argument("-d", "--root-dir", dest="root_dir", metavar="DIR", help="Root directory for index")
    add_auto_update_args(p)
    p.add_argument("-a", "--apparent-size", "--apparent", dest="apparent_size", action="store_true", help="Show apparent size by default")
    p.add_argument("--si", action="store_true", help="Use SI (base-10) size prefixes")
    p.add_argument("--chart", choices=["rings", "treemap"], default="rings", help="Initial chart type")
    p.add_argument("-l", "--levels", type=int, default=4, help="Initial rings depth (2..6)")
    p.add_argument("--dark", action="store_true", help="Use dark chart theme")
    ns = p.parse_args(list(args))

    eff_root_dir = ns.root_dir or global_root_dir
    if ns.dir and not validate_paths_within_root([ns.dir], eff_root_dir, "dirindex gui"):
        return 2

    wx = _check_wx_and_display(sys.stderr)
    if wx is None:
        return 1

    eff_auto = ns.auto_update if ns.auto_update is not None else global_auto
    wx_app: Optional[Any] = None
    if plan_ro_db is not None:
        plan = plan_ro_db(
            ns.db or global_db,
            config_path=global_conf,
            root_dir=eff_root_dir,
            target_paths=[ns.dir] if ns.dir else None,
            auto_update=eff_auto,
        )
        wx_app = wx.App(False)
        db, prep_rc = run_gui_prepare_db(
            wx,
            plan,
            config_path=global_conf,
            prog="dirindex gui",
            verbose=global_verbose,
            quiet=global_quiet,
            err=sys.stderr,
        )
        if db is None:
            return prep_rc
    else:
        assert open_ro_db is not None
        db = open_ro_db(
            ns.db or global_db,
            "dirindex gui",
            config_path=global_conf,
            root_dir=eff_root_dir,
            target_paths=[ns.dir] if ns.dir else None,
            auto_update=eff_auto,
            verbose=global_verbose,
            progress=global_progress,
            quiet=global_quiet,
        )
        if db is None:
            return 1

    try:
        return run_gui(
            db,
            ns.dir,
            apparent_size=ns.apparent_size,
            si=ns.si,
            chart_mode=ns.chart,
            max_depth=ns.levels,
            dark=ns.dark,
            app=wx_app,
        )
    finally:
        db.close()
