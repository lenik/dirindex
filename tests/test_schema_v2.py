# Copyright (C) 2026 Lenik <dirindex@bodz.net>
# SPDX-License-Identifier: AGPL-3.0-or-later

from __future__ import annotations

import contextlib
import io
import os
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path

from dirindex.blob import (
    FileRecord,
    build_dir_fts_text,
    pack_files_blob,
    unpack_file_names,
    unpack_files_blob,
)
from dirindex.cli import main as cli_main
from dirindex.db import (
    DirIndexDB,
    FTYPE_REG,
    FTYPE_SYMLINK,
    LegacySchemaError,
    SCHEMA_VERSION,
    UnsupportedSchemaError,
)
from dirindex.indexer import DirectoryIndexer
from dirindex.locate import locate_entries
from dirindex.migrate import MigrationProgress, detect_schema_version, migrate_database, migrate_v1_to_v2


class BlobAndSchemaV2Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="dirindex_v2_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_blob_roundtrip_edge_cases(self) -> None:
        self.assertIsNone(pack_files_blob(1000, 1000, 42, 1_700_000_000_000_000_000, []))
        self.assertEqual(unpack_files_blob(1000, 1000, 42, 0, None), [])
        self.assertEqual(unpack_file_names(None), [])

        records = [
            FileRecord(
                name="zebra.txt",
                ftype=FTYPE_REG,
                mode=0o100644,
                uid=0,
                gid=0,
                dev=100,
                ino=(1 << 62) + 7,
                nlink=1,
                size=4096,
                apparent_size=123,
                mtime_ns=-5_000_000_000,  # pre-1970 negative timestamp
                ctime_ns=1_700_000_000_123_456_789,
            ),
            FileRecord(
                name="中文_file (1).py",
                ftype=FTYPE_SYMLINK,
                mode=0o120777,
                uid=1000,
                gid=1000,
                dev=42,
                ino=12345,
                nlink=1,
                size=0,
                apparent_size=16,
                mtime_ns=1_720_000_000_000_000_000,
                ctime_ns=1_720_000_000_000_000_000,
            ),
            FileRecord(
                name="alpha.bin",
                ftype=FTYPE_REG,
                mode=0o100755,
                uid=1000,
                gid=100,
                dev=42,
                ino=99999999,
                nlink=3,
                size=65536,
                apparent_size=65536,
                mtime_ns=1_720_000_001_000_000_000,
                ctime_ns=1_720_000_001_000_000_000,
            ),
        ]

        blob = pack_files_blob(1000, 1000, 42, 1_720_000_000_000_000_000, records)
        self.assertIsNotNone(blob)
        # Sorted order by name
        expected = sorted(records, key=lambda r: r.name)
        self.assertEqual(unpack_file_names(blob), [r.name for r in expected])
        decoded = unpack_files_blob(1000, 1000, 42, 1_720_000_000_000_000_000, blob)
        self.assertEqual(decoded, expected)

        txt = build_dir_fts_text("/tmp/demo", blob)
        self.assertTrue(txt.startswith("/tmp/demo\n"))
        self.assertIn("中文_file (1).py", txt)

    def test_large_dir_blob_compression_ratio(self) -> None:
        base_t = 1_720_000_000_000_000_000
        records = [
            FileRecord(
                name=f"module_{i:04d}_handler.py",
                ftype=FTYPE_REG,
                mode=0o100644,
                uid=1000,
                gid=1000,
                dev=42,
                ino=100000 + i,
                nlink=1,
                size=4096,
                apparent_size=1200 + i,
                mtime_ns=base_t + i * 1_000_000,
                ctime_ns=base_t + i * 1_000_000,
            )
            for i in range(200)
        ]
        blob = pack_files_blob(1000, 1000, 42, base_t, records)
        assert blob is not None
        # 200 files with full stat metadata should pack well below 15 bytes/file!
        self.assertLess(len(blob), 200 * 15)
        self.assertEqual(unpack_files_blob(1000, 1000, 42, base_t, blob), records)

    def test_dir_mtime_seed_change_preserves_child_file_metadata(self) -> None:
        tree = self.tmp / "seed_tree"
        tree.mkdir()
        f1 = tree / "keep.txt"
        f1.write_bytes(b"hello world")
        t_file = 1_710_000_000
        t_dir1 = 1_700_000_000
        t_dir2 = 1_725_000_000
        os.utime(f1, (t_file, t_file))
        os.utime(tree, (t_dir1, t_dir1))

        db_path = str(self.tmp / "seed.db")
        with DirIndexDB(db_path) as db:
            DirectoryIndexer(db).index_path(str(tree))
            before = db.get_entry_by_path(os.path.realpath(f1))
            assert before is not None

            # Change ONLY the directory's own mtime (delta seed) without touching keep.txt
            os.utime(tree, (t_dir2, t_dir2))
            DirectoryIndexer(db).index_path(str(tree))
            after = db.get_entry_by_path(os.path.realpath(f1))
            assert after is not None

            self.assertEqual(after.mtime_ns, before.mtime_ns)
            self.assertEqual(after.size, before.size)
            self.assertEqual(after.apparent_size, before.apparent_size)
            self.assertEqual(after.ino, before.ino)

    def test_legacy_v1_schema_rejected_ro_and_auto_upgraded_rw(self) -> None:
        db_path = str(self.tmp / "legacy.db")
        # Create a minimal legacy v1 database
        conn = sqlite3.connect(db_path)
        conn.executescript(
            """
            CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            INSERT INTO meta(key, value) VALUES ('schema_version', '1');
            CREATE TABLE entries (id INTEGER PRIMARY KEY, path TEXT UNIQUE);
            """
        )
        conn.commit()
        conn.close()

        with self.assertRaises(LegacySchemaError):
            DirIndexDB(db_path, read_only=True)

        # Opening read-write should auto-recreate as compact schema v2 with 16 KiB pages
        tree = self.tmp / "upgraded"
        tree.mkdir()
        (tree / "sample.txt").write_text("upgraded", encoding="utf-8")

        with DirIndexDB(db_path, read_only=False) as db:
            self.assertEqual(int(db.get_meta("schema_version") or "0"), SCHEMA_VERSION)
            self.assertEqual(db.conn.execute("PRAGMA page_size").fetchone()[0], 16384)
            DirectoryIndexer(db).index_path(str(tree))
            hits = [e.name for e in locate_entries(db, ["sample.txt"])]
            self.assertEqual(hits, ["sample.txt"])

    def test_migrate_v1_to_v2_streaming(self) -> None:
        v1_path = str(self.tmp / "src_v1.db")
        v2_path = str(self.tmp / "dst_v2.db")
        conn = sqlite3.connect(v1_path)
        conn.executescript(
            """
            CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            INSERT INTO meta VALUES ('schema_version', '1');
            CREATE TABLE roots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                path TEXT NOT NULL UNIQUE,
                entry_id INTEGER,
                last_scan_ns INTEGER NOT NULL DEFAULT 0,
                last_duration_ms INTEGER NOT NULL DEFAULT 0,
                prune_paths TEXT NOT NULL DEFAULT '[]',
                one_file_system INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE entries (
                id INTEGER PRIMARY KEY, parent_id INTEGER, root_id INTEGER NOT NULL,
                name TEXT NOT NULL, path TEXT NOT NULL UNIQUE, is_dir INTEGER NOT NULL,
                ftype INTEGER NOT NULL, mode INTEGER NOT NULL, uid INTEGER NOT NULL,
                gid INTEGER NOT NULL, dev INTEGER NOT NULL, ino INTEGER NOT NULL,
                nlink INTEGER NOT NULL, size INTEGER NOT NULL, apparent_size INTEGER NOT NULL,
                mtime_ns INTEGER NOT NULL, ctime_ns INTEGER NOT NULL,
                total_size INTEGER NOT NULL, total_apparent_size INTEGER NOT NULL,
                file_count INTEGER NOT NULL, dir_count INTEGER NOT NULL,
                deep_mtime_ns INTEGER NOT NULL
            );
            INSERT INTO roots VALUES (1, '/demo', 1, 100, 10, '[]', 0);
            INSERT INTO entries VALUES (1, NULL, 1, 'demo', '/demo', 1, 1, 16877, 1000, 1000, 1, 10, 2, 4096, 4096, 1000, 1000, 8192, 5096, 1, 1, 2000);
            INSERT INTO entries VALUES (2, 1, 1, 'sub', '/demo/sub', 1, 1, 16877, 1000, 1000, 1, 11, 2, 4096, 4096, 1000, 1000, 4096, 1000, 1, 0, 2000);
            INSERT INTO entries VALUES (3, 2, 1, 'hello.txt', '/demo/sub/hello.txt', 0, 0, 33188, 1000, 1000, 1, 12, 1, 4096, 1000, 2000, 2000, 4096, 1000, 0, 0, 2000);
            """
        )
        conn.commit()
        conn.close()

        res = migrate_v1_to_v2(v1_path, v2_path, verbose=False, optimize=True, vacuum=True)
        self.assertEqual(res["dirs"], 2)
        self.assertEqual(res["files"], 1)

        # Complete migration from v2 -> current SCHEMA_VERSION (v3)
        mres = migrate_database(v2_path, quiet=True)
        self.assertTrue(mres["migrated"])
        self.assertEqual(mres["from_version"], 2)
        self.assertEqual(mres["to_version"], SCHEMA_VERSION)

        with DirIndexDB(v2_path, read_only=True) as db:
            e = db.get_entry_by_path("/demo/sub/hello.txt")
            self.assertIsNotNone(e)
            assert e is not None
            self.assertEqual(e.apparent_size, 1000)
            hits = [h.path for h in locate_entries(db, ["sub/hello.txt"])]
            self.assertEqual(hits, ["/demo/sub/hello.txt"])

    def test_schema_v3_optimizations_index_user_version_and_auto_vacuum(self) -> None:
        db_path = str(self.tmp / "v3_new.db")
        with DirIndexDB(db_path, read_only=False) as db:
            self.assertEqual(int(db.get_meta("schema_version") or "0"), 3)
            self.assertEqual(db.conn.execute("PRAGMA user_version").fetchone()[0], 3)
            self.assertEqual(db.conn.execute("PRAGMA auto_vacuum").fetchone()[0], 2)  # INCREMENTAL
            indexes = {
                r[0]
                for r in db.conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
            }
            self.assertIn("idx_dirs_root_id", indexes)

    def test_auto_migrate_v2_to_v3_on_cli_query_and_stderr_message(self) -> None:
        # Build a genuine Schema v2 DB (without idx_dirs_root_id and user_version=0)
        tree = self.tmp / "v2_tree"
        (tree / "sub").mkdir(parents=True)
        (tree / "sub" / "hello.txt").write_bytes(b"hello world" * 100)
        db_path = str(self.tmp / "v2_legacy.db")

        with DirIndexDB(db_path, read_only=False) as db:
            DirectoryIndexer(db).index_path(str(tree))
            db.conn.execute("DROP INDEX IF EXISTS idx_dirs_root_id")
            db.conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_version', '2')")
            db.conn.execute("PRAGMA user_version = 0")
            db.conn.commit()
            db.finalize_for_readers()

        # Direct RO open raises LegacySchemaError
        with self.assertRaises(LegacySchemaError):
            DirIndexDB(db_path, read_only=True)

        # CLI query auto-migrates v2 -> v3, shows "migrating..." on stderr, keeps stdout clean
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli_main(["dirindex", "-f", db_path, "du", "-s", str(tree)])
        self.assertEqual(rc, 0, msg=err.getvalue())
        self.assertIn("migrating database", err.getvalue())
        self.assertIn("v2 to v3", err.getvalue())
        self.assertIn(str(tree), out.getvalue())
        self.assertNotIn("migrating", out.getvalue())

        # Verify DB is now v3 with idx_dirs_root_id and preserved data
        with DirIndexDB(db_path, read_only=True) as db:
            self.assertEqual(detect_schema_version(db.conn), 3)
            self.assertEqual(db.conn.execute("PRAGMA user_version").fetchone()[0], 3)
            indexes = {
                r[0]
                for r in db.conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
            }
            self.assertIn("idx_dirs_root_id", indexes)
            self.assertIsNotNone(db.get_entry_by_path(os.path.realpath(tree / "sub" / "hello.txt")))

    def test_auto_migrate_v1_to_v3_in_place_verbose_and_tty_progress(self) -> None:
        v1_path = str(self.tmp / "inplace_v1.db")
        conn = sqlite3.connect(v1_path)
        conn.executescript(
            """
            CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            INSERT INTO meta VALUES ('schema_version', '1');
            CREATE TABLE roots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                path TEXT NOT NULL UNIQUE,
                entry_id INTEGER,
                last_scan_ns INTEGER NOT NULL DEFAULT 0,
                last_duration_ms INTEGER NOT NULL DEFAULT 0,
                prune_paths TEXT NOT NULL DEFAULT '[]',
                one_file_system INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE entries (
                id INTEGER PRIMARY KEY, parent_id INTEGER, root_id INTEGER NOT NULL,
                name TEXT NOT NULL, path TEXT NOT NULL UNIQUE, is_dir INTEGER NOT NULL,
                ftype INTEGER NOT NULL, mode INTEGER NOT NULL, uid INTEGER NOT NULL,
                gid INTEGER NOT NULL, dev INTEGER NOT NULL, ino INTEGER NOT NULL,
                nlink INTEGER NOT NULL, size INTEGER NOT NULL, apparent_size INTEGER NOT NULL,
                mtime_ns INTEGER NOT NULL, ctime_ns INTEGER NOT NULL,
                total_size INTEGER NOT NULL, total_apparent_size INTEGER NOT NULL,
                file_count INTEGER NOT NULL, dir_count INTEGER NOT NULL,
                deep_mtime_ns INTEGER NOT NULL
            );
            INSERT INTO roots VALUES (1, '/demo', 1, 100, 10, '[]', 0);
            INSERT INTO entries VALUES (1, NULL, 1, 'demo', '/demo', 1, 1, 16877, 1000, 1000, 1, 10, 2, 4096, 4096, 1000, 1000, 8192, 5096, 1, 1, 2000);
            INSERT INTO entries VALUES (2, 1, 1, 'sub', '/demo/sub', 1, 1, 16877, 1000, 1000, 1, 11, 2, 4096, 4096, 1000, 1000, 4096, 1000, 1, 0, 2000);
            INSERT INTO entries VALUES (3, 2, 1, 'hello.txt', '/demo/sub/hello.txt', 0, 0, 33188, 1000, 1000, 1, 12, 1, 4096, 1000, 2000, 2000, 4096, 1000, 0, 0, 2000);
            """
        )
        conn.commit()
        conn.close()

        class _FakeTTY(io.StringIO):
            encoding = "utf-8"

            def isatty(self) -> bool:
                return True

        tty_err = _FakeTTY()
        res = migrate_database(v1_path, verbose=1, show_progress=True, stream=tty_err)
        self.assertTrue(res["migrated"])
        self.assertEqual(res["from_version"], 1)
        self.assertEqual(res["to_version"], SCHEMA_VERSION)
        err_text = tty_err.getvalue()
        self.assertIn("migrating database", err_text)
        self.assertIn("v1 -> v2", err_text)
        self.assertIn("v2 -> v3", err_text)
        self.assertIn("\r\033[K", err_text)  # TTY spinner / live line animation

        # Data must be preserved end-to-end
        with DirIndexDB(v1_path, read_only=True) as db:
            hits = [h.path for h in locate_entries(db, ["hello.txt"])]
            self.assertEqual(hits, ["/demo/sub/hello.txt"])

    def test_unsupported_future_schema_version_rejected(self) -> None:
        future_path = str(self.tmp / "future.db")
        conn = sqlite3.connect(future_path)
        conn.executescript(
            """
            CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            INSERT INTO meta VALUES ('schema_version', '999');
            PRAGMA user_version = 999;
            """
        )
        conn.commit()
        conn.close()

        with self.assertRaises(UnsupportedSchemaError):
            DirIndexDB(future_path, read_only=True)
        with self.assertRaises(UnsupportedSchemaError):
            DirIndexDB(future_path, read_only=False)

        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli_main(["dirindex", "-f", future_path, "info"])
        self.assertEqual(rc, 1)
        self.assertIn("newer schema v999", err.getvalue())

    def test_readonly_open_on_wal_db_in_nonwritable_dir_and_finalize_for_readers(self) -> None:
        ro_dir = self.tmp / "ro_dir"
        ro_dir.mkdir()
        db_path = str(ro_dir / "wal.db")
        tree = self.tmp / "wal_tree"
        tree.mkdir()
        (tree / "item.txt").write_text("hello", encoding="utf-8")

        with DirIndexDB(db_path, read_only=False) as db:
            DirectoryIndexer(db).index_path(str(tree))
            # Leave DB intentionally in WAL mode to test immutable=1 fallback
            self.assertEqual(db.conn.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")

        os.chmod(db_path, 0o444)
        os.chmod(ro_dir, 0o555)
        try:
            with DirIndexDB(db_path, read_only=True) as db:
                hits = [h.name for h in locate_entries(db, ["item.txt"])]
                self.assertEqual(hits, ["item.txt"])
        finally:
            os.chmod(ro_dir, 0o755)
            os.chmod(db_path, 0o644)

        with DirIndexDB(db_path, read_only=False) as db:
            db.finalize_for_readers()
            self.assertEqual(db.conn.execute("PRAGMA journal_mode").fetchone()[0].lower(), "delete")


if __name__ == "__main__":
    unittest.main()
