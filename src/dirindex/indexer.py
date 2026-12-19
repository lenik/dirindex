# Copyright (C) 2026 Lenik <dirindex@bodz.net>
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Incremental directory indexer utilizing mtime and rolling up directory statistics."""

from __future__ import annotations

import fnmatch
import json
import os
import stat
import sys
import time
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from .config import detect_mount_prunes, is_cachedir_tag_dir, parse_conf_file
from .db import DirIndexDB, FTYPE_DIR, mode_to_ftype
from .formatters import join_child_path, normalize_path

# Virtual filesystems auto-pruned when indexing '/' unless --no-default-prunes
DEFAULT_ROOT_PRUNES = (
    "/proc",
    "/sys",
    "/dev",
    "/run",
)

# Safety margin for filesystem timestamp granularity (1 second in ns)
_RACY_WINDOW_NS = 1_000_000_000


@dataclass
class IndexStats:
    root_path: str
    dirs_scanned: int = 0
    dirs_unchanged: int = 0
    dirs_skipped_fast: int = 0
    files_unchanged: int = 0
    added: int = 0
    updated: int = 0
    deleted: int = 0
    errors: int = 0
    duration_ms: int = 0


@dataclass
class _Agg:
    total_size: int
    total_apparent_size: int
    file_count: int
    dir_count: int
    deep_mtime_ns: int

    def as_tuple(self) -> Tuple[int, int, int, int, int]:
        return (
            self.total_size,
            self.total_apparent_size,
            self.file_count,
            self.dir_count,
            self.deep_mtime_ns,
        )


def _stat_disk_size(st: os.stat_result) -> int:
    blocks = getattr(st, "st_blocks", None)
    if blocks is not None:
        return int(blocks) * 512
    return int(st.st_size)


def load_system_config(conf_path: str = "/etc/dirindex.conf") -> Dict[str, str]:
    """Load optional key=value config file (similar to /etc/updatedb.conf)."""
    return parse_conf_file(conf_path)


class DirectoryIndexer:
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
            print(f"dirindex: warning: {msg}", file=sys.stderr)

    def index_path(self, target: str) -> IndexStats:
        """Index or incrementally update `target` directory."""
        root_path = normalize_path(target)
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

    def _rollup_ancestors(self, parent_id: Optional[int]) -> None:
        cur_id = parent_id
        while cur_id is not None:
            row = self.conn.execute(
                "SELECT parent_id, size, apparent_size, mtime_ns FROM entries WHERE id = ?",
                (cur_id,),
            ).fetchone()
            if row is None:
                break
            next_parent, own_size, own_app, own_mtime = row
            agg = self._recompute_dir_agg_sql(cur_id, own_size, own_app, own_mtime)
            self.conn.execute(
                """
                UPDATE entries
                SET total_size = ?, total_apparent_size = ?,
                    file_count = ?, dir_count = ?, deep_mtime_ns = ?
                WHERE id = ?
                """,
                (
                    agg.total_size,
                    agg.total_apparent_size,
                    agg.file_count,
                    agg.dir_count,
                    agg.deep_mtime_ns,
                    cur_id,
                ),
            )
            cur_id = next_parent

    # Raw row layout:
    # 0:id, 1:parent_id, 2:name, 3:is_dir, 4:ftype, 5:mode, 6:uid, 7:gid,
    # 8:dev, 9:ino, 10:nlink, 11:size, 12:apparent_size, 13:mtime_ns, 14:ctime_ns,
    # 15:total_size, 16:total_apparent_size, 17:file_count, 18:dir_count, 19:deep_mtime_ns
    _RAW_COLS = (
        "id, parent_id, name, is_dir, ftype, mode, uid, gid, "
        "dev, ino, nlink, size, apparent_size, mtime_ns, ctime_ns, "
        "total_size, total_apparent_size, file_count, dir_count, deep_mtime_ns"
    )

    def _fetch_entry_raw(self, entry_id: int) -> Optional[Tuple]:
        return self.conn.execute(
            f"SELECT {self._RAW_COLS} FROM entries WHERE id = ?", (entry_id,)
        ).fetchone()

    def _fetch_entry_by_path_raw(self, path: str) -> Optional[Tuple]:
        return self.conn.execute(
            f"SELECT {self._RAW_COLS} FROM entries WHERE path = ?", (path,)
        ).fetchone()

    def _fetch_children_raw(self, parent_id: int) -> Dict[str, Tuple]:
        rows = self.conn.execute(
            f"SELECT {self._RAW_COLS} FROM entries WHERE parent_id = ?", (parent_id,)
        ).fetchall()
        return {r[2]: r for r in rows}

    def _adopt_descendant_roots(
        self,
        *,
        root_path: str,
        root_st: os.stat_result,
        prunes: Set[str],
        descendant_roots: Sequence,
    ) -> Tuple[int, int, int]:
        """Reparent existing descendant roots under a new ancestor root without touching FTS5."""
        if self.progress is not None:
            names = ", ".join(r.path for r in descendant_roots[:3])
            if len(descendant_roots) > 3:
                names += f", +{len(descendant_roots) - 3} more"
            self._report_phase(f"adopting existing root(s): {names}")

        last_scan_ns = min((r.last_scan_ns for r in descendant_roots), default=0)
        cur = self.conn.execute(
            """
            INSERT INTO roots(path, entry_id, last_scan_ns, last_duration_ms, prune_paths, one_file_system)
            VALUES (?, NULL, ?, 0, ?, ?)
            """,
            (root_path, last_scan_ns, json.dumps(sorted(prunes)), int(self.one_file_system)),
        )
        new_root_id = int(cur.lastrowid)

        # Insert placeholder entry for root_path with mtime_ns=0 so _update_existing_dir
        # always runs scandir() on newly created ancestor directories to discover siblings.
        def _insert_placeholder_dir(parent_id: Optional[int], dpath: str, st: os.stat_result) -> int:
            dname = "/" if dpath == "/" else os.path.basename(dpath)
            own_size = _stat_disk_size(st)
            own_app = int(st.st_size)
            cur_e = self.conn.execute(
                """
                INSERT INTO entries (
                    parent_id, root_id, name, path, is_dir, ftype,
                    mode, uid, gid, dev, ino, nlink,
                    size, apparent_size, mtime_ns, ctime_ns,
                    total_size, total_apparent_size, file_count, dir_count, deep_mtime_ns
                ) VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?, ?, 0, 0, 0)
                """,
                (
                    parent_id,
                    new_root_id,
                    dname,
                    dpath,
                    FTYPE_DIR,
                    st.st_mode,
                    st.st_uid,
                    st.st_gid,
                    st.st_dev,
                    st.st_ino,
                    st.st_nlink,
                    own_size,
                    own_app,
                    own_size,
                    own_app,
                ),
            )
            return int(cur_e.lastrowid)

        root_entry_id = _insert_placeholder_dir(None, root_path, root_st)
        self.conn.execute(
            "UPDATE roots SET entry_id = ? WHERE id = ?", (root_entry_id, new_root_id)
        )

        path_to_id: Dict[str, int] = {root_path: root_entry_id}

        def _ensure_chain(target_dir: str) -> int:
            if target_dir in path_to_id:
                return path_to_id[target_dir]
            existing_row = self.conn.execute(
                "SELECT id FROM entries WHERE path = ?", (target_dir,)
            ).fetchone()
            if existing_row is not None:
                path_to_id[target_dir] = int(existing_row[0])
                return path_to_id[target_dir]
            parent_dir = os.path.dirname(target_dir)
            parent_id = _ensure_chain(parent_dir)
            st = os.lstat(target_dir)
            eid = _insert_placeholder_dir(parent_id, target_dir, st)
            path_to_id[target_dir] = eid
            return eid

        for cr in sorted(descendant_roots, key=lambda r: len(r.path)):
            if cr.entry_id is None:
                self.conn.execute("DELETE FROM roots WHERE id = ?", (cr.id,))
                continue
            parent_dir = os.path.dirname(cr.path)
            parent_id = _ensure_chain(parent_dir)
            # Reassign root_id & parent_id without touching name/path -> zero FTS5 triggers!
            self.conn.execute(
                "UPDATE entries SET root_id = ? WHERE root_id = ?",
                (new_root_id, cr.id),
            )
            self.conn.execute(
                "UPDATE entries SET parent_id = ? WHERE id = ?",
                (parent_id, cr.entry_id),
            )
            self.conn.execute("DELETE FROM roots WHERE id = ?", (cr.id,))
            path_to_id[cr.path] = cr.entry_id

        return new_root_id, root_entry_id, last_scan_ns

    def _preload_dir_children(self, root_id: int) -> None:
        """Load all directory rows for a root in one sequential scan for fast mtime-skip."""
        cache: Dict[int, List[Tuple]] = {}
        cur = self.conn.execute(
            f"SELECT {self._RAW_COLS} FROM entries WHERE root_id = ? AND is_dir = 1",
            (root_id,),
        )
        for row in cur:
            pid = row[1]
            if pid is not None:
                cache.setdefault(pid, []).append(row)
        self._dir_children_cache = cache

    def _fetch_child_dirs_raw(self, parent_id: int) -> List[Tuple]:
        if self._dir_children_cache is not None:
            return self._dir_children_cache.get(parent_id, [])
        return self.conn.execute(
            f"SELECT {self._RAW_COLS} FROM entries WHERE parent_id = ? AND is_dir = 1",
            (parent_id,),
        ).fetchall()

    def _recompute_dir_agg_sql(
        self, dir_id: int, own_size: int, own_app: int, own_mtime: int
    ) -> _Agg:
        row = self.conn.execute(
            """
            SELECT COALESCE(SUM(total_size), 0),
                   COALESCE(SUM(total_apparent_size), 0),
                   COALESCE(SUM(CASE WHEN is_dir = 0 THEN 1 ELSE file_count END), 0),
                   COALESCE(SUM(CASE WHEN is_dir = 1 THEN 1 + dir_count ELSE 0 END), 0),
                   COALESCE(MAX(deep_mtime_ns), 0)
            FROM entries
            WHERE parent_id = ?
            """,
            (dir_id,),
        ).fetchone()
        return _Agg(
            total_size=own_size + row[0],
            total_apparent_size=own_app + row[1],
            file_count=row[2],
            dir_count=row[3],
            deep_mtime_ns=max(own_mtime, row[4]),
        )

    def _insert_entry(
        self,
        *,
        parent_id: Optional[int],
        root_id: int,
        name: str,
        path: str,
        is_dir: int,
        ftype: int,
        st: os.stat_result,
        size: int,
        apparent_size: int,
        agg: _Agg,
    ) -> int:
        cur = self.conn.execute(
            """
            INSERT INTO entries (
                parent_id, root_id, name, path, is_dir, ftype,
                mode, uid, gid, dev, ino, nlink,
                size, apparent_size, mtime_ns, ctime_ns,
                total_size, total_apparent_size, file_count, dir_count, deep_mtime_ns
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                parent_id,
                root_id,
                name,
                path,
                is_dir,
                ftype,
                st.st_mode,
                st.st_uid,
                st.st_gid,
                st.st_dev,
                st.st_ino,
                st.st_nlink,
                size,
                apparent_size,
                st.st_mtime_ns,
                st.st_ctime_ns,
                agg.total_size,
                agg.total_apparent_size,
                agg.file_count,
                agg.dir_count,
                agg.deep_mtime_ns,
            ),
        )
        return int(cur.lastrowid)

    def _update_entry_row(
        self,
        entry_id: int,
        ftype: int,
        st: os.stat_result,
        size: int,
        apparent_size: int,
        agg: _Agg,
    ) -> None:
        self.conn.execute(
            """
            UPDATE entries
            SET ftype = ?, mode = ?, uid = ?, gid = ?, dev = ?, ino = ?, nlink = ?,
                size = ?, apparent_size = ?, mtime_ns = ?, ctime_ns = ?,
                total_size = ?, total_apparent_size = ?,
                file_count = ?, dir_count = ?, deep_mtime_ns = ?
            WHERE id = ?
            """,
            (
                ftype,
                st.st_mode,
                st.st_uid,
                st.st_gid,
                st.st_dev,
                st.st_ino,
                st.st_nlink,
                size,
                apparent_size,
                st.st_mtime_ns,
                st.st_ctime_ns,
                agg.total_size,
                agg.total_apparent_size,
                agg.file_count,
                agg.dir_count,
                agg.deep_mtime_ns,
                entry_id,
            ),
        )

    def _index_new_dir(
        self,
        *,
        parent_id: Optional[int],
        root_id: int,
        name: str,
        dir_path: str,
        st: os.stat_result,
        root_dev: int,
        prunes: Set[str],
        stats: IndexStats,
    ) -> Tuple[int, _Agg]:
        own_size = _stat_disk_size(st)
        own_app = int(st.st_size)
        own_mtime = st.st_mtime_ns

        placeholder = _Agg(own_size, own_app, 0, 0, own_mtime)
        dir_id = self._insert_entry(
            parent_id=parent_id,
            root_id=root_id,
            name=name,
            path=dir_path,
            is_dir=1,
            ftype=FTYPE_DIR,
            st=st,
            size=own_size,
            apparent_size=own_app,
            agg=placeholder,
        )
        stats.added += 1
        stats.dirs_scanned += 1
        if self.progress is not None:
            self.progress.tick(stats, dir_path)

        total_size = own_size
        total_app = own_app
        file_count = 0
        dir_count = 0
        deep_mtime = own_mtime

        try:
            it = os.scandir(dir_path)
        except OSError as exc:
            stats.errors += 1
            self._log_warn(f"{dir_path}: {exc}")
            return dir_id, placeholder

        file_batch: List[Tuple] = []
        with it:
            for dent in it:
                cname = dent.name
                cpath = join_child_path(dir_path, cname)
                if self._is_excluded(cname, cpath, prunes):
                    continue
                try:
                    cst = dent.stat(follow_symlinks=False)
                except OSError as exc:
                    stats.errors += 1
                    self._log_warn(f"{cpath}: {exc}")
                    continue

                if self.one_file_system and cst.st_dev != root_dev:
                    continue

                if stat.S_ISDIR(cst.st_mode):
                    if self.exclude_caches and is_cachedir_tag_dir(cpath):
                        continue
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
                    file_batch.append(
                        (
                            dir_id,
                            root_id,
                            cname,
                            cpath,
                            0,
                            cftype,
                            cst.st_mode,
                            cst.st_uid,
                            cst.st_gid,
                            cst.st_dev,
                            cst.st_ino,
                            cst.st_nlink,
                            csize,
                            capp,
                            cmtime,
                            cst.st_ctime_ns,
                            csize,
                            capp,
                            0,
                            0,
                            cmtime,
                        )
                    )
                    stats.added += 1
                    total_size += csize
                    total_app += capp
                    file_count += 1
                    if cmtime > deep_mtime:
                        deep_mtime = cmtime

        if file_batch:
            self.conn.executemany(
                """
                INSERT INTO entries (
                    parent_id, root_id, name, path, is_dir, ftype,
                    mode, uid, gid, dev, ino, nlink,
                    size, apparent_size, mtime_ns, ctime_ns,
                    total_size, total_apparent_size, file_count, dir_count, deep_mtime_ns
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                file_batch,
            )

        agg = _Agg(total_size, total_app, file_count, dir_count, deep_mtime)
        if agg.as_tuple() != placeholder.as_tuple():
            self.conn.execute(
                """
                UPDATE entries
                SET total_size = ?, total_apparent_size = ?,
                    file_count = ?, dir_count = ?, deep_mtime_ns = ?
                WHERE id = ?
                """,
                (
                    agg.total_size,
                    agg.total_apparent_size,
                    agg.file_count,
                    agg.dir_count,
                    agg.deep_mtime_ns,
                    dir_id,
                ),
            )
        return dir_id, agg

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
