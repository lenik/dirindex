# Copyright (C) 2026 Lenik <dirindex@bodz.net>
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Baobab-inspired GUI disk usage analyzer (Rings Sunburst + Treemap) backed by dirindex DB."""

from __future__ import annotations

import colorsys
import math
import os
import sys
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, TextIO, Tuple

from . import __version__
from .db import DirIndexDB, Entry
from .formatters import format_count, format_mtime_ns, format_size, normalize_path

# Vibrant GNOME/Baobab-inspired base hue palette
_PALETTE = (
    "#3584e4",  # blue
    "#33d17a",  # green
    "#f6d32d",  # yellow
    "#ff7800",  # orange
    "#e01b24",  # red
    "#9141ac",  # purple
    "#2ec27e",  # emerald
    "#1c71d8",  # deep blue
    "#e66100",  # tangerine
    "#c061cb",  # orchid
    "#26a269",  # forest
    "#f5c211",  # gold
)


def _shade_hex(hex_color: str, depth: int) -> str:
    """Lighten a base palette color slightly for deeper rings/nested levels."""
    hex_color = hex_color.lstrip("#")
    r = int(hex_color[0:2], 16) / 255.0
    g = int(hex_color[2:4], 16) / 255.0
    b = int(hex_color[4:6], 16) / 255.0
    h, l, s = colorsys.rgb_to_hls(r, g, b)
    l = min(0.86, l + depth * 0.08)
    s = max(0.32, s - depth * 0.04)
    nr, ng, nb = colorsys.hls_to_rgb(h, l, s)
    return f"#{int(nr * 255):02x}{int(ng * 255):02x}{int(nb * 255):02x}"


@dataclass
class RingSlice:
    entry: Entry
    depth: int
    start_deg: float
    extent_deg: float
    r_inner: float
    r_outer: float
    color: str
    pct: float


@dataclass
class TreemapRect:
    entry: Entry
    x: float
    y: float
    w: float
    h: float
    color: str
    pct: float


def compute_rings_layout(
    db: DirIndexDB,
    root_entry: Entry,
    *,
    apparent_size: bool = False,
    max_depth: int = 4,
    inner_radius: float = 0.24,
    outer_radius: float = 0.96,
    min_extent_deg: float = 1.2,
) -> List[RingSlice]:
    """Compute concentric sunburst ring slices (normalized radii 0..1) for Baobab Rings view."""
    total = root_entry.total_apparent_size if apparent_size else root_entry.total_size
    if total <= 0 or not root_entry.is_dir:
        return []

    ring_width = (outer_radius - inner_radius) / max(1, max_depth)
    slices: List[RingSlice] = []

    def _metric(e: Entry) -> int:
        return e.total_apparent_size if apparent_size else e.total_size

    def _populate(parent: Entry, depth: int, start_deg: float, span_deg: float, base_color: Optional[str]) -> None:
        if depth > max_depth or span_deg < min_extent_deg:
            return
        kids = db.get_children(
            parent.id,
            sort_by="apparent" if apparent_size else "size",
            descending=True,
        )
        parent_val = _metric(parent)
        if parent_val <= 0 or not kids:
            return

        r_in = inner_radius + (depth - 1) * ring_width
        r_out = r_in + ring_width * 0.94
        cur_angle = start_deg

        for idx, child in enumerate(kids):
            val = _metric(child)
            if val <= 0:
                continue
            extent = span_deg * (val / parent_val)
            if extent < min_extent_deg:
                continue
            if depth == 1:
                col = _PALETTE[idx % len(_PALETTE)]
                next_base = col
            else:
                next_base = base_color or _PALETTE[idx % len(_PALETTE)]
                col = _shade_hex(next_base, depth - 1)

            pct = (val * 100.0) / total
            slices.append(
                RingSlice(
                    entry=child,
                    depth=depth,
                    start_deg=cur_angle,
                    extent_deg=extent,
                    r_inner=r_in,
                    r_outer=r_out,
                    color=col,
                    pct=pct,
                )
            )
            if child.is_dir and depth < max_depth:
                _populate(child, depth + 1, cur_angle, extent, next_base)
            cur_angle += extent

    _populate(root_entry, 1, 90.0, 360.0, None)
    return slices


def compute_treemap_layout(
    entries: Sequence[Entry],
    x: float,
    y: float,
    w: float,
    h: float,
    *,
    apparent_size: bool = False,
) -> List[TreemapRect]:
    """Compute a squarified treemap layout over `entries` inside rectangle (x, y, w, h)."""
    if w <= 1.0 or h <= 1.0 or not entries:
        return []

    def _val(e: Entry) -> float:
        return float(e.total_apparent_size if apparent_size else e.total_size)

    items = [e for e in entries if _val(e) > 0]
    items.sort(key=_val, reverse=True)
    total = sum(_val(e) for e in items)
    if total <= 0:
        return []

    area = w * h
    areas = [(_val(e) / total) * area for e in items]
    rects: List[TreemapRect] = []

    def worst_aspect(row_areas: List[float], side: float) -> float:
        if not row_areas or side <= 0:
            return float("inf")
        s = sum(row_areas)
        if s <= 0:
            return float("inf")
        rmax = max(row_areas)
        rmin = min(row_areas)
        s2 = s * s
        side2 = side * side
        return max((side2 * rmax) / s2, s2 / (side2 * rmin))

    idx = 0
    rx, ry, rw, rh = x, y, w, h
    n = len(items)
    while idx < n and rw > 0.5 and rh > 0.5:
        side = min(rw, rh)
        row_items: List[Tuple[int, Entry, float]] = [(idx, items[idx], areas[idx])]
        row_areas: List[float] = [areas[idx]]
        idx += 1

        while idx < n:
            cand = row_areas + [areas[idx]]
            if worst_aspect(cand, side) <= worst_aspect(row_areas, side):
                row_items.append((idx, items[idx], areas[idx]))
                row_areas.append(areas[idx])
                idx += 1
            else:
                break

        row_sum = sum(row_areas)
        if rw >= rh:
            # Lay out vertical strip on the left
            strip_w = row_sum / rh if rh > 0 else 0.0
            cy = ry
            for orig_i, ent, a in row_items:
                ch = a / strip_w if strip_w > 0 else 0.0
                pct = (_val(ent) * 100.0) / total
                rects.append(
                    TreemapRect(
                        entry=ent,
                        x=rx,
                        y=cy,
                        w=strip_w,
                        h=ch,
                        color=_PALETTE[orig_i % len(_PALETTE)],
                        pct=pct,
                    )
                )
                cy += ch
            rx += strip_w
            rw = max(0.0, rw - strip_w)
        else:
            # Lay out horizontal strip on the top
            strip_h = row_sum / rw if rw > 0 else 0.0
            cx = rx
            for orig_i, ent, a in row_items:
                cw = a / strip_h if strip_h > 0 else 0.0
                pct = (_val(ent) * 100.0) / total
                rects.append(
                    TreemapRect(
                        entry=ent,
                        x=cx,
                        y=ry,
                        w=cw,
                        h=strip_h,
                        color=_PALETTE[orig_i % len(_PALETTE)],
                        pct=pct,
                    )
                )
                cx += cw
            ry += strip_h
            rh = max(0.0, rh - strip_h)

    return rects


def run_baobab(
    db: DirIndexDB,
    raw_dir: Optional[str] = None,
    *,
    apparent_size: bool = False,
    si: bool = False,
    chart_mode: str = "rings",
    err: Optional[TextIO] = None,
) -> int:
    """Launch the Baobab-style graphical disk usage analyzer."""
    err_stream = err or sys.stderr

    if raw_dir:
        norm = normalize_path(raw_dir)
        start_entry = db.get_entry_by_path(norm)
    else:
        cwd = normalize_path(".")
        start_entry = db.get_entry_by_path(cwd)
        if start_entry is None:
            roots = db.get_roots()
            if roots and roots[0].entry_id is not None:
                start_entry = db.get_entry_by_id(roots[0].entry_id)
                norm = roots[0].path
            else:
                norm = cwd
        else:
            norm = cwd

    if start_entry is None:
        err_stream.write(f"dirindex baobab: path not indexed: {norm}\n")
        roots = db.get_roots()
        if roots:
            err_stream.write("  Indexed roots: " + ", ".join(r.path for r in roots) + "\n")
        else:
            err_stream.write("  Database is empty. Run 'dirindex update <DIR>' first.\n")
        return 1

    if sys.platform.startswith("linux") and not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
        err_stream.write("dirindex baobab: no graphical display found (DISPLAY / WAYLAND_DISPLAY unset).\n")
        return 1

    try:
        import tkinter as tk
        from tkinter import ttk
    except Exception as exc:
        err_stream.write(f"dirindex baobab: tkinter GUI unavailable: {exc}\n")
        return 1

    try:
        root = tk.Tk()
    except tk.TclError as exc:
        err_stream.write(f"dirindex baobab: failed to open GUI display: {exc}\n")
        return 1

    root.title(f"dirindex baobab {__version__} — {start_entry.path}")
    root.geometry("1180x720")
    root.minsize(760, 480)

    style = ttk.Style()
    for theme in ("clam", "alt", "default"):
        if theme in style.theme_names():
            style.theme_use(theme)
            break

    state = {
        "current": start_entry,
        "history": [start_entry.id],
        "apparent": tk.BooleanVar(value=apparent_size),
        "si": tk.BooleanVar(value=si),
        "chart": tk.StringVar(value=chart_mode),
        "search": tk.StringVar(value=""),
        "sort_col": "size",
        "sort_desc": True,
        "slices": [],
        "rects": [],
        "hover_entry": None,
        "center_bounds": (0.0, 0.0, 0.0),
    }

    # --- Top Toolbar ---
    toolbar = ttk.Frame(root, padding=(8, 6))
    toolbar.pack(side=tk.TOP, fill=tk.X)

    btn_back = ttk.Button(toolbar, text="◀ Back", width=8)
    btn_back.pack(side=tk.LEFT, padx=(0, 4))
    btn_up = ttk.Button(toolbar, text="▲ Up", width=7)
    btn_up.pack(side=tk.LEFT, padx=(0, 8))

    path_var = tk.StringVar(value=start_entry.path)
    path_label = ttk.Label(toolbar, textvariable=path_var, font=("TkDefaultFont", 10, "bold"))
    path_label.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8))

    ttk.Label(toolbar, text="Filter:").pack(side=tk.LEFT, padx=(0, 4))
    search_entry = ttk.Entry(toolbar, textvariable=state["search"], width=18)
    search_entry.pack(side=tk.LEFT, padx=(0, 10))

    ttk.Checkbutton(toolbar, text="Apparent", variable=state["apparent"]).pack(side=tk.LEFT, padx=(0, 6))
    ttk.Checkbutton(toolbar, text="SI", variable=state["si"]).pack(side=tk.LEFT, padx=(0, 10))

    ttk.Radiobutton(toolbar, text="Rings", variable=state["chart"], value="rings").pack(side=tk.LEFT, padx=(0, 4))
    ttk.Radiobutton(toolbar, text="Treemap", variable=state["chart"], value="treemap").pack(side=tk.LEFT, padx=(0, 8))

    # --- Main Split Pane ---
    paned = ttk.PanedWindow(root, orient=tk.HORIZONTAL)
    paned.pack(side=tk.TOP, fill=tk.BOTH, expand=True, padx=6, pady=(0, 4))

    # Left: Treeview table
    left_frame = ttk.Frame(paned)
    paned.add(left_frame, weight=3)

    columns = ("size", "share", "items", "mtime")
    tree = ttk.Treeview(left_frame, columns=columns, show="tree headings", selectmode="browse")
    tree.heading("#0", text="Folder / File", anchor=tk.W)
    tree.heading("size", text="Size", anchor=tk.E)
    tree.heading("share", text="Share", anchor=tk.E)
    tree.heading("items", text="Contents", anchor=tk.E)
    tree.heading("mtime", text="Deep Modified", anchor=tk.W)

    tree.column("#0", width=260, stretch=True)
    tree.column("size", width=95, anchor=tk.E, stretch=False)
    tree.column("share", width=65, anchor=tk.E, stretch=False)
    tree.column("items", width=90, anchor=tk.E, stretch=False)
    tree.column("mtime", width=135, anchor=tk.W, stretch=False)

    tree_scroll = ttk.Scrollbar(left_frame, orient=tk.VERTICAL, command=tree.yview)
    tree.configure(yscrollcommand=tree_scroll.set)
    tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
    tree_scroll.pack(side=tk.RIGHT, fill=tk.Y)

    # Right: Interactive Canvas
    right_frame = ttk.Frame(paned)
    paned.add(right_frame, weight=4)

    canvas = tk.Canvas(right_frame, bg="#fafafa", highlightthickness=0)
    canvas.pack(fill=tk.BOTH, expand=True)

    # --- Bottom Status Bar ---
    status_var = tk.StringVar(value="")
    status_bar = ttk.Label(root, textvariable=status_var, relief=tk.SUNKEN, anchor=tk.W, padding=(8, 4))
    status_bar.pack(side=tk.BOTTOM, fill=tk.X)

    # Tooltip label overlaid on canvas
    tooltip_win: Dict[str, Optional[tk.Toplevel]] = {"win": None}
    row_to_entry: Dict[str, Entry] = {}

    def hide_tooltip() -> None:
        w = tooltip_win["win"]
        if w is not None:
            try:
                w.destroy()
            except tk.TclError:
                pass
            tooltip_win["win"] = None

    def show_tooltip(entry: Entry, x_root: int, y_root: int) -> None:
        hide_tooltip()
        use_si = state["si"].get()
        tw = tk.Toplevel(root)
        tw.wm_overrideredirect(True)
        tw.wm_geometry(f"+{x_root + 16}+{y_root + 12}")
        cur = state["current"]
        tot = (cur.total_apparent_size if state["apparent"].get() else cur.total_size) or 1
        val = entry.total_apparent_size if state["apparent"].get() else entry.total_size
        pct = val * 100.0 / tot
        txt = (
            f"{entry.path}\n"
            f"Disk usage: {format_size(entry.total_size, si=use_si)}   "
            f"Apparent: {format_size(entry.total_apparent_size, si=use_si)} ({pct:.1f}%)\n"
            f"Contents: {format_count(entry.file_count)} files, {format_count(entry.dir_count)} dirs   "
            f"Deep mtime: {format_mtime_ns(entry.deep_mtime_ns, 'long-iso')}"
        )
        lbl = tk.Label(
            tw,
            text=txt,
            justify=tk.LEFT,
            background="#22252a",
            foreground="#f5f5f5",
            relief=tk.SOLID,
            borderwidth=1,
            padx=8,
            pady=5,
            font=("TkDefaultFont", 9),
        )
        lbl.pack()
        tooltip_win["win"] = tw

    def metric_of(e: Entry) -> int:
        return e.total_apparent_size if state["apparent"].get() else e.total_size

    def draw_chart() -> None:
        canvas.delete("all")
        cur: Entry = state["current"]
        cw = canvas.winfo_width()
        ch = canvas.winfo_height()
        if cw < 40 or ch < 40:
            return

        apparent = state["apparent"].get()
        use_si = state["si"].get()
        mode = state["chart"].get()

        if mode == "treemap":
            state["slices"] = []
            kids = db.get_children(
                cur.id,
                sort_by="apparent" if apparent else "size",
                descending=True,
            )
            rects = compute_treemap_layout(kids, 10, 10, cw - 20, ch - 20, apparent_size=apparent)
            state["rects"] = rects
            for r in rects:
                canvas.create_rectangle(
                    r.x,
                    r.y,
                    r.x + r.w,
                    r.y + r.h,
                    fill=r.color,
                    outline="#ffffff",
                    width=2,
                )
                if r.w >= 58 and r.h >= 24:
                    label = (r.entry.name + ("/" if r.entry.is_dir else ""))
                    sz = format_size(metric_of(r.entry), si=use_si)
                    max_chars = max(4, int(r.w / 7.5))
                    if len(label) > max_chars:
                        label = label[: max_chars - 1] + "…"
                    text = f"{label}\n{sz}" if r.h >= 38 else label
                    canvas.create_text(
                        r.x + 6,
                        r.y + 5,
                        text=text,
                        anchor=tk.NW,
                        fill="#111111",
                        font=("TkDefaultFont", 9, "bold" if r.entry.is_dir else "normal"),
                    )
            return

        # Rings (Sunburst) Chart
        state["rects"] = []
        slices = compute_rings_layout(db, cur, apparent_size=apparent, max_depth=4)
        state["slices"] = slices
        cx = cw / 2.0
        cy = ch / 2.0
        max_r = min(cw, ch) * 0.46
        state["center_bounds"] = (cx, cy, max_r * 0.24)

        # Draw rings from outermost inward so inner rings overlay cleanly
        for sl in sorted(slices, key=lambda s: -s.depth):
            r_out = sl.r_outer * max_r
            canvas.create_arc(
                cx - r_out,
                cy - r_out,
                cx + r_out,
                cy + r_out,
                start=sl.start_deg,
                extent=sl.extent_deg,
                fill=sl.color,
                outline="#ffffff",
                width=1,
                style=tk.PIESLICE,
            )

        # Draw center circle (current directory summary)
        cr = max_r * 0.24
        canvas.create_oval(
            cx - cr,
            cy - cr,
            cx + cr,
            cy + cr,
            fill="#ffffff",
            outline="#cccccc",
            width=2,
        )
        name_disp = cur.name if len(cur.name) <= 16 else cur.name[:15] + "…"
        center_text = (
            f"{name_disp}\n"
            f"{format_size(metric_of(cur), si=use_si)}\n"
            f"{format_count(cur.item_count)} items"
        )
        canvas.create_text(
            cx,
            cy,
            text=center_text,
            fill="#222222",
            justify=tk.CENTER,
            font=("TkDefaultFont", 9, "bold"),
        )

    def refresh_view() -> None:
        cur: Entry = state["current"]
        apparent = state["apparent"].get()
        use_si = state["si"].get()
        flt = state["search"].get().strip().lower()

        path_var.set(cur.path)
        root.title(f"dirindex baobab {__version__} — {cur.path}")
        btn_up.configure(state=tk.NORMAL if cur.parent_id is not None else tk.DISABLED)
        btn_back.configure(state=tk.NORMAL if len(state["history"]) > 1 else tk.DISABLED)

        tree.delete(*tree.get_children())
        row_to_entry.clear()

        sort_map = {
            "name": "name",
            "size": "apparent" if apparent else "size",
            "share": "apparent" if apparent else "size",
            "items": "count",
            "mtime": "mtime",
        }
        kids = db.get_children(
            cur.id,
            sort_by=sort_map.get(state["sort_col"], "size"),
            descending=state["sort_desc"],
        )
        total = metric_of(cur) or 1

        for child in kids:
            if flt and flt not in child.name.lower():
                continue
            val = metric_of(child)
            pct = (val * 100.0) / total
            icon = "📁 " if child.is_dir else "📄 "
            cnt_str = f"{format_count(child.item_count)} items" if child.is_dir else "1 file"
            iid = tree.insert(
                "",
                tk.END,
                text=icon + child.name,
                values=(
                    format_size(val, si=use_si),
                    f"{pct:5.1f}%",
                    cnt_str,
                    format_mtime_ns(child.deep_mtime_ns, "long-iso"),
                ),
            )
            row_to_entry[iid] = child

        status_var.set(
            f"DB: {db.db_path}  |  "
            f"Disk: {format_size(cur.total_size, si=use_si)}  |  "
            f"Apparent: {format_size(cur.total_apparent_size, si=use_si)}  |  "
            f"Files: {format_count(cur.file_count)}, Dirs: {format_count(cur.dir_count)}  |  "
            f"Deep mtime: {format_mtime_ns(cur.deep_mtime_ns, 'compact')}"
        )
        draw_chart()

    def navigate_to(entry: Entry, push_history: bool = True) -> None:
        if not entry.is_dir:
            return
        hide_tooltip()
        state["current"] = entry
        if push_history and (not state["history"] or state["history"][-1] != entry.id):
            state["history"].append(entry.id)
        refresh_view()

    def go_up() -> None:
        cur: Entry = state["current"]
        if cur.parent_id is not None:
            parent = db.get_entry_by_id(cur.parent_id)
            if parent is not None:
                navigate_to(parent, push_history=True)

    def go_back() -> None:
        if len(state["history"]) > 1:
            state["history"].pop()
            prev = db.get_entry_by_id(state["history"][-1])
            if prev is not None:
                navigate_to(prev, push_history=False)

    def hit_test_canvas(x: float, y: float) -> Tuple[str, Optional[Entry]]:
        if state["chart"].get() == "treemap":
            for r in state["rects"]:
                if r.x <= x <= r.x + r.w and r.y <= y <= r.y + r.h:
                    return ("entry", r.entry)
            return ("none", None)

        cx, cy, cr = state["center_bounds"]
        dx = x - cx
        dy = cy - y  # Tk arc angles are CCW from +x
        dist = math.hypot(dx, dy)
        if dist <= cr:
            return ("center", state["current"])

        cw = canvas.winfo_width()
        ch = canvas.winfo_height()
        max_r = min(cw, ch) * 0.46
        if max_r <= 0:
            return ("none", None)
        norm_r = dist / max_r
        angle = math.degrees(math.atan2(dy, dx)) % 360.0

        for sl in state["slices"]:
            if sl.r_inner <= norm_r <= sl.r_outer:
                rel = (angle - sl.start_deg) % 360.0
                if 0.0 <= rel <= sl.extent_deg:
                    return ("entry", sl.entry)
        return ("none", None)

    def on_canvas_motion(event) -> None:
        kind, ent = hit_test_canvas(event.x, event.y)
        if kind == "entry" and ent is not None:
            canvas.configure(cursor="hand2" if ent.is_dir else "")
            if state["hover_entry"] != ent.id:
                state["hover_entry"] = ent.id
            show_tooltip(ent, event.x_root, event.y_root)
        elif kind == "center":
            canvas.configure(cursor="hand2" if state["current"].parent_id is not None else "")
            hide_tooltip()
        else:
            canvas.configure(cursor="")
            state["hover_entry"] = None
            hide_tooltip()

    def on_canvas_click(event) -> None:
        kind, ent = hit_test_canvas(event.x, event.y)
        if kind == "center":
            go_up()
        elif kind == "entry" and ent is not None and ent.is_dir:
            navigate_to(ent)

    def on_tree_double_click(_event) -> None:
        sel = tree.selection()
        if not sel:
            return
        ent = row_to_entry.get(sel[0])
        if ent is not None and ent.is_dir:
            navigate_to(ent)

    def sort_by_col(col: str) -> None:
        if state["sort_col"] == col:
            state["sort_desc"] = not state["sort_desc"]
        else:
            state["sort_col"] = col
            state["sort_desc"] = col != "name"
        refresh_view()

    btn_back.configure(command=go_back)
    btn_up.configure(command=go_up)
    tree.heading("#0", command=lambda: sort_by_col("name"))
    tree.heading("size", command=lambda: sort_by_col("size"))
    tree.heading("share", command=lambda: sort_by_col("share"))
    tree.heading("items", command=lambda: sort_by_col("items"))
    tree.heading("mtime", command=lambda: sort_by_col("mtime"))
    tree.bind("<Double-1>", on_tree_double_click)
    tree.bind("<Return>", on_tree_double_click)
    canvas.bind("<Configure>", lambda _e: draw_chart())
    canvas.bind("<Motion>", on_canvas_motion)
    canvas.bind("<Leave>", lambda _e: hide_tooltip())
    canvas.bind("<Button-1>", on_canvas_click)

    state["apparent"].trace_add("write", lambda *_: refresh_view())
    state["si"].trace_add("write", lambda *_: refresh_view())
    state["chart"].trace_add("write", lambda *_: draw_chart())
    state["search"].trace_add("write", lambda *_: refresh_view())

    root.after(20, refresh_view)
    root.mainloop()
    return 0
