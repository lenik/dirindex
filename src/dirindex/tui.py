# Copyright (C) 2026 Lenik <dirindex@bodz.net>
# SPDX-License-Identifier: AGPL-3.0-or-later

"""ncdu and gdu alternatives powered instantaneously by dirindex SQLite DB."""

from __future__ import annotations

import json
import os
import stat
import sys
import time
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, TextIO, Tuple

from . import __version__
from .db import DirIndexDB, Entry, FTYPE_DIR, FTYPE_SYMLINK, FTYPE_NAMES
from .formatters import (
    format_bar,
    format_count,
    format_mtime_ns,
    format_size,
    mode_to_string,
    normalize_path,
)


@dataclass
class TuiOptions:
    mode: str = "ncdu"  # "ncdu" or "gdu"
    apparent_size: bool = False
    si: bool = False
    show_itemcount: bool = False
    show_mtime: bool = False
    show_graph: bool = True
    show_percent: bool = False
    graph_style: str = "hash"  # "hash", "half-block", "eighth-block"
    sort_by: str = "size"  # "size", "apparent", "name", "count", "mtime"
    descending: bool = True
    hide_hidden: bool = False
    dirs_first: bool = False
    color: bool = True
    non_interactive: bool = False
    summarize: bool = False
    no_prefix: bool = False
    export_json: Optional[str] = None


def _resolve_dir_target(db: DirIndexDB, raw_dir: Optional[str]) -> Tuple[Optional[Entry], List[Entry], str]:
    """Resolve target directory from DB.

    Returns (entry, virtual_children, display_path).
    If entry is None and virtual_children is non-empty, caller renders a virtual view of roots.
    """
    if raw_dir:
        norm = normalize_path(raw_dir)
    else:
        cwd = normalize_path(".")
        if db.get_entry_by_path(cwd) is not None:
            norm = cwd
        else:
            roots = db.get_roots()
            if len(roots) == 1:
                norm = roots[0].path
            else:
                norm = cwd

    entry = db.get_entry_by_path(norm)
    if entry is not None:
        return entry, [], entry.path

    child_roots = db.get_child_roots_under(norm)
    if child_roots:
        return None, child_roots, norm

    return None, [], norm


def _entry_metric(entry: Entry, apparent: bool) -> int:
    return entry.total_apparent_size if apparent else entry.total_size


def _entry_prefix(entry: Entry) -> str:
    if entry.is_dir:
        return "/"
    if entry.ftype == FTYPE_SYMLINK:
        return "@"
    return " "


def _sort_entries(entries: List[Entry], sort_by: str, descending: bool, dirs_first: bool) -> List[Entry]:
    def key(e: Entry):
        if sort_by == "name":
            primary = e.name.lower()
        elif sort_by in ("apparent", "apparent-size"):
            primary = e.total_apparent_size
        elif sort_by in ("count", "itemcount"):
            primary = e.item_count
        elif sort_by in ("mtime", "deep-mtime"):
            primary = e.deep_mtime_ns
        else:
            primary = e.total_size
        return primary

    if sort_by == "name":
        out = sorted(entries, key=key, reverse=descending)
    else:
        out = sorted(entries, key=lambda e: (key(e), e.name.lower()), reverse=descending)
    if dirs_first:
        out.sort(key=lambda e: 0 if e.is_dir else 1)
    return out


def export_ncdu_json(db: DirIndexDB, root_entry: Entry, output_path: str) -> None:
    """Export directory tree in ncdu 1.x compatible JSON format."""
    subtree = db.get_subtree_entries(root_entry)
    children_map: Dict[int, List[Entry]] = {}
    for item, _depth in subtree:
        if item.parent_id is not None:
            children_map.setdefault(item.parent_id, []).append(item)

    def build_node(e: Entry, is_root: bool = False):
        obj = {
            "name": e.path if is_root else e.name,
            "asize": e.apparent_size,
            "dsize": e.size,
            "ino": e.ino,
            "mtime": e.mtime_ns // 1_000_000_000,
        }
        if not e.is_dir:
            return obj
        kids = sorted(children_map.get(e.id, ()), key=lambda x: (-x.total_size, x.name))
        return [obj] + [build_node(k) for k in kids]

    payload = [
        1,
        0,
        {
            "progname": "dirindex",
            "progver": __version__,
            "timestamp": int(time.time()),
        },
        build_node(root_entry, is_root=True),
    ]
    if output_path == "-":
        sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    else:
        with open(output_path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)
            fh.write("\n")


def render_snapshot(
    db: DirIndexDB,
    raw_dir: Optional[str],
    opts: TuiOptions,
    *,
    out: Optional[TextIO] = None,
    err: Optional[TextIO] = None,
    width: int = 80,
) -> int:
    """Render a non-interactive snapshot in ncdu or gdu style."""
    stream = out or sys.stdout
    err_stream = err or sys.stderr

    entry, virtual_roots, disp_path = _resolve_dir_target(db, raw_dir)
    if entry is None and not virtual_roots:
        err_stream.write(f"dirindex {opts.mode}: path not indexed: {disp_path}\n")
        roots = db.get_roots()
        if roots:
            err_stream.write("  Indexed roots: " + ", ".join(r.path for r in roots) + "\n")
        else:
            err_stream.write("  Database is empty. Run 'dirindex update <DIR>' first.\n")
        return 1

    if opts.export_json and entry is not None:
        export_ncdu_json(db, entry, opts.export_json)
        return 0

    if entry is not None:
        if entry.is_dir:
            children = db.get_children(
                entry.id,
                sort_by=opts.sort_by,
                descending=opts.descending,
                dirs_first=opts.dirs_first,
                include_hidden=not opts.hide_hidden,
            )
        else:
            children = [entry]
        total_disk = entry.total_size
        total_app = entry.total_apparent_size
        total_items = entry.item_count
    else:
        children = _sort_entries(virtual_roots, opts.sort_by, opts.descending, opts.dirs_first)
        total_disk = sum(c.total_size for c in children)
        total_app = sum(c.total_apparent_size for c in children)
        total_items = sum(c.item_count + 1 for c in children)

    total_metric = total_app if opts.apparent_size else total_disk
    max_child = max((_entry_metric(c, opts.apparent_size) for c in children), default=1) or 1

    use_color = opts.color and hasattr(stream, "isatty") and stream.isatty()
    c_bold_blue = "\033[1;34m" if use_color else ""
    c_cyan = "\033[36m" if use_color else ""
    c_bold = "\033[1m" if use_color else ""
    c_dim = "\033[2m" if use_color else ""
    c_reset = "\033[0m" if use_color else ""

    if opts.mode == "gdu":
        if opts.summarize:
            val_str = (
                str(total_metric)
                if opts.no_prefix
                else format_size(total_metric, si=opts.si)
            )
            stream.write(f"{val_str:>10}  {disp_path}\n")
            return 0

        # gdu non-interactive output: reverse (largest last) like gdu -n, or sorted
        for c in children:
            val = _entry_metric(c, opts.apparent_size)
            val_str = str(val) if opts.no_prefix else format_size(val, si=opts.si)
            parts = [f"{val_str:>10}"]
            if opts.show_percent:
                pct = (val * 100.0 / total_metric) if total_metric > 0 else 0.0
                parts.append(f"{pct:5.1f}%")
            if opts.show_itemcount:
                cnt = c.item_count if c.is_dir else 1
                parts.append(f"{cnt:>8}")
            if opts.show_mtime:
                parts.append(format_mtime_ns(c.deep_mtime_ns, "long-iso"))
            prefix = _entry_prefix(c)
            name = c.path if entry is None else c.name
            if c.is_dir:
                name_disp = f"{c_bold_blue}{prefix}{name}{c_reset}"
            elif c.ftype == FTYPE_SYMLINK:
                name_disp = f"{c_cyan}{prefix}{name}{c_reset}"
            else:
                name_disp = f"{prefix}{name}"
            parts.append(name_disp)
            stream.write(" ".join(parts) + "\n")
        return 0

    # ncdu snapshot style
    header = f"--- {disp_path} "
    header += "-" * max(0, width - len(header))
    stream.write(f"{c_bold}{header}{c_reset}\n")

    for c in children:
        val = _entry_metric(c, opts.apparent_size)
        sz_str = format_size(val, si=opts.si)
        cols = [f"{sz_str:>10}"]
        if opts.show_graph or opts.show_percent:
            gbits = []
            if opts.show_percent:
                pct = (val * 100.0 / total_metric) if total_metric > 0 else 0.0
                gbits.append(f"{pct:5.1f}%")
            if opts.show_graph:
                gbits.append(format_bar(val / max_child, 10, opts.graph_style))
            cols.append("[" + " ".join(gbits) + "]")
        if opts.show_itemcount:
            cnt = c.item_count if c.is_dir else 1
            cols.append(f"{cnt:>9}")
        if opts.show_mtime:
            cols.append(format_mtime_ns(c.deep_mtime_ns, "long-iso"))
        prefix = _entry_prefix(c)
        name = c.path if entry is None else c.name
        if c.is_dir:
            cols.append(f"{c_bold_blue}{prefix}{name}{c_reset}")
        elif c.ftype == FTYPE_SYMLINK:
            cols.append(f"{c_cyan}{prefix}{name}{c_reset}")
        else:
            cols.append(f"{prefix}{name}")
        stream.write(" ".join(cols) + "\n")

    footer = (
        f"Total disk usage: {format_size(total_disk, si=opts.si)}  "
        f"Apparent size: {format_size(total_app, si=opts.si)}  "
        f"Items: {format_count(total_items)}"
    )
    stream.write(f"{c_dim}{footer}{c_reset}\n")
    return 0


def _run_curses_tui(db: DirIndexDB, start_entry: Optional[Entry], virtual_roots: List[Entry], start_path: str, opts: TuiOptions) -> int:
    import curses

    state = {
        "apparent": opts.apparent_size,
        "show_count": opts.show_itemcount,
        "show_mtime": opts.show_mtime,
        "graph_mode": 3 if (opts.show_graph and opts.show_percent) else (1 if opts.show_graph else (2 if opts.show_percent else 0)),
        "sort_by": opts.sort_by,
        "descending": opts.descending,
        "hide_hidden": opts.hide_hidden,
        "dirs_first": opts.dirs_first,
        "si": opts.si,
        "modal": None,  # None | "help" | "info"
    }

    # Navigation stack: list of (entry_or_None, display_path, cursor_idx, scroll_top)
    stack: List[Tuple[Optional[Entry], str, int, int]] = [(start_entry, start_path, 0, 0)]

    def load_items(cur_entry: Optional[Entry]) -> Tuple[List[Optional[Entry]], int, int, int]:
        """Return (display_rows, total_disk, total_app, total_items).
        display_rows[0] is None when a '/..' parent link is shown.
        """
        rows: List[Optional[Entry]] = []
        if cur_entry is None:
            kids = _sort_entries(virtual_roots, state["sort_by"], state["descending"], state["dirs_first"])
            total_disk = sum(c.total_size for c in kids)
            total_app = sum(c.total_apparent_size for c in kids)
            total_items = sum(c.item_count + 1 for c in kids)
            rows.extend(kids)
            return rows, total_disk, total_app, total_items

        has_parent = cur_entry.parent_id is not None or len(stack) > 1
        if has_parent:
            rows.append(None)  # /..
        if cur_entry.is_dir:
            kids = db.get_children(
                cur_entry.id,
                sort_by=state["sort_by"],
                descending=state["descending"],
                dirs_first=state["dirs_first"],
                include_hidden=not state["hide_hidden"],
            )
            rows.extend(kids)
        return rows, cur_entry.total_size, cur_entry.total_apparent_size, cur_entry.item_count

    def _draw_modal(stdscr, title: str, lines: List[str], h: int, w: int) -> None:
        box_w = min(w - 4, max(len(title) + 6, max((len(l) for l in lines), default=20) + 4))
        box_h = min(h - 4, len(lines) + 4)
        top = max(1, (h - box_h) // 2)
        left = max(1, (w - box_w) // 2)

        for y in range(top, top + box_h):
            stdscr.addstr(y, left, " " * box_w, curses.A_NORMAL)

        # Border
        stdscr.addstr(top, left, "+" + "-" * (box_w - 2) + "+", curses.A_BOLD)
        stdscr.addstr(top + box_h - 1, left, "+" + "-" * (box_w - 2) + "+", curses.A_BOLD)
        for y in range(top + 1, top + box_h - 1):
            stdscr.addstr(y, left, "|", curses.A_BOLD)
            stdscr.addstr(y, left + box_w - 1, "|", curses.A_BOLD)

        title_str = f" {title} "[: box_w - 4]
        stdscr.addstr(top, left + 2, title_str, curses.A_BOLD | curses.A_REVERSE)

        for idx, line in enumerate(lines[: box_h - 3]):
            stdscr.addstr(top + 1 + idx, left + 2, line[: box_w - 4])

        hint = " Press any key to close "
        if box_w > len(hint) + 4:
            stdscr.addstr(top + box_h - 1, left + (box_w - len(hint)) // 2, hint, curses.A_DIM)

    def _main(stdscr) -> int:
        curses.curs_set(0)
        stdscr.keypad(True)
        has_color = opts.color and curses.has_colors()
        if has_color:
            curses.start_color()
            curses.use_default_colors()
            curses.init_pair(1, curses.COLOR_BLUE, -1)      # dirs
            curses.init_pair(2, curses.COLOR_CYAN, -1)      # symlinks / gdu path
            curses.init_pair(3, curses.COLOR_YELLOW, -1)    # graph bar
            curses.init_pair(4, curses.COLOR_GREEN, -1)     # sizes / executables
            curses.init_pair(5, curses.COLOR_BLACK, curses.COLOR_CYAN)  # gdu header

        while True:
            cur_entry, cur_path, cursor, scroll = stack[-1]
            rows, total_disk, total_app, total_items = load_items(cur_entry)
            total_metric = total_app if state["apparent"] else total_disk
            real_entries = [r for r in rows if r is not None]
            max_child = max((_entry_metric(r, state["apparent"]) for r in real_entries), default=1) or 1

            if rows:
                cursor = max(0, min(cursor, len(rows) - 1))
            else:
                cursor = 0

            stdscr.erase()
            h, w = stdscr.getmaxyx()
            if h < 5 or w < 20:
                stdscr.addstr(0, 0, "Terminal too small")
                stdscr.refresh()
                ch = stdscr.getch()
                if ch in (ord("q"), ord("Q"), 27):
                    return 0
                continue

            # Top header bar
            if opts.mode == "gdu":
                left_hdr = f" gdu (dirindex) {__version__}"
                right_hdr = "Press ? for help "
                pad = max(1, w - len(left_hdr) - len(right_hdr))
                hdr_line = (left_hdr + " " * pad + right_hdr)[:w]
                hdr_attr = (curses.color_pair(5) | curses.A_BOLD) if has_color else curses.A_REVERSE
                stdscr.addnstr(0, 0, hdr_line.ljust(w), w, hdr_attr)
                path_line = f" --- {cur_path} ---"
                path_attr = (curses.color_pair(2) | curses.A_BOLD) if has_color else curses.A_BOLD
                stdscr.addnstr(1, 0, path_line, w - 1, path_attr)
            else:
                hdr_line = f" ncdu (dirindex) {__version__} ~ Use the arrow keys to navigate, press ? for help"
                stdscr.addnstr(0, 0, hdr_line.ljust(w), w, curses.A_REVERSE)
                sep = f"--- {cur_path} "
                sep += "-" * max(0, w - len(sep))
                stdscr.addnstr(1, 0, sep, w, curses.A_BOLD)

            # List viewport: lines 2 .. h-2
            list_height = max(1, h - 3)
            if cursor < scroll:
                scroll = cursor
            elif cursor >= scroll + list_height:
                scroll = cursor - list_height + 1
            stack[-1] = (cur_entry, cur_path, cursor, scroll)

            bar_style = "eighth-block" if opts.mode == "gdu" else opts.graph_style

            for i in range(list_height):
                idx = scroll + i
                if idx >= len(rows):
                    break
                row_y = 2 + i
                item = rows[idx]
                is_sel = idx == cursor

                if item is None:
                    line = " " * 11 + "/.."
                    attr = curses.A_REVERSE if is_sel else (curses.color_pair(1) | curses.A_BOLD if has_color else curses.A_BOLD)
                    stdscr.addnstr(row_y, 0, line.ljust(w - 1), w - 1, attr)
                    continue

                val = _entry_metric(item, state["apparent"])
                sz_str = format_size(val, si=state["si"])
                parts = [f"{sz_str:>10}"]

                gm = state["graph_mode"]
                if gm in (1, 2, 3):
                    gbits = []
                    if gm in (2, 3):
                        pct = (val * 100.0 / total_metric) if total_metric > 0 else 0.0
                        gbits.append(f"{pct:5.1f}%")
                    if gm in (1, 3):
                        gbits.append(format_bar(val / max_child, 10, bar_style))
                    parts.append("[" + " ".join(gbits) + "]")

                if state["show_count"]:
                    cnt = item.item_count if item.is_dir else 1
                    parts.append(f"{cnt:>9}")

                if state["show_mtime"]:
                    parts.append(format_mtime_ns(item.deep_mtime_ns, "long-iso"))

                prefix = _entry_prefix(item)
                disp_name = item.path if cur_entry is None else item.name
                parts.append(f"{prefix}{disp_name}")
                line = " ".join(parts)

                if is_sel:
                    attr = curses.A_REVERSE | curses.A_BOLD
                elif item.is_dir and has_color:
                    attr = curses.color_pair(1) | curses.A_BOLD
                elif item.ftype == FTYPE_SYMLINK and has_color:
                    attr = curses.color_pair(2)
                else:
                    attr = curses.A_NORMAL

                stdscr.addnstr(row_y, 0, line.ljust(w - 1) if is_sel else line, w - 1, attr)

            # Bottom status bar
            sort_tag = f"Sort:{state['sort_by']}{'↓' if state['descending'] else '↑'}"
            mode_tag = "Apparent" if state["apparent"] else "Disk"
            footer = (
                f" Total disk usage: {format_size(total_disk, si=state['si'])}  "
                f"Apparent size: {format_size(total_app, si=state['si'])}  "
                f"Items: {format_count(total_items)}  [{mode_tag} | {sort_tag}]"
            )
            stdscr.addnstr(h - 1, 0, footer.ljust(w - 1), w - 1, curses.A_REVERSE)

            # Optional modal overlay
            if state["modal"] == "help":
                help_lines = [
                    "Navigation:",
                    "  Up / Down / j / k      Move selection",
                    "  PgUp / PgDn / g / G    Page / jump to top or bottom",
                    "  Enter / Right / l      Open selected directory",
                    "  Left / h / Backspace   Go to parent directory",
                    "",
                    "Sorting & Display:",
                    "  s / n / C / m          Sort by size / name / count / deep mtime",
                    "  a                      Toggle apparent size vs disk usage",
                    "  c                      Toggle item count column",
                    "  M                      Toggle deep mtime column",
                    "  g                      Cycle graph / percentage / both / none",
                    "  e                      Toggle hidden dotfiles",
                    "  t                      Toggle directories before files",
                    "  u                      Toggle binary (KiB) vs SI (kB) units",
                    "  i                      Show detailed item info",
                    "  q                      Quit",
                ]
                _draw_modal(stdscr, f"{opts.mode} (dirindex) Help", help_lines, h, w)
            elif state["modal"] == "info" and rows and rows[cursor] is not None:
                sel = rows[cursor]
                info_lines = [
                    f"Path:           {sel.path}",
                    f"Type:           {FTYPE_NAMES.get(sel.ftype, 'other')}",
                    f"Mode:           {mode_to_string(sel.mode)}  (uid={sel.uid}, gid={sel.gid})",
                    f"Disk usage:     {format_size(sel.total_size, si=state['si'])} ({sel.total_size:,} B)",
                    f"Apparent size:  {format_size(sel.total_apparent_size, si=state['si'])} ({sel.total_apparent_size:,} B)",
                    f"Files / Dirs:   {format_count(sel.file_count)} files, {format_count(sel.dir_count)} dirs",
                    f"Own mtime:      {format_mtime_ns(sel.mtime_ns, 'compact')}",
                    f"Deep mtime:     {format_mtime_ns(sel.deep_mtime_ns, 'compact')}",
                    f"Device / Inode: {sel.dev} / {sel.ino} (nlink={sel.nlink})",
                ]
                _draw_modal(stdscr, "Item Information", info_lines, h, w)

            stdscr.refresh()
            ch = stdscr.getch()

            if state["modal"] is not None:
                state["modal"] = None
                continue

            if ch in (ord("q"), ord("Q"), 27):
                return 0
            elif ch == ord("?"):
                state["modal"] = "help"
            elif ch == ord("i"):
                if rows and rows[cursor] is not None:
                    state["modal"] = "info"
            elif ch in (curses.KEY_DOWN, ord("j")):
                if cursor < len(rows) - 1:
                    stack[-1] = (cur_entry, cur_path, cursor + 1, scroll)
            elif ch in (curses.KEY_UP, ord("k")):
                if cursor > 0:
                    stack[-1] = (cur_entry, cur_path, cursor - 1, scroll)
            elif ch == curses.KEY_NPAGE:
                nxt = min(len(rows) - 1, cursor + list_height) if rows else 0
                stack[-1] = (cur_entry, cur_path, nxt, scroll)
            elif ch == curses.KEY_PPAGE:
                nxt = max(0, cursor - list_height)
                stack[-1] = (cur_entry, cur_path, nxt, scroll)
            elif ch in (curses.KEY_HOME, ord("0")):
                stack[-1] = (cur_entry, cur_path, 0, 0)
            elif ch in (curses.KEY_END, ord("G")):
                nxt = max(0, len(rows) - 1)
                stack[-1] = (cur_entry, cur_path, nxt, scroll)
            elif ch in (curses.KEY_RIGHT, ord("l"), 10, 13, curses.KEY_ENTER):
                if rows:
                    sel = rows[cursor]
                    if sel is None:
                        # Go up
                        if len(stack) > 1:
                            stack.pop()
                        elif cur_entry is not None and cur_entry.parent_id is not None:
                            parent = db.get_entry_by_id(cur_entry.parent_id)
                            if parent is not None:
                                stack[-1] = (parent, parent.path, 0, 0)
                    elif sel.is_dir:
                        stack.append((sel, sel.path, 0, 0))
            elif ch in (curses.KEY_LEFT, ord("h"), curses.KEY_BACKSPACE, 127, 8):
                if len(stack) > 1:
                    stack.pop()
                elif cur_entry is not None and cur_entry.parent_id is not None:
                    parent = db.get_entry_by_id(cur_entry.parent_id)
                    if parent is not None:
                        stack[-1] = (parent, parent.path, 0, 0)
            elif ch == ord("a"):
                state["apparent"] = not state["apparent"]
                if state["sort_by"] in ("size", "apparent"):
                    state["sort_by"] = "apparent" if state["apparent"] else "size"
            elif ch == ord("c"):
                state["show_count"] = not state["show_count"]
            elif ch == ord("M"):
                state["show_mtime"] = not state["show_mtime"]
            elif ch == ord("g"):
                state["graph_mode"] = (state["graph_mode"] + 1) % 4
            elif ch == ord("e"):
                state["hide_hidden"] = not state["hide_hidden"]
            elif ch == ord("t"):
                state["dirs_first"] = not state["dirs_first"]
            elif ch == ord("u"):
                state["si"] = not state["si"]
            elif ch == ord("s"):
                target = "apparent" if state["apparent"] else "size"
                if state["sort_by"] == target:
                    state["descending"] = not state["descending"]
                else:
                    state["sort_by"] = target
                    state["descending"] = True
            elif ch == ord("n"):
                if state["sort_by"] == "name":
                    state["descending"] = not state["descending"]
                else:
                    state["sort_by"] = "name"
                    state["descending"] = False
            elif ch == ord("C"):
                if state["sort_by"] == "count":
                    state["descending"] = not state["descending"]
                else:
                    state["sort_by"] = "count"
                    state["descending"] = True
            elif ch == ord("m"):
                if state["sort_by"] == "mtime":
                    state["descending"] = not state["descending"]
                else:
                    state["sort_by"] = "mtime"
                    state["descending"] = True

    return curses.wrapper(_main)


def run_tui(
    db: DirIndexDB,
    raw_dir: Optional[str],
    opts: TuiOptions,
    *,
    out: Optional[TextIO] = None,
    err: Optional[TextIO] = None,
) -> int:
    """Launch ncdu or gdu interface (interactive curses on TTY, snapshot otherwise)."""
    stream = out or sys.stdout
    err_stream = err or sys.stderr

    if opts.export_json or opts.non_interactive or opts.summarize:
        return render_snapshot(db, raw_dir, opts, out=stream, err=err_stream)

    if not (sys.stdin.isatty() and stream.isatty()):
        return render_snapshot(db, raw_dir, opts, out=stream, err=err_stream)

    entry, virtual_roots, disp_path = _resolve_dir_target(db, raw_dir)
    if entry is None and not virtual_roots:
        err_stream.write(f"dirindex {opts.mode}: path not indexed: {disp_path}\n")
        roots = db.get_roots()
        if roots:
            err_stream.write("  Indexed roots: " + ", ".join(r.path for r in roots) + "\n")
        else:
            err_stream.write("  Database is empty. Run 'dirindex update <DIR>' first.\n")
        return 1

    return _run_curses_tui(db, entry, virtual_roots, disp_path, opts)
