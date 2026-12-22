# Copyright (C) 2026 Lenik <dirindex@bodz.net>
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Low-level SQLite v2 directory operations and descendant-root adoption helpers."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Set, Tuple

from .blob import FileRecord, pack_files_blob
from .config import is_cachedir_tag_dir
from .db import mode_to_ftype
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


SQLITE_INT64_MIN = -(1 << 63)
SQLITE_INT64_MAX = (1 << 63) - 1


def _clamp_i64(value: int) -> int:
    """Clamp an integer to SQLite's signed 64-bit INTEGER range."""
    if value > SQLITE_INT64_MAX:
        return SQLITE_INT64_MAX
    if value < SQLITE_INT64_MIN:
        return SQLITE_INT64_MIN
    return value


def _to_i64_id(value: int) -> int:
    """Bijectively map an unsigned 64-bit identifier (st_ino, st_dev) into SQLite signed int64."""
    if SQLITE_INT64_MIN <= value <= SQLITE_INT64_MAX:
        return value
    value &= 0xFFFFFFFFFFFFFFFF
    if value >= (1 << 63):
        return value - (1 << 64)
    return value


@dataclass
class _Agg:
    total_size: int
    total_apparent_size: int
    file_count: int
    dir_count: int
    deep_mtime_ns: int

    def as_tuple(self) -> Tuple[int, int, int, int, int]:
        return (
            _clamp_i64(self.total_size),
            _clamp_i64(self.total_apparent_size),
            _clamp_i64(self.file_count),
            _clamp_i64(self.dir_count),
            _clamp_i64(self.deep_mtime_ns),
        )


def _stat_disk_size(st: os.stat_result) -> int:
    blocks = getattr(st, "st_blocks", None)
    if blocks is not None:
        return _clamp_i64(int(blocks) * 512)
    return _clamp_i64(int(st.st_size))


def _dir_stat_fields(
    st: os.stat_result,
) -> Tuple[int, int, int, int, int, int, int, int, int, int]:
    """Extract SQLite-int64-safe directory stat columns:
    (mode, uid, gid, dev, ino, nlink, size, apparent_size, mtime_ns, ctime_ns).
    """
    return (
        _clamp_i64(st.st_mode),
        _clamp_i64(st.st_uid),
        _clamp_i64(st.st_gid),
        _to_i64_id(st.st_dev),
        _to_i64_id(st.st_ino),
        _clamp_i64(st.st_nlink),
        _stat_disk_size(st),
        _clamp_i64(int(st.st_size)),
        _clamp_i64(st.st_mtime_ns),
        _clamp_i64(st.st_ctime_ns),
    )


def _file_record_from_stat(name: str, st: os.stat_result) -> FileRecord:
    """Build a SQLite-int64-safe FileRecord from an os.stat_result."""
    return FileRecord(
        name=name,
        ftype=mode_to_ftype(st.st_mode),
        mode=_clamp_i64(st.st_mode),
        uid=_clamp_i64(st.st_uid),
        gid=_clamp_i64(st.st_gid),
        dev=_to_i64_id(st.st_dev),
        ino=_to_i64_id(st.st_ino),
        nlink=_clamp_i64(st.st_nlink),
        size=_stat_disk_size(st),
        apparent_size=_clamp_i64(int(st.st_size)),
        mtime_ns=_clamp_i64(st.st_mtime_ns),
        ctime_ns=_clamp_i64(st.st_ctime_ns),
    )


class IndexerSqlMixin:
    """Mixin providing SQLite v2 directory row fetches, updates, rollups, and root adoption."""

    # Raw dir row layout (lightweight; omits files_blob so preload cache stays compact):
    # 0:id, 1:parent_id, 2:name, 3:mode, 4:uid, 5:gid, 6:dev, 7:ino, 8:nlink,
    # 9:size, 10:apparent_size, 11:mtime_ns, 12:ctime_ns,
    # 13:total_size, 14:total_apparent_size, 15:file_count, 16:dir_count, 17:deep_mtime_ns,
    # 18:direct_file_count
    _RAW_COLS = (
        "id, parent_id, name, mode, uid, gid, dev, ino, nlink, "
        "size, apparent_size, mtime_ns, ctime_ns, "
        "total_size, total_apparent_size, file_count, dir_count, deep_mtime_ns, "
        "direct_file_count"
    )

    def _rollup_ancestors(self, parent_id: Optional[int]) -> None:
        cur_id = parent_id
        while cur_id is not None:
            row = self.conn.execute(
                "SELECT parent_id, size, apparent_size, mtime_ns FROM dirs WHERE id = ?",
                (cur_id,),
            ).fetchone()
            if row is None:
                break
            next_parent, own_size, own_app, own_mtime = row
            agg = self._recompute_dir_agg_sql(cur_id, own_size, own_app, own_mtime)
            self.conn.execute(
                """
                UPDATE dirs
                SET total_size = ?, total_apparent_size = ?,
                    file_count = ?, dir_count = ?, deep_mtime_ns = ?
                WHERE id = ?
                """,
                (*agg.as_tuple(), cur_id),
            )
            cur_id = next_parent

    def _fetch_dir_raw(self, dir_id: int) -> Optional[Tuple]:
        return self.conn.execute(
            f"SELECT {self._RAW_COLS} FROM dirs WHERE id = ?", (dir_id,)
        ).fetchone()

    def _fetch_dir_by_path_raw(self, path: str) -> Optional[Tuple]:
        did = self.db.resolve_dir_id(path)
        if did is None:
            return None
        return self._fetch_dir_raw(did)

    def _fetch_dir_files_blob(self, dir_id: int) -> Optional[bytes]:
        row = self.conn.execute(
            "SELECT files_blob FROM dirs WHERE id = ?", (dir_id,)
        ).fetchone()
        return row[0] if row else None

    def _fetch_child_dirs_map(self, parent_id: int) -> Dict[str, Tuple]:
        rows = self.conn.execute(
            f"SELECT {self._RAW_COLS} FROM dirs WHERE parent_id = ?", (parent_id,)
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
            (
                own_mode, own_uid, own_gid, own_dev, own_ino, own_nlink,
                own_size, own_app, _own_mtime, _own_ctime,
            ) = _dir_stat_fields(st)
            cur_e = self.conn.execute(
                """
                INSERT INTO dirs (
                    parent_id, root_id, name,
                    mode, uid, gid, dev, ino, nlink,
                    size, apparent_size, mtime_ns, ctime_ns,
                    total_size, total_apparent_size, file_count, dir_count, deep_mtime_ns,
                    direct_file_size, direct_file_apparent, direct_file_count, direct_file_mtime_ns,
                    files_blob
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?, ?, 0, 0, 0, 0, 0, 0, 0, NULL)
                """,
                (
                    parent_id, new_root_id, dname,
                    own_mode, own_uid, own_gid, own_dev, own_ino, own_nlink,
                    own_size, own_app, own_size, own_app,
                ),
            )
            eid = int(cur_e.lastrowid)
            self.db.fts_insert(eid, dpath, None)
            return eid

        root_entry_id = _insert_placeholder_dir(None, root_path, root_st)
        self.conn.execute(
            "UPDATE roots SET entry_id = ? WHERE id = ?", (root_entry_id, new_root_id)
        )

        path_to_id: Dict[str, int] = {root_path: root_entry_id}

        def _ensure_chain(target_dir: str) -> int:
            if target_dir in path_to_id:
                return path_to_id[target_dir]
            existing_id = self.db.resolve_dir_id(target_dir)
            if existing_id is not None:
                path_to_id[target_dir] = existing_id
                return existing_id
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
                """
                WITH RECURSIVE sub(id) AS (
                    SELECT id FROM dirs WHERE id = ?
                    UNION ALL
                    SELECT d.id FROM dirs d JOIN sub ON d.parent_id = sub.id
                )
                UPDATE dirs SET root_id = ? WHERE id IN (SELECT id FROM sub)
                """,
                (cr.entry_id, new_root_id),
            )
            self.conn.execute(
                "UPDATE dirs SET parent_id = ? WHERE id = ?",
                (parent_id, cr.entry_id),
            )
            self.conn.execute("DELETE FROM roots WHERE id = ?", (cr.id,))
            path_to_id[cr.path] = cr.entry_id

        return new_root_id, root_entry_id, last_scan_ns

    def _preload_dir_children(self, root_id: int) -> None:
        """Load all directory rows for a root in one sequential scan for fast mtime-skip."""
        cache: Dict[int, List[Tuple]] = {}
        cur = self.conn.execute(
            f"SELECT {self._RAW_COLS} FROM dirs WHERE root_id = ?",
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
            f"SELECT {self._RAW_COLS} FROM dirs WHERE parent_id = ?",
            (parent_id,),
        ).fetchall()

    def _recompute_dir_agg_sql(
        self, dir_id: int, own_size: int, own_app: int, own_mtime: int
    ) -> _Agg:
        df = self.conn.execute(
            """
            SELECT direct_file_size, direct_file_apparent,
                   direct_file_count, direct_file_mtime_ns
            FROM dirs WHERE id = ?
            """,
            (dir_id,),
        ).fetchone()
        df_size, df_app, df_cnt, df_mtime = df if df else (0, 0, 0, 0)

        sub = self.conn.execute(
            """
            SELECT COALESCE(SUM(total_size), 0),
                   COALESCE(SUM(total_apparent_size), 0),
                   COALESCE(SUM(file_count), 0),
                   COALESCE(SUM(1 + dir_count), 0),
                   COALESCE(MAX(deep_mtime_ns), 0)
            FROM dirs
            WHERE parent_id = ?
            """,
            (dir_id,),
        ).fetchone()
        return _Agg(
            total_size=_clamp_i64(own_size + df_size + sub[0]),
            total_apparent_size=_clamp_i64(own_app + df_app + sub[1]),
            file_count=_clamp_i64(df_cnt + sub[2]),
            dir_count=_clamp_i64(sub[3]),
            deep_mtime_ns=_clamp_i64(max(own_mtime, df_mtime, sub[4])),
        )

    def _insert_dir_row(
        self,
        *,
        parent_id: Optional[int],
        root_id: int,
        name: str,
        path: str,
        st: os.stat_result,
        size: int,
        apparent_size: int,
        agg: _Agg,
    ) -> int:
        (
            own_mode, own_uid, own_gid, own_dev, own_ino, own_nlink,
            _own_size, _own_app, own_mtime, own_ctime,
        ) = _dir_stat_fields(st)
        cur = self.conn.execute(
            """
            INSERT INTO dirs (
                parent_id, root_id, name,
                mode, uid, gid, dev, ino, nlink,
                size, apparent_size, mtime_ns, ctime_ns,
                total_size, total_apparent_size, file_count, dir_count, deep_mtime_ns,
                direct_file_size, direct_file_apparent, direct_file_count, direct_file_mtime_ns,
                files_blob
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0, 0, NULL)
            """,
            (
                parent_id, root_id, name,
                own_mode, own_uid, own_gid, own_dev, own_ino, own_nlink,
                _clamp_i64(size), _clamp_i64(apparent_size), own_mtime, own_ctime,
                *agg.as_tuple(),
            ),
        )
        return int(cur.lastrowid)

    def _update_dir_row(
        self,
        dir_id: int,
        st: os.stat_result,
        size: int,
        apparent_size: int,
        agg: _Agg,
        *,
        direct_stats: Optional[Tuple[int, int, int, int]] = None,
        files_blob_update: Tuple[bool, Optional[bytes]] = (False, None),
    ) -> None:
        update_blob, new_blob = files_blob_update
        (
            own_mode, own_uid, own_gid, own_dev, own_ino, own_nlink,
            _own_size, _own_app, own_mtime, own_ctime,
        ) = _dir_stat_fields(st)
        common = (
            own_mode, own_uid, own_gid, own_dev, own_ino, own_nlink,
            _clamp_i64(size), _clamp_i64(apparent_size), own_mtime, own_ctime,
            *agg.as_tuple(),
        )
        if direct_stats is not None and update_blob:
            clamped_direct = tuple(_clamp_i64(x) for x in direct_stats)
            self.conn.execute(
                """
                UPDATE dirs
                SET mode = ?, uid = ?, gid = ?, dev = ?, ino = ?, nlink = ?,
                    size = ?, apparent_size = ?, mtime_ns = ?, ctime_ns = ?,
                    total_size = ?, total_apparent_size = ?,
                    file_count = ?, dir_count = ?, deep_mtime_ns = ?,
                    direct_file_size = ?, direct_file_apparent = ?,
                    direct_file_count = ?, direct_file_mtime_ns = ?,
                    files_blob = ?
                WHERE id = ?
                """,
                common + (*clamped_direct, new_blob, dir_id),
            )
        else:
            self.conn.execute(
                """
                UPDATE dirs
                SET mode = ?, uid = ?, gid = ?, dev = ?, ino = ?, nlink = ?,
                    size = ?, apparent_size = ?, mtime_ns = ?, ctime_ns = ?,
                    total_size = ?, total_apparent_size = ?,
                    file_count = ?, dir_count = ?, deep_mtime_ns = ?
                WHERE id = ?
                """,
                common + (dir_id,),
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
        (
            _own_mode, own_uid, own_gid, own_dev, _own_ino, _own_nlink,
            own_size, own_app, own_mtime, _own_ctime,
        ) = _dir_stat_fields(st)

        placeholder = _Agg(own_size, own_app, 0, 0, own_mtime)
        dir_id = self._insert_dir_row(
            parent_id=parent_id,
            root_id=root_id,
            name=name,
            path=dir_path,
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

        df_size = 0
        df_app = 0
        df_cnt = 0
        df_mtime = 0

        try:
            it = os.scandir(dir_path)
        except OSError as exc:
            stats.errors += 1
            self._log_warn(f"{dir_path}: {exc}")
            self.db.fts_insert(dir_id, dir_path, None)
            return dir_id, placeholder

        file_records: List[FileRecord] = []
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
                    rec = _file_record_from_stat(cname, cst)
                    file_records.append(rec)
                    csize = rec.size
                    capp = rec.apparent_size
                    cmtime = rec.mtime_ns
                    stats.added += 1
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

        files_blob: Optional[bytes] = None
        if file_records:
            try:
                files_blob = pack_files_blob(
                    own_uid, own_gid, own_dev, own_mtime, file_records
                )
            except (UnicodeError, ValueError) as exc:
                # Filter out any offending file record individually and continue
                clean_records: List[FileRecord] = []
                for rec in file_records:
                    try:
                        rec.name.encode("utf-8")
                        clean_records.append(rec)
                    except UnicodeError:
                        stats.errors += 1
                        stats.added = max(0, stats.added - 1)
                        df_size -= rec.size
                        df_app -= rec.apparent_size
                        df_cnt = max(0, df_cnt - 1)
                        total_size -= rec.size
                        total_app -= rec.apparent_size
                        file_count = max(0, file_count - 1)
                        self._log_warn(
                            f"{_safe_display_path(join_child_path(dir_path, rec.name))}: {exc} (skipped)"
                        )
                files_blob = pack_files_blob(
                    own_uid, own_gid, own_dev, own_mtime, clean_records
                )

        agg = _Agg(
            _clamp_i64(total_size),
            _clamp_i64(total_app),
            _clamp_i64(file_count),
            _clamp_i64(dir_count),
            _clamp_i64(deep_mtime),
        )
        if agg.as_tuple() != placeholder.as_tuple() or files_blob is not None:
            self.conn.execute(
                """
                UPDATE dirs
                SET total_size = ?, total_apparent_size = ?,
                    file_count = ?, dir_count = ?, deep_mtime_ns = ?,
                    direct_file_size = ?, direct_file_apparent = ?,
                    direct_file_count = ?, direct_file_mtime_ns = ?,
                    files_blob = ?
                WHERE id = ?
                """,
                (
                    *agg.as_tuple(),
                    _clamp_i64(df_size),
                    _clamp_i64(df_app),
                    _clamp_i64(df_cnt),
                    _clamp_i64(df_mtime),
                    files_blob,
                    dir_id,
                ),
            )
        try:
            self.db.fts_insert(dir_id, dir_path, files_blob)
        except (UnicodeError, sqlite3.Error) as exc:
            stats.errors += 1
            self._log_warn(f"{_safe_display_path(dir_path)}: FTS index error: {exc}")
        return dir_id, agg
