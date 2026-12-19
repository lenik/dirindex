# Copyright (C) 2026 Lenik <dirindex@bodz.net>
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Database information summary command (`dirindex info`)."""

from __future__ import annotations

import json
import sys
from typing import Optional, TextIO

from .db import DirIndexDB
from .formatters import format_count, format_mtime_ns, format_size


def run_info(
    db: DirIndexDB,
    *,
    as_json: bool = False,
    si: bool = False,
    raw_bytes: bool = False,
    out: Optional[TextIO] = None,
) -> int:
    """Print summary information about the dirindex SQLite database."""
    stream = out or sys.stdout
    summary = db.get_db_summary()

    if as_json:
        payload = {
            "db_path": summary["db_path"],
            "db_file_size": summary["db_file_size"],
            "sqlite_version": summary["sqlite_version"],
            "schema_version": summary["schema_version"],
            "dirindex_version": summary["dirindex_version"],
            "fts5_trigram": summary["fts5_trigram"],
            "created_at_ns": summary["created_at_ns"],
            "updated_at_ns": summary["updated_at_ns"],
            "total_entries": summary["total_entries"],
            "total_dirs": summary["total_dirs"],
            "total_files": summary["total_files"],
            "roots": [
                {
                    "path": r.path,
                    "total_size": r.total_size,
                    "total_apparent_size": r.total_apparent_size,
                    "file_count": r.file_count,
                    "dir_count": r.dir_count,
                    "deep_mtime_ns": r.deep_mtime_ns,
                    "last_scan_ns": r.last_scan_ns,
                    "last_duration_ms": r.last_duration_ms,
                    "one_file_system": r.one_file_system,
                    "prune_paths": r.prune_paths,
                }
                for r in summary["roots"]
            ],
        }
        stream.write(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
        return 0

    def _fmt(n: int) -> str:
        return str(n) if raw_bytes else format_size(n, si=si)

    stream.write(f"Database:       {summary['db_path']}\n")
    stream.write(f"DB file size:   {_fmt(summary['db_file_size'])}\n")
    stream.write(
        f"SQLite:         {summary['sqlite_version']} "
        f"(schema v{summary['schema_version']}, FTS5 trigram: "
        f"{'enabled' if summary['fts5_trigram'] else 'unavailable'})\n"
    )
    if summary["updated_at_ns"]:
        stream.write(
            f"Last updated:   {format_mtime_ns(summary['updated_at_ns'], 'compact')}\n"
        )
    stream.write(
        f"Total entries:  {format_count(summary['total_entries'])} "
        f"({format_count(summary['total_files'])} files, "
        f"{format_count(summary['total_dirs'])} dirs)\n"
    )

    roots = summary["roots"]
    stream.write(f"Indexed roots:  {len(roots)}\n")
    if roots:
        stream.write("\n")
        for r in roots:
            stream.write(f"  {r.path}\n")
            stream.write(
                f"    Disk usage:    {_fmt(r.total_size)}    "
                f"Apparent size: {_fmt(r.total_apparent_size)}\n"
            )
            stream.write(
                f"    Items:         {format_count(r.file_count)} files, "
                f"{format_count(r.dir_count)} dirs\n"
            )
            if r.deep_mtime_ns:
                stream.write(
                    f"    Deep mtime:    {format_mtime_ns(r.deep_mtime_ns, 'compact')}\n"
                )
            if r.last_scan_ns:
                stream.write(
                    f"    Last scan:     {format_mtime_ns(r.last_scan_ns, 'compact')} "
                    f"({r.last_duration_ms} ms)\n"
                )
            if r.one_file_system or r.prune_paths:
                opts = []
                if r.one_file_system:
                    opts.append("one-file-system")
                if r.prune_paths:
                    opts.append("prune=" + ",".join(r.prune_paths))
                stream.write(f"    Options:       {'; '.join(opts)}\n")

    return 0
