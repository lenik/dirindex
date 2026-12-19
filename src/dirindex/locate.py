# Copyright (C) 2026 Lenik <dirindex@bodz.net>
# SPDX-License-Identifier: AGPL-3.0-or-later

"""plocate-style file search backed by directory-level SQLite FTS5 trigram index."""

from __future__ import annotations

import fnmatch
import os
import re
import sys
from typing import Iterator, List, Optional, Sequence, TextIO

from .db import (
    DirIndexDB,
    Entry,
    FTYPE_DIR,
    FTYPE_REG,
    FTYPE_SYMLINK,
    _DIR_COLS_D_WITH_BLOB,
    _dir_row_to_entry,
    unpack_dir_file_entries,
)
from .formatters import format_mtime_ns, format_size, normalize_path

_GLOB_CHARS = set("*?[")


def _has_glob(pattern: str) -> bool:
    return any(ch in _GLOB_CHARS for ch in pattern)


def extract_glob_literals(pattern: str) -> List[str]:
    """Extract maximal literal substrings of length >= 3 from a glob pattern."""
    literals: List[str] = []
    buf: List[str] = []
    i = 0
    n = len(pattern)
    while i < n:
        ch = pattern[i]
        if ch in ("*", "?"):
            if len(buf) >= 3:
                literals.append("".join(buf))
            buf.clear()
            i += 1
        elif ch == "[":
            if len(buf) >= 3:
                literals.append("".join(buf))
            buf.clear()
            j = i + 1
            if j < n and pattern[j] in ("!", "^"):
                j += 1
            if j < n and pattern[j] == "]":
                j += 1
            while j < n and pattern[j] != "]":
                j += 1
            i = j + 1 if j < n else n
        else:
            buf.append(ch)
            i += 1
    if len(buf) >= 3:
        literals.append("".join(buf))
    return literals


def extract_regex_literals(pattern: str) -> List[str]:
    """Conservatively extract required literal runs (>= 3 chars) from a regex.

    Returns an empty list if alternation is present so we never miss matches.
    """
    i = 0
    n = len(pattern)
    while i < n:
        if pattern[i] == "\\":
            i += 2
            continue
        if pattern[i] == "|":
            return []
        i += 1

    literals: List[str] = []
    buf: List[str] = []
    depth = 0
    i = 0
    _META = set(".^$*+?{}[]()\\|")
    _QUANT = set("*?{")

    while i < n:
        ch = pattern[i]
        if ch == "\\":
            if i + 1 < n:
                nxt = pattern[i + 1]
                if nxt not in "dDsSwWbBAZz0123456789" and depth == 0:
                    if i + 2 < n and pattern[i + 2] in _QUANT:
                        if len(buf) >= 3:
                            literals.append("".join(buf))
                        buf.clear()
                    else:
                        buf.append(nxt)
                else:
                    if len(buf) >= 3:
                        literals.append("".join(buf))
                    buf.clear()
                i += 2
                continue
            i += 1
            continue

        if ch == "[":
            if len(buf) >= 3:
                literals.append("".join(buf))
            buf.clear()
            j = i + 1
            if j < n and pattern[j] == "^":
                j += 1
            if j < n and pattern[j] == "]":
                j += 1
            while j < n and pattern[j] != "]":
                if pattern[j] == "\\" and j + 1 < n:
                    j += 2
                else:
                    j += 1
            i = j + 1 if j < n else n
            continue

        if ch == "(":
            if len(buf) >= 3:
                literals.append("".join(buf))
            buf.clear()
            depth += 1
            i += 1
            continue

        if ch == ")":
            if len(buf) >= 3:
                literals.append("".join(buf))
            buf.clear()
            depth = max(0, depth - 1)
            i += 1
            continue

        if depth > 0 or ch in _META:
            if len(buf) >= 3:
                literals.append("".join(buf))
            buf.clear()
            if ch == "{":
                j = pattern.find("}", i + 1)
                i = j + 1 if j != -1 else i + 1
            else:
                i += 1
            continue

        if i + 1 < n and pattern[i + 1] in _QUANT:
            if len(buf) >= 3:
                literals.append("".join(buf))
            buf.clear()
            i += 1
            continue

        buf.append(ch)
        i += 1

    if len(buf) >= 3:
        literals.append("".join(buf))
    return literals


def _literal_to_trigrams(lit: str) -> List[str]:
    """Split a literal on '/' and '\\n' and return all 3-char trigrams of each part.

    Splitting on '/' guarantees zero false negatives against directory-grouped FTS5
    documents (`dir_path + '\\n' + file_names`) where the last '/' between parent
    directory and filename is represented as a newline separator.
    """
    out: List[str] = []
    for part in lit.replace("\n", "/").split("/"):
        plen = len(part)
        if plen < 3:
            continue
        for i in range(plen - 2):
            out.append(part[i : i + 3])
    return out


def build_fts_query(
    patterns: Sequence[str],
    *,
    basename: bool = False,
    regex: bool = False,
) -> Optional[str]:
    """Build a `detail=none`-compatible FTS5 trigram AND expression, or None if not indexable."""
    del basename  # dirs_fts has a single column `txt` containing dir_path + child filenames
    terms: List[str] = []
    seen = set()

    for pat in patterns:
        if regex:
            lits = extract_regex_literals(pat)
        elif _has_glob(pat):
            lits = extract_glob_literals(pat)
        else:
            lits = [pat] if len(pat) >= 3 else []

        for lit in lits:
            for tri in _literal_to_trigrams(lit):
                key = tri.lower()
                if key in seen:
                    continue
                seen.add(key)
                escaped = tri.replace('"', '""')
                terms.append(f'"{escaped}"')

    if not terms:
        return None
    return " ".join(terms)


def _compile_matcher(pattern: str, *, ignore_case: bool, regex: bool):
    flags = re.IGNORECASE if ignore_case else 0
    if regex:
        rx = re.compile(pattern, flags)
        return lambda s: rx.search(s) is not None

    if _has_glob(pattern):
        rx = re.compile(fnmatch.translate(pattern), flags)
        return lambda s: rx.match(s) is not None

    if ignore_case:
        needle = pattern.lower()
        return lambda s: needle in s.lower()
    return lambda s: pattern in s


def locate_entries(
    db: DirIndexDB,
    patterns: Sequence[str],
    *,
    basename: bool = False,
    ignore_case: bool = False,
    regex: bool = False,
    limit: Optional[int] = None,
    existing_only: bool = False,
    file_type: Optional[str] = None,
    prefix: Optional[str] = None,
) -> Iterator[Entry]:
    """Yield matching Entry objects using the directory-level FTS5 trigram index."""
    if not patterns:
        return

    matchers = [_compile_matcher(p, ignore_case=ignore_case, regex=regex) for p in patterns]
    fts_expr = build_fts_query(patterns, basename=basename, regex=regex)

    ft: Optional[int] = None
    if file_type:
        tmap = {
            "f": FTYPE_REG,
            "file": FTYPE_REG,
            "d": FTYPE_DIR,
            "dir": FTYPE_DIR,
            "l": FTYPE_SYMLINK,
            "symlink": FTYPE_SYMLINK,
        }
        ft = tmap.get(file_type.lower())
        if ft is None:
            raise ValueError(f"Unknown file type filter: {file_type!r} (expected f, d, or l)")

    norm_prefix: Optional[str] = None
    prefix_slash: Optional[str] = None
    if prefix:
        norm_prefix = normalize_path(prefix)
        if norm_prefix != "/":
            prefix_slash = norm_prefix + "/"

    want_dirs = ft is None or ft == FTYPE_DIR
    want_files = ft is None or ft != FTYPE_DIR
    yielded = 0

    if fts_expr is not None:
        sql = (
            f"SELECT {_DIR_COLS_D_WITH_BLOB} FROM dirs d "
            f"JOIN dirs_fts f ON f.rowid = d.id "
            f"WHERE dirs_fts MATCH ?"
        )
        path_cache: dict = {}
        root_paths = db._root_entry_paths()
        cur = db.conn.execute(sql, (fts_expr,))
        for row in cur:
            dpath = db.get_dir_path(row[0], cache=path_cache, root_paths=root_paths)
            if dpath is None:
                continue
            if prefix_slash is not None and dpath != norm_prefix and not dpath.startswith(prefix_slash):
                continue

            if want_dirs:
                dir_entry = _dir_row_to_entry(row, dpath)
                target = dir_entry.name if basename else dir_entry.path
                if all(m(target) for m in matchers):
                    if not existing_only or os.path.lexists(dir_entry.path):
                        yield dir_entry
                        yielded += 1
                        if limit is not None and yielded >= limit:
                            return

            if want_files and row[19]:
                for fe in unpack_dir_file_entries(row, dpath):
                    if ft is not None and fe.ftype != ft:
                        continue
                    target = fe.name if basename else fe.path
                    if not all(m(target) for m in matchers):
                        continue
                    if existing_only and not os.path.lexists(fe.path):
                        continue
                    yield fe
                    yielded += 1
                    if limit is not None and yielded >= limit:
                        return
    else:
        # Fallback for short (<3 char) or alternation patterns: walk roots (or prefix subtree) via CTE.
        seeds: List[tuple] = []
        if norm_prefix is not None and norm_prefix != "/":
            pid = db.resolve_dir_id(norm_prefix)
            if pid is not None:
                seeds.append((pid, norm_prefix))
        else:
            for r in db.get_roots():
                if r.entry_id is not None:
                    seeds.append((r.entry_id, r.path))

        for seed_id, seed_path in seeds:
            sql = f"""
                WITH RECURSIVE tree(id, path) AS (
                    SELECT id, ? FROM dirs WHERE id = ?
                    UNION ALL
                    SELECT d.id,
                           CASE WHEN tree.path = '/' THEN '/' || d.name ELSE tree.path || '/' || d.name END
                    FROM dirs d JOIN tree ON d.parent_id = tree.id
                )
                SELECT {_DIR_COLS_D_WITH_BLOB}, tree.path
                FROM dirs d JOIN tree ON d.id = tree.id
            """
            for row in db.conn.execute(sql, (seed_path, seed_id)):
                dpath = row[-1]
                if want_dirs:
                    dir_entry = _dir_row_to_entry(row, dpath)
                    target = dir_entry.name if basename else dir_entry.path
                    if all(m(target) for m in matchers):
                        if not existing_only or os.path.lexists(dir_entry.path):
                            yield dir_entry
                            yielded += 1
                            if limit is not None and yielded >= limit:
                                return

                if want_files and row[19]:
                    for fe in unpack_dir_file_entries(row, dpath):
                        if ft is not None and fe.ftype != ft:
                            continue
                        target = fe.name if basename else fe.path
                        if not all(m(target) for m in matchers):
                            continue
                        if existing_only and not os.path.lexists(fe.path):
                            continue
                        yield fe
                        yielded += 1
                        if limit is not None and yielded >= limit:
                            return


def run_locate(
    db: DirIndexDB,
    patterns: Sequence[str],
    *,
    basename: bool = False,
    ignore_case: bool = False,
    regex: bool = False,
    count_only: bool = False,
    limit: Optional[int] = None,
    null_delim: bool = False,
    existing_only: bool = False,
    file_type: Optional[str] = None,
    long_format: bool = False,
    si: bool = False,
    prefix: Optional[str] = None,
    out: Optional[TextIO] = None,
) -> int:
    """Execute locate command and write formatted output. Returns exit code (0 if matches found, 1 if none)."""
    stream = out or sys.stdout
    delim = "\0" if null_delim else "\n"
    matches = 0

    for entry in locate_entries(
        db,
        patterns,
        basename=basename,
        ignore_case=ignore_case,
        regex=regex,
        limit=limit,
        existing_only=existing_only,
        file_type=file_type,
        prefix=prefix,
    ):
        matches += 1
        if count_only:
            continue
        if long_format:
            kind = "d" if entry.is_dir else ("l" if entry.ftype == FTYPE_SYMLINK else "-")
            sz = format_size(entry.total_size, si=si)
            app = format_size(entry.total_apparent_size, si=si)
            mt = format_mtime_ns(entry.deep_mtime_ns, "long-iso")
            stream.write(f"{kind} {sz:>10} ({app:>10}) {mt} {entry.path}{delim}")
        else:
            stream.write(f"{entry.path}{delim}")

    if count_only:
        stream.write(f"{matches}{delim}")

    return 0 if matches > 0 else 1
