# Copyright (C) 2026 Lenik <dirindex@bodz.net>
# SPDX-License-Identifier: AGPL-3.0-or-later

from __future__ import annotations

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
from dirindex.db import DirIndexDB, FTYPE_REG, FTYPE_SYMLINK, LegacySchemaError, SCHEMA_VERSION
from dirindex.indexer import DirectoryIndexer
from dirindex.locate import locate_entries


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


if __name__ == "__main__":
    unittest.main()
