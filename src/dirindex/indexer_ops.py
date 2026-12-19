# Copyright (C) 2026 Lenik <dirindex@bodz.net>
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Low-level SQLite row operations and descendant-root adoption helpers for DirectoryIndexer."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Set, Tuple

from .config import is_cachedir_tag_dir
from .db import FTYPE_DIR, mode_to_ftype
from .formatters import join_child_path


def _has_surrogates(s: str) -> bool:
    """Fast check for lone UTF-16 surrogates produced by OS surrogateescape."""
    if s.isascii():
        return False
    try:
        s.encode("utf-8")
        return False
    except UnicodeEncodeError:
        return True


def _safe_display_path(text: str) -> str:
    """Convert any path/string (including surrogateescape non-UTF-8 bytes) to safe UTF-8 text."""
    if not _has_surrogates(text):
        return text
    try:
        raw = os.fsencode(text)
        return raw.decode("utf-8", errors="backslashreplace")
    except Exception:
        return text.encode("utf-8", errors="backslashreplace").decode("ascii", errors="replace")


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


class IndexerSqlMixin:
    """Mixin providing SQL row fetches, updates, rollups, and root adoption."""

    # Raw row layout:
    # 0:id, 1:parent_id, 2:name, 3:is_dir, 4:ftype, 5:mode, 6:uid, 7:gid,
    # 8:dev, 9:ino, 10:nlink, 11:size, 12:apparent_size, 13:mtime_ns, 14:ctime_ns,
    # 15:total_size, 16:total_apparent_size, 17:file_count, 18:dir_count, 19:deep_mtime_ns
    _RAW_COLS = (
        "id, parent_id, name, is_dir, ftype, mode, uid, gid, "
        "dev, ino, nlink, size, apparent_size, mtime_ns, ctime_ns, "
        "total_size, total_apparent_size, file_count, dir_count, deep_mtime_ns"
    )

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
            insert_sql = """
                INSERT INTO entries (
                    parent_id, root_id, name, path, is_dir, ftype,
                    mode, uid, gid, dev, ino, nlink,
                    size, apparent_size, mtime_ns, ctime_ns,
                    total_size, total_apparent_size, file_count, dir_count, deep_mtime_ns
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """
            try:
                self.conn.executemany(insert_sql, file_batch)
            except (UnicodeError, sqlite3.Error):
                # Fall back to per-row insertion so one bad entry logs its exact path and continues.
                for row in file_batch:
                    try:
                        self.conn.execute(insert_sql, row)
                    except (UnicodeError, sqlite3.Error) as exc:
                        stats.errors += 1
                        stats.added = max(0, stats.added - 1)
                        total_size -= row[12]
                        total_app -= row[13]
                        file_count = max(0, file_count - 1)
                        self._log_warn(f"{_safe_display_path(row[3])}: {exc} (skipped)")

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
