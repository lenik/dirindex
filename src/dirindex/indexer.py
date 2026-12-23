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
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from .blob import FileRecord, pack_files_blob, unpack_files_blob
from .config import detect_mount_prunes, is_cachedir_tag_dir, parse_conf_file
from .db import DirIndexDB, mode_to_ftype
from .formatters import join_child_path, normalize_path
from .removable import detect_removable_mounts
from .indexer_ops import (
    IndexStats,
    IndexerSqlMixin,
    _Agg,
    _clamp_i64,
    _dir_stat_fields,
    _file_record_from_stat,
    _has_surrogates,
    _safe_display_path,
)
from .parallel import index_new_root_batched, update_existing_root_concurrent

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
    """Incrementally scans a directory tree into a DirIndexDB (schema v2)."""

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
        exclude_removable: bool = True,
        default_prunes: bool = True,
        fast_mtime_skip: bool = True,
        full_rescan: bool = False,
        jobs: int = 0,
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
        self.exclude_removable = exclude_removable
        self.default_prunes = default_prunes
        self.fast_mtime_skip = fast_mtime_skip
        self.full_rescan = full_rescan
        self.jobs = jobs
        self.verbose = verbose
        self.quiet = quiet
        self.progress = progress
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
        if self.exclude_removable:
            prunes.update(detect_removable_mounts())
        prunes.discard(root_path)
        anc = os.path.dirname(root_path)
        while anc and anc != root_path:
            prunes.discard(anc)
            nxt = os.path.dirname(anc)
            if nxt == anc:
                break
            anc = nxt
        # Exclude the active database file, its SQLite/lock sidecars, and any `.dirindex` metadata dir
        if getattr(self.db, "db_path", None) and self.db.db_path != ":memory:":
            db_real = normalize_path(self.db.db_path)
            for suffix in ("", "-wal", "-shm", "-journal", ".lock"):
                p = db_real + suffix
                if p != root_path:
                    prunes.add(p)
            db_parent = os.path.dirname(db_real)
            if (
                os.path.basename(db_parent) == ".dirindex"
                and db_parent != root_path
                and not root_path.startswith(db_parent + "/")
            ):
                prunes.add(db_parent)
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

                row = (
                    self._fetch_dir_raw(existing_root_entry_id)
                    if existing_root_entry_id is not None
                    else None
                )

                if row is None:
                    self._report_phase(f"scanning {root_path}")
                    entry_id = index_new_root_batched(
                        self,
                        root_id=root_id,
                        root_path=root_path,
                        root_st=root_st,
                        root_dev=root_dev,
                        prunes=prunes,
                        stats=stats,
                        jobs=self.jobs,
                    )
                    self.conn.execute(
                        "UPDATE roots SET entry_id = ? WHERE id = ?", (entry_id, root_id)
                    )
                else:
                    if self.fast_mtime_skip and not self.full_rescan:
                        self._report_phase(f"loading directory cache for {root_path}")
                        self._preload_dir_children(root_id)
                    try:
                        ran_concurrent = update_existing_root_concurrent(
                            self,
                            root_row=row,
                            root_id=root_id,
                            root_path=root_path,
                            root_st=root_st,
                            root_dev=root_dev,
                            last_scan_ns=last_scan_ns,
                            prunes=prunes,
                            stats=stats,
                            jobs=self.jobs,
                        )
                        if not ran_concurrent:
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

            self.db.set_meta("updated_at_ns", str(time.time_ns()))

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
        cur_path = target_path
        row = self._fetch_dir_by_path_raw(cur_path)
        while row is None:
            parent_path = os.path.dirname(cur_path)
            if parent_path == cur_path:
                break
            cur_path = parent_path
            row = self._fetch_dir_by_path_raw(cur_path)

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
        (
            own_mode, own_uid, own_gid, own_dev, own_ino, own_nlink,
            own_size, own_app, own_mtime, own_ctime,
        ) = _dir_stat_fields(st)
        if self.progress is not None:
            self.progress.tick(stats, dir_path)

        old_agg = _Agg(
            existing_row[13],
            existing_row[14],
            existing_row[15],
            existing_row[16],
            existing_row[17],
        )

        own_changed = (
            self.full_rescan
            or own_mode != existing_row[3]
            or own_uid != existing_row[4]
            or own_gid != existing_row[5]
            or own_dev != existing_row[6]
            or own_ino != existing_row[7]
            or own_nlink != existing_row[8]
            or own_size != existing_row[9]
            or own_app != existing_row[10]
            or own_mtime != existing_row[11]
            or own_ctime != existing_row[12]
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
                        UPDATE dirs
                        SET total_size = ?, total_apparent_size = ?,
                            file_count = ?, dir_count = ?, deep_mtime_ns = ?
                        WHERE id = ?
                        """,
                        (*new_agg.as_tuple(), dir_id),
                    )
                    return new_agg, True
                return old_agg, False

        # Standard incremental path: scandir + lstat, writing ONLY changed directories to SQLite.
        stats.dirs_scanned += 1
        db_child_dirs = self._fetch_child_dirs_map(dir_id)
        old_files_blob = self._fetch_dir_files_blob(dir_id)
        old_files: Dict[str, FileRecord] = {
            f.name: f
            for f in unpack_files_blob(
                existing_row[4],
                existing_row[5],
                existing_row[6],
                existing_row[11],
                old_files_blob,
            )
        }

        seen_dirs: Set[str] = set()
        seen_files: Set[str] = set()
        new_file_records: List[FileRecord] = []

        total_size = own_size
        total_app = own_app
        file_count = 0
        dir_count = 0
        deep_mtime = own_mtime

        df_size = 0
        df_app = 0
        df_cnt = 0
        df_mtime = 0

        any_child_changed = False
        files_changed = False
        file_names_changed = False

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

                new_is_dir = stat.S_ISDIR(cst.st_mode)
                if new_is_dir:
                    if self.exclude_caches and is_cachedir_tag_dir(cpath):
                        continue
                    seen_dirs.add(cname)
                    old_dir = db_child_dirs.get(cname)
                    if old_dir is not None:
                        cagg, cchanged = self._update_existing_dir(
                            existing_row=old_dir,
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
                    else:
                        any_child_changed = True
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
                    seen_files.add(cname)
                    if cname in db_child_dirs:
                        # Type flipped from directory to non-directory; delete old dir subtree.
                        stats.deleted += self.db.delete_subtree(db_child_dirs.pop(cname)[0])
                        any_child_changed = True

                    rec = _file_record_from_stat(cname, cst)
                    new_file_records.append(rec)
                    csize = rec.size
                    capp = rec.apparent_size
                    cmtime = rec.mtime_ns

                    old_f = old_files.get(cname)
                    if old_f is None:
                        stats.added += 1
                        files_changed = True
                        file_names_changed = True
                        any_child_changed = True
                    elif self.full_rescan or rec != old_f:
                        stats.updated += 1
                        files_changed = True
                        any_child_changed = True
                    else:
                        stats.files_unchanged += 1

                    df_size += csize
                    df_app += capp
                    df_cnt += 1
                    if cmtime > df_mtime:
                        df_mtime = cmtime
                    total_size += csize
                    total_app += capp
                    file_count += 1
                    if cmtime > deep_mtime:
                        deep_mtime = cmtime

        # Remove disappeared/excluded child directories
        for cname, old_dir in db_child_dirs.items():
            if cname not in seen_dirs:
                stats.deleted += self.db.delete_subtree(old_dir[0])
                any_child_changed = True

        # Account for disappeared/excluded direct files
        for cname in old_files:
            if cname not in seen_files:
                stats.deleted += 1
                files_changed = True
                file_names_changed = True
                any_child_changed = True

        new_agg = _Agg(
            _clamp_i64(total_size),
            _clamp_i64(total_app),
            _clamp_i64(file_count),
            _clamp_i64(dir_count),
            _clamp_i64(deep_mtime),
        )
        agg_changed = new_agg.as_tuple() != old_agg.as_tuple()

        # Re-pack files_blob if files changed OR if the directory delta seed changed.
        seed_changed = (
            own_uid != existing_row[4]
            or own_gid != existing_row[5]
            or own_dev != existing_row[6]
            or own_mtime != existing_row[11]
        )
        need_repack = files_changed or (seed_changed and bool(new_file_records))

        if own_changed or agg_changed or need_repack:
            new_blob = old_files_blob
            if need_repack:
                new_blob = pack_files_blob(
                    own_uid, own_gid, own_dev, own_mtime, new_file_records
                )
            self._update_dir_row(
                dir_id,
                st,
                own_size,
                own_app,
                new_agg,
                direct_stats=(
                    _clamp_i64(df_size),
                    _clamp_i64(df_app),
                    _clamp_i64(df_cnt),
                    _clamp_i64(df_mtime),
                ) if need_repack else None,
                files_blob_update=(need_repack, new_blob),
            )
            if file_names_changed:
                try:
                    self.db.fts_update(dir_id, dir_path, old_files_blob, dir_path, new_blob)
                except (UnicodeError, sqlite3.Error) as exc:
                    stats.errors += 1
                    self._log_warn(f"{_safe_display_path(dir_path)}: FTS update error: {exc}")
            if own_changed:
                stats.updated += 1
            return new_agg, True

        if not any_child_changed:
            stats.dirs_unchanged += 1
            return old_agg, False

        return new_agg, True
