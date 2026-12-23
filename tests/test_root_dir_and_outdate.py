# Copyright (C) 2026 Lenik <dirindex@bodz.net>
# SPDX-License-Identifier: AGPL-3.0-or-later

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import dirindex.config as cfg_mod
import dirindex.db_models as db_models
import dirindex.removable as rem_mod
from dirindex.cli import main as cli_main
from dirindex.db import DirIndexDB


class RootDirAndOutdateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="dirindex_rootdir_"))
        self.root = self.tmp / "proj"
        self.sibling = self.tmp / "proj2"
        self.outside = self.tmp / "other"

        (self.root / "sub").mkdir(parents=True)
        (self.root / "sub" / "alpha.txt").write_bytes(b"A" * 2048)
        self.sibling.mkdir(parents=True)
        (self.sibling / "sib.txt").write_bytes(b"S" * 1024)
        self.outside.mkdir(parents=True)
        (self.outside / "out.txt").write_bytes(b"O" * 1024)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run_cli(
        self,
        argv: list[str],
        *,
        env_extra: dict[str, str] | None = None,
        rem_mounts: set[str] | None = None,
    ) -> tuple[int, str, str]:
        out = io.StringIO()
        err = io.StringIO()
        env = dict(os.environ)
        env.pop("DIRINDEX_DB", None)
        env.pop("DIRINDEX_CONF", None)
        env.pop("DIRINDEX_AUTO", None)
        if env_extra:
            env.update(env_extra)
        mounts = rem_mounts if rem_mounts is not None else set()
        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch("dirindex.indexer.detect_removable_mounts", return_value=mounts), \
             mock.patch("dirindex.cli.detect_removable_mounts", return_value=mounts), \
             mock.patch("dirindex.cli_update.detect_removable_mounts", return_value=mounts), \
             mock.patch("dirindex.removable.detect_removable_mounts", return_value=mounts), \
             contextlib.redirect_stdout(out), \
             contextlib.redirect_stderr(err):
            rc = cli_main(argv)
        return rc, out.getvalue(), err.getvalue()

    def test_system_default_db_path_is_var_log(self) -> None:
        self.assertEqual(cfg_mod.SYSTEM_DATADIR, "/var/log/dirindex")
        self.assertEqual(db_models.SYSTEM_DB_PATH, "/var/log/dirindex/dirindex.db")

    def test_parse_duration_seconds(self) -> None:
        self.assertEqual(cfg_mod.parse_duration_seconds("1d"), 86400)
        self.assertEqual(cfg_mod.parse_duration_seconds("1 day"), 86400)
        self.assertEqual(cfg_mod.parse_duration_seconds("2 days"), 172800)
        self.assertEqual(cfg_mod.parse_duration_seconds("12h"), 43200)
        self.assertEqual(cfg_mod.parse_duration_seconds("30m"), 1800)
        self.assertEqual(cfg_mod.parse_duration_seconds("45s"), 45)
        self.assertEqual(cfg_mod.parse_duration_seconds("3600"), 3600)
        self.assertEqual(cfg_mod.parse_duration_seconds("0"), 0)
        self.assertEqual(cfg_mod.parse_duration_seconds("1w"), 604800)
        self.assertEqual(cfg_mod.parse_duration_seconds("invalid", default=123), 123)

    def test_default_config_resolution_order(self) -> None:
        mount = self.tmp / "usb"
        subroot = mount / "subroot"
        (mount / ".dirindex").mkdir(parents=True)
        (subroot / ".dirindex").mkdir(parents=True)

        mount_conf = mount / ".dirindex" / "dirindex.conf"
        mount_conf.write_text('OUTDATE="6h"\nPRUNENAMES="mount_skip"\n', encoding="utf-8")

        with mock.patch.dict(os.environ, {}, clear=True):
            # Only mount_point conf exists -> picks <mount>/.dirindex/dirindex.conf
            cfg_m = cfg_mod.load_config(root_dir=str(subroot), mount_point=str(mount))
            self.assertEqual(cfg_m.config_path, os.path.realpath(mount_conf))
            self.assertEqual(cfg_m.outdate_seconds, 21600)
            self.assertEqual(cfg_m.prunenames, ["mount_skip"])

            # Once <root_dir>/.dirindex/dirindex.conf exists, it takes precedence over mount_point
            root_conf = subroot / ".dirindex" / "dirindex.conf"
            root_conf.write_text('OUTDATE="2h"\nPRUNENAMES="root_skip"\n', encoding="utf-8")
            cfg_r = cfg_mod.load_config(root_dir=str(subroot), mount_point=str(mount))
            self.assertEqual(cfg_r.config_path, os.path.realpath(root_conf))
            self.assertEqual(cfg_r.outdate_seconds, 7200)
            self.assertEqual(cfg_r.prunenames, ["root_skip"])

        # CLI `dirindex config -d <root> --json` reports the local root config
        rc, out, err = self._run_cli(["dirindex", "config", "-d", str(subroot), "--json"])
        self.assertEqual(rc, 0, msg=err)
        data = json.loads(out)
        self.assertEqual(data["config_path"], os.path.realpath(root_conf))
        self.assertEqual(data["outdate_seconds"], 7200)

    def test_file_arg_outside_root_dir_errors(self) -> None:
        local_db = self.root / ".dirindex" / "dirindex.db"
        cases = [
            ["dirindex", "-d", str(self.root), str(self.outside)],
            ["dirindex", "-d", str(self.root), str(self.sibling)],
            ["dirindex", "-d", str(self.root), "du", str(self.outside)],
            ["dirindex", "-d", str(self.root), "du", str(self.sibling)],
            ["dirindex", "-d", str(self.root), "dust", str(self.outside)],
            ["dirindex", "-d", str(self.root), "locate", "-P", str(self.outside), "out.txt"],
            ["dirindex", "-d", str(self.root), "ncdu", "-n", str(self.outside)],
            ["dirindex", "-d", str(self.root), "gdu", "-n", str(self.outside)],
            ["dirindex", "-d", str(self.root), "duc", "ls", str(self.outside)],
            ["dirindex", "-d", str(self.root), "update", str(self.outside)],
        ]
        for argv in cases:
            rc, _out, err = self._run_cli(argv)
            self.assertEqual(rc, 2, msg=f"expected rc=2 for {argv}, got {rc}, err={err}")
            self.assertIn("not within root directory", err, msg=f"argv={argv}")
        # None of those failed commands should have created the DB
        self.assertFalse(local_db.exists())

    def test_root_dir_auto_create_and_outdate_update(self) -> None:
        local_db = self.root / ".dirindex" / "dirindex.db"
        self.assertFalse(local_db.exists())

        # 1. With --noauto, missing DB is NOT auto-created
        rc, _out, err = self._run_cli(["dirindex", "--noauto", "-d", str(self.root), "du", "-s"])
        self.assertNotEqual(rc, 0)
        self.assertFalse(local_db.exists())

        # 2. Without --noauto, specifying -d/--root-dir auto-creates <root>/.dirindex/dirindex.db
        rc, out, err = self._run_cli(["dirindex", "-d", str(self.root), "du", "-s", "-b"])
        self.assertEqual(rc, 0, msg=err)
        self.assertTrue(local_db.is_file())
        self.assertIn(str(self.root), out)

        # .dirindex metadata dir itself must NOT be indexed
        with DirIndexDB(str(local_db), read_only=True) as db:
            self.assertIsNone(db.get_entry_by_path(os.path.realpath(self.root / ".dirindex")))
            self.assertIsNotNone(db.get_entry_by_path(os.path.realpath(self.root / "sub" / "alpha.txt")))

        # 3. Add a new file while DB is fresh (< 1 day default OUTDATE): NOT auto-updated
        (self.root / "sub" / "beta.txt").write_bytes(b"B" * 2048)
        rc, out, err = self._run_cli(["dirindex", "-d", str(self.root), "locate", "beta.txt"])
        self.assertEqual(rc, 1, msg=err)
        self.assertEqual(out.strip(), "")

        # 4. Make DB older than 1 day -> auto-updated on access!
        old_ts = time.time() - 90000
        os.utime(local_db, (old_ts, old_ts))
        rc, out, err = self._run_cli(["dirindex", "-d", str(self.root), "locate", "beta.txt"])
        self.assertEqual(rc, 0, msg=err)
        self.assertIn("beta.txt", out)

        # 5. Custom OUTDATE in <root>/.dirindex/dirindex.conf (e.g. 60s)
        local_conf = self.root / ".dirindex" / "dirindex.conf"
        local_conf.write_text('OUTDATE="60s"\n', encoding="utf-8")
        (self.root / "sub" / "gamma.txt").write_bytes(b"G" * 2048)

        # Still fresh (< 60s) -> not updated
        rc, out, err = self._run_cli(["dirindex", "-d", str(self.root), "locate", "gamma.txt"])
        self.assertEqual(rc, 1, msg=err)

        # Backdate DB by 120s (> 60s) -> auto-updated!
        stale_ts = time.time() - 120
        os.utime(local_db, (stale_ts, stale_ts))
        rc, out, err = self._run_cli(["dirindex", "-d", str(self.root), "locate", "gamma.txt"])
        self.assertEqual(rc, 0, msg=err)
        self.assertIn("gamma.txt", out)

        # 6. Explicit --auto updates even when fresh
        (self.root / "sub" / "delta.txt").write_bytes(b"D" * 2048)
        rc, out, err = self._run_cli(["dirindex", "--auto", "-d", str(self.root), "locate", "delta.txt"])
        self.assertEqual(rc, 0, msg=err)
        self.assertIn("delta.txt", out)

    def test_db_file_option_overrides_default_with_root_dir(self) -> None:
        custom_db = self.tmp / "custom.db"
        rc, out, err = self._run_cli(
            ["dirindex", "-f", str(custom_db), "-d", str(self.root), "locate", "alpha.txt"]
        )
        self.assertEqual(rc, 0, msg=err)
        self.assertIn("alpha.txt", out)
        self.assertTrue(custom_db.is_file())
        self.assertFalse((self.root / ".dirindex" / "dirindex.db").exists())

    def test_is_path_within_helper(self) -> None:
        self.assertTrue(rem_mod.is_path_within("/a/b", "/a/b"))
        self.assertTrue(rem_mod.is_path_within("/a/b/c", "/a/b"))
        self.assertTrue(rem_mod.is_path_within("/a/b", "/"))
        self.assertFalse(rem_mod.is_path_within("/a/b2", "/a/b"))
        self.assertFalse(rem_mod.is_path_within("/a", "/a/b"))


if __name__ == "__main__":
    unittest.main()
