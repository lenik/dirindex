# Copyright (C) 2026 Lenik <dirindex@bodz.net>
# SPDX-License-Identifier: AGPL-3.0-or-later

"""`dirindex duc`: duc-compatible subcommands backed by dirindex SQLite DB."""

from __future__ import annotations

import argparse
import datetime
import html
import json
import math
import os
import sys
import xml.etree.ElementTree as ET
from typing import Any, Callable, Dict, List, Optional, Sequence, TextIO, Tuple

from .baobab_layout import compute_rings_layout
from .db import DirIndexDB, Entry, FTYPE_SYMLINK
from .formatters import format_count, format_size, normalize_path, parse_size_spec
from .removable import add_auto_update_args, validate_paths_within_root
from .tui import TuiOptions, run_tui


_DUC_PALETTES: Dict[str, Tuple[str, ...]] = {
    "size": ("#e01b24", "#ff7800", "#f6d32d", "#33d17a", "#3584e4", "#9141ac"),
    "rainbow": ("#ff4b4b", "#ff9e2c", "#ffd93d", "#4dd865", "#35a7ff", "#9b5de5", "#f15bb5"),
    "greyscale": ("#404040", "#5a5a5a", "#747474", "#8e8e8e", "#a8a8a8", "#c2c2c2"),
    "monochrome": ("#d8d8d8", "#c4c4c4", "#b0b0b0", "#9c9c9c", "#e8e8e8"),
    "classic": ("#c94c4c", "#de9e48", "#88b04b", "#5b9aa0", "#6b5b95", "#d64161"),
}


def _metric(entry: Entry, *, apparent: bool = False, count: bool = False) -> int:
    if count:
        return entry.file_count if entry.is_dir else 1
    return entry.total_apparent_size if apparent else entry.total_size


def _fmt_val(val: int, *, raw_bytes: bool = False, si: bool = False, count: bool = False) -> str:
    if count:
        return str(val)
    if raw_bytes:
        return str(val)
    return format_size(val, si=si)


def _resolve_target(db: DirIndexDB, raw_path: Optional[str]) -> Tuple[Optional[Entry], str]:
    if raw_path:
        norm = normalize_path(raw_path)
        return db.get_entry_by_path(norm), norm
    cwd = normalize_path(os.getcwd())
    ent = db.get_entry_by_path(cwd)
    if ent is not None:
        return ent, cwd
    roots = db.get_roots()
    if len(roots) == 1 and roots[0].entry_id is not None:
        ent = db.get_entry_by_id(roots[0].entry_id)
        if ent is not None:
            return ent, ent.path
    return None, cwd


def run_duc_info(
    db: DirIndexDB,
    *,
    apparent: bool = False,
    raw_bytes: bool = False,
    si: bool = False,
    out: Optional[TextIO] = None,
) -> int:
    stream = out or sys.stdout
    roots = db.get_roots()
    stream.write(f"{'Date':<10} {'Time':<8} {'Files':>9} {'Dirs':>8} {'Size':>10} Path\n")
    for r in roots:
        ent = db.get_entry_by_id(r.entry_id) if r.entry_id is not None else None
        if r.last_scan_ns > 0:
            dt = datetime.datetime.fromtimestamp(r.last_scan_ns / 1e9)
            d_s, t_s = dt.strftime("%Y-%m-%d"), dt.strftime("%H:%M:%S")
        else:
            d_s, t_s = "----------", "--:--:--"
        files = ent.file_count if ent else 0
        dirs = ent.dir_count if ent else 0
        sz = (ent.total_apparent_size if apparent else ent.total_size) if ent else 0
        sz_str = _fmt_val(sz, raw_bytes=raw_bytes, si=si)
        stream.write(f"{d_s:<10} {t_s:<8} {files:>9} {dirs:>8} {sz_str:>10} {r.path}\n")
    return 0


def run_duc_ls(
    db: DirIndexDB,
    paths: Sequence[str],
    *,
    apparent: bool = False,
    ascii_tree: bool = False,
    raw_bytes: bool = False,
    si: bool = False,
    classify: bool = False,
    color: bool = False,
    count: bool = False,
    directory: bool = False,
    dirs_only: bool = False,
    full_path: bool = False,
    graph: bool = False,
    levels: int = 4,
    name_sort: bool = False,
    recursive: bool = False,
    out: Optional[TextIO] = None,
    err: Optional[TextIO] = None,
) -> int:
    stream = out or sys.stdout
    err_stream = err or sys.stderr
    use_color = color and getattr(stream, "isatty", lambda: False)()
    targets = list(paths) if paths else [None]
    sort_by = "name" if name_sort else ("count" if count else ("apparent" if apparent else "size"))
    descending = not name_sort

    def suffix(e: Entry) -> str:
        if not classify:
            return ""
        if e.is_dir:
            return "/"
        if e.ftype == FTYPE_SYMLINK:
            return "@"
        if e.mode & 0o111:
            return "*"
        return ""

    def graph_str(val: int, max_val: int) -> str:
        if not graph:
            return ""
        width = 10
        filled = int(round((val / max_val) * width)) if max_val > 0 else 0
        filled = max(0, min(width, filled))
        ch = "+" if ascii_tree else "█"
        return f" [{ch * filled}{' ' * (width - filled)}]"

    def emit_entry(e: Entry, prefix: str, max_val: int, show_full: bool) -> None:
        val = _metric(e, apparent=apparent, count=count)
        sz = _fmt_val(val, raw_bytes=raw_bytes, si=si, count=count)
        bar = graph_str(val, max_val)
        label = (e.path if show_full else e.name) + suffix(e)
        if use_color and e.is_dir:
            label = f"\033[1;34m{label}\033[0m"
        stream.write(f"{sz:>10}{bar} {prefix}{label}\n")

    def walk(parent: Entry, depth: int, prefix: str) -> None:
        kids = db.get_children(parent.id, sort_by=sort_by, descending=descending)
        if dirs_only:
            kids = [k for k in kids if k.is_dir]
        if not kids:
            return
        max_val = max((_metric(k, apparent=apparent, count=count) for k in kids), default=1) or 1
        for idx, child in enumerate(kids):
            is_last = idx == len(kids) - 1
            if recursive and not full_path:
                if ascii_tree:
                    conn = "`-- " if is_last else "|-- "
                    next_pre = prefix + ("    " if is_last else "|   ")
                else:
                    conn = "└── " if is_last else "├── "
                    next_pre = prefix + ("    " if is_last else "│   ")
                emit_entry(child, prefix + conn, max_val, False)
            else:
                emit_entry(child, "", max_val, full_path)
            if recursive and child.is_dir and depth + 1 < levels:
                walk(child, depth + 1, next_pre if not full_path else "")

    rc = 0
    for raw in targets:
        ent, disp = _resolve_target(db, raw)
        if ent is None:
            err_stream.write(f"dirindex duc ls: path not indexed: {disp}\n")
            rc = 1
            continue
        if directory or not ent.is_dir:
            emit_entry(ent, "", max(_metric(ent, apparent=apparent, count=count), 1), True)
        else:
            walk(ent, 0, "")
    return rc


def _build_export_tree(
    db: DirIndexDB,
    entry: Entry,
    *,
    apparent: bool,
    exclude_files: bool,
    min_size: int,
) -> Dict[str, Any]:
    node: Dict[str, Any] = {
        "name": entry.name if entry.parent_id is not None else entry.path,
        "size_actual": entry.total_size,
        "size_apparent": entry.total_apparent_size,
        "count_files": entry.file_count if entry.is_dir else 1,
        "count_dirs": entry.dir_count if entry.is_dir else 0,
    }
    if entry.is_dir:
        kids = db.get_children(entry.id, sort_by="apparent" if apparent else "size", descending=True)
        child_nodes: List[Dict[str, Any]] = []
        for k in kids:
            if exclude_files and not k.is_dir:
                continue
            val = k.total_apparent_size if apparent else k.total_size
            if val < min_size:
                continue
            child_nodes.append(
                _build_export_tree(db, k, apparent=apparent, exclude_files=exclude_files, min_size=min_size)
            )
        if child_nodes:
            node["children"] = child_nodes
    return node


def run_duc_json(
    db: DirIndexDB,
    raw_path: Optional[str],
    *,
    apparent: bool = False,
    exclude_files: bool = False,
    min_size: int = 0,
    out: Optional[TextIO] = None,
    err: Optional[TextIO] = None,
) -> int:
    stream = out or sys.stdout
    err_stream = err or sys.stderr
    ent, disp = _resolve_target(db, raw_path)
    if ent is None:
        err_stream.write(f"dirindex duc json: path not indexed: {disp}\n")
        return 1
    tree = _build_export_tree(db, ent, apparent=apparent, exclude_files=exclude_files, min_size=min_size)
    stream.write(json.dumps(tree, indent=2) + "\n")
    return 0


def run_duc_xml(
    db: DirIndexDB,
    raw_path: Optional[str],
    *,
    apparent: bool = False,
    exclude_files: bool = False,
    min_size: int = 0,
    out: Optional[TextIO] = None,
    err: Optional[TextIO] = None,
) -> int:
    stream = out or sys.stdout
    err_stream = err or sys.stderr
    ent, disp = _resolve_target(db, raw_path)
    if ent is None:
        err_stream.write(f"dirindex duc xml: path not indexed: {disp}\n")
        return 1

    root_el = ET.Element("duc", {"root": ent.path})

    def add_node(parent_el: ET.Element, node: Dict[str, Any]) -> None:
        attrs = {
            "name": str(node["name"]),
            "size_actual": str(node["size_actual"]),
            "size_apparent": str(node["size_apparent"]),
            "count_files": str(node["count_files"]),
            "count_dirs": str(node["count_dirs"]),
        }
        el = ET.SubElement(parent_el, "ent", attrs)
        for ch in node.get("children", ()):
            add_node(el, ch)

    tree = _build_export_tree(db, ent, apparent=apparent, exclude_files=exclude_files, min_size=min_size)
    for ch in tree.get("children", ()):
        add_node(root_el, ch)
    if hasattr(ET, "indent"):
        ET.indent(root_el, space="  ")
    stream.write('<?xml version="1.0" encoding="UTF-8"?>\n')
    stream.write(ET.tostring(root_el, encoding="unicode") + "\n")
    return 0


def _render_sunburst_svg(
    db: DirIndexDB,
    root_entry: Entry,
    *,
    size: int = 800,
    levels: int = 4,
    apparent: bool = False,
    palette: str = "rainbow",
    ring_gap: int = 2,
) -> str:
    slices = compute_rings_layout(db, root_entry, apparent_size=apparent, max_depth=max(1, levels))
    pal = _DUC_PALETTES.get(palette, _DUC_PALETTES["rainbow"])
    cx = cy = size / 2.0
    max_r = size * 0.46
    total = root_entry.total_apparent_size if apparent else root_entry.total_size
    parts: List[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{size}" height="{size}" viewBox="0 0 {size} {size}">',
        f'<rect width="{size}" height="{size}" fill="#ffffff"/>',
    ]

    for idx, sl in enumerate(slices):
        r0 = sl.r_inner * max_r + ring_gap * 0.5
        r1 = max(r0 + 1.0, sl.r_outer * max_r - ring_gap * 0.5)
        a0 = math.radians(sl.start_deg)
        a1 = math.radians(sl.start_deg + min(sl.extent_deg, 359.9))
        large = 1 if sl.extent_deg > 180.0 else 0
        x0_out, y0_out = cx + r1 * math.cos(a0), cy - r1 * math.sin(a0)
        x1_out, y1_out = cx + r1 * math.cos(a1), cy - r1 * math.sin(a1)
        x1_in, y1_in = cx + r0 * math.cos(a1), cy - r0 * math.sin(a1)
        x0_in, y0_in = cx + r0 * math.cos(a0), cy - r0 * math.sin(a0)
        d = (
            f"M {x0_out:.2f} {y0_out:.2f} "
            f"A {r1:.2f} {r1:.2f} 0 {large} 0 {x1_out:.2f} {y1_out:.2f} "
            f"L {x1_in:.2f} {y1_in:.2f} "
            f"A {r0:.2f} {r0:.2f} 0 {large} 1 {x0_in:.2f} {y0_in:.2f} Z"
        )
        fill = pal[idx % len(pal)] if palette in _DUC_PALETTES and palette != "rainbow" else sl.color
        val = sl.entry.total_apparent_size if apparent else sl.entry.total_size
        tip = html.escape(f"{sl.entry.path} ({format_size(val)}, {sl.pct:.1f}%)")
        parts.append(
            f'<path d="{d}" fill="{fill}" stroke="#ffffff" stroke-width="1"><title>{tip}</title></path>'
        )
        if sl.extent_deg >= 14.0:
            mid = (a0 + a1) * 0.5
            mr = (r0 + r1) * 0.5
            tx, ty = cx + mr * math.cos(mid), cy - mr * math.sin(mid)
            lbl = html.escape(sl.entry.name[:16])
            parts.append(
                f'<text x="{tx:.1f}" y="{ty:.1f}" font-family="sans-serif" font-size="11" '
                f'text-anchor="middle" dominant-baseline="middle" fill="#111111">{lbl}</text>'
            )

    center_name = html.escape(root_entry.name or root_entry.path)
    center_sz = html.escape(format_size(total))
    parts.append(
        f'<text x="{cx:.1f}" y="{cy - 8:.1f}" font-family="sans-serif" font-size="15" font-weight="bold" '
        f'text-anchor="middle" fill="#111111">{center_name}</text>'
    )
    parts.append(
        f'<text x="{cx:.1f}" y="{cy + 14:.1f}" font-family="sans-serif" font-size="13" '
        f'text-anchor="middle" fill="#444444">{center_sz}</text>'
    )
    parts.append("</svg>\n")
    return "\n".join(parts)


def run_duc_graph(
    db: DirIndexDB,
    raw_path: Optional[str],
    *,
    output: str = "duc.svg",
    fmt: Optional[str] = None,
    size: int = 800,
    levels: int = 4,
    apparent: bool = False,
    palette: str = "rainbow",
    ring_gap: int = 2,
    out: Optional[TextIO] = None,
    err: Optional[TextIO] = None,
) -> int:
    stream = out or sys.stdout
    err_stream = err or sys.stderr
    ent, disp = _resolve_target(db, raw_path)
    if ent is None:
        err_stream.write(f"dirindex duc graph: path not indexed: {disp}\n")
        return 1

    eff_fmt = fmt
    if not eff_fmt:
        ext = os.path.splitext(output)[1].lower().lstrip(".")
        eff_fmt = ext if ext in ("svg", "html", "png") else "svg"

    svg_doc = _render_sunburst_svg(
        db, ent, size=size, levels=levels, apparent=apparent, palette=palette, ring_gap=ring_gap
    )
    if eff_fmt == "html":
        payload = (
            "<!DOCTYPE html><html><head><meta charset='utf-8'>"
            f"<title>duc: {html.escape(ent.path)}</title>"
            "<style>body{margin:0;display:flex;justify-content:center;align-items:center;"
            "min-height:100vh;background:#f8f9fa;font-family:sans-serif;}</style></head>"
            f"<body>{svg_doc}</body></html>\n"
        )
    elif eff_fmt == "svg":
        payload = svg_doc
    else:
        err_stream.write(
            f"dirindex duc graph: format '{eff_fmt}' requires cairo/png backend; use -f svg or -f html.\n"
        )
        return 1

    if output == "-":
        stream.write(payload)
    else:
        with open(output, "w", encoding="utf-8") as fh:
            fh.write(payload)
    return 0


def _print_duc_help(stream: TextIO) -> None:
    stream.write(
        "Usage: dirindex duc <SUBCOMMAND> [OPTIONS] [ARGS]\n"
        "\n"
        "Mimic duc(1) using the dirindex SQLite database.\n"
        "\n"
        "Subcommands:\n"
        "  index [OPTS] [DIR...]   update the dirindex database (alias for update)\n"
        "  info  [OPTS]            dump database roots and statistics\n"
        "  ls    [OPTS] [PATH...]  list directory sizes and optional ASCII/UTF-8 bars\n"
        "  xml   [OPTS] [PATH]     dump XML directory tree\n"
        "  json  [OPTS] [PATH]     dump JSON directory tree\n"
        "  graph [OPTS] [PATH]     generate a sunburst graph (SVG or HTML)\n"
        "  ui    [OPTS] [PATH]     interactive ncurses user interface\n"
        "  gui   [OPTS] [PATH]     interactive wxWidgets graphical sunburst viewer\n"
        "  help  [SUBCOMMAND]      show help\n"
    )


def cmd_duc(
    args: Sequence[str],
    *,
    global_db: Optional[str],
    global_root_dir: Optional[str] = None,
    global_conf: Optional[str] = None,
    global_auto: Optional[bool] = None,
    global_verbose: int = 0,
    global_progress: bool = False,
    global_quiet: bool = False,
    open_ro_db: Callable,
    cmd_update_fn: Callable,
) -> int:
    argv = list(args)
    if not argv or argv[0] in ("-h", "--help"):
        _print_duc_help(sys.stdout)
        return 0

    sub = argv[0]
    rest = argv[1:]

    if sub == "help":
        if not rest:
            _print_duc_help(sys.stdout)
            return 0
        return cmd_duc(
            [rest[0], "--help"],
            global_db=global_db,
            global_root_dir=global_root_dir,
            global_conf=global_conf,
            global_auto=global_auto,
            global_verbose=global_verbose,
            global_progress=global_progress,
            global_quiet=global_quiet,
            open_ro_db=open_ro_db,
            cmd_update_fn=cmd_update_fn,
        )

    if sub == "index":
        p = argparse.ArgumentParser(prog="dirindex duc index", description="Index directories into dirindex DB.")
        p.add_argument("dirs", nargs="*", metavar="DIR")
        p.add_argument("-f", "--db-file", dest="db", metavar="PATH")
        p.add_argument("-d", "--root-dir", dest="root_dir", metavar="DIR")
        p.add_argument("-x", "--one-file-system", action="store_true")
        p.add_argument("-e", "--exclude", action="append", default=[])
        p.add_argument("-j", "--jobs", type=int, default=None, metavar="N")
        p.add_argument("-p", "--progress", action="store_true")
        p.add_argument("-v", "--verbose", action="count", default=0)
        p.add_argument("-q", "--quiet", action="store_true")
        ns = p.parse_args(rest)
        u_args: List[str] = []
        if ns.db:
            u_args.extend(["-f", ns.db])
        if ns.root_dir:
            u_args.extend(["-d", ns.root_dir])
        if ns.one_file_system:
            u_args.append("-x")
        for ex in ns.exclude:
            u_args.extend(["--exclude", ex])
        if ns.jobs is not None:
            u_args.extend(["-j", str(ns.jobs)])
        if ns.progress:
            u_args.append("--progress")
        if ns.quiet:
            u_args.append("-q")
        u_args.extend(["-v"] * ns.verbose)
        u_args.extend(ns.dirs)
        return cmd_update_fn(
            u_args,
            global_db=global_db,
            global_root_dir=global_root_dir,
            global_conf=global_conf,
            global_verbose=global_verbose,
            global_progress=global_progress,
            global_quiet=global_quiet,
            prog="dirindex duc index",
            allow_setuid_delegate=True,
        )

    if sub == "info":
        p = argparse.ArgumentParser(prog="dirindex duc info", description="Dump database info.")
        p.add_argument("-a", "--apparent", action="store_true")
        p.add_argument("-b", "--bytes", action="store_true")
        p.add_argument("--si", action="store_true")
        p.add_argument("-f", "--db-file", dest="db", metavar="PATH")
        p.add_argument("-d", "--root-dir", dest="root_dir", metavar="DIR")
        add_auto_update_args(p)
        ns = p.parse_args(rest)
        eff_root_dir = ns.root_dir or global_root_dir
        eff_auto = ns.auto_update if ns.auto_update is not None else global_auto
        db = open_ro_db(
            ns.db or global_db,
            "dirindex duc info",
            config_path=global_conf,
            root_dir=eff_root_dir,
            auto_update=eff_auto,
            verbose=global_verbose,
            progress=global_progress,
            quiet=global_quiet,
        )
        if db is None:
            return 1
        try:
            return run_duc_info(db, apparent=ns.apparent, raw_bytes=ns.bytes, si=ns.si)
        finally:
            db.close()

    if sub == "ls":
        p = argparse.ArgumentParser(prog="dirindex duc ls", description="List sizes of directory.")
        p.add_argument("paths", nargs="*", metavar="PATH")
        p.add_argument("-a", "--apparent", action="store_true")
        p.add_argument("--ascii", action="store_true")
        p.add_argument("-b", "--bytes", action="store_true")
        p.add_argument("--si", action="store_true")
        p.add_argument("-F", "--classify", action="store_true")
        p.add_argument("-c", "--color", action="store_true")
        p.add_argument("--count", action="store_true")
        p.add_argument("-f", "--db-file", dest="db", metavar="PATH")
        p.add_argument("-d", "--root-dir", dest="root_dir", metavar="DIR")
        add_auto_update_args(p)
        p.add_argument("-D", "--directory", action="store_true")
        p.add_argument("--dirs-only", action="store_true")
        p.add_argument("--full-path", action="store_true")
        p.add_argument("-g", "--graph", action="store_true")
        p.add_argument("-l", "--levels", type=int, default=4)
        p.add_argument("-n", "--name-sort", action="store_true")
        p.add_argument("-R", "--recursive", action="store_true")
        ns = p.parse_args(rest)
        eff_root_dir = ns.root_dir or global_root_dir
        if ns.paths and not validate_paths_within_root(ns.paths, eff_root_dir, "dirindex duc ls"):
            return 2
        eff_auto = ns.auto_update if ns.auto_update is not None else global_auto
        db = open_ro_db(
            ns.db or global_db,
            "dirindex duc ls",
            config_path=global_conf,
            root_dir=eff_root_dir,
            target_paths=ns.paths or None,
            auto_update=eff_auto,
            verbose=global_verbose,
            progress=global_progress,
            quiet=global_quiet,
        )
        if db is None:
            return 1
        try:
            return run_duc_ls(
                db, ns.paths, apparent=ns.apparent, ascii_tree=ns.ascii, raw_bytes=ns.bytes,
                si=ns.si, classify=ns.classify, color=ns.color, count=ns.count,
                directory=ns.directory, dirs_only=ns.dirs_only, full_path=ns.full_path,
                graph=ns.graph, levels=ns.levels, name_sort=ns.name_sort, recursive=ns.recursive,
            )
        finally:
            db.close()

    if sub in ("xml", "json"):
        p = argparse.ArgumentParser(prog=f"dirindex duc {sub}", description=f"Dump {sub.upper()} output.")
        p.add_argument("path", nargs="?", metavar="PATH")
        p.add_argument("-a", "--apparent", action="store_true")
        p.add_argument("-f", "--db-file", dest="db", metavar="PATH")
        p.add_argument("-d", "--root-dir", dest="root_dir", metavar="DIR")
        add_auto_update_args(p)
        p.add_argument("-x", "--exclude-files", action="store_true")
        p.add_argument("-s", "--min_size", "--min-size", dest="min_size", default="0")
        ns = p.parse_args(rest)
        eff_root_dir = ns.root_dir or global_root_dir
        if ns.path and not validate_paths_within_root([ns.path], eff_root_dir, f"dirindex duc {sub}"):
            return 2
        min_sz = parse_size_spec(ns.min_size) if ns.min_size and ns.min_size != "0" else 0
        eff_auto = ns.auto_update if ns.auto_update is not None else global_auto
        db = open_ro_db(
            ns.db or global_db,
            f"dirindex duc {sub}",
            config_path=global_conf,
            root_dir=eff_root_dir,
            target_paths=[ns.path] if ns.path else None,
            auto_update=eff_auto,
            verbose=global_verbose,
            progress=global_progress,
            quiet=global_quiet,
        )
        if db is None:
            return 1
        try:
            fn = run_duc_xml if sub == "xml" else run_duc_json
            return fn(db, ns.path, apparent=ns.apparent, exclude_files=ns.exclude_files, min_size=min_sz)
        finally:
            db.close()

    if sub == "graph":
        p = argparse.ArgumentParser(prog="dirindex duc graph", description="Generate a sunburst graph.")
        p.add_argument("path", nargs="?", metavar="PATH")
        p.add_argument("-a", "--apparent", action="store_true")
        p.add_argument("--db-file", dest="db", metavar="PATH")
        p.add_argument("-d", "--root-dir", dest="root_dir", metavar="DIR")
        add_auto_update_args(p)
        p.add_argument("-f", "--format", dest="fmt", choices=["svg", "html", "png"], default=None)
        p.add_argument("-l", "--levels", type=int, default=4)
        p.add_argument("-o", "--output", default="duc.svg")
        p.add_argument("--palette", choices=list(_DUC_PALETTES.keys()), default="rainbow")
        p.add_argument("--ring-gap", type=int, default=2)
        p.add_argument("-s", "--size", type=int, default=800)
        ns = p.parse_args(rest)
        eff_root_dir = ns.root_dir or global_root_dir
        if ns.path and not validate_paths_within_root([ns.path], eff_root_dir, "dirindex duc graph"):
            return 2
        eff_auto = ns.auto_update if ns.auto_update is not None else global_auto
        db = open_ro_db(
            ns.db or global_db,
            "dirindex duc graph",
            config_path=global_conf,
            root_dir=eff_root_dir,
            target_paths=[ns.path] if ns.path else None,
            auto_update=eff_auto,
            verbose=global_verbose,
            progress=global_progress,
            quiet=global_quiet,
        )
        if db is None:
            return 1
        try:
            return run_duc_graph(
                db, ns.path, output=ns.output, fmt=ns.fmt, size=ns.size, levels=ns.levels,
                apparent=ns.apparent, palette=ns.palette, ring_gap=ns.ring_gap,
            )
        finally:
            db.close()

    if sub == "ui":
        p = argparse.ArgumentParser(prog="dirindex duc ui", description="Interactive ncurses UI.")
        p.add_argument("path", nargs="?", metavar="PATH")
        p.add_argument("-a", "--apparent", action="store_true")
        p.add_argument("-b", "--bytes", action="store_true")
        p.add_argument("--count", action="store_true")
        p.add_argument("-f", "--db-file", dest="db", metavar="PATH")
        p.add_argument("-d", "--root-dir", dest="root_dir", metavar="DIR")
        add_auto_update_args(p)
        p.add_argument("-n", "--name-sort", action="store_true")
        p.add_argument("--no-color", action="store_true")
        ns = p.parse_args(rest)
        eff_root_dir = ns.root_dir or global_root_dir
        if ns.path and not validate_paths_within_root([ns.path], eff_root_dir, "dirindex duc ui"):
            return 2
        eff_auto = ns.auto_update if ns.auto_update is not None else global_auto
        db = open_ro_db(
            ns.db or global_db,
            "dirindex duc ui",
            config_path=global_conf,
            root_dir=eff_root_dir,
            target_paths=[ns.path] if ns.path else None,
            auto_update=eff_auto,
            verbose=global_verbose,
            progress=global_progress,
            quiet=global_quiet,
        )
        if db is None:
            return 1
        try:
            sort_by = "name" if ns.name_sort else ("count" if ns.count else ("apparent" if ns.apparent else "size"))
            opts = TuiOptions(
                mode="ncdu", apparent_size=ns.apparent, show_itemcount=ns.count,
                sort_by=sort_by, descending=not ns.name_sort, color=not ns.no_color,
            )
            return run_tui(db, ns.path, opts)
        finally:
            db.close()

    if sub == "gui":
        from .gui import cmd_gui

        return cmd_gui(
            rest,
            global_db=global_db,
            global_root_dir=global_root_dir,
            global_conf=global_conf,
            global_auto=global_auto,
            global_verbose=global_verbose,
            global_progress=global_progress,
            global_quiet=global_quiet,
            open_ro_db=open_ro_db,
        )

    print(f"dirindex duc: unknown subcommand: {sub}", file=sys.stderr)
    _print_duc_help(sys.stderr)
    return 2
