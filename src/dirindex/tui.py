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


from .tui_curses import run_curses_tui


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

    return run_curses_tui(db, entry, virtual_roots, disp_path, opts, _sort_entries)
