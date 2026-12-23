# Copyright (C) 2026 Lenik <dirindex@bodz.net>
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Schema v2 DDL, dataclasses, path resolution, and row/blob conversion helpers."""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from typing import List, Optional, Tuple

from .blob import FileRecord, synthetic_file_id, unpack_files_blob
from .config import (
    DB_FILENAME,
    RUNNING_FROM_BUILD_DIR,
    SYSTEM_DATADIR,
    load_config,
    local_db_path,
    user_datadir,
)
from .formatters import join_child_path, normalize_path

SCHEMA_VERSION = 3

SYSTEM_DB_PATH = os.path.join(SYSTEM_DATADIR, DB_FILENAME)

# File type codes stored in Entry.ftype and files_blob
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


class SchemaError(RuntimeError):
    """Base error for database schema version mismatches."""

    def __init__(self, message: str, *, db_version: Optional[int] = None) -> None:
        super().__init__(message)
        self.db_version = db_version


class LegacySchemaError(SchemaError):
    """Raised when opening an older schema DB in read-only mode without migration."""


class UnsupportedSchemaError(SchemaError):
    """Raised when opening a DB whose schema version is newer than this dirindex supports."""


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
    root_dir: Optional[str] = None,
    mount_point: Optional[str] = None,
) -> str:
    """Resolve which SQLite database file to open.

    Default db-file order (when no explicit -f/--db-file or DIRINDEX_DB):
      1. <root_dir>/.dirindex/dirindex.db (when root_dir is specified and != '/')
      2. <mount_point>/.dirindex/dirindex.db (when on a removable mount point)
      3. /.dirindex/dirindex.db (if it exists)
      4. Configured DATADIR / /var/log/dirindex/dirindex.db (or user cache dir)
    """
    if system_only:
        return load_config(system_only=True).db_path
    if explicit_db:
        return os.path.abspath(os.path.expanduser(explicit_db))

    env_db = os.environ.get("DIRINDEX_DB")
    if env_db:
        return os.path.abspath(os.path.expanduser(env_db))

    if root_dir:
        norm_root = normalize_path(root_dir)
        r_db = local_db_path(norm_root)
        if norm_root != "/":
            return r_db
        if os.path.exists(r_db):
            return r_db

    if mount_point:
        return local_db_path(normalize_path(mount_point))

    root_local_db = local_db_path("/")
    if not for_write and os.path.exists(root_local_db):
        return root_local_db

    if datadir:
        cfg_db = os.path.join(os.path.abspath(os.path.expanduser(datadir)), DB_FILENAME)
    else:
        cfg_db = load_config(
            config_path,
            system_only=False,
            root_dir=root_dir,
            mount_point=mount_point,
        ).db_path

    if for_write or os.path.exists(cfg_db):
        return cfg_db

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
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS roots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT NOT NULL UNIQUE,
    entry_id INTEGER,
    last_scan_ns INTEGER NOT NULL DEFAULT 0,
    last_duration_ms INTEGER NOT NULL DEFAULT 0,
    prune_paths TEXT NOT NULL DEFAULT '[]',
    one_file_system INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS dirs (
    id INTEGER PRIMARY KEY,
    parent_id INTEGER REFERENCES dirs(id) ON DELETE CASCADE,
    root_id INTEGER NOT NULL REFERENCES roots(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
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
    deep_mtime_ns INTEGER NOT NULL,
    direct_file_size INTEGER NOT NULL DEFAULT 0,
    direct_file_apparent INTEGER NOT NULL DEFAULT 0,
    direct_file_count INTEGER NOT NULL DEFAULT 0,
    direct_file_mtime_ns INTEGER NOT NULL DEFAULT 0,
    files_blob BLOB,
    UNIQUE(parent_id, name)
);

CREATE INDEX IF NOT EXISTS idx_dirs_root_id ON dirs(root_id);

CREATE VIRTUAL TABLE IF NOT EXISTS dirs_fts USING fts5(
    txt,
    content='',
    detail=none,
    columnsize=0,
    tokenize='trigram'
);
"""

# 19 columns (no redundant `path` column — reconstructed from parent_id + name)
_DIR_COLS = (
    "id, parent_id, root_id, name, mode, uid, gid, "
    "dev, ino, nlink, size, apparent_size, mtime_ns, ctime_ns, "
    "total_size, total_apparent_size, file_count, dir_count, deep_mtime_ns"
)

_DIR_COLS_D = ", ".join(f"d.{c.strip()}" for c in _DIR_COLS.split(","))
_DIR_COLS_WITH_BLOB = _DIR_COLS + ", files_blob"
_DIR_COLS_D_WITH_BLOB = _DIR_COLS_D + ", d.files_blob"


def _dir_row_to_entry(row: Tuple, path: str) -> Entry:
    return Entry(
        id=row[0], parent_id=row[1], root_id=row[2], name=row[3], path=path,
        is_dir=True, ftype=FTYPE_DIR, mode=row[4], uid=row[5], gid=row[6],
        dev=row[7], ino=row[8], nlink=row[9], size=row[10], apparent_size=row[11],
        mtime_ns=row[12], ctime_ns=row[13], total_size=row[14],
        total_apparent_size=row[15], file_count=row[16], dir_count=row[17],
        deep_mtime_ns=row[18],
    )


def _file_record_to_entry(
    dir_id: int, root_id: int, dir_path: str, idx: int, rec: FileRecord
) -> Entry:
    return Entry(
        id=synthetic_file_id(dir_id, idx), parent_id=dir_id, root_id=root_id,
        name=rec.name, path=join_child_path(dir_path, rec.name), is_dir=False,
        ftype=rec.ftype, mode=rec.mode, uid=rec.uid, gid=rec.gid, dev=rec.dev,
        ino=rec.ino, nlink=rec.nlink, size=rec.size, apparent_size=rec.apparent_size,
        mtime_ns=rec.mtime_ns, ctime_ns=rec.ctime_ns, total_size=rec.size,
        total_apparent_size=rec.apparent_size, file_count=0, dir_count=0,
        deep_mtime_ns=rec.mtime_ns,
    )


def unpack_dir_file_entries(dir_row_with_blob: Tuple, dir_path: str) -> List[Entry]:
    """Unpack all child file Entry objects from a `_DIR_COLS_WITH_BLOB` row."""
    blob = dir_row_with_blob[19]
    if not blob:
        return []
    dir_id, root_id = dir_row_with_blob[0], dir_row_with_blob[2]
    records = unpack_files_blob(
        dir_row_with_blob[5], dir_row_with_blob[6], dir_row_with_blob[7], dir_row_with_blob[12], blob
    )
    return [
        _file_record_to_entry(dir_id, root_id, dir_path, idx, rec)
        for idx, rec in enumerate(records)
    ]


def _sort_entries(
    entries: List[Entry], *, sort_by: str, descending: bool, dirs_first: bool
) -> List[Entry]:
    key_map = {
        "size": lambda e: e.total_size,
        "disk-usage": lambda e: e.total_size,
        "apparent": lambda e: e.total_apparent_size,
        "apparent-size": lambda e: e.total_apparent_size,
        "name": lambda e: e.name.lower(),
        "count": lambda e: e.file_count + e.dir_count,
        "itemcount": lambda e: e.file_count + e.dir_count,
        "mtime": lambda e: e.deep_mtime_ns,
        "deep-mtime": lambda e: e.deep_mtime_ns,
    }
    key_fn = key_map.get(sort_by, key_map["size"])
    entries.sort(key=lambda e: e.name.lower())
    if sort_by == "name":
        if descending:
            entries.reverse()
    else:
        entries.sort(key=key_fn, reverse=descending)
    if dirs_first:
        entries.sort(key=lambda e: not e.is_dir)
    return entries
