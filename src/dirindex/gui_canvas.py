# Copyright (C) 2026 Lenik <dirindex@bodz.net>
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Anti-aliased wxWidgets (wxPython) Sunburst Rings & Squarified Treemap canvas."""

from __future__ import annotations

import math
import subprocess
import sys
from typing import Callable, List, Optional, Tuple

from .baobab_layout import (
    RingSlice,
    TreemapRect,
    compute_rings_layout,
    compute_treemap_layout,
)
from .db import DirIndexDB, Entry
from .formatters import format_count, format_size


def _hex_to_rgb(hex_color: str) -> Tuple[int, int, int]:
    h = hex_color.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def _norm_deg(angle: float) -> float:
    a = angle % 360.0
    return a + 360.0 if a < 0 else a


def create_chart_panel_class():
    """Return a wx.Panel subclass for rendering Rings and Treemap charts.

    Imported lazily so headless environments without wxPython can still import dirindex.
    """
    import wx

    class UsageChartPanel(wx.Panel):
        def __init__(
            self,
            parent: wx.Window,
            db: DirIndexDB,
            *,
            on_navigate: Callable[[Entry], None],
            on_up: Callable[[], None],
            on_hover: Callable[[Optional[Entry]], None],
            dark: bool = False,
        ) -> None:
            super().__init__(parent)
            self.SetBackgroundStyle(wx.BG_STYLE_PAINT)
            self.db = db
            self.on_navigate = on_navigate
            self.on_up = on_up
            self.on_hover = on_hover

            self.root_entry: Optional[Entry] = None
            self.children: List[Entry] = []
            self.chart_mode: str = "rings"
            self.apparent_size: bool = False
            self.si: bool = False
            self.max_depth: int = 4
            self.dark: bool = dark

            self.rings: List[RingSlice] = []
            self.rects: List[TreemapRect] = []
            self.hover_entry_id: Optional[int] = None
            self.selected_entry_id: Optional[int] = None
            self._center: Tuple[float, float, float] = (0.0, 0.0, 0.0)  # cx, cy, max_r

            self.Bind(wx.EVT_PAINT, self._on_paint)
            self.Bind(wx.EVT_SIZE, self._on_size)
            self.Bind(wx.EVT_MOTION, self._on_motion)
            self.Bind(wx.EVT_LEAVE_WINDOW, self._on_leave)
            self.Bind(wx.EVT_LEFT_DOWN, self._on_left_down)
            self.Bind(wx.EVT_RIGHT_UP, self._on_right_up)

        def set_data(
            self,
            root_entry: Optional[Entry],
            children: List[Entry],
            *,
            chart_mode: str,
            apparent_size: bool,
            si: bool,
            max_depth: int,
            dark: bool,
        ) -> None:
            self.root_entry = root_entry
            self.children = list(children)
            self.chart_mode = chart_mode
            self.apparent_size = apparent_size
            self.si = si
            self.max_depth = max(1, min(6, max_depth))
            self.dark = dark
            self.hover_entry_id = None
            self._recompute_layout()
            self.Refresh()

        def set_selected_entry(self, entry_id: Optional[int]) -> None:
            if self.selected_entry_id != entry_id:
                self.selected_entry_id = entry_id
                self.Refresh()

        def _recompute_layout(self) -> None:
            w, h = self.GetClientSize()
            if self.root_entry is None or w < 20 or h < 20:
                self.rings = []
                self.rects = []
                return
            if self.chart_mode == "rings":
                self.rings = compute_rings_layout(
                    self.db,
                    self.root_entry,
                    apparent_size=self.apparent_size,
                    max_depth=self.max_depth,
                )
                self.rects = []
            else:
                pad = 12.0
                self.rects = compute_treemap_layout(
                    self.children,
                    pad,
                    pad,
                    max(1.0, w - 2 * pad),
                    max(1.0, h - 2 * pad),
                    apparent_size=self.apparent_size,
                )
                self.rings = []

        def _on_size(self, event: wx.SizeEvent) -> None:
            self._recompute_layout()
            self.Refresh()
            event.Skip()

        def _theme_colors(self) -> Tuple[wx.Colour, wx.Colour, wx.Colour, wx.Colour]:
            if self.dark:
                return (
                    wx.Colour(28, 30, 34),
                    wx.Colour(236, 239, 244),
                    wx.Colour(160, 170, 184),
                    wx.Colour(46, 52, 64),
                )
            return (
                wx.Colour(250, 251, 253),
                wx.Colour(24, 28, 34),
                wx.Colour(92, 102, 114),
                wx.Colour(255, 255, 255),
            )

        def _on_paint(self, _event: wx.PaintEvent) -> None:
            dc = wx.AutoBufferedPaintDC(self)
            bg, fg, muted, border_bg = self._theme_colors()
            dc.SetBackground(wx.Brush(bg))
            dc.Clear()

            w, h = self.GetClientSize()
            if self.root_entry is None or w < 20 or h < 20:
                return

            gc = wx.GraphicsContext.Create(dc)
            if gc is None:
                return

            if self.chart_mode == "rings":
                self._paint_rings(gc, w, h, fg, muted, border_bg)
            else:
                self._paint_treemap(gc, fg, border_bg)

        def _paint_rings(
            self,
            gc: wx.GraphicsContext,
            w: int,
            h: int,
            fg: wx.Colour,
            muted: wx.Colour,
            border_bg: wx.Colour,
        ) -> None:
            cx = w / 2.0
            cy = h / 2.0
            max_r = max(20.0, min(w, h) * 0.45)
            self._center = (cx, cy, max_r)

            for sl in self.rings:
                r_in = sl.r_inner * max_r
                r_out = sl.r_outer * max_r
                # Convert math CCW degrees (0=East, 90=North) to wxGraphicsContext CW radians (y-down)
                a0 = -math.radians(sl.start_deg)
                a1 = -math.radians(sl.start_deg + min(sl.extent_deg, 359.8))

                path = gc.CreatePath()
                path.MoveToPoint(cx + r_out * math.cos(a0), cy + r_out * math.sin(a0))
                path.AddArc(cx, cy, r_out, a0, a1, False)
                path.AddLineToPoint(cx + r_in * math.cos(a1), cy + r_in * math.sin(a1))
                path.AddArc(cx, cy, r_in, a1, a0, True)
                path.CloseSubpath()

                r, g, b = _hex_to_rgb(sl.color)
                is_hi = sl.entry.id in (self.hover_entry_id, self.selected_entry_id)
                if is_hi:
                    r = min(255, int(r * 1.12 + 16))
                    g = min(255, int(g * 1.12 + 16))
                    b = min(255, int(b * 1.12 + 16))

                gc.SetBrush(wx.Brush(wx.Colour(r, g, b)))
                if is_hi:
                    gc.SetPen(wx.Pen(fg, 2))
                else:
                    gc.SetPen(wx.Pen(border_bg, 1))
                gc.DrawPath(path)

                if sl.extent_deg >= 18.0 and (r_out - r_in) >= 22.0:
                    mid = (a0 + a1) * 0.5
                    mr = (r_in + r_out) * 0.5
                    tx = cx + mr * math.cos(mid)
                    ty = cy + mr * math.sin(mid)
                    font = wx.Font(8, wx.FONTFAMILY_SWISS, wx.FONTSTYLE_NORMAL, wx.FONTWEIGHT_NORMAL)
                    gc.SetFont(font, wx.Colour(20, 20, 20))
                    lbl = sl.entry.name[:14]
                    tw, th = gc.GetTextExtent(lbl)
                    gc.DrawText(lbl, tx - tw / 2.0, ty - th / 2.0)

            # Center hub summary circle
            hub_r = 0.22 * max_r
            gc.SetBrush(wx.Brush(border_bg))
            gc.SetPen(wx.Pen(muted, 1))
            hub = gc.CreatePath()
            hub.AddCircle(cx, cy, hub_r)
            gc.DrawPath(hub)

            assert self.root_entry is not None
            total = (
                self.root_entry.total_apparent_size
                if self.apparent_size
                else self.root_entry.total_size
            )
            title = self.root_entry.name if self.root_entry.name != "/" else "/"
            if len(title) > 16:
                title = title[:15] + "…"
            sz_txt = format_size(total, si=self.si)
            cnt_txt = f"{format_count(self.root_entry.file_count)}f / {format_count(self.root_entry.dir_count)}d"

            f_bold = wx.Font(10, wx.FONTFAMILY_SWISS, wx.FONTSTYLE_NORMAL, wx.FONTWEIGHT_BOLD)
            f_sub = wx.Font(9, wx.FONTFAMILY_SWISS, wx.FONTSTYLE_NORMAL, wx.FONTWEIGHT_NORMAL)
            f_small = wx.Font(8, wx.FONTFAMILY_SWISS, wx.FONTSTYLE_NORMAL, wx.FONTWEIGHT_NORMAL)

            gc.SetFont(f_bold, fg)
            tw, th = gc.GetTextExtent(title)
            gc.DrawText(title, cx - tw / 2.0, cy - th - 6)

            gc.SetFont(f_sub, fg)
            sw, sh = gc.GetTextExtent(sz_txt)
            gc.DrawText(sz_txt, cx - sw / 2.0, cy - sh / 2.0 + 4)

            if hub_r >= 48:
                gc.SetFont(f_small, muted)
                cw, _ch = gc.GetTextExtent(cnt_txt)
                gc.DrawText(cnt_txt, cx - cw / 2.0, cy + sh / 2.0 + 8)

        def _paint_treemap(
            self,
            gc: wx.GraphicsContext,
            fg: wx.Colour,
            border_bg: wx.Colour,
        ) -> None:
            font_name = wx.Font(9, wx.FONTFAMILY_SWISS, wx.FONTSTYLE_NORMAL, wx.FONTWEIGHT_BOLD)
            font_sub = wx.Font(8, wx.FONTFAMILY_SWISS, wx.FONTSTYLE_NORMAL, wx.FONTWEIGHT_NORMAL)

            for tr in self.rects:
                if tr.w < 2 or tr.h < 2:
                    continue
                r, g, b = _hex_to_rgb(tr.color)
                is_hi = tr.entry.id in (self.hover_entry_id, self.selected_entry_id)
                if is_hi:
                    r = min(255, int(r * 1.12 + 16))
                    g = min(255, int(g * 1.12 + 16))
                    b = min(255, int(b * 1.12 + 16))

                gc.SetBrush(wx.Brush(wx.Colour(r, g, b)))
                gc.SetPen(wx.Pen(fg if is_hi else border_bg, 2 if is_hi else 1))
                gc.DrawRectangle(tr.x + 1, tr.y + 1, max(1.0, tr.w - 2), max(1.0, tr.h - 2))

                if tr.w >= 54 and tr.h >= 24:
                    gc.Clip(tr.x + 4, tr.y + 3, max(1.0, tr.w - 8), max(1.0, tr.h - 6))
                    gc.SetFont(font_name, wx.Colour(18, 18, 18))
                    lbl = tr.entry.name + ("/" if tr.entry.is_dir else "")
                    gc.DrawText(lbl, tr.x + 6, tr.y + 5)
                    if tr.h >= 42:
                        val = tr.entry.total_apparent_size if self.apparent_size else tr.entry.total_size
                        sub = f"{format_size(val, si=self.si)} ({tr.pct:.1f}%)"
                        gc.SetFont(font_sub, wx.Colour(30, 30, 30))
                        gc.DrawText(sub, tr.x + 6, tr.y + 22)
                    gc.ResetClip()

        def _hit_test(self, x: float, y: float) -> Tuple[Optional[Entry], bool]:
            """Return (hit_entry, is_center_hub)."""
            if self.chart_mode == "rings":
                cx, cy, max_r = self._center
                if max_r <= 0:
                    return None, False
                dx = x - cx
                dy = cy - y  # math y-up
                dist = math.hypot(dx, dy)
                if dist <= 0.22 * max_r:
                    return None, True
                norm_r = dist / max_r
                ang = _norm_deg(math.degrees(math.atan2(dy, dx)))
                for sl in self.rings:
                    if sl.r_inner <= norm_r <= sl.r_outer:
                        diff = _norm_deg(ang - sl.start_deg)
                        if diff <= sl.extent_deg:
                            return sl.entry, False
                return None, False

            for tr in self.rects:
                if tr.x <= x <= tr.x + tr.w and tr.y <= y <= tr.y + tr.h:
                    return tr.entry, False
            return None, False

        def _on_motion(self, event: wx.MouseEvent) -> None:
            x, y = event.GetPosition()
            ent, is_hub = self._hit_test(float(x), float(y))
            new_id = ent.id if ent is not None else None
            if new_id != self.hover_entry_id:
                self.hover_entry_id = new_id
                self.on_hover(ent)
                if ent is not None:
                    val = ent.total_apparent_size if self.apparent_size else ent.total_size
                    self.SetToolTip(
                        f"{ent.path}\n{format_size(val, si=self.si)} "
                        f"({format_count(ent.file_count)} files, {format_count(ent.dir_count)} dirs)"
                    )
                    self.SetCursor(wx.Cursor(wx.CURSOR_HAND if ent.is_dir else wx.CURSOR_ARROW))
                elif is_hub:
                    self.SetToolTip("Click to go to parent directory")
                    self.SetCursor(wx.Cursor(wx.CURSOR_HAND))
                else:
                    self.UnsetToolTip()
                    self.SetCursor(wx.Cursor(wx.CURSOR_ARROW))
                self.Refresh()
            event.Skip()

        def _on_leave(self, event: wx.MouseEvent) -> None:
            if self.hover_entry_id is not None:
                self.hover_entry_id = None
                self.on_hover(None)
                self.Refresh()
            event.Skip()

        def _on_left_down(self, event: wx.MouseEvent) -> None:
            x, y = event.GetPosition()
            ent, is_hub = self._hit_test(float(x), float(y))
            if is_hub:
                self.on_up()
            elif ent is not None and ent.is_dir:
                self.on_navigate(ent)
            event.Skip()

        def _on_right_up(self, event: wx.MouseEvent) -> None:
            x, y = event.GetPosition()
            ent, _is_hub = self._hit_test(float(x), float(y))
            target = ent or self.root_entry
            if target is None:
                return
            menu = wx.Menu()
            id_focus = wx.NewIdRef()
            id_up = wx.NewIdRef()
            id_copy = wx.NewIdRef()
            id_open = wx.NewIdRef()
            if target.is_dir and target != self.root_entry:
                menu.Append(id_focus, f"Focus '{target.name}'")
            menu.Append(id_up, "Go to Parent Directory")
            menu.AppendSeparator()
            menu.Append(id_copy, "Copy Full Path")
            menu.Append(id_open, "Open in File Manager")

            def _copy(_e):
                if wx.TheClipboard.Open():
                    wx.TheClipboard.SetData(wx.TextDataObject(target.path))
                    wx.TheClipboard.Close()

            def _open(_e):
                opener = "xdg-open" if sys.platform.startswith("linux") else ("open" if sys.platform == "darwin" else "explorer")
                try:
                    subprocess.Popen([opener, target.path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                except OSError:
                    pass

            self.Bind(wx.EVT_MENU, lambda _e: self.on_navigate(target), id=id_focus)
            self.Bind(wx.EVT_MENU, lambda _e: self.on_up(), id=id_up)
            self.Bind(wx.EVT_MENU, _copy, id=id_copy)
            self.Bind(wx.EVT_MENU, _open, id=id_open)
            self.PopupMenu(menu)
            menu.Destroy()

    return UsageChartPanel
