# Copyright (C) 2026 Lenik <dirindex@bodz.net>
# SPDX-License-Identifier: AGPL-3.0-or-later

"""`dirindex dust`: instant dust-compatible visual disk usage tree from SQLite index."""

from __future__ import annotations

import argparse
import heapq
import json
import os
import re
import shutil
import sys
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, TextIO, Tuple

from .db import DirIndexDB, Entry
from .formatters import (
    format_count,
    format_mtime_ns,
    format_size,
    normalize_path,
    parse_size_spec,
)
from .removable import add_auto_update_args, validate_paths_within_root


_UNIT_DIVISORS: Dict[str, Tuple[int, str]] = {
    "b": (1, "B"),
    "k": (1024, "Ki"),
    "m": (1024 ** 2, "Mi"),
    "g": (1024 ** 3, "Gi"),
    "t": (1024 ** 4, "Ti"),
    "kb": (1000, "K"),
    "mb": (1000 ** 2, "M"),
    "gb": (1000 ** 3, "G"),
    "tb": (1000 ** 4, "T"),
}


@dataclass
class _Node:
    entry: Optional[Entry]
    name: str
    path: str
    value: int
    is_dir: bool
    depth: int
    children: List["_Node"] = field(default_factory=list)


def _format_dust_size(
    val: int,
    *,
    output_format: Optional[str] = None,
    filecount: bool = False,
    filetime: Optional[str] = None,
) -> str:
    if filetime:
        return format_mtime_ns(val, "iso")
    if filecount:
        return format_count(val)
    if output_format == "si":
        s = format_size(val, si=True)
        return s.replace(" ", "").replace("kB", "K").replace("MB", "M").replace("GB", "G").replace("TB", "T")
    if output_format in _UNIT_DIVISORS:
        div, suf = _UNIT_DIVISORS[output_format]
        if div == 1:
            return f"{val}{suf}"
        q = val / div
        return f"{q:.0f}{suf}" if q >= 10 else f"{q:.1f}{suf}"
    # Default dust binary short style (e.g. 532Ki, 1.4Gi, 4.0Ki, 0B)
    if val < 1024:
        return f"{val}B"
    v = float(val)
    for suf in ("Ki", "Mi", "Gi", "Ti", "Pi"):
        v /= 1024.0
        if v < 1024.0 or suf == "Pi":
            return f"{v:.0f}{suf}" if v >= 10.0 else f"{v:.1f}{suf}"
    return f"{val}B"


def _entry_value(entry: Entry, *, apparent: bool, filecount: bool, filetime: Optional[str]) -> int:
    if filetime:
        return entry.deep_mtime_ns if entry.is_dir else entry.mtime_ns
    if filecount:
        return entry.file_count if entry.is_dir else 1
    return entry.total_apparent_size if apparent else entry.total_size


def _matches_filters(
    path: str,
    name: str,
    *,
    ignore_hidden: bool,
    inc_re: Optional[re.Pattern],
    exc_re: Optional[re.Pattern],
) -> bool:
    if ignore_hidden and name.startswith(".") and name not in (".", ".."):
        return False
    if inc_re is not None and not inc_re.search(path):
        return False
    if exc_re is not None and exc_re.search(path):
        return False
    return True


def _resolve_targets(db: DirIndexDB, raw_paths: Sequence[str]) -> Tuple[List[Entry], List[str]]:
    missing: List[str] = []
    found: List[Entry] = []
    if not raw_paths:
        cwd = normalize_path(os.getcwd())
        ent = db.get_entry_by_path(cwd)
        if ent is not None:
            return [ent], []
        roots = db.get_roots()
        for r in roots:
            if r.entry_id is not None:
                e = db.get_entry_by_id(r.entry_id)
                if e is not None:
                    found.append(e)
        if not found:
            missing.append(cwd)
        return found, missing

    for raw in raw_paths:
        norm = normalize_path(raw)
        ent = db.get_entry_by_path(norm)
        if ent is None:
            missing.append(raw)
        else:
            found.append(ent)
    return found, missing


def _select_top_tree(
    db: DirIndexDB,
    roots: List[Entry],
    *,
    max_lines: int,
    max_depth: Optional[int],
    apparent: bool,
    filecount: bool,
    filetime: Optional[str],
    min_size: int,
    only_dir: bool,
    only_file: bool,
    ignore_hidden: bool,
    inc_re: Optional[re.Pattern],
    exc_re: Optional[re.Pattern],
    full_paths: bool,
    skip_total: bool,
) -> Tuple[List[_Node], int]:
    """Expand the largest directories greedily (dust's priority-queue selection)."""
    sort_by = "mtime" if filetime else ("count" if filecount else ("apparent" if apparent else "size"))

    def make_node(e: Entry, depth: int) -> _Node:
        label = e.path if (full_paths or depth == 0) else e.name
        return _Node(
            entry=e,
            name=label,
            path=e.path,
            value=_entry_value(e, apparent=apparent, filecount=filecount, filetime=filetime),
            is_dir=e.is_dir,
            depth=depth,
        )

    if only_file:
        # Flat list of the N largest matching files under the selected roots
        all_files: List[_Node] = []
        for r in roots:
            for e, _d in db.get_subtree_entries(r, max_depth=max_depth):
                if e.is_dir:
                    continue
                if not _matches_filters(
                    e.path, e.name, ignore_hidden=ignore_hidden, inc_re=inc_re, exc_re=exc_re
                ):
                    continue
                val = _entry_value(e, apparent=apparent, filecount=filecount, filetime=filetime)
                if val < min_size:
                    continue
                all_files.append(
                    _Node(
                        entry=e,
                        name=e.path if full_paths else e.name,
                        path=e.path,
                        value=val,
                        is_dir=False,
                        depth=1,
                    )
                )
        all_files.sort(key=lambda n: n.value, reverse=True)
        chosen = all_files[: max(1, max_lines)]
        total_val = sum(_entry_value(r, apparent=apparent, filecount=filecount, filetime=filetime) for r in roots)
        if len(roots) == 1:
            top = make_node(roots[0], 0)
            top.children = chosen
            return [top], max(total_val, 1)
        if not skip_total and len(roots) > 1:
            syn = _Node(None, "(total)", "(total)", total_val, True, 0, chosen)
            return [syn], max(total_val, 1)
        return chosen, max(total_val, 1)

    root_nodes = [make_node(r, 0) for r in roots]
    root_nodes.sort(key=lambda n: n.value, reverse=True)
    total_val = sum(n.value for n in root_nodes) if not filetime else max((n.value for n in root_nodes), default=0)

    if len(root_nodes) > 1 and not skip_total:
        top_roots = [_Node(None, "(total)", "(total)", total_val, True, 0, root_nodes)]
        for rn in root_nodes:
            rn.depth = 1
        budget = max(1, max_lines - 1 - len(root_nodes))
        expand_queue: List[Tuple[int, int, _Node]] = []
        seq = 0
        for rn in root_nodes:
            if rn.is_dir and (max_depth is None or rn.depth < max_depth):
                heapq.heappush(expand_queue, (-rn.value, seq, rn))
                seq += 1
    else:
        top_roots = root_nodes
        budget = max(1, max_lines - len(root_nodes))
        expand_queue = []
        seq = 0
        for rn in root_nodes:
            if rn.is_dir and (max_depth is None or rn.depth < max_depth):
                heapq.heappush(expand_queue, (-rn.value, seq, rn))
                seq += 1

    # Candidate heap of unshown children: (-value, seq, parent_node, child_entry, child_depth)
    cand_heap: List[Tuple[int, int, _Node, Entry, int]] = []

    def enqueue_children(parent: _Node) -> None:
        nonlocal seq
        if parent.entry is None or not parent.is_dir:
            return
        if max_depth is not None and parent.depth >= max_depth:
            return
        kids = db.get_children(
            parent.entry.id,
            sort_by=sort_by,
            descending=True,
            include_hidden=not ignore_hidden,
        )[: max(budget + 16, 64)]
        for k in kids:
            if only_dir and not k.is_dir:
                continue
            if not _matches_filters(
                k.path, k.name, ignore_hidden=ignore_hidden, inc_re=inc_re, exc_re=exc_re
            ):
                continue
            val = _entry_value(k, apparent=apparent, filecount=filecount, filetime=filetime)
            if val < min_size:
                continue
            heapq.heappush(cand_heap, (-val, seq, parent, k, parent.depth + 1))
            seq += 1

    while expand_queue:
        _neg, _s, node = heapq.heappop(expand_queue)
        enqueue_children(node)

    shown = 0
    while cand_heap and shown < budget:
        _neg, _s, parent, centry, cdepth = heapq.heappop(cand_heap)
        cnode = make_node(centry, cdepth)
        parent.children.append(cnode)
        shown += 1
        if cnode.is_dir and (max_depth is None or cdepth < max_depth):
            enqueue_children(cnode)

    def sort_tree(node: _Node) -> None:
        node.children.sort(key=lambda c: c.value, reverse=True)
        for c in node.children:
            sort_tree(c)

    for tr in top_roots:
        sort_tree(tr)

    return top_roots, max(total_val, 1)


def _run_file_types(
    db: DirIndexDB,
    roots: List[Entry],
    *,
    max_lines: int,
    apparent: bool,
    filecount: bool,
    min_size: int,
    ignore_hidden: bool,
    inc_re: Optional[re.Pattern],
    exc_re: Optional[re.Pattern],
) -> Tuple[List[_Node], int]:
    buckets: Dict[str, int] = {}
    total = 0
    for r in roots:
        for e, _d in db.get_subtree_entries(r):
            if e.is_dir:
                continue
            if not _matches_filters(
                e.path, e.name, ignore_hidden=ignore_hidden, inc_re=inc_re, exc_re=exc_re
            ):
                continue
            val = 1 if filecount else (e.apparent_size if apparent else e.size)
            _, ext = os.path.splitext(e.name)
            key = ext.lower() if ext else "(no extension)"
            buckets[key] = buckets.get(key, 0) + val
            total += val

    items = [
        _Node(None, ext, ext, val, False, 1)
        for ext, val in buckets.items()
        if val >= min_size
    ]
    items.sort(key=lambda n: n.value, reverse=True)
    top = _Node(None, "(file types)", "(file types)", total, True, 0, items[: max(1, max_lines - 1)])
    return [top], max(total, 1)


def _node_to_json(node: _Node, *, output_format: Optional[str], filecount: bool, filetime: Optional[str]) -> Dict:
    return {
        "size": _format_dust_size(
            node.value, output_format=output_format, filecount=filecount, filetime=filetime
        ),
        "bytes": node.value,
        "name": node.path,
        "children": [
            _node_to_json(c, output_format=output_format, filecount=filecount, filetime=filetime)
            for c in node.children
        ],
    }


def _render_tree_lines(
    top_roots: List[_Node],
    total_val: int,
    *,
    reverse: bool,
    no_bars: bool,
    bars_on_right: bool,
    screen_reader: bool,
    use_color: bool,
    dim: bool,
    width: int,
    output_format: Optional[str],
    filecount: bool,
    filetime: Optional[str],
) -> List[str]:
    # Flatten with parent-level reference for dust-style shaded bars
    # Each row: (node, prefix_str, parent_val)
    rows: List[Tuple[_Node, str, int]] = []

    def walk_top_down(node: _Node, prefix: str, is_last: bool, is_root: bool, parent_val: int) -> None:
        if is_root:
            branch = "┌─┴ " if (not reverse and node.children) else ("└─┬ " if (reverse and node.children) else "─── ")
            rows.append((node, branch, parent_val))
            child_base = ""
        else:
            if reverse:
                conn = "└── " if is_last else "├── "
                next_pre = prefix + ("    " if is_last else "│   ")
            else:
                conn = "┌── " if is_last else "├── "
                next_pre = prefix + ("    " if is_last else "│   ")
            rows.append((node, prefix + conn, parent_val))
            child_base = next_pre

        kids = node.children
        if not reverse:
            # Inverted bottom-up: emit smallest children above parent, biggest nearest parent
            ordered = list(reversed(kids))
            idx_of_self = len(rows) - 1
            sub_rows: List[Tuple[_Node, str, int]] = []
            saved = len(rows)
            for idx, child in enumerate(ordered):
                first_in_inverted = idx == 0
                walk_top_down(child, child_base, first_in_inverted, False, node.value)
            sub_rows = rows[saved:]
            del rows[saved:]
            rows[idx_of_self:idx_of_self] = sub_rows
        else:
            for idx, child in enumerate(kids):
                walk_top_down(child, child_base, idx == len(kids) - 1, False, node.value)

    for tr in top_roots:
        walk_top_down(tr, "", True, True, total_val)

    size_strs = [
        _format_dust_size(n.value, output_format=output_format, filecount=filecount, filetime=filetime)
        for n, _, _ in rows
    ]
    size_w = max((len(s) for s in size_strs), default=4)

    # Bar width
    show_bars = not no_bars and not screen_reader and not filetime
    bar_w = max(12, min(42, width // 3)) if show_bars else 0

    lines: List[str] = []
    c_size = "\033[1;31m" if use_color else ""
    c_dir = "\033[1;34m" if use_color else ""
    c_bar = "\033[2;37m" if (use_color and dim) else ("\033[33m" if use_color else "")
    c_reset = "\033[0m" if use_color else ""

    name_col_w = max(16, width - size_w - (bar_w + 10 if show_bars else 2) - 4)

    for (node, tree_prefix, _pval), s_str in zip(rows, size_strs):
        sz_part = f"{c_size}{s_str:>{size_w}}{c_reset}"
        if screen_reader:
            lines.append(f"{sz_part} {node.depth:>2} {node.name}")
            continue

        label_plain = f"{tree_prefix}{node.name}"
        if show_bars and len(label_plain) > name_col_w:
            label_plain = label_plain[: max(4, name_col_w - 1)] + "…"
        pad_label = label_plain.ljust(name_col_w) if show_bars else label_plain
        if use_color and node.is_dir:
            colored_name = f"{tree_prefix}{c_dir}{node.name}{c_reset}"
            extra = len(pad_label) - len(label_plain)
            name_part = colored_name + (" " * max(0, extra))
        else:
            name_part = pad_label

        if not show_bars:
            lines.append(f"{sz_part} {name_part}")
            continue

        pct = (node.value * 100.0 / total_val) if total_val > 0 else 0.0
        filled = max(0, min(bar_w, int(round((node.value / total_val) * bar_w)) if total_val > 0 else 0))
        bar = "█" * filled + "░" * (bar_w - filled)
        pct_str = f"{pct:3.0f}%"
        lines.append(f"{sz_part} {name_part} │{c_bar}{bar}{c_reset}│ {pct_str}")

    return lines


def run_dust(
    db: DirIndexDB,
    paths: Sequence[str],
    *,
    depth: Optional[int] = None,
    number_of_lines: Optional[int] = None,
    full_paths: bool = False,
    apparent_size: bool = False,
    reverse: bool = False,
    no_colors: bool = False,
    force_colors: bool = False,
    dim: bool = False,
    no_percent_bars: bool = False,
    bars_on_right: bool = False,
    min_size: int = 0,
    screen_reader: bool = False,
    skip_total: bool = False,
    filecount: bool = False,
    ignore_hidden: bool = False,
    filter_regex: Optional[str] = None,
    invert_filter_regex: Optional[str] = None,
    file_types: bool = False,
    only_dir: bool = False,
    only_file: bool = False,
    terminal_width: Optional[int] = None,
    output_format: Optional[str] = None,
    output_json: bool = False,
    filetime: Optional[str] = None,
    out: Optional[TextIO] = None,
    err: Optional[TextIO] = None,
) -> int:
    stream = out or sys.stdout
    err_stream = err or sys.stderr
    inc_re = re.compile(filter_regex) if filter_regex else None
    exc_re = re.compile(invert_filter_regex) if invert_filter_regex else None
    roots, missing = _resolve_targets(db, paths)
    for m in missing:
        err_stream.write(f"dirindex dust: path not indexed: {m}\n")
    if not roots:
        return 1

    term_size = shutil.get_terminal_size((100, 32))
    width = terminal_width or term_size.columns
    max_lines = number_of_lines if number_of_lines is not None else max(10, term_size.lines - 2)
    use_color = force_colors or (not no_colors and getattr(stream, "isatty", lambda: False)())

    if file_types:
        top_roots, total_val = _run_file_types(
            db, roots, max_lines=max_lines, apparent=apparent_size, filecount=filecount,
            min_size=min_size, ignore_hidden=ignore_hidden, inc_re=inc_re, exc_re=exc_re,
        )
    else:
        top_roots, total_val = _select_top_tree(
            db, roots, max_lines=max_lines, max_depth=depth, apparent=apparent_size,
            filecount=filecount, filetime=filetime, min_size=min_size, only_dir=only_dir,
            only_file=only_file, ignore_hidden=ignore_hidden, inc_re=inc_re, exc_re=exc_re,
            full_paths=full_paths, skip_total=skip_total,
        )

    if output_json:
        payload = (
            _node_to_json(top_roots[0], output_format=output_format, filecount=filecount, filetime=filetime)
            if len(top_roots) == 1
            else [_node_to_json(r, output_format=output_format, filecount=filecount, filetime=filetime) for r in top_roots]
        )
        stream.write(json.dumps(payload, indent=2) + "\n")
        return 0 if not missing else 1

    lines = _render_tree_lines(
        top_roots, total_val, reverse=reverse, no_bars=no_percent_bars, bars_on_right=bars_on_right,
        screen_reader=screen_reader, use_color=use_color, dim=dim, width=width,
        output_format=output_format, filecount=filecount, filetime=filetime,
    )
    for ln in lines:
        stream.write(ln + "\n")
    return 0 if not missing else 1


def cmd_dust(
    args: Sequence[str],
    *,
    global_db: Optional[str],
    global_root_dir: Optional[str] = None,
    global_conf: Optional[str] = None,
    global_auto: Optional[bool] = None,
    global_verbose: int = 0,
    global_progress: bool = False,
    global_quiet: bool = False,
    open_ro_db,
) -> int:
    p = argparse.ArgumentParser(
        prog="dirindex dust",
        description="Instant dust-like visual disk usage tree backed by dirindex SQLite DB.",
    )
    p.add_argument("paths", nargs="*", metavar="PATH", help="Directories or files to inspect")
    p.add_argument("--db-file", dest="db", metavar="PATH", help="SQLite database path")
    p.add_argument("--root-dir", dest="root_dir", metavar="DIR", help="Root directory for index")
    add_auto_update_args(p)
    p.add_argument("-d", "--depth", type=int, default=None, help="Depth to show")
    p.add_argument("-n", "--number-of-lines", type=int, default=None, help="Display the N largest entries")
    p.add_argument("-p", "--full-paths", action="store_true", help="Do not shorten subdirectory paths")
    p.add_argument("-s", "--apparent-size", action="store_true", help="Use apparent file length instead of blocks")
    p.add_argument("-r", "--reverse", action="store_true", help="Print tree top-down (biggest highest)")
    p.add_argument("-c", "--no-colors", action="store_true", help="Disable ANSI colors")
    p.add_argument("-C", "--force-colors", action="store_true", help="Force ANSI colors")
    p.add_argument("--dim", action="store_true", help="Dim the percent bars")
    p.add_argument("-b", "--no-percent-bars", action="store_true", help="Hide percent bars and percentages")
    p.add_argument("-B", "--bars-on-right", action="store_true", help="Place percent bars on right side")
    p.add_argument("-z", "--min-size", default=None, help="Minimum size to include (e.g. 1M, 500K)")
    p.add_argument("-R", "--screen-reader", action="store_true", help="Screen reader mode (depth column, no bars)")
    p.add_argument("--skip-total", action="store_true", help="Do not display synthetic total row")
    p.add_argument("-f", "--filecount", action="store_true", help="Use recursive file count instead of disk size")
    p.add_argument("-i", "--ignore-hidden", action="store_true", help="Ignore hidden dotfiles")
    p.add_argument("-e", "--filter", default=None, metavar="REGEX", help="Only include paths matching REGEX")
    p.add_argument("-v", "--invert-filter", default=None, metavar="REGEX", help="Exclude paths matching REGEX")
    p.add_argument("-t", "--file-types", action="store_true", help="Group usage by file extension")
    p.add_argument("-D", "--only-dir", action="store_true", help="Only display directories")
    p.add_argument("-F", "--only-file", action="store_true", help="Only display files")
    p.add_argument("-w", "--terminal-width", type=int, default=None, help="Override terminal width")
    p.add_argument("-o", "--output-format", choices=["si", "b", "k", "m", "g", "t", "kb", "mb", "gb", "tb"], default=None)
    p.add_argument("-j", "--output-json", action="store_true", help="Output directory tree as JSON")
    p.add_argument("-m", "--filetime", choices=["a", "c", "m"], default=None, help="Display/sort by deep mtime")
    ns = p.parse_args(list(args))

    eff_root_dir = ns.root_dir or global_root_dir
    if ns.paths and not validate_paths_within_root(ns.paths, eff_root_dir, "dirindex dust"):
        return 2

    min_sz = 0
    if ns.min_size:
        try:
            min_sz = parse_size_spec(ns.min_size)
        except ValueError as exc:
            print(f"dirindex dust: invalid --min-size: {exc}", file=sys.stderr)
            return 2

    eff_auto = ns.auto_update if ns.auto_update is not None else global_auto
    db = open_ro_db(
        ns.db or global_db,
        "dirindex dust",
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
        return run_dust(
            db, ns.paths, depth=ns.depth, number_of_lines=ns.number_of_lines,
            full_paths=ns.full_paths, apparent_size=ns.apparent_size, reverse=ns.reverse,
            no_colors=ns.no_colors, force_colors=ns.force_colors, dim=ns.dim,
            no_percent_bars=ns.no_percent_bars, bars_on_right=ns.bars_on_right,
            min_size=min_sz, screen_reader=ns.screen_reader, skip_total=ns.skip_total,
            filecount=ns.filecount, ignore_hidden=ns.ignore_hidden,
            filter_regex=ns.filter, invert_filter_regex=ns.invert_filter,
            file_types=ns.file_types, only_dir=ns.only_dir, only_file=ns.only_file,
            terminal_width=ns.terminal_width, output_format=ns.output_format,
            output_json=ns.output_json, filetime=ns.filetime,
        )
    finally:
        db.close()
