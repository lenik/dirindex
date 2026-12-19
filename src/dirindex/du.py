# Copyright (C) 2026 Lenik <dirindex@bodz.net>
# SPDX-License-Identifier: AGPL-3.0-or-later

"""GNU du-compatible command powered by dirindex SQLite database."""

from __future__ import annotations

import os
import sys
from typing import Dict, List, Optional, Sequence, TextIO, Tuple

from .db import DirIndexDB, Entry
from .formatters import (
    display_relpath,
    format_blocks,
    format_mtime_ns,
    format_size_du,
    normalize_path,
)


def _format_du_size(
    val: int,
    *,
    human_readable: bool,
    si: bool,
    block_size: int,
) -> str:
    if human_readable:
        return format_size_du(val, si=False)
    if si:
        return format_size_du(val, si=True)
    return format_blocks(val, block_size)


def _entry_metric(entry: Entry, *, apparent_size: bool, separate_dirs: bool, children_map: Dict[int, List[Entry]]) -> int:
    if not entry.is_dir or not separate_dirs:
        return entry.total_apparent_size if apparent_size else entry.total_size
    # Separate dirs (-S): directory own size + direct non-dir children only
    own = entry.apparent_size if apparent_size else entry.size
    direct_files = sum(
        (c.apparent_size if apparent_size else c.size)
        for c in children_map.get(entry.id, ())
        if not c.is_dir
    )
    return own + direct_files


def _postorder_collect(
    root: Entry,
    children_map: Dict[int, List[Entry]],
    *,
    max_depth: Optional[int],
    show_all: bool,
    sort_by: Optional[str],
    apparent_size: bool,
) -> List[Entry]:
    result: List[Entry] = []

    def _key_fn(e: Entry):
        if sort_by == "name":
            return e.name.lower()
        if sort_by == "mtime":
            return -e.deep_mtime_ns
        if sort_by == "count":
            return -(e.file_count + e.dir_count)
        if sort_by == "apparent":
            return -e.total_apparent_size
        # default size
        return -(e.total_apparent_size if apparent_size else e.total_size)

    def _walk(node: Entry, depth: int) -> None:
        if max_depth is None or depth < max_depth:
            kids = children_map.get(node.id, [])
            if sort_by:
                kids = sorted(kids, key=_key_fn)
            else:
                kids = sorted(kids, key=lambda e: e.name)
            for child in kids:
                if child.is_dir:
                    _walk(child, depth + 1)
                elif show_all:
                    result.append(child)
        result.append(node)

    _walk(root, 0)
    return result


def run_du(
    db: DirIndexDB,
    paths: Sequence[str],
    *,
    show_all: bool = False,
    summarize: bool = False,
    max_depth: Optional[int] = None,
    human_readable: bool = False,
    si: bool = False,
    apparent_size: bool = False,
    block_size: int = 1024,
    grand_total: bool = False,
    show_time: bool = False,
    time_style: str = "long-iso",
    show_files: bool = False,
    separate_dirs: bool = False,
    threshold: Optional[int] = None,
    null_delim: bool = False,
    sort_by: Optional[str] = None,
    out: Optional[TextIO] = None,
    err: Optional[TextIO] = None,
) -> int:
    """Mimic GNU du output using precomputed statistics from dirindex DB."""
    stream = out or sys.stdout
    err_stream = err or sys.stderr
    delim = "\0" if null_delim else "\n"

    effective_depth = 0 if summarize else max_depth
    targets = list(paths) if paths else ["."]

    rc = 0
    total_bytes = 0
    total_files = 0
    total_mtime = 0

    for raw_target in targets:
        norm = normalize_path(raw_target)
        entry = db.get_entry_by_path(norm)
        if entry is None:
            roots = db.get_roots()
            err_stream.write(f"dirindex du: path not indexed: {raw_target} ({norm})\n")
            if roots:
                err_stream.write(
                    "  Indexed roots: " + ", ".join(r.path for r in roots) + "\n"
                )
            else:
                err_stream.write(
                    "  Database is empty. Run 'dirindex update <DIR>' first.\n"
                )
            rc = 1
            continue

        fetch_depth: Optional[int]
        if separate_dirs and effective_depth is not None:
            fetch_depth = effective_depth + 1
        else:
            fetch_depth = effective_depth

        subtree = db.get_subtree_entries(
            entry,
            max_depth=fetch_depth,
            dirs_only=(not show_all and not separate_dirs),
        )
        children_map: Dict[int, List[Entry]] = {}
        for item, _d in subtree:
            if item.parent_id is not None:
                children_map.setdefault(item.parent_id, []).append(item)

        if not entry.is_dir:
            ordered = [entry]
        else:
            ordered = _postorder_collect(
                entry,
                children_map,
                max_depth=effective_depth,
                show_all=show_all,
                sort_by=sort_by,
                apparent_size=apparent_size,
            )

        if sort_by:
            # When --sort is explicitly requested, also sort the flat output list
            def _flat_key(e: Entry):
                if sort_by == "name":
                    return e.path
                if sort_by == "mtime":
                    return -e.deep_mtime_ns
                if sort_by == "count":
                    return -(e.file_count + e.dir_count)
                if sort_by == "apparent":
                    return -e.total_apparent_size
                return -_entry_metric(
                    e, apparent_size=apparent_size, separate_dirs=separate_dirs, children_map=children_map
                )

            ordered.sort(key=_flat_key)

        for item in ordered:
            val = _entry_metric(
                item,
                apparent_size=apparent_size,
                separate_dirs=separate_dirs,
                children_map=children_map,
            )
            if threshold is not None:
                if threshold > 0 and val < threshold:
                    continue
                if threshold < 0 and val > -threshold:
                    continue

            sz_str = _format_du_size(
                val,
                human_readable=human_readable,
                si=si,
                block_size=block_size,
            )
            cols = [sz_str]
            if show_files:
                cols.append(str(item.file_count if item.is_dir else 1))
            if show_time:
                cols.append(format_mtime_ns(item.deep_mtime_ns, time_style))
            cols.append(display_relpath(item.path, norm, raw_target))
            stream.write("\t".join(cols) + delim)

        root_val = entry.total_apparent_size if apparent_size else entry.total_size
        total_bytes += root_val
        total_files += entry.file_count if entry.is_dir else 1
        if entry.deep_mtime_ns > total_mtime:
            total_mtime = entry.deep_mtime_ns

    if grand_total and rc == 0:
        sz_str = _format_du_size(
            total_bytes,
            human_readable=human_readable,
            si=si,
            block_size=block_size,
        )
        cols = [sz_str]
        if show_files:
            cols.append(str(total_files))
        if show_time:
            cols.append(format_mtime_ns(total_mtime, time_style))
        cols.append("total")
        stream.write("\t".join(cols) + delim)

    return rc
