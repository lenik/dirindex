# Copyright (C) 2026 Lenik <dirindex@bodz.net>
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Incremental directory indexer utilizing mtime and rolling up directory statistics."""

from __future__ import annotations

import fnmatch
import json
import os
import sqlite3
import stat
import sys
import time
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from .config import detect_mount_prunes, is_cachedir_tag_dir, parse_conf_file
from .db import DirIndexDB, FTYPE_DIR, mode_to_ftype
from .formatters import join_child_path, normalize_path
from .indexer_ops import (
    IndexStats,
    IndexerSqlMixin,
    _Agg,
    _has_surrogates,
    _safe_display_path,
    _stat_disk_size,
)

# Virtual filesystems auto-pruned when indexing '/' unless --no-default-prunes
DEFAULT_ROOT_PRUNES = (
    "/proc",
    "/sys",
    "/dev",
    "/run",
)

# Safety margin for filesystem timestamp granularity (1 second in ns)
_RACY_WINDOW_NS = 1_000_000_000


def load_system_config(conf_path: str = "/etc/dirindex.conf") -> Dict[str, str]:
    """Load optional key=value config file (similar to /etc/updatedb.conf)."""
    return parse_conf_file(conf_path)


class DirectoryIndexer(IndexerSqlMixin):
    """Incrementally scans a directory tree into a DirIndexDB."""

    def __init__(
        self,
        db: DirIndexDB,
        *,
        one_file_system: bool = False,
        exclude_patterns: Sequence[str] = (),
        prune_paths: Sequence[str] = (),
        prune_fs: Sequence[str] = (),
        prune_bind_mounts: bool = False,
        exclude_caches: bool = False,
        default_prunes: bool = True,
        fast_mtime_skip: bool = True,
        full_rescan: bool = False,
        verbose: int = 0,
        quiet: bool = False,
        progress: Optional[Any] = None,
    ) -> None:
        self.db = db
        self.conn = db.conn
        self.one_file_system = one_file_system
        self.exclude_patterns = list(exclude_patterns)
        self.explicit_prunes: Set[str] = {normalize_path(p) for p in prune_paths if p}
        self.prune_fs = list(prune_fs)
        self.prune_bind_mounts = prune_bind_mounts
        self.exclude_caches = exclude_caches
        self.default_prunes = default_prunes
        self.fast_mtime_skip = fast_mtime_skip
        self.full_rescan = full_rescan
        self.verbose = verbose
        self.quiet = quiet
        # Optional ProgressReporter (see progress.py); called once per visited directory.
        self.progress = progress
        # Preloaded parent_id -> [dir_row, ...] cache for O(1) mtime-skip traversal.
        self._dir_children_cache: Optional[Dict[int, List[Tuple]]] = None

    def _effective_prunes(self, root_path: str) -> Set[str]:
        prunes = set(self.explicit_prunes)
        if self.default_prunes and root_path == "/":
            prunes.update(DEFAULT_ROOT_PRUNES)
        if self.prune_fs or self.prune_bind_mounts:
            prunes.update(
                detect_mount_prunes(
                    prunefs=self.prune_fs,
                    prune_bind_mounts=self.prune_bind_mounts,
                )
            )
        # Never prune the target root itself or any ancestor of the target root
        prunes.discard(root_path)
        anc = os.path.dirname(root_path)
        while anc and anc != root_path:
            prunes.discard(anc)
            nxt = os.path.dirname(anc)
            if nxt == anc:
                break
            anc = nxt
        return prunes

    def _is_excluded(self, name: str, full_path: str, prunes: Set[str]) -> bool:
        if full_path in prunes:
            return True
        for pat in self.exclude_patterns:
            if "/" in pat:
                if fnmatch.fnmatch(full_path, pat):
                    return True
            else:
                if fnmatch.fnmatch(name, pat):
                    return True
        return False

    def _report_phase(self, msg: str) -> None:
        if self.progress is not None and hasattr(self.progress, "phase"):
            self.progress.phase(msg)

    def _log_warn(self, msg: str) -> None:
        if not self.quiet:
            if self.progress is not None and hasattr(self.progress, "finish"):
                self.progress.finish()
            safe = _safe_display_path(msg)
            print(f"dirindex: warning: {safe}", file=sys.stderr)

    def index_path(self, target: str) -> IndexStats:
        """Index or incrementally update `target` directory."""
        root_path = normalize_path(target)
        if _has_surrogates(root_path):
            raise ValueError(f"Invalid UTF-8 path: {_safe_display_path(root_path)}")
        if not os.path.isdir(root_path):
            raise NotADirectoryError(f"Not a directory: {target}")

        start_wall_ns = time.time_ns()
        start_mono = time.monotonic()
        stats = IndexStats(root_path=root_path)

        root_st = os.lstat(root_path)
        root_dev = root_st.st_dev
        prunes = self._effective_prunes(root_path)

        enclosing = self.db.find_enclosing_root(root_path)

        with self.conn:
            if enclosing is not None and enclosing.path != root_path:
                # Updating a subtree inside an already indexed ancestor root!
                self._update_subtree_in_root(
                    enclosing.id,
                    enclosing.last_scan_ns,
                    root_path,
                    root_st,
                    root_dev,
                    prunes,
                    stats,
                )
            else:
                # Adopt any narrower descendant roots that this root now supersedes
                # instead of deleting millions of FTS5 rows only to re-index them.
                prefix = "/" if root_path == "/" else root_path + "/"
                descendant_roots = [
                    existing
                    for existing in self.db.get_roots()
                    if existing.path != root_path and existing.path.startswith(prefix)
                ]

                if enclosing is not None and enclosing.path == root_path:
                    root_id = enclosing.id
                    last_scan_ns = 0 if self.full_rescan else enclosing.last_scan_ns
                    existing_root_entry_id = enclosing.entry_id
                elif descendant_roots:
                    root_id, existing_root_entry_id, last_scan_ns = self._adopt_descendant_roots(
                        root_path=root_path,
                        root_st=root_st,
                        prunes=prunes,
                        descendant_roots=descendant_roots,
                    )
                    if self.full_rescan:
                        last_scan_ns = 0
                else:
                    cur = self.conn.execute(
                        """
                        INSERT INTO roots(path, entry_id, last_scan_ns, last_duration_ms, prune_paths, one_file_system)
                        VALUES (?, NULL, 0, 0, ?, ?)
                        """,
                        (root_path, json.dumps(sorted(prunes)), int(self.one_file_system)),
                    )
                    root_id = int(cur.lastrowid)
                    last_scan_ns = 0
                    existing_root_entry_id = None

                if existing_root_entry_id is not None:
                    row = self._fetch_entry_raw(existing_root_entry_id)
                else:
                    row = None

                if row is None:
                    self._report_phase(f"scanning {root_path}")
                    entry_id, _agg = self._index_new_dir(
                        parent_id=None,
                        root_id=root_id,
                        name="/" if root_path == "/" else os.path.basename(root_path),
                        dir_path=root_path,
                        st=root_st,
                        root_dev=root_dev,
                        prunes=prunes,
                        stats=stats,
                    )
                    self.conn.execute(
                        "UPDATE roots SET entry_id = ? WHERE id = ?", (entry_id, root_id)
                    )
                else:
                    if self.fast_mtime_skip and not self.full_rescan:
                        self._report_phase(f"loading directory cache for {root_path}")
                        self._preload_dir_children(root_id)
                    try:
                        self._update_existing_dir(
                            existing_row=row,
                            root_id=root_id,
                            dir_path=root_path,
                            st=root_st,
                            root_dev=root_dev,
                            last_scan_ns=last_scan_ns,
                            prunes=prunes,
                            stats=stats,
                        )
                    finally:
                        self._dir_children_cache = None

                elapsed_ms = int((time.monotonic() - start_mono) * 1000)
                self.conn.execute(
                    """
                    UPDATE roots
                    SET last_scan_ns = ?, last_duration_ms = ?, prune_paths = ?, one_file_system = ?
                    WHERE id = ?
                    """,
                    (
                        start_wall_ns,
                        elapsed_ms,
                        json.dumps(sorted(prunes)),
                        int(self.one_file_system),
                        root_id,
                    ),
                )

            now_ns = time.time_ns()
            self.db.set_meta("updated_at_ns", str(now_ns))

        stats.duration_ms = int((time.monotonic() - start_mono) * 1000)
        return stats

    def _update_subtree_in_root(
        self,
        root_id: int,
        last_scan_ns: int,
        target_path: str,
        target_st: os.stat_result,
        root_dev: int,
        prunes: Set[str],
        stats: IndexStats,
    ) -> None:
        # Walk up to find the deepest existing entry if target_path itself is brand new
        cur_path = target_path
        row = self._fetch_entry_by_path_raw(cur_path)
        while row is None:
            parent_path = os.path.dirname(cur_path)
            if parent_path == cur_path:
                break
            cur_path = parent_path
            row = self._fetch_entry_by_path_raw(cur_path)

        if row is None:
            return

        if cur_path != target_path:
            target_st = os.lstat(cur_path)

        _agg, changed = self._update_existing_dir(
            existing_row=row,
            root_id=root_id,
            dir_path=cur_path,
            st=target_st,
            root_dev=root_dev,
            last_scan_ns=0 if self.full_rescan else last_scan_ns,
            prunes=prunes,
            stats=stats,
        )
        if changed:
            self._rollup_ancestors(row[1])  # row[1] is parent_id

    def _update_existing_dir(
        self,
        *,
        existing_row: Tuple,
        root_id: int,
        dir_path: str,
        st: os.stat_result,
        root_dev: int,
        last_scan_ns: int,
        prunes: Set[str],
        stats: IndexStats,
    ) -> Tuple[_Agg, bool]:
        dir_id = existing_row[0]
        own_size = _stat_disk_size(st)
        own_app = int(st.st_size)
        own_mtime = st.st_mtime_ns
        own_ctime = st.st_ctime_ns
        if self.progress is not None:
            self.progress.tick(stats, dir_path)

        old_agg = _Agg(
            existing_row[15],
            existing_row[16],
            existing_row[17],
            existing_row[18],
            existing_row[19],
        )

        own_changed = (
            self.full_rescan
            or st.st_mode != existing_row[5]
            or st.st_uid != existing_row[6]
            or st.st_gid != existing_row[7]
            or st.st_dev != existing_row[8]
            or st.st_ino != existing_row[9]
            or st.st_nlink != existing_row[10]
            or own_size != existing_row[11]
            or own_app != existing_row[12]
            or own_mtime != existing_row[13]
            or own_ctime != existing_row[14]
        )

        # Fast mtime-skip path: when directory mtime & ctime are unchanged (and outside
        # the racy-clean window), skip scandir() and only recurse into known DB subdirs.
        if (
            self.fast_mtime_skip
            and not own_changed
            and last_scan_ns > 0
            and own_mtime < last_scan_ns - _RACY_WINDOW_NS
            and own_ctime < last_scan_ns - _RACY_WINDOW_NS
        ):
            child_dirs = self._fetch_child_dirs_raw(dir_id)
            fallback_needed = False
            any_sub_changed = False
            for crow in child_dirs:
                cpath = join_child_path(dir_path, crow[2])
                if self._is_excluded(crow[2], cpath, prunes):
                    fallback_needed = True
                    break
                try:
                    cst = os.lstat(cpath)
                except OSError:
                    fallback_needed = True
                    break
                if not stat.S_ISDIR(cst.st_mode):
                    fallback_needed = True
                    break
                if self.one_file_system and cst.st_dev != root_dev:
                    fallback_needed = True
                    break
                _cagg, cchanged = self._update_existing_dir(
                    existing_row=crow,
                    root_id=root_id,
                    dir_path=cpath,
                    st=cst,
                    root_dev=root_dev,
                    last_scan_ns=last_scan_ns,
                    prunes=prunes,
                    stats=stats,
                )
                if cchanged:
                    any_sub_changed = True

            if not fallback_needed:
                stats.dirs_skipped_fast += 1
                if not any_sub_changed:
                    stats.dirs_unchanged += 1
                    return old_agg, False
                new_agg = self._recompute_dir_agg_sql(dir_id, own_size, own_app, own_mtime)
                if new_agg.as_tuple() != old_agg.as_tuple():
                    self.conn.execute(
                        """
                        UPDATE entries
                        SET total_size = ?, total_apparent_size = ?,
                            file_count = ?, dir_count = ?, deep_mtime_ns = ?
                        WHERE id = ?
                        """,
                        (
                            new_agg.total_size,
                            new_agg.total_apparent_size,
                            new_agg.file_count,
                            new_agg.dir_count,
                            new_agg.deep_mtime_ns,
                            dir_id,
                        ),
                    )
                    return new_agg, True
                return old_agg, False

        # Standard incremental path: scandir + lstat, writing ONLY changed entries to SQLite.
        stats.dirs_scanned += 1
        db_children = self._fetch_children_raw(dir_id)
        seen_names: Set[str] = set()

        total_size = own_size
        total_app = own_app
        file_count = 0
        dir_count = 0
        deep_mtime = own_mtime
        any_child_changed = False

        try:
            it = os.scandir(dir_path)
        except OSError as exc:
            stats.errors += 1
            self._log_warn(f"{dir_path}: {exc}")
            return old_agg, False

        with it:
            for dent in it:
                cname = dent.name
                cpath = join_child_path(dir_path, cname)
                if self._is_excluded(cname, cpath, prunes):
                    continue
                if _has_surrogates(cname) or _has_surrogates(cpath):
                    stats.errors += 1
                    self._log_warn(
                        f"{_safe_display_path(cpath)}: invalid UTF-8 filename (skipped)"
                    )
                    continue
                try:
                    cst = dent.stat(follow_symlinks=False)
                except OSError as exc:
                    stats.errors += 1
                    self._log_warn(f"{cpath}: {exc}")
                    continue

                if self.one_file_system and cst.st_dev != root_dev:
                    continue

                seen_names.add(cname)
                new_is_dir = stat.S_ISDIR(cst.st_mode)
                if new_is_dir and self.exclude_caches and is_cachedir_tag_dir(cpath):
                    seen_names.discard(cname)
                    continue
                old_child = db_children.get(cname)

                if old_child is not None and bool(old_child[3]) != new_is_dir:
                    # Type flipped between dir and non-dir; delete old subtree first
                    stats.deleted += self.db.delete_subtree(old_child[0])
                    old_child = None
                    any_child_changed = True

                if old_child is not None:
                    if new_is_dir:
                        cagg, cchanged = self._update_existing_dir(
                            existing_row=old_child,
                            root_id=root_id,
                            dir_path=cpath,
                            st=cst,
                            root_dev=root_dev,
                            last_scan_ns=last_scan_ns,
                            prunes=prunes,
                            stats=stats,
                        )
                        if cchanged:
                            any_child_changed = True
                        total_size += cagg.total_size
                        total_app += cagg.total_apparent_size
                        file_count += cagg.file_count
                        dir_count += 1 + cagg.dir_count
                        if cagg.deep_mtime_ns > deep_mtime:
                            deep_mtime = cagg.deep_mtime_ns
                    else:
                        csize = _stat_disk_size(cst)
                        capp = int(cst.st_size)
                        cmtime = cst.st_mtime_ns
                        cctime = cst.st_ctime_ns
                        file_changed = (
                            self.full_rescan
                            or cmtime != old_child[13]
                            or cctime != old_child[14]
                            or csize != old_child[11]
                            or capp != old_child[12]
                            or cst.st_mode != old_child[5]
                            or cst.st_uid != old_child[6]
                            or cst.st_gid != old_child[7]
                            or cst.st_dev != old_child[8]
                            or cst.st_ino != old_child[9]
                            or cst.st_nlink != old_child[10]
                        )
                        if file_changed:
                            cftype = mode_to_ftype(cst.st_mode)
                            cagg = _Agg(csize, capp, 0, 0, cmtime)
                            self._update_entry_row(
                                old_child[0], cftype, cst, csize, capp, cagg
                            )
                            stats.updated += 1
                            any_child_changed = True
                        else:
                            stats.files_unchanged += 1
                        total_size += csize
                        total_app += capp
                        file_count += 1
                        if cmtime > deep_mtime:
                            deep_mtime = cmtime
                else:
                    any_child_changed = True
                    if new_is_dir:
                        _cid, cagg = self._index_new_dir(
                            parent_id=dir_id,
                            root_id=root_id,
                            name=cname,
                            dir_path=cpath,
                            st=cst,
                            root_dev=root_dev,
                            prunes=prunes,
                            stats=stats,
                        )
                        total_size += cagg.total_size
                        total_app += cagg.total_apparent_size
                        file_count += cagg.file_count
                        dir_count += 1 + cagg.dir_count
                        if cagg.deep_mtime_ns > deep_mtime:
                            deep_mtime = cagg.deep_mtime_ns
                    else:
                        csize = _stat_disk_size(cst)
                        capp = int(cst.st_size)
                        cmtime = cst.st_mtime_ns
                        cftype = mode_to_ftype(cst.st_mode)
                        cagg = _Agg(csize, capp, 0, 0, cmtime)
                        try:
                            self._insert_entry(
                                parent_id=dir_id,
                                root_id=root_id,
                                name=cname,
                                path=cpath,
                                is_dir=0,
                                ftype=cftype,
                                st=cst,
                                size=csize,
                                apparent_size=capp,
                                agg=cagg,
                            )
                        except (UnicodeError, sqlite3.Error) as exc:
                            stats.errors += 1
                            self._log_warn(f"{_safe_display_path(cpath)}: {exc} (skipped)")
                            continue
                        stats.added += 1
                        total_size += csize
                        total_app += capp
                        file_count += 1
                        if cmtime > deep_mtime:
                            deep_mtime = cmtime

        # Remove entries that disappeared or became excluded/pruned
        for cname, old_child in db_children.items():
            if cname not in seen_names:
                stats.deleted += self.db.delete_subtree(old_child[0])
                any_child_changed = True

        new_agg = _Agg(total_size, total_app, file_count, dir_count, deep_mtime)
        agg_changed = new_agg.as_tuple() != old_agg.as_tuple()

        if own_changed or agg_changed:
            self._update_entry_row(dir_id, FTYPE_DIR, st, own_size, own_app, new_agg)
            if own_changed:
                stats.updated += 1
            return new_agg, True

        if not any_child_changed:
            stats.dirs_unchanged += 1
            return old_agg, False

        return new_agg, True
