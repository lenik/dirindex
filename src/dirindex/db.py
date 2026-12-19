# Copyright (C) 2026 Lenik <dirindex@bodz.net>
# SPDX-License-Identifier: AGPL-3.0-or-later

"""SQLite database schema v2 (directory-block + detail=none FTS5) and query layer."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import sys
from typing import List, Optional, Tuple

from .blob import build_dir_fts_text
from .config import DB_FILENAME, ensure_cachedir_tag
from .db_models import (
    Entry,
    FTYPE_BLK,
    FTYPE_CHR,
    FTYPE_DIR,
    FTYPE_FIFO,
    FTYPE_NAMES,
    FTYPE_OTHER,
    FTYPE_REG,
    FTYPE_SOCK,
    FTYPE_SYMLINK,
    LegacySchemaError,
    RootInfo,
    SCHEMA_SQL,
    SCHEMA_VERSION,
    SYSTEM_DB_PATH,
    _DIR_COLS,
    _DIR_COLS_D,
    _DIR_COLS_D_WITH_BLOB,
    _DIR_COLS_WITH_BLOB,
    _dir_row_to_entry,
    _file_record_to_entry,
    _sort_entries,
    mode_to_ftype,
    resolve_db_path,
    unpack_dir_file_entries,
    user_db_path,
)

__all__ = [
    "DirIndexDB",
    "Entry",
    "FTYPE_BLK",
    "FTYPE_CHR",
    "FTYPE_DIR",
    "FTYPE_FIFO",
    "FTYPE_NAMES",
    "FTYPE_OTHER",
    "FTYPE_REG",
    "FTYPE_SOCK",
    "FTYPE_SYMLINK",
    "LegacySchemaError",
    "RootInfo",
    "SCHEMA_SQL",
    "SCHEMA_VERSION",
    "SYSTEM_DB_PATH",
    "_DIR_COLS",
    "_DIR_COLS_D",
    "_DIR_COLS_D_WITH_BLOB",
    "_DIR_COLS_WITH_BLOB",
    "_dir_row_to_entry",
    "_file_record_to_entry",
    "mode_to_ftype",
    "resolve_db_path",
    "unpack_dir_file_entries",
    "user_db_path",
]


class DirIndexDB:
    """Wrapper around the dirindex SQLite v2 database."""

    def __init__(self, db_path: str, *, read_only: bool = False) -> None:
        self.db_path = db_path
        self.read_only = read_only

        if read_only:
            if not os.path.exists(db_path):
                raise FileNotFoundError(f"Database not found: {db_path}")
            uri = f"file:{db_path}?mode=ro"
            self.conn = sqlite3.connect(uri, uri=True, timeout=30.0)
            self.conn.execute("PRAGMA temp_store = MEMORY")
            self._check_ro_schema()
        else:
            parent = os.path.dirname(os.path.abspath(db_path))
            if parent:
                os.makedirs(parent, exist_ok=True)
                if os.path.basename(db_path) == DB_FILENAME:
                    ensure_cachedir_tag(parent)
            self.conn = sqlite3.connect(db_path, timeout=60.0)
            self._maybe_recreate_legacy_v1()
            self._configure_rw_and_init()

    def _detect_existing_schema(self) -> Tuple[Optional[int], bool]:
        tables = {
            r[0]
            for r in self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        has_dirs = "dirs" in tables
        ver: Optional[int] = None
        if "meta" in tables:
            row = self.conn.execute(
                "SELECT value FROM meta WHERE key = 'schema_version'"
            ).fetchone()
            if row is not None:
                try:
                    ver = int(row[0])
                except ValueError:
                    ver = 0
        elif "entries" in tables and not has_dirs:
            ver = 1
        return ver, has_dirs

    def _check_ro_schema(self) -> None:
        ver, has_dirs = self._detect_existing_schema()
        if not has_dirs or (ver is not None and ver < SCHEMA_VERSION):
            self.conn.close()
            raise LegacySchemaError(
                f"Database {self.db_path} uses legacy schema v{ver or 1}; "
                f"run 'dirindex update' to rebuild in compact v{SCHEMA_VERSION} format."
            )

    def _maybe_recreate_legacy_v1(self) -> None:
        ver, has_dirs = self._detect_existing_schema()
        if ver is not None and ver < SCHEMA_VERSION and not has_dirs:
            old_mode: Optional[int] = None
            try:
                old_mode = stat.S_IMODE(os.stat(self.db_path).st_mode)
            except OSError:
                pass
            print(
                f"dirindex: upgrading database {self.db_path} from schema v{ver} "
                f"to compact v{SCHEMA_VERSION} (directory-block format); rebuilding index...",
                file=sys.stderr,
            )
            self.conn.close()
            for suffix in ("", "-wal", "-shm"):
                p = self.db_path + suffix
                try:
                    if os.path.exists(p):
                        os.unlink(p)
                except OSError:
                    pass
            self.conn = sqlite3.connect(self.db_path, timeout=60.0)
            if old_mode is not None:
                try:
                    os.chmod(self.db_path, old_mode)
                except OSError:
                    pass

    def _configure_rw_and_init(self) -> None:
        if self.conn.execute("PRAGMA page_count").fetchone()[0] == 0:
            self.conn.execute("PRAGMA page_size = 16384")
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.execute("PRAGMA temp_store = MEMORY")
        self.conn.execute("PRAGMA journal_mode = WAL")
        self.conn.execute("PRAGMA synchronous = NORMAL")
        self.conn.execute("PRAGMA cache_size = -65536")  # 64 MiB
        self._init_schema()

    def _init_schema(self) -> None:
        self.conn.executescript(SCHEMA_SQL)
        row = self.conn.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'"
        ).fetchone()
        if row is None:
            import time
            from . import __version__

            now = str(time.time_ns())
            self.conn.executemany(
                "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                [
                    ("schema_version", str(SCHEMA_VERSION)),
                    ("created_at_ns", now),
                    ("updated_at_ns", now),
                    ("dirindex_version", __version__),
                ],
            )
            self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "DirIndexDB":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    # -- FTS5 helpers (explicit management for contentless detail=none dirs_fts) --

    def fts_insert(self, dir_id: int, dir_path: str, files_blob: Optional[bytes]) -> None:
        txt = build_dir_fts_text(dir_path, files_blob)
        self.conn.execute("INSERT INTO dirs_fts(rowid, txt) VALUES (?, ?)", (dir_id, txt))

    def fts_delete(self, dir_id: int, old_path: str, old_files_blob: Optional[bytes]) -> None:
        txt = build_dir_fts_text(old_path, old_files_blob)
        self.conn.execute(
            "INSERT INTO dirs_fts(dirs_fts, rowid, txt) VALUES('delete', ?, ?)",
            (dir_id, txt),
        )

    def fts_update(
        self,
        dir_id: int,
        old_path: str,
        old_files_blob: Optional[bytes],
        new_path: str,
        new_files_blob: Optional[bytes],
    ) -> None:
        old_txt = build_dir_fts_text(old_path, old_files_blob)
        new_txt = build_dir_fts_text(new_path, new_files_blob)
        if old_txt == new_txt:
            return
        self.conn.execute(
            "INSERT INTO dirs_fts(dirs_fts, rowid, txt) VALUES('delete', ?, ?)",
            (dir_id, old_txt),
        )
        self.conn.execute("INSERT INTO dirs_fts(rowid, txt) VALUES (?, ?)", (dir_id, new_txt))

    # -- Metadata --

    def get_meta(self, key: str, default: Optional[str] = None) -> Optional[str]:
        row = self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else default

    def set_meta(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (key, value)
        )

    # -- Roots --

    def get_roots(self) -> List[RootInfo]:
        rows = self.conn.execute(
            """
            SELECT r.id, r.path, r.entry_id, r.last_scan_ns, r.last_duration_ms,
                   r.prune_paths, r.one_file_system,
                   COALESCE(d.total_size, 0), COALESCE(d.total_apparent_size, 0),
                   COALESCE(d.file_count, 0), COALESCE(d.dir_count, 0),
                   COALESCE(d.deep_mtime_ns, 0)
            FROM roots r
            LEFT JOIN dirs d ON d.id = r.entry_id
            ORDER BY r.path
            """
        ).fetchall()
        result: List[RootInfo] = []
        for row in rows:
            try:
                prunes = json.loads(row[5]) if row[5] else []
            except json.JSONDecodeError:
                prunes = []
            result.append(
                RootInfo(
                    id=row[0], path=row[1], entry_id=row[2], last_scan_ns=row[3],
                    last_duration_ms=row[4], prune_paths=prunes, one_file_system=bool(row[6]),
                    total_size=row[7], total_apparent_size=row[8], file_count=row[9],
                    dir_count=row[10], deep_mtime_ns=row[11],
                )
            )
        return result

    def get_root_by_path(self, path: str) -> Optional[RootInfo]:
        for r in self.get_roots():
            if r.path == path:
                return r
        return None

    def find_enclosing_root(self, path: str) -> Optional[RootInfo]:
        """Return the deepest indexed root that equals or encloses `path`."""
        best: Optional[RootInfo] = None
        for r in self.get_roots():
            if path == r.path:
                return r
            prefix = "/" if r.path == "/" else r.path + "/"
            if path.startswith(prefix):
                if best is None or len(r.path) > len(best.path):
                    best = r
        return best

    def delete_root(self, root_id: int) -> int:
        """Delete a root and all its directories (cleaning up dirs_fts)."""
        rows = self.conn.execute(
            "SELECT id, path, files_blob, direct_file_count FROM dirs WHERE root_id = ?",
            (root_id,),
        ).fetchall()
        deleted = 0
        for did, dpath, fblob, fcnt in rows:
            self.fts_delete(did, dpath, fblob)
            deleted += 1 + fcnt
        self.conn.execute("DELETE FROM dirs WHERE root_id = ?", (root_id,))
        self.conn.execute("DELETE FROM roots WHERE id = ?", (root_id,))
        return deleted

    def delete_subtree(self, entry_id: int) -> int:
        """Delete a directory and all its descendant directories/files cleanly."""
        rows = self.conn.execute(
            """
            WITH RECURSIVE sub(id) AS (
                SELECT id FROM dirs WHERE id = ?
                UNION ALL
                SELECT d.id FROM dirs d JOIN sub ON d.parent_id = sub.id
            )
            SELECT d.id, d.path, d.files_blob, d.direct_file_count
            FROM dirs d JOIN sub ON d.id = sub.id
            """,
            (entry_id,),
        ).fetchall()
        if not rows:
            return 0
        deleted = 0
        ids: List[int] = []
        for did, dpath, fblob, fcnt in rows:
            self.fts_delete(did, dpath, fblob)
            ids.append(did)
            deleted += 1 + fcnt
        for i in range(0, len(ids), 500):
            part = ids[i : i + 500]
            placeholders = ",".join("?" for _ in part)
            self.conn.execute(f"DELETE FROM dirs WHERE id IN ({placeholders})", part)
        return deleted

    # -- Entry queries --

    def get_entry_by_id(self, entry_id: int) -> Optional[Entry]:
        if entry_id < 0:
            return None
        row = self.conn.execute(
            f"SELECT {_DIR_COLS} FROM dirs WHERE id = ?", (entry_id,)
        ).fetchone()
        return _dir_row_to_entry(row) if row else None

    def get_entry_by_path(self, path: str) -> Optional[Entry]:
        row = self.conn.execute(
            f"SELECT {_DIR_COLS} FROM dirs WHERE path = ?", (path,)
        ).fetchone()
        if row is not None:
            return _dir_row_to_entry(row)
        if path == "/":
            return None
        parent_path, fname = os.path.dirname(path), os.path.basename(path)
        prow = self.conn.execute(
            f"SELECT {_DIR_COLS_WITH_BLOB} FROM dirs WHERE path = ?", (parent_path,)
        ).fetchone()
        if prow is None or not prow[20]:
            return None
        for fe in unpack_dir_file_entries(prow):
            if fe.name == fname:
                return fe
        return None

    def get_children(
        self,
        parent_id: int,
        *,
        sort_by: str = "size",
        descending: bool = True,
        dirs_first: bool = False,
        include_hidden: bool = True,
        dirs_only: bool = False,
    ) -> List[Entry]:
        where = ["parent_id = ?"]
        params: List[object] = [parent_id]
        if not include_hidden:
            where.append("name NOT LIKE '.%'")

        dir_rows = self.conn.execute(
            f"SELECT {_DIR_COLS} FROM dirs WHERE {' AND '.join(where)}", params
        ).fetchall()
        result = [_dir_row_to_entry(r) for r in dir_rows]

        if not dirs_only:
            prow = self.conn.execute(
                f"SELECT {_DIR_COLS_WITH_BLOB} FROM dirs WHERE id = ?", (parent_id,)
            ).fetchone()
            if prow is not None and prow[20]:
                for fe in unpack_dir_file_entries(prow):
                    if include_hidden or not fe.name.startswith("."):
                        result.append(fe)

        return _sort_entries(
            result, sort_by=sort_by, descending=descending, dirs_first=dirs_first
        )

    def get_subtree_entries(
        self,
        root_entry: Entry,
        *,
        max_depth: Optional[int] = None,
        dirs_only: bool = False,
    ) -> List[Tuple[Entry, int]]:
        """Return (entry, depth) for root_entry and descendants up to max_depth."""
        if not root_entry.is_dir or (max_depth is not None and max_depth <= 0):
            return [(root_entry, 0)]

        cols = _DIR_COLS_D if dirs_only else _DIR_COLS_D_WITH_BLOB
        if max_depth is None:
            sql = f"""
                WITH RECURSIVE tree(id, depth) AS (
                    SELECT id, 0 FROM dirs WHERE id = ?
                    UNION ALL
                    SELECT d.id, t.depth + 1 FROM dirs d JOIN tree t ON d.parent_id = t.id
                )
                SELECT {cols}, t.depth FROM dirs d JOIN tree t ON d.id = t.id
            """
            rows = self.conn.execute(sql, (root_entry.id,)).fetchall()
        else:
            sql = f"""
                WITH RECURSIVE tree(id, depth) AS (
                    SELECT id, 0 FROM dirs WHERE id = ?
                    UNION ALL
                    SELECT d.id, t.depth + 1 FROM dirs d JOIN tree t ON d.parent_id = t.id
                    WHERE t.depth < ?
                )
                SELECT {cols}, t.depth FROM dirs d JOIN tree t ON d.id = t.id
            """
            rows = self.conn.execute(sql, (root_entry.id, max_depth)).fetchall()

        out: List[Tuple[Entry, int]] = []
        for r in rows:
            depth = r[-1]
            out.append((_dir_row_to_entry(r), depth))
            if not dirs_only and (max_depth is None or depth < max_depth) and r[20]:
                for fe in unpack_dir_file_entries(r):
                    out.append((fe, depth + 1))
        return out

    def get_child_roots_under(self, path: str) -> List[Entry]:
        """If `path` is an ancestor of indexed root(s), return those root Entry rows."""
        prefix = "/" if path == "/" else path + "/"
        entries: List[Entry] = []
        for r in self.get_roots():
            if r.entry_id is None:
                continue
            if r.path == path or r.path.startswith(prefix):
                e = self.get_entry_by_id(r.entry_id)
                if e is not None:
                    entries.append(e)
        return entries

    def get_db_summary(self) -> dict:
        total_dirs, total_files = self.conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(direct_file_count), 0) FROM dirs"
        ).fetchone()
        total_entries = total_dirs + total_files

        db_file_size = os.path.getsize(self.db_path) if os.path.exists(self.db_path) else 0
        wal_path = self.db_path + "-wal"
        if os.path.exists(wal_path):
            db_file_size += os.path.getsize(wal_path)

        fts_ok = True
        try:
            self.conn.execute(
                "SELECT rowid FROM dirs_fts WHERE dirs_fts MATCH '\"___\"' LIMIT 1"
            ).fetchall()
        except sqlite3.Error:
            fts_ok = False

        return {
            "db_path": self.db_path,
            "db_file_size": db_file_size,
            "sqlite_version": sqlite3.sqlite_version,
            "schema_version": int(self.get_meta("schema_version", "0") or "0"),
            "dirindex_version": self.get_meta("dirindex_version", "unknown"),
            "created_at_ns": int(self.get_meta("created_at_ns", "0") or "0"),
            "updated_at_ns": int(self.get_meta("updated_at_ns", "0") or "0"),
            "fts5_trigram": fts_ok,
            "total_entries": total_entries,
            "total_dirs": total_dirs,
            "total_files": total_files,
            "roots": self.get_roots(),
        }

    def optimize_and_vacuum(self) -> None:
        self.conn.execute("INSERT INTO dirs_fts(dirs_fts) VALUES('optimize')")
        self.conn.commit()
        self.conn.execute("VACUUM")
