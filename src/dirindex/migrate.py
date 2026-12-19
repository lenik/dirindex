# Copyright (C) 2026 Lenik <dirindex@bodz.net>
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Fast streaming migration from legacy Schema v1 (entries) to compact Schema v2 (pathless dirs + files_blob)."""

from __future__ import annotations

import os
import sqlite3
import sys
import time
from typing import Dict, List, Optional, Tuple

from .blob import (
    FileRecord,
    build_dir_fts_text,
    pack_files_blob,
    unpack_files_blob,
)
from .db_models import SCHEMA_VERSION


def migrate_v1_to_v2(
    src_path: str,
    dst_path: str,
    *,
    verbose: bool = True,
    optimize: bool = True,
    vacuum: bool = True,
) -> dict:
    """Convert a Schema v1 `dirindex.db` into a compact pathless Schema v2 database."""
    t0 = time.monotonic()
    if os.path.exists(dst_path):
        os.unlink(dst_path)

    src = sqlite3.connect(f"file:{src_path}?immutable=1", uri=True)
    dst = sqlite3.connect(dst_path)
    dst.execute("PRAGMA page_size = 16384")
    dst.execute("PRAGMA journal_mode = OFF")
    dst.execute("PRAGMA synchronous = OFF")
    dst.execute("PRAGMA locking_mode = EXCLUSIVE")
    dst.execute("PRAGMA temp_store = MEMORY")
    dst.execute("PRAGMA cache_size = -262144")  # 256 MiB
    dst.execute("PRAGMA foreign_keys = OFF")

    dst.executescript(
        """
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE roots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            path TEXT NOT NULL UNIQUE,
            entry_id INTEGER,
            last_scan_ns INTEGER NOT NULL DEFAULT 0,
            last_duration_ms INTEGER NOT NULL DEFAULT 0,
            prune_paths TEXT NOT NULL DEFAULT '[]',
            one_file_system INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE dirs (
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
        """
    )

    meta_map = dict(src.execute("SELECT key, value FROM meta").fetchall())
    meta_map["schema_version"] = str(SCHEMA_VERSION)
    dst.executemany("INSERT INTO meta(key, value) VALUES (?, ?)", list(meta_map.items()))

    roots_rows = src.execute(
        "SELECT id, path, entry_id, last_scan_ns, last_duration_ms, prune_paths, one_file_system FROM roots"
    ).fetchall()
    dst.executemany(
        "INSERT INTO roots(id, path, entry_id, last_scan_ns, last_duration_ms, prune_paths, one_file_system) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        roots_rows,
    )

    # Lightweight per-dir cache: dir_id -> (uid, gid, dev, mtime_ns)
    dir_seeds: Dict[int, Tuple[int, int, int, int]] = {}
    dir_batch: List[Tuple] = []
    file_update_batch: List[Tuple] = []

    insert_dir_sql = (
        "INSERT INTO dirs ("
        "id, parent_id, root_id, name, mode, uid, gid, dev, ino, nlink, "
        "size, apparent_size, mtime_ns, ctime_ns, "
        "total_size, total_apparent_size, file_count, dir_count, deep_mtime_ns, "
        "direct_file_size, direct_file_apparent, direct_file_count, direct_file_mtime_ns, files_blob"
        ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,0,0,0,NULL)"
    )
    update_files_sql = (
        "UPDATE dirs SET direct_file_size = ?, direct_file_apparent = ?, "
        "direct_file_count = ?, direct_file_mtime_ns = ?, files_blob = ? WHERE id = ?"
    )

    cur_parent: Optional[int] = None
    cur_files: List[FileRecord] = []
    seen_file_parents: set[int] = set()
    n_dirs = 0
    n_files = 0
    merges = 0

    def _flush_dirs() -> None:
        if dir_batch:
            dst.executemany(insert_dir_sql, dir_batch)
            dir_batch.clear()

    def _flush_file_updates() -> None:
        if file_update_batch:
            _flush_dirs()
            dst.executemany(update_files_sql, file_update_batch)
            file_update_batch.clear()

    def _flush_cur_files() -> None:
        nonlocal cur_parent, merges
        if cur_parent is None or not cur_files:
            cur_parent = None
            cur_files.clear()
            return
        pid = cur_parent
        seed = dir_seeds.get(pid)
        if seed is None:
            cur_parent = None
            cur_files.clear()
            return
        duid, dgid, ddev, dmtime = seed
        recs = list(cur_files)
        if pid in seen_file_parents:
            _flush_file_updates()
            old_blob = dst.execute("SELECT files_blob FROM dirs WHERE id = ?", (pid,)).fetchone()[0]
            if old_blob:
                existing = {f.name: f for f in unpack_files_blob(duid, dgid, ddev, dmtime, old_blob)}
                for r in recs:
                    existing[r.name] = r
                recs = list(existing.values())
                merges += 1
        seen_file_parents.add(pid)
        blob = pack_files_blob(duid, dgid, ddev, dmtime, recs)
        df_size = sum(r.size for r in recs)
        df_app = sum(r.apparent_size for r in recs)
        df_cnt = len(recs)
        df_mtime = max((r.mtime_ns for r in recs), default=0)
        file_update_batch.append((df_size, df_app, df_cnt, df_mtime, blob, pid))
        if len(file_update_batch) >= 5000:
            _flush_file_updates()
        cur_parent = None
        cur_files.clear()

    if verbose:
        print(f"migrate: pass 1 — streaming entries from {src_path}...", file=sys.stderr, flush=True)

    cur = src.execute(
        "SELECT id, parent_id, root_id, name, is_dir, ftype, "
        "mode, uid, gid, dev, ino, nlink, size, apparent_size, mtime_ns, ctime_ns, "
        "total_size, total_apparent_size, file_count, dir_count, deep_mtime_ns "
        "FROM entries"
    )
    for row in cur:
        if row[4]:  # is_dir
            n_dirs += 1
            dir_seeds[row[0]] = (row[7], row[8], row[9], row[14])
            dir_batch.append(
                (
                    row[0], row[1], row[2], row[3],
                    row[6], row[7], row[8], row[9], row[10], row[11],
                    row[12], row[13], row[14], row[15],
                    row[16], row[17], row[18], row[19], row[20],
                )
            )
            if len(dir_batch) >= 5000:
                _flush_dirs()
        else:
            n_files += 1
            pid = row[1]
            if pid != cur_parent:
                _flush_cur_files()
                cur_parent = pid
            cur_files.append(
                FileRecord(
                    row[3], row[5], row[6], row[7], row[8], row[9],
                    row[10], row[11], row[12], row[13], row[14], row[15],
                )
            )
        if verbose and (n_dirs + n_files) % 1_000_000 == 0:
            elapsed = time.monotonic() - t0
            print(
                f"  migrated {n_dirs + n_files:,} entries ({n_dirs:,} dirs, {n_files:,} files) in {elapsed:.1f}s",
                file=sys.stderr,
                flush=True,
            )

    _flush_cur_files()
    _flush_file_updates()
    _flush_dirs()
    dst.commit()
    src.close()
    dir_seeds.clear()
    seen_file_parents.clear()

    t1 = time.monotonic()
    if verbose:
        print(
            f"migrate: pass 1 done ({n_dirs:,} dirs, {n_files:,} files, {merges} merges) in {t1 - t0:.1f}s; "
            f"building dirs_fts...",
            file=sys.stderr,
            flush=True,
        )

    dst.execute(
        "CREATE VIRTUAL TABLE dirs_fts USING fts5("
        "txt, content='', detail=none, columnsize=0, tokenize='trigram')"
    )

    fts_batch: List[Tuple[int, str]] = []
    for _rid, rpath, rentry_id, *_rest in roots_rows:
        if rentry_id is None:
            continue
        cte = """
            WITH RECURSIVE tree(id, path) AS (
                SELECT id, ? FROM dirs WHERE id = ?
                UNION ALL
                SELECT d.id,
                       CASE WHEN tree.path = '/' THEN '/' || d.name ELSE tree.path || '/' || d.name END
                FROM dirs d JOIN tree ON d.parent_id = tree.id
            )
            SELECT d.id, tree.path, d.files_blob
            FROM dirs d JOIN tree ON d.id = tree.id
        """
        for did, dpath, fblob in dst.execute(cte, (rpath, rentry_id)):
            fts_batch.append((did, build_dir_fts_text(dpath, fblob)))
            if len(fts_batch) >= 10000:
                dst.executemany("INSERT INTO dirs_fts(rowid, txt) VALUES (?, ?)", fts_batch)
                fts_batch.clear()
    if fts_batch:
        dst.executemany("INSERT INTO dirs_fts(rowid, txt) VALUES (?, ?)", fts_batch)
        fts_batch.clear()
    dst.commit()

    if optimize:
        if verbose:
            print("migrate: optimizing dirs_fts...", file=sys.stderr, flush=True)
        dst.execute("INSERT INTO dirs_fts(dirs_fts) VALUES('optimize')")
        dst.commit()

    if vacuum:
        if verbose:
            print("migrate: vacuuming...", file=sys.stderr, flush=True)
        dst.execute("VACUUM")

    dst.execute("PRAGMA locking_mode = NORMAL")
    dst.execute("PRAGMA journal_mode = WAL")
    dst.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    dst.close()

    total_s = time.monotonic() - t0
    dst_size = os.path.getsize(dst_path)
    if verbose:
        print(
            f"migrate: finished in {total_s:.1f}s -> {dst_path}: "
            f"{dst_size / 1048576:.2f} MiB ({dst_size / 1e9:.3f} GB, "
            f"{dst_size / max(n_dirs + n_files, 1):.1f} B/entry)",
            file=sys.stderr,
            flush=True,
        )
    return {
        "dirs": n_dirs,
        "files": n_files,
        "merges": merges,
        "size_bytes": dst_size,
        "elapsed_s": total_s,
    }


def main(argv: Optional[List[str]] = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 2:
        print("Usage: python3 -m dirindex.migrate <v1_src.db> <v2_dst.db>", file=sys.stderr)
        return 2
    migrate_v1_to_v2(args[0], args[1], verbose=True, optimize=True, vacuum=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
