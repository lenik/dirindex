# Copyright (C) 2026 Lenik <dirindex@bodz.net>
# SPDX-License-Identifier: AGPL-3.0-or-later

"""SQLite database schema, FTS5 trigram index, and query layer for dirindex."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, List, Optional, Sequence, Tuple

from .config import (
    DB_FILENAME,
    RUNNING_FROM_BUILD_DIR,
    SYSTEM_DATADIR,
    ensure_cachedir_tag,
    load_config,
    user_datadir,
)

SCHEMA_VERSION = 1

SYSTEM_DB_PATH = os.path.join(SYSTEM_DATADIR, DB_FILENAME)

# File type codes stored in entries.ftype
FTYPE_REG = 0
FTYPE_DIR = 1
FTYPE_SYMLINK = 2
FTYPE_FIFO = 3
FTYPE_SOCK = 4
FTYPE_BLK = 5
FTYPE_CHR = 6
FTYPE_OTHER = 7

FTYPE_NAMES = {
    FTYPE_REG: "file",
    FTYPE_DIR: "dir",
    FTYPE_SYMLINK: "symlink",
    FTYPE_FIFO: "fifo",
    FTYPE_SOCK: "socket",
    FTYPE_BLK: "block",
    FTYPE_CHR: "char",
    FTYPE_OTHER: "other",
}


def mode_to_ftype(mode: int) -> int:
    if stat.S_ISDIR(mode):
        return FTYPE_DIR
    if stat.S_ISREG(mode):
        return FTYPE_REG
    if stat.S_ISLNK(mode):
        return FTYPE_SYMLINK
    if stat.S_ISFIFO(mode):
        return FTYPE_FIFO
    if stat.S_ISSOCK(mode):
        return FTYPE_SOCK
    if stat.S_ISBLK(mode):
        return FTYPE_BLK
    if stat.S_ISCHR(mode):
        return FTYPE_CHR
    return FTYPE_OTHER


@dataclass
class Entry:
    id: int
    parent_id: Optional[int]
    root_id: int
    name: str
    path: str
    is_dir: bool
    ftype: int
    mode: int
    uid: int
    gid: int
    dev: int
    ino: int
    nlink: int
    size: int
    apparent_size: int
    mtime_ns: int
    ctime_ns: int
    total_size: int
    total_apparent_size: int
    file_count: int
    dir_count: int
    deep_mtime_ns: int

    @property
    def item_count(self) -> int:
        return self.file_count + self.dir_count


@dataclass
class RootInfo:
    id: int
    path: str
    entry_id: Optional[int]
    last_scan_ns: int
    last_duration_ms: int
    prune_paths: List[str]
    one_file_system: bool
    total_size: int = 0
    total_apparent_size: int = 0
    file_count: int = 0
    dir_count: int = 0
    deep_mtime_ns: int = 0


def user_db_path() -> str:
    return os.path.join(user_datadir(), DB_FILENAME)


def resolve_db_path(
    explicit_db: Optional[str] = None,
    *,
    for_write: bool = False,
    system_only: bool = False,
    config_path: Optional[str] = None,
    datadir: Optional[str] = None,
) -> str:
    """Resolve which SQLite database file to open.

    Priority:
      1. system_only=True (setuid root mode) -> DATADIR from /etc/dirindex.conf (default /var/lib/dirindex)/dirindex.db
      2. explicit_db (-d / --db)
      3. DIRINDEX_DB environment variable
      4. Configured DATADIR (from ~/.config/dirindex/dirindex.conf in build dir / user mode, or /etc/dirindex.conf)
      5. For reads: if configured/user DB does not exist, fall back to system DB if it exists.
    """
    if system_only:
        sys_cfg = load_config(system_only=True)
        return sys_cfg.db_path
    if explicit_db:
        return os.path.abspath(os.path.expanduser(explicit_db))

    env_db = os.environ.get("DIRINDEX_DB")
    if env_db:
        return os.path.abspath(os.path.expanduser(env_db))

    if datadir:
        cfg_db = os.path.join(os.path.abspath(os.path.expanduser(datadir)), DB_FILENAME)
    else:
        cfg = load_config(config_path, system_only=False)
        cfg_db = cfg.db_path

    if for_write:
        return cfg_db

    if os.path.exists(cfg_db):
        return cfg_db

    # Fallback between user DB and system DB for reads
    sys_db = load_config(system_only=True).db_path
    u_db = user_db_path()
    is_root = hasattr(os, "geteuid") and os.geteuid() == 0

    if not is_root or RUNNING_FROM_BUILD_DIR:
        if os.path.exists(u_db):
            return u_db
        if os.path.exists(sys_db):
            return sys_db
        return cfg_db

    if os.path.exists(sys_db):
        return sys_db
    if os.path.exists(u_db):
        return u_db
    return cfg_db


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS roots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT NOT NULL UNIQUE,
    entry_id INTEGER,
    last_scan_ns INTEGER NOT NULL DEFAULT 0,
    last_duration_ms INTEGER NOT NULL DEFAULT 0,
    prune_paths TEXT NOT NULL DEFAULT '[]',
    one_file_system INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS entries (
    id INTEGER PRIMARY KEY,
    parent_id INTEGER REFERENCES entries(id) ON DELETE CASCADE,
    root_id INTEGER NOT NULL REFERENCES roots(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    path TEXT NOT NULL UNIQUE,
    is_dir INTEGER NOT NULL,
    ftype INTEGER NOT NULL,
    mode INTEGER NOT NULL,
    uid INTEGER NOT NULL,
    gid INTEGER NOT NULL,
    dev INTEGER NOT NULL,
    ino INTEGER NOT NULL,
    nlink INTEGER NOT NULL,
    size INTEGER NOT NULL,
    apparent_size INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    ctime_ns INTEGER NOT NULL,
    total_size INTEGER NOT NULL,
    total_apparent_size INTEGER NOT NULL,
    file_count INTEGER NOT NULL,
    dir_count INTEGER NOT NULL,
    deep_mtime_ns INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_entries_parent ON entries(parent_id);
CREATE INDEX IF NOT EXISTS idx_entries_root ON entries(root_id);
CREATE INDEX IF NOT EXISTS idx_entries_parent_size ON entries(parent_id, total_size DESC);
CREATE INDEX IF NOT EXISTS idx_entries_parent_apparent ON entries(parent_id, total_apparent_size DESC);
CREATE INDEX IF NOT EXISTS idx_entries_parent_name ON entries(parent_id, name);
CREATE INDEX IF NOT EXISTS idx_entries_parent_mtime ON entries(parent_id, deep_mtime_ns DESC);
CREATE INDEX IF NOT EXISTS idx_entries_parent_count ON entries(parent_id, file_count DESC);
CREATE INDEX IF NOT EXISTS idx_entries_dev_ino ON entries(dev, ino);

CREATE VIRTUAL TABLE IF NOT EXISTS entries_fts USING fts5(
    name,
    path,
    content='entries',
    content_rowid='id',
    tokenize='trigram'
);

CREATE TRIGGER IF NOT EXISTS entries_ai AFTER INSERT ON entries BEGIN
    INSERT INTO entries_fts(rowid, name, path) VALUES (new.id, new.name, new.path);
END;

CREATE TRIGGER IF NOT EXISTS entries_ad AFTER DELETE ON entries BEGIN
    INSERT INTO entries_fts(entries_fts, rowid, name, path) VALUES('delete', old.id, old.name, old.path);
END;

CREATE TRIGGER IF NOT EXISTS entries_au AFTER UPDATE OF name, path ON entries BEGIN
    INSERT INTO entries_fts(entries_fts, rowid, name, path) VALUES('delete', old.id, old.name, old.path);
    INSERT INTO entries_fts(rowid, name, path) VALUES (new.id, new.name, new.path);
END;
"""

_ENTRY_COLS = (
    "id, parent_id, root_id, name, path, is_dir, ftype, mode, uid, gid, "
    "dev, ino, nlink, size, apparent_size, mtime_ns, ctime_ns, "
    "total_size, total_apparent_size, file_count, dir_count, deep_mtime_ns"
)

_ENTRY_COLS_E = ", ".join(f"e.{col.strip()}" for col in _ENTRY_COLS.split(","))


def _row_to_entry(row: Tuple) -> Entry:
    return Entry(
        id=row[0],
        parent_id=row[1],
        root_id=row[2],
        name=row[3],
        path=row[4],
        is_dir=bool(row[5]),
        ftype=row[6],
        mode=row[7],
        uid=row[8],
        gid=row[9],
        dev=row[10],
        ino=row[11],
        nlink=row[12],
        size=row[13],
        apparent_size=row[14],
        mtime_ns=row[15],
        ctime_ns=row[16],
        total_size=row[17],
        total_apparent_size=row[18],
        file_count=row[19],
        dir_count=row[20],
        deep_mtime_ns=row[21],
    )


class DirIndexDB:
    """Wrapper around the dirindex SQLite database."""

    def __init__(self, db_path: str, *, read_only: bool = False) -> None:
        self.db_path = db_path
        self.read_only = read_only

        if read_only:
            if not os.path.exists(db_path):
                raise FileNotFoundError(f"Database not found: {db_path}")
            uri = f"file:{db_path}?mode=ro"
            self.conn = sqlite3.connect(uri, uri=True, timeout=30.0)
        else:
            parent = os.path.dirname(os.path.abspath(db_path))
            if parent:
                os.makedirs(parent, exist_ok=True)
                if os.path.basename(db_path) == DB_FILENAME:
                    ensure_cachedir_tag(parent)
            self.conn = sqlite3.connect(db_path, timeout=60.0)

        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.execute("PRAGMA temp_store = MEMORY")
        if not read_only:
            self.conn.execute("PRAGMA journal_mode = WAL")
            self.conn.execute("PRAGMA synchronous = NORMAL")
            self.conn.execute("PRAGMA cache_size = -32768")  # 32 MiB
            self._init_schema()

    def _init_schema(self) -> None:
        self.conn.executescript(SCHEMA_SQL)
        cur = self.conn.execute("SELECT value FROM meta WHERE key = 'schema_version'")
        row = cur.fetchone()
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
                   COALESCE(e.total_size, 0), COALESCE(e.total_apparent_size, 0),
                   COALESCE(e.file_count, 0), COALESCE(e.dir_count, 0),
                   COALESCE(e.deep_mtime_ns, 0)
            FROM roots r
            LEFT JOIN entries e ON e.id = r.entry_id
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
                    id=row[0],
                    path=row[1],
                    entry_id=row[2],
                    last_scan_ns=row[3],
                    last_duration_ms=row[4],
                    prune_paths=prunes,
                    one_file_system=bool(row[6]),
                    total_size=row[7],
                    total_apparent_size=row[8],
                    file_count=row[9],
                    dir_count=row[10],
                    deep_mtime_ns=row[11],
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
        """Delete a root and all its entries (triggering FTS5 cleanup cleanly)."""
        # Delete entries explicitly so FTS5 triggers fire reliably on all SQLite versions.
        cur = self.conn.execute("DELETE FROM entries WHERE root_id = ?", (root_id,))
        deleted = cur.rowcount
        self.conn.execute("DELETE FROM roots WHERE id = ?", (root_id,))
        return deleted

    def delete_subtree(self, entry_id: int) -> int:
        """Delete an entry and all its descendants cleanly (firing FTS5 delete triggers)."""
        ids = [
            row[0]
            for row in self.conn.execute(
                """
                WITH RECURSIVE sub(id) AS (
                    SELECT id FROM entries WHERE id = ?
                    UNION ALL
                    SELECT e.id FROM entries e JOIN sub ON e.parent_id = sub.id
                )
                SELECT id FROM sub
                """,
                (entry_id,),
            ).fetchall()
        ]
        if not ids:
            return 0
        # Delete in chunks to stay well below SQLite's max variable limit
        deleted = 0
        chunk = 500
        for i in range(0, len(ids), chunk):
            part = ids[i : i + chunk]
            placeholders = ",".join("?" for _ in part)
            cur = self.conn.execute(
                f"DELETE FROM entries WHERE id IN ({placeholders})", part
            )
            if cur.rowcount > 0:
                deleted += cur.rowcount
        return deleted or len(ids)

    # -- Entry queries --

    def get_entry_by_id(self, entry_id: int) -> Optional[Entry]:
        row = self.conn.execute(
            f"SELECT {_ENTRY_COLS} FROM entries WHERE id = ?", (entry_id,)
        ).fetchone()
        return _row_to_entry(row) if row else None

    def get_entry_by_path(self, path: str) -> Optional[Entry]:
        row = self.conn.execute(
            f"SELECT {_ENTRY_COLS} FROM entries WHERE path = ?", (path,)
        ).fetchone()
        return _row_to_entry(row) if row else None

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
        sort_map = {
            "size": "total_size",
            "disk-usage": "total_size",
            "apparent": "total_apparent_size",
            "apparent-size": "total_apparent_size",
            "name": "name COLLATE NOCASE",
            "count": "(file_count + dir_count)",
            "itemcount": "(file_count + dir_count)",
            "mtime": "deep_mtime_ns",
            "deep-mtime": "deep_mtime_ns",
        }
        col = sort_map.get(sort_by, "total_size")
        direction = "DESC" if descending else "ASC"
        order_parts = []
        if dirs_first:
            order_parts.append("is_dir DESC")
        order_parts.append(f"{col} {direction}")
        if col != "name COLLATE NOCASE":
            order_parts.append("name COLLATE NOCASE ASC")

        where = ["parent_id = ?"]
        params: List[object] = [parent_id]
        if not include_hidden:
            where.append("name NOT LIKE '.%'")
        if dirs_only:
            where.append("is_dir = 1")

        sql = (
            f"SELECT {_ENTRY_COLS} FROM entries "
            f"WHERE {' AND '.join(where)} "
            f"ORDER BY {', '.join(order_parts)}"
        )
        return [_row_to_entry(r) for r in self.conn.execute(sql, params).fetchall()]

    def get_subtree_entries(self, root_entry: Entry, *, max_depth: Optional[int] = None) -> List[Tuple[Entry, int]]:
        """Return (entry, depth) for root_entry and descendants up to max_depth."""
        if max_depth is not None and max_depth <= 0:
            return [(root_entry, 0)]

        if max_depth is None:
            sql = f"""
                WITH RECURSIVE tree(id, depth) AS (
                    SELECT id, 0 FROM entries WHERE id = ?
                    UNION ALL
                    SELECT e.id, t.depth + 1
                    FROM entries e
                    JOIN tree t ON e.parent_id = t.id
                )
                SELECT {_ENTRY_COLS_E}, t.depth
                FROM entries e
                JOIN tree t ON e.id = t.id
            """
            rows = self.conn.execute(sql, (root_entry.id,)).fetchall()
        else:
            sql = f"""
                WITH RECURSIVE tree(id, depth) AS (
                    SELECT id, 0 FROM entries WHERE id = ?
                    UNION ALL
                    SELECT e.id, t.depth + 1
                    FROM entries e
                    JOIN tree t ON e.parent_id = t.id
                    WHERE t.depth < ?
                )
                SELECT {_ENTRY_COLS_E}, t.depth
                FROM entries e
                JOIN tree t ON e.id = t.id
            """
            rows = self.conn.execute(sql, (root_entry.id, max_depth)).fetchall()

        return [(_row_to_entry(r[:-1]), r[-1]) for r in rows]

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
        total_entries, total_dirs, total_files = self.conn.execute(
            """
            SELECT COUNT(*),
                   COALESCE(SUM(CASE WHEN is_dir = 1 THEN 1 ELSE 0 END), 0),
                   COALESCE(SUM(CASE WHEN is_dir = 0 THEN 1 ELSE 0 END), 0)
            FROM entries
            """
        ).fetchone()

        db_file_size = os.path.getsize(self.db_path) if os.path.exists(self.db_path) else 0
        wal_path = self.db_path + "-wal"
        if os.path.exists(wal_path):
            db_file_size += os.path.getsize(wal_path)

        fts_ok = True
        try:
            self.conn.execute("SELECT rowid FROM entries_fts LIMIT 1").fetchall()
        except sqlite3.Error:
            fts_ok = False

        roots = self.get_roots()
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
            "roots": roots,
        }

    def optimize_and_vacuum(self) -> None:
        self.conn.execute("INSERT INTO entries_fts(entries_fts) VALUES('optimize')")
        self.conn.commit()
        self.conn.execute("VACUUM")
