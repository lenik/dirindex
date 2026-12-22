# Copyright (C) 2026 Lenik <dirindex@bodz.net>
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Versioned SQLite schema migration framework with progress animation and verbosity levels."""

from __future__ import annotations

import os
import shutil
import sqlite3
import stat
import sys
import time
from typing import Callable, Dict, List, Optional, TextIO, Tuple

from .blob import (
    FileRecord,
    build_dir_fts_text,
    pack_files_blob,
    unpack_files_blob,
)
from .db_models import SCHEMA_VERSION, UnsupportedSchemaError
from .progress import _fmt_elapsed

_SPINNER_UTF8 = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")
_SPINNER_ASCII = ("|", "/", "-", "\\")

_V1_REQUIRED_ENTRY_COLS = {
    "id", "parent_id", "root_id", "name", "is_dir", "ftype",
    "mode", "uid", "gid", "dev", "ino", "nlink", "size", "apparent_size",
    "mtime_ns", "ctime_ns", "total_size", "total_apparent_size",
    "file_count", "dir_count", "deep_mtime_ns",
}


def detect_schema_version(conn: sqlite3.Connection) -> Optional[int]:
    """Detect schema version of an open SQLite connection (None if brand new/empty)."""
    tables = {
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    if not tables:
        return None

    if "meta" in tables:
        row = conn.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'"
        ).fetchone()
        if row is not None:
            try:
                return int(row[0])
            except ValueError:
                pass

    user_ver = int(conn.execute("PRAGMA user_version").fetchone()[0])
    if user_ver > 0:
        return user_ver

    if "entries" in tables and "dirs" not in tables:
        return 1
    if "dirs" in tables:
        indexes = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            ).fetchall()
        }
        return 3 if "idx_dirs_root_id" in indexes else 2
    return 0


class MigrationProgress:
    """Reports schema migration status to stderr with optional spinner animation and details."""

    def __init__(
        self,
        stream: Optional[TextIO] = None,
        *,
        verbose: int = 0,
        show_progress: bool = False,
        quiet: bool = False,
        tty_interval: float = 0.1,
        pipe_interval: float = 3.0,
    ) -> None:
        self.stream = stream if stream is not None else sys.stderr
        self.verbose = verbose
        self.show_progress = show_progress
        self.quiet = quiet
        self.is_tty = bool(getattr(self.stream, "isatty", lambda: False)())
        self.animate = (show_progress or verbose >= 2) and not quiet
        self.interval = tty_interval if self.is_tty else pipe_interval
        self.t0 = time.monotonic()
        self.last_draw = 0.0
        self.frame = 0
        self.drawn = False
        self.current_phase = ""
        enc = (getattr(self.stream, "encoding", None) or "").lower()
        self._frames = _SPINNER_UTF8 if "utf" in enc else _SPINNER_ASCII

    def _clear_live_line(self) -> None:
        if self.is_tty and self.drawn:
            self.stream.write("\r\033[K")
            self.stream.flush()
            self.drawn = False

    def start(self, db_path: str, from_ver: int, to_ver: int) -> None:
        if not self.quiet:
            self._clear_live_line()
            self.stream.write(
                f"dirindex: migrating database {db_path} from schema v{from_ver} to v{to_ver}...\n"
            )
            self.stream.flush()

    def detail(self, message: str, *, level: int = 1) -> None:
        if self.quiet or self.verbose < level:
            return
        self._clear_live_line()
        self.stream.write(f"  {message}\n")
        self.stream.flush()

    def phase(self, message: str) -> None:
        self.current_phase = message
        if self.quiet:
            return
        if self.animate:
            self._draw(message, force=True)
        elif self.verbose >= 1:
            self._clear_live_line()
            self.stream.write(f"  {message}...\n")
            self.stream.flush()

    def tick(
        self,
        done: int,
        *,
        total: Optional[int] = None,
        unit: str = "items",
        extra: str = "",
    ) -> None:
        if not self.animate:
            return
        now = time.monotonic()
        if now - self.last_draw < self.interval:
            return
        pct = f" ({(done / total) * 100.0:.1f}%)" if total and total > 0 else ""
        tail = f" {extra}" if extra else ""
        msg = f"{self.current_phase}: {done:,} {unit}{pct}{tail}"
        self._draw(msg, force=True)

    def _draw(self, text: str, *, force: bool = False) -> None:
        now = time.monotonic()
        if not force and (now - self.last_draw < self.interval):
            return
        self.last_draw = now
        elapsed = _fmt_elapsed(now - self.t0)
        spin = self._frames[self.frame % len(self._frames)]
        self.frame += 1
        line = f"{spin} migrating: {text} [{elapsed}]"
        if self.is_tty:
            width = shutil.get_terminal_size((80, 24)).columns
            self.stream.write(f"\r\033[K{line[: width - 1]}")
            self.stream.flush()
            self.drawn = True
        else:
            self.stream.write(f"  {text} [{elapsed}]\n")
            self.stream.flush()

    def finish(self, from_ver: int, to_ver: int, elapsed_s: float, summary: str = "") -> None:
        self._clear_live_line()
        if self.quiet:
            return
        extra = f" ({summary})" if summary and self.verbose >= 1 else ""
        self.stream.write(
            f"dirindex: migration complete (v{from_ver} -> v{to_ver}) in {elapsed_s:.1f}s{extra}\n"
        )
        self.stream.flush()


def migrate_v1_to_v2(
    src_path: str,
    dst_path: str,
    *,
    verbose: bool = True,
    optimize: bool = True,
    vacuum: bool = True,
    reporter: Optional[MigrationProgress] = None,
) -> dict:
    """Convert a Schema v1 `dirindex.db` into a compact pathless Schema v2 database."""
    t0 = time.monotonic()
    if os.path.exists(dst_path):
        os.unlink(dst_path)

    rep = reporter or MigrationProgress(
        verbose=1 if verbose else 0,
        show_progress=False,
        quiet=not verbose,
    )

    src = sqlite3.connect(f"file:{src_path}?immutable=1", uri=True)
    dst = sqlite3.connect(dst_path)
    dst.execute("PRAGMA page_size = 16384")
    dst.execute("PRAGMA auto_vacuum = INCREMENTAL")
    dst.execute("PRAGMA journal_mode = OFF")
    dst.execute("PRAGMA synchronous = OFF")
    dst.execute("PRAGMA locking_mode = EXCLUSIVE")
    dst.execute("PRAGMA temp_store = MEMORY")
    dst.execute("PRAGMA cache_size = -262144")  # 256 MiB
    dst.execute("PRAGMA foreign_keys = OFF")

    dst.executescript(
        """
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID;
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
    meta_map["schema_version"] = "2"
    dst.executemany("INSERT INTO meta(key, value) VALUES (?, ?)", list(meta_map.items()))

    roots_rows = src.execute(
        "SELECT id, path, entry_id, last_scan_ns, last_duration_ms, prune_paths, one_file_system FROM roots"
    ).fetchall()
    dst.executemany(
        "INSERT INTO roots(id, path, entry_id, last_scan_ns, last_duration_ms, prune_paths, one_file_system) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        roots_rows,
    )

    total_entries: Optional[int] = None
    if rep.animate or rep.verbose >= 1:
        try:
            total_entries = int(src.execute("SELECT COUNT(*) FROM entries").fetchone()[0])
        except sqlite3.Error:
            total_entries = None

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

    rep.phase("v1 -> v2: streaming entries")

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
        processed = n_dirs + n_files
        if processed % 10000 == 0:
            rep.tick(
                processed,
                total=total_entries,
                unit="entries",
                extra=f"({n_dirs:,} dirs, {n_files:,} files)",
            )
        if not rep.animate and rep.verbose >= 1 and processed % 1_000_000 == 0:
            elapsed = time.monotonic() - t0
            rep.detail(
                f"migrated {processed:,} entries ({n_dirs:,} dirs, {n_files:,} files) in {elapsed:.1f}s"
            )

    _flush_cur_files()
    _flush_file_updates()
    _flush_dirs()
    dst.commit()
    src.close()
    dir_seeds.clear()
    seen_file_parents.clear()

    t1 = time.monotonic()
    rep.detail(
        f"pass 1 done ({n_dirs:,} dirs, {n_files:,} files, {merges} merges) in {t1 - t0:.1f}s"
    )
    rep.phase("v1 -> v2: building dirs_fts trigram index")

    dst.execute(
        "CREATE VIRTUAL TABLE dirs_fts USING fts5("
        "txt, content='', detail=none, columnsize=0, tokenize='trigram')"
    )

    fts_batch: List[Tuple[int, str]] = []
    fts_done = 0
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
            fts_done += 1
            if len(fts_batch) >= 10000:
                dst.executemany("INSERT INTO dirs_fts(rowid, txt) VALUES (?, ?)", fts_batch)
                fts_batch.clear()
                rep.tick(fts_done, total=n_dirs or None, unit="dirs")
    if fts_batch:
        dst.executemany("INSERT INTO dirs_fts(rowid, txt) VALUES (?, ?)", fts_batch)
        fts_batch.clear()
    dst.commit()

    if optimize:
        rep.phase("v1 -> v2: optimizing dirs_fts")
        dst.execute("INSERT INTO dirs_fts(dirs_fts) VALUES('optimize')")
        dst.commit()

    if vacuum:
        rep.phase("v1 -> v2: vacuuming database")
        dst.execute("VACUUM")

    dst.execute("PRAGMA user_version = 2")
    dst.execute("PRAGMA locking_mode = NORMAL")
    dst.execute("PRAGMA journal_mode = DELETE")
    dst.close()

    total_s = time.monotonic() - t0
    dst_size = os.path.getsize(dst_path)
    rep.detail(
        f"v1 -> v2 finished in {total_s:.1f}s -> {dst_path}: "
        f"{dst_size / 1048576:.2f} MiB ({dst_size / max(n_dirs + n_files, 1):.1f} B/entry)"
    )
    return {
        "dirs": n_dirs,
        "files": n_files,
        "merges": merges,
        "size_bytes": dst_size,
        "elapsed_s": total_s,
    }


def _can_stream_migrate_v1(db_path: str) -> bool:
    """Return True if `db_path` has intact Schema v1 `roots` and `entries` tables."""
    conn = sqlite3.connect(f"file:{db_path}?immutable=1", uri=True)
    try:
        tables = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "roots" not in tables or "entries" not in tables:
            return False
        cols = {
            r[1] for r in conn.execute("PRAGMA table_info(entries)").fetchall()
        }
        return _V1_REQUIRED_ENTRY_COLS.issubset(cols)
    except sqlite3.Error:
        return False
    finally:
        conn.close()


def _step_v1_to_v2(db_path: str, reporter: MigrationProgress) -> int:
    """Migration step: Schema v1 -> Schema v2 (in-place atomic replacement)."""
    old_mode: Optional[int] = None
    try:
        old_mode = stat.S_IMODE(os.stat(db_path).st_mode)
    except OSError:
        pass

    tmp_path = db_path + ".migrating.tmp"
    try:
        if _can_stream_migrate_v1(db_path):
            migrate_v1_to_v2(
                db_path,
                tmp_path,
                verbose=reporter.verbose >= 1,
                optimize=True,
                vacuum=True,
                reporter=reporter,
            )
        else:
            reporter.phase("v1 -> v2: recreating incomplete v1 database in compact v2 format")
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
            conn = sqlite3.connect(tmp_path)
            conn.execute("PRAGMA page_size = 16384")
            conn.execute("PRAGMA auto_vacuum = INCREMENTAL")
            conn.executescript(
                """
                CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID;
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
                CREATE VIRTUAL TABLE dirs_fts USING fts5(
                    txt, content='', detail=none, columnsize=0, tokenize='trigram'
                );
                """
            )
            now = str(time.time_ns())
            conn.executemany(
                "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                [("schema_version", "2"), ("created_at_ns", now), ("updated_at_ns", now)],
            )
            conn.execute("PRAGMA user_version = 2")
            conn.commit()
            conn.close()

        if old_mode is not None:
            try:
                os.chmod(tmp_path, old_mode)
            except OSError:
                pass

        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = db_path + suffix
            try:
                if os.path.exists(sidecar):
                    os.unlink(sidecar)
            except OSError:
                pass

        os.replace(tmp_path, db_path)
    except Exception:
        try:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
        except OSError:
            pass
        raise

    return 2


def _step_v2_to_v3(db_path: str, reporter: MigrationProgress) -> int:
    """Migration step: Schema v2 -> Schema v3 (idx_dirs_root_id, user_version, PRAGMA optimize)."""
    t0 = time.monotonic()
    conn = sqlite3.connect(db_path, timeout=60.0)
    try:
        conn.execute("PRAGMA temp_store = MEMORY")
        conn.execute("PRAGMA cache_size = -65536")

        reporter.phase("v2 -> v3: creating idx_dirs_root_id index")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_dirs_root_id ON dirs(root_id)")

        reporter.phase("v2 -> v3: updating schema metadata and running PRAGMA optimize")
        now = str(time.time_ns())
        conn.executemany(
            "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
            [
                ("schema_version", "3"),
                ("migrated_from_version", "2"),
                ("migrated_at_ns", now),
            ],
        )
        conn.execute("PRAGMA user_version = 3")
        conn.commit()
        conn.execute("PRAGMA optimize")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("PRAGMA journal_mode = DELETE")
    finally:
        conn.close()

    reporter.detail(f"v2 -> v3 finished in {time.monotonic() - t0:.2f}s")
    return 3


# Ordered registry of step-by-step schema migrations: from_version -> step_fn(db_path, reporter) -> next_version
MIGRATIONS: Dict[int, Callable[[str, MigrationProgress], int]] = {
    1: _step_v1_to_v2,
    2: _step_v2_to_v3,
}


def migrate_database(
    db_path: str,
    *,
    verbose: int = 0,
    show_progress: bool = False,
    quiet: bool = False,
    target_version: int = SCHEMA_VERSION,
    stream: Optional[TextIO] = None,
) -> dict:
    """Auto-migrate `db_path` step-by-step up to `target_version`.

    Safe to call when already at `target_version` (no-op). Raises
    `UnsupportedSchemaError` if the database schema is newer than `target_version`.
    """
    if not os.path.exists(db_path):
        return {"migrated": False, "from_version": None, "to_version": None}

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=30.0)
    try:
        from_ver = detect_schema_version(conn)
    except sqlite3.OperationalError:
        conn.close()
        conn = sqlite3.connect(f"file:{db_path}?immutable=1", uri=True, timeout=30.0)
        from_ver = detect_schema_version(conn)
    finally:
        conn.close()

    if from_ver is None or from_ver == target_version:
        return {"migrated": False, "from_version": from_ver, "to_version": from_ver}

    if from_ver > target_version:
        raise UnsupportedSchemaError(
            f"Database {db_path} uses newer schema v{from_ver}; "
            f"this dirindex supports up to v{target_version}. Please upgrade dirindex.",
            db_version=from_ver,
        )

    reporter = MigrationProgress(
        stream=stream,
        verbose=verbose,
        show_progress=show_progress,
        quiet=quiet,
    )
    t0 = time.monotonic()
    reporter.start(db_path, from_ver, target_version)

    cur = from_ver
    while cur < target_version:
        step = MIGRATIONS.get(cur)
        if step is None:
            raise UnsupportedSchemaError(
                f"No migration path from schema v{cur} to v{target_version} for {db_path}.",
                db_version=cur,
            )
        cur = step(db_path, reporter)

    elapsed = time.monotonic() - t0
    size_mib = os.path.getsize(db_path) / 1048576 if os.path.exists(db_path) else 0.0
    reporter.finish(from_ver, cur, elapsed, summary=f"{size_mib:.2f} MiB")
    return {
        "migrated": True,
        "from_version": from_ver,
        "to_version": cur,
        "elapsed_s": elapsed,
    }


def main(argv: Optional[List[str]] = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) == 1:
        migrate_database(args[0], verbose=1, show_progress=True)
        return 0
    if len(args) == 2:
        migrate_v1_to_v2(args[0], args[1], verbose=True, optimize=True, vacuum=True)
        migrate_database(args[1], verbose=1, show_progress=True)
        return 0
    print(
        "Usage:\n"
        "  python3 -m dirindex.migrate <db_path>              # in-place auto-migration to latest schema\n"
        "  python3 -m dirindex.migrate <v1_src.db> <dst.db>   # streaming migration to new file",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
