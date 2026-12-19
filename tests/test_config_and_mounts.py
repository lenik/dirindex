# Copyright (C) 2026 Lenik <dirindex@bodz.net>
# SPDX-License-Identifier: AGPL-3.0-or-later

from __future__ import annotations

import io
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import dirindex.config as cfg_mod
from dirindex.cli import _update_lock, main as cli_main
from dirindex.db import DirIndexDB, resolve_db_path
from dirindex.indexer import DirectoryIndexer


class ConfigAndMountsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="dirindex_cfg_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_parse_conf_and_datadir_resolution(self) -> None:
        datadir = self.tmp / "custom_data"
        conf = self.tmp / "dirindex.conf"
        conf.write_text(
            f'# comment\n'
            f'DATADIR="{datadir}"\n'
            f'ROOTS="/srv /opt"\n'
            f'PRUNE_BIND_MOUNTS="no"\n'
            f'PRUNEPATHS="/tmp /var/tmp"\n'
            f'PRUNENAMES=".git *.tmp"\n'
            f'PRUNEFS="proc sysfs nfs4"\n'
            f'ONE_FILE_SYSTEM="yes"\n'
            f'EXCLUDE_CACHES="yes"\n',
            encoding="utf-8",
        )

        loaded = cfg_mod.load_config(str(conf))
        self.assertEqual(loaded.config_path, str(conf))
        self.assertEqual(loaded.datadir, str(datadir))
        self.assertEqual(loaded.db_path, str(datadir / "dirindex.db"))
        self.assertEqual(loaded.roots, ["/srv", "/opt"])
        self.assertFalse(loaded.prune_bind_mounts)
        self.assertEqual(loaded.prunepaths, ["/tmp", "/var/tmp"])
        self.assertEqual(loaded.prunenames, [".git", "*.tmp"])
        self.assertEqual(loaded.prunefs, ["proc", "sysfs", "nfs4"])
        self.assertTrue(loaded.one_file_system)
        self.assertTrue(loaded.exclude_caches)

        resolved = resolve_db_path(None, for_write=True, config_path=str(conf))
        self.assertEqual(resolved, str(datadir / "dirindex.db"))

    def test_build_dir_mode_uses_user_config_and_cache(self) -> None:
        fake_xdg_cfg = self.tmp / "xdg_config"
        fake_xdg_cache = self.tmp / "xdg_cache"
        user_conf = fake_xdg_cfg / "dirindex" / "dirindex.conf"
        user_conf.parent.mkdir(parents=True)
        custom_store = self.tmp / "my_store"
        user_conf.write_text(f'DATADIR="{custom_store}"\n', encoding="utf-8")

        env = {
            "XDG_CONFIG_HOME": str(fake_xdg_cfg),
            "XDG_CACHE_HOME": str(fake_xdg_cache),
        }
        with mock.patch.dict(os.environ, env, clear=False), \
             mock.patch.object(cfg_mod, "RUNNING_FROM_BUILD_DIR", True):
            loaded = cfg_mod.load_config()
            self.assertEqual(loaded.config_path, str(user_conf))
            self.assertEqual(loaded.datadir, str(custom_store))

        # When user config does not exist, build-dir defaults DATADIR to ~/.cache/dirindex
        user_conf.unlink()
        with mock.patch.dict(os.environ, env, clear=False), \
             mock.patch.object(cfg_mod, "RUNNING_FROM_BUILD_DIR", True):
            loaded2 = cfg_mod.load_config()
            self.assertEqual(loaded2.datadir, str(fake_xdg_cache / "dirindex"))

    def test_detect_mount_prunes_prunefs_and_bind_mounts(self) -> None:
        mi = self.tmp / "mountinfo"
        mi.write_text(
            "22 1 8:1 / / rw,relatime - ext4 /dev/sda1 rw\n"
            "23 22 0:21 / /proc rw,nosuid - proc proc rw\n"
            "24 22 0:22 / /mnt/my\\040share rw - nfs4 server:/export rw\n"
            "25 22 8:1 /home/lenik /srv/bind_lenik rw,relatime - ext4 /dev/sda1 rw\n"
            "26 22 8:2 / /data rw,relatime - ext4 /dev/sdb1 rw\n",
            encoding="utf-8",
        )
        prunes = cfg_mod.detect_mount_prunes(
            prunefs=["proc", "nfs4"],
            prune_bind_mounts=True,
            mountinfo_path=str(mi),
        )
        self.assertIn("/proc", prunes)
        self.assertIn("/mnt/my share", prunes)
        self.assertIn("/srv/bind_lenik", prunes)
        self.assertNotIn("/", prunes)
        self.assertNotIn("/data", prunes)

    def test_cachedir_tag_created_and_excluded_when_enabled(self) -> None:
        store = self.tmp / "store"
        db_path = str(store / "dirindex.db")

        tree = self.tmp / "tree"
        (tree / "keep").mkdir(parents=True)
        (tree / "keep" / "a.txt").write_text("ok", encoding="utf-8")
        (tree / "cached").mkdir(parents=True)
        (tree / "cached" / "CACHEDIR.TAG").write_text(cfg_mod.CACHEDIR_TAG_CONTENT, encoding="utf-8")
        (tree / "cached" / "blob.bin").write_bytes(b"0" * 1024)

        with DirIndexDB(db_path) as db:
            # CACHEDIR.TAG must be automatically created in the DB datadir
            self.assertTrue((store / "CACHEDIR.TAG").is_file())
            DirectoryIndexer(db, exclude_caches=True).index_path(str(tree))
            self.assertIsNotNone(db.get_entry_by_path(os.path.realpath(tree / "keep" / "a.txt")))
            self.assertIsNone(db.get_entry_by_path(os.path.realpath(tree / "cached")))

    def test_config_cli_init_and_json(self) -> None:
        fake_xdg_cfg = self.tmp / "cfg_cli"
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(fake_xdg_cfg)}, clear=False):
            rc = cli_main(["dirindex", "config", "--init"])
            self.assertEqual(rc, 0)
            target = fake_xdg_cfg / "dirindex" / "dirindex.conf"
            self.assertTrue(target.is_file())
            self.assertIn("DATADIR=", target.read_text(encoding="utf-8"))

            buf = io.StringIO()
            cfg = cfg_mod.load_config(str(target))
            self.assertEqual(cfg_mod.run_config_cmd(cfg, as_json=True, out=buf), 0)
            data = json.loads(buf.getvalue())
            self.assertEqual(data["config_path"], str(target))

    def test_concurrent_update_lock_blocks_second_holder(self) -> None:
        db_path = str(self.tmp / "locked.db")
        with _update_lock(db_path):
            with self.assertRaises(BlockingIOError):
                with _update_lock(db_path):
                    pass


if __name__ == "__main__":
    unittest.main()
