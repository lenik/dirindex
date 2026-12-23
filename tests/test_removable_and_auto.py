# Copyright (C) 2026 Lenik <dirindex@bodz.net>
# SPDX-License-Identifier: AGPL-3.0-or-later

from __future__ import annotations

import contextlib
import io
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import dirindex.config as cfg_mod
import dirindex.removable as rem_mod
from dirindex.cli import main as cli_main
from dirindex.db import DirIndexDB
from dirindex.indexer import DirectoryIndexer


def _make_fake_sysfs(root: Path) -> Path:
    """Create a fake /sys tree with internal, USB flash, USB HDD, SD, eMMC, and dm-crypt devices."""
    sysfs = root / "sys"
    dev_block = sysfs / "dev" / "block"
    dev_block.mkdir(parents=True)

    # 1. Internal NVMe (259:1) -> non-removable
    nvme_disk = sysfs / "devices" / "pci0000:00" / "nvme" / "nvme0" / "nvme0n1"
    nvme_part = nvme_disk / "nvme0n1p1"
    nvme_part.mkdir(parents=True)
    (nvme_disk / "removable").write_text("0\n", encoding="utf-8")
    (nvme_part / "partition").write_text("1\n", encoding="utf-8")
    os.symlink(nvme_part, dev_block / "259:1")

    # 2. USB flash drive (8:17) -> removable=1
    usb_flash_disk = sysfs / "devices" / "pci0000:00" / "usb1" / "1-1" / "block" / "sdb"
    usb_flash_part = usb_flash_disk / "sdb1"
    usb_flash_part.mkdir(parents=True)
    (usb_flash_disk / "removable").write_text("1\n", encoding="utf-8")
    (usb_flash_part / "partition").write_text("1\n", encoding="utf-8")
    os.symlink(usb_flash_part, dev_block / "8:17")

    # 3. External USB HDD enclosure (8:33) -> removable=0, but under usb2 bus
    usb_hdd_disk = sysfs / "devices" / "pci0000:00" / "usb2" / "2-1" / "block" / "sdc"
    usb_hdd_part = usb_hdd_disk / "sdc1"
    usb_hdd_part.mkdir(parents=True)
    (usb_hdd_disk / "removable").write_text("0\n", encoding="utf-8")
    (usb_hdd_part / "partition").write_text("1\n", encoding="utf-8")
    os.symlink(usb_hdd_part, dev_block / "8:33")

    # 4. SD card (179:1) -> removable=0, device/type=SD
    sd_disk = sysfs / "devices" / "pci0000:00" / "mmc_host" / "mmc0" / "block" / "mmcblk0"
    sd_part = sd_disk / "mmcblk0p1"
    (sd_disk / "device").mkdir(parents=True)
    sd_part.mkdir(parents=True)
    (sd_disk / "removable").write_text("0\n", encoding="utf-8")
    (sd_disk / "device" / "type").write_text("SD\n", encoding="utf-8")
    (sd_part / "partition").write_text("1\n", encoding="utf-8")
    os.symlink(sd_part, dev_block / "179:1")

    # 5. Internal eMMC (179:9) -> removable=0, device/type=MMC
    emmc_disk = sysfs / "devices" / "pci0000:00" / "mmc_host" / "mmc1" / "block" / "mmcblk1"
    emmc_part = emmc_disk / "mmcblk1p1"
    (emmc_disk / "device").mkdir(parents=True)
    emmc_part.mkdir(parents=True)
    (emmc_disk / "removable").write_text("0\n", encoding="utf-8")
    (emmc_disk / "device" / "type").write_text("MMC\n", encoding="utf-8")
    (emmc_part / "partition").write_text("1\n", encoding="utf-8")
    os.symlink(emmc_part, dev_block / "179:9")

    # 6. dm-crypt on top of USB HDD (253:0) -> slaves/sdc1
    dm_disk = sysfs / "devices" / "virtual" / "block" / "dm-0"
    (dm_disk / "slaves").mkdir(parents=True)
    (dm_disk / "removable").write_text("0\n", encoding="utf-8")
    os.symlink(usb_hdd_part, dm_disk / "slaves" / "sdc1")
    os.symlink(dm_disk, dev_block / "253:0")

    return sysfs


class RemovableDetectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="dirindex_rem_det_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_detect_removable_mounts_from_mountinfo_and_sysfs(self) -> None:
        sysfs = _make_fake_sysfs(self.tmp)
        mi = self.tmp / "mountinfo"
        mi.write_text(
            "21 1 8:17 / / rw,relatime - ext4 /dev/sdb1 rw\n"
            "22 21 259:1 / /home rw,relatime - ext4 /dev/nvme0n1p1 rw\n"
            "23 21 8:17 / /media/user/My\\040USB rw,relatime - vfat /dev/sdb1 rw\n"
            "24 21 8:33 / /mnt/ext_hdd rw,relatime - ext4 /dev/sdc1 rw\n"
            "25 21 179:1 / /mnt/sdcard rw,relatime - exfat /dev/mmcblk0p1 rw\n"
            "26 21 179:9 / /mnt/emmc rw,relatime - ext4 /dev/mmcblk1p1 rw\n"
            "27 21 253:0 / /mnt/luks_usb rw,relatime - ext4 /dev/mapper/usb rw\n"
            "28 21 0:25 / /tmp rw,relatime - tmpfs tmpfs rw\n",
            encoding="utf-8",
        )

        mounts = rem_mod.detect_removable_mounts(
            mountinfo_path=str(mi),
            sysfs_root=str(sysfs),
        )
        self.assertIn("/media/user/My USB", mounts)
        self.assertIn("/mnt/ext_hdd", mounts)
        self.assertIn("/mnt/sdcard", mounts)
        self.assertIn("/mnt/luks_usb", mounts)
        self.assertNotIn("/", mounts)
        self.assertNotIn("/home", mounts)
        self.assertNotIn("/mnt/emmc", mounts)
        self.assertNotIn("/tmp", mounts)

    def test_find_removable_mount_boundaries(self) -> None:
        mounts = {"/media/usb", "/media/usb/nested"}
        self.assertEqual(rem_mod.find_removable_mount("/media/usb", removable_mounts=mounts), "/media/usb")
        self.assertEqual(rem_mod.find_removable_mount("/media/usb/photos/a.jpg", removable_mounts=mounts), "/media/usb")
        self.assertEqual(rem_mod.find_removable_mount("/media/usb/nested/x", removable_mounts=mounts), "/media/usb/nested")
        self.assertIsNone(rem_mod.find_removable_mount("/media/usb2", removable_mounts=mounts))
        self.assertIsNone(rem_mod.find_removable_mount("/media", removable_mounts=mounts))
        self.assertEqual(rem_mod.removable_db_path("/media/usb"), "/media/usb/.dirindex/dirindex.db")

    def test_resolve_auto_update_precedence(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertFalse(rem_mod.resolve_auto_update(None, is_removable=False))
            self.assertTrue(rem_mod.resolve_auto_update(None, is_removable=True))
            self.assertTrue(rem_mod.resolve_auto_update(True, is_removable=False))
            self.assertFalse(rem_mod.resolve_auto_update(False, is_removable=True))

        with mock.patch.dict(os.environ, {"DIRINDEX_AUTO": "1"}, clear=True):
            self.assertTrue(rem_mod.resolve_auto_update(None, is_removable=False))
            self.assertFalse(rem_mod.resolve_auto_update(False, is_removable=False))
            self.assertFalse(rem_mod.resolve_auto_update(False, is_removable=True))

        with mock.patch.dict(os.environ, {"DIRINDEX_AUTO": "0"}, clear=True):
            self.assertFalse(rem_mod.resolve_auto_update(None, is_removable=True))
            self.assertTrue(rem_mod.resolve_auto_update(True, is_removable=True))
            self.assertTrue(rem_mod.resolve_auto_update(True, is_removable=False))


class RemovableAndAutoWorkflowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="dirindex_rem_wf_"))
        self.host = self.tmp / "host"
        self.usb = self.host / "usb_disk"
        (self.host / "docs").mkdir(parents=True)
        (self.host / "docs" / "local.txt").write_bytes(b"A" * 4096)
        (self.usb / "photos").mkdir(parents=True)
        (self.usb / "photos" / "vacation.jpg").write_bytes(b"B" * 8192)

        self.datadir = self.tmp / "datadir"
        self.conf = self.tmp / "dirindex.conf"
        self.conf.write_text(
            f'DATADIR="{self.datadir}"\n'
            f'ROOTS="{self.host}"\n'
            f'PRUNEPATHS=""\n'
            f'PRUNEFS=""\n'
            f'PRUNE_BIND_MOUNTS="no"\n'
            f'EXCLUDE_REMOVABLE="yes"\n',
            encoding="utf-8",
        )
        self.usb_real = os.path.realpath(self.usb)
        self.host_real = os.path.realpath(self.host)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run_cli(self, argv: list[str], *, env_extra: dict[str, str] | None = None) -> tuple[int, str, str]:
        out = io.StringIO()
        err = io.StringIO()
        env = dict(os.environ)
        env.pop("DIRINDEX_DB", None)
        env.pop("DIRINDEX_AUTO", None)
        env["DIRINDEX_CONF"] = str(self.conf)
        if env_extra:
            env.update(env_extra)
        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch("dirindex.indexer.detect_removable_mounts", return_value={self.usb_real}), \
             mock.patch("dirindex.cli.detect_removable_mounts", return_value={self.usb_real}), \
             mock.patch("dirindex.cli_update.detect_removable_mounts", return_value={self.usb_real}), \
             mock.patch("dirindex.removable.detect_removable_mounts", return_value={self.usb_real}), \
             contextlib.redirect_stdout(out), \
             contextlib.redirect_stderr(err):
            rc = cli_main(argv)
        return rc, out.getvalue(), err.getvalue()

    def test_indexer_excludes_removable_by_default_and_can_include(self) -> None:
        db_path = str(self.tmp / "main.db")
        with mock.patch("dirindex.indexer.detect_removable_mounts", return_value={self.usb_real}):
            with DirIndexDB(db_path) as db:
                DirectoryIndexer(db, default_prunes=False).index_path(self.host_real)
                self.assertIsNotNone(db.get_entry_by_path(os.path.join(self.host_real, "docs", "local.txt")))
                self.assertIsNone(db.get_entry_by_path(self.usb_real))
                self.assertIsNone(db.get_entry_by_path(os.path.join(self.usb_real, "photos", "vacation.jpg")))

            with DirIndexDB(db_path) as db:
                DirectoryIndexer(db, default_prunes=False, exclude_removable=False, full_rescan=True).index_path(self.host_real)
                self.assertIsNotNone(db.get_entry_by_path(os.path.join(self.usb_real, "photos", "vacation.jpg")))

    def test_query_on_removable_uses_local_dirindex_and_auto_updates_by_default(self) -> None:
        usb_db = self.usb / ".dirindex" / "dirindex.db"
        self.assertFalse(usb_db.exists())

        # First query on removable disk auto-creates <usb>/.dirindex/dirindex.db and returns results
        rc, out, err = self._run_cli(["dirindex", "du", "-s", "-b", str(self.usb)])
        self.assertEqual(rc, 0, msg=err)
        self.assertTrue(usb_db.is_file())
        self.assertIn(str(self.usb), out)
        # Main DB must NOT have been created
        self.assertFalse((self.datadir / "dirindex.db").exists())

        # .dirindex directory and DB itself must NOT be indexed inside the DB
        with DirIndexDB(str(usb_db), read_only=True) as db:
            self.assertIsNone(db.get_entry_by_path(os.path.join(self.usb_real, ".dirindex")))
            self.assertIsNone(db.get_entry_by_path(os.path.join(self.usb_real, ".dirindex", "dirindex.db")))
            self.assertIsNotNone(db.get_entry_by_path(os.path.join(self.usb_real, "photos", "vacation.jpg")))

        # Add a new file on the removable disk; query with locate auto-updates by default
        new_file = self.usb / "photos" / "brand_new.png"
        new_file.write_bytes(b"C" * 4096)
        rc, out, err = self._run_cli(["dirindex", "locate", "-P", str(self.usb), "brand_new.png"])
        self.assertEqual(rc, 0, msg=err)
        self.assertIn("brand_new.png", out)

        # With --noauto, newly added file is NOT picked up (locate exits 1 on 0 matches)
        later_file = self.usb / "photos" / "skipped_noauto.png"
        later_file.write_bytes(b"D" * 4096)
        rc, out, err = self._run_cli(["dirindex", "locate", "--noauto", "-P", str(self.usb), "skipped_noauto.png"])
        self.assertEqual(rc, 1, msg=err)
        self.assertNotIn("skipped_noauto.png", out)

        # With DIRINDEX_AUTO=0, newly added file is also NOT picked up
        rc, out, err = self._run_cli(
            ["dirindex", "locate", "-P", str(self.usb), "skipped_noauto.png"],
            env_extra={"DIRINDEX_AUTO": "0"},
        )
        self.assertEqual(rc, 1, msg=err)
        self.assertNotIn("skipped_noauto.png", out)

        # Explicit --auto overrides DIRINDEX_AUTO=0
        rc, out, err = self._run_cli(
            ["dirindex", "--auto", "locate", "-P", str(self.usb), "skipped_noauto.png"],
            env_extra={"DIRINDEX_AUTO": "0"},
        )
        self.assertEqual(rc, 0, msg=err)
        self.assertIn("skipped_noauto.png", out)

    def test_query_on_removable_with_noauto_fails_if_no_db(self) -> None:
        usb_db = self.usb / ".dirindex"
        self.assertFalse(usb_db.exists())
        rc, _out, err = self._run_cli(["dirindex", "--noauto", "du", str(self.usb)])
        self.assertNotEqual(rc, 0)
        self.assertIn(".dirindex", err)
        self.assertFalse(usb_db.exists())

    def test_non_removable_auto_update_and_no_recurse_into_removable(self) -> None:
        # Index host normally (removable disk excluded by default)
        rc, _out, err = self._run_cli(["dirindex", "update", str(self.host)])
        self.assertEqual(rc, 0, msg=err)
        self.assertFalse((self.usb / ".dirindex").exists())

        # Querying host must NOT recurse into removable disk
        rc, out, err = self._run_cli(["dirindex", "locate", "-P", str(self.host), "vacation.jpg"])
        self.assertEqual(rc, 1, msg=err)
        self.assertEqual(out.strip(), "")

        # Add a new file on host; default query (no --auto) does NOT auto-update
        added = self.host / "docs" / "fresh_local.txt"
        added.write_bytes(b"E" * 2048)
        rc, out, err = self._run_cli(["dirindex", "locate", "-P", str(self.host), "fresh_local.txt"])
        self.assertEqual(rc, 1, msg=err)
        self.assertEqual(out.strip(), "")

        # With --auto, host query auto-updates and still does NOT recurse into removable disk
        rc, out, err = self._run_cli(["dirindex", "locate", "--auto", "-P", str(self.host), "fresh_local.txt"])
        self.assertEqual(rc, 0, msg=err)
        self.assertIn("fresh_local.txt", out)
        self.assertFalse((self.usb / ".dirindex").exists())

        rc, out, err = self._run_cli(["dirindex", "locate", "-P", str(self.host), "vacation.jpg"])
        self.assertEqual(rc, 1, msg=err)
        self.assertEqual(out.strip(), "")

        # With DIRINDEX_AUTO=1 on non-removable path, auto-update is enabled
        added2 = self.host / "docs" / "env_auto.txt"
        added2.write_bytes(b"F" * 2048)
        rc, out, err = self._run_cli(
            ["dirindex", "locate", "-P", str(self.host), "env_auto.txt"],
            env_extra={"DIRINDEX_AUTO": "1"},
        )
        self.assertEqual(rc, 0, msg=err)
        self.assertIn("env_auto.txt", out)

        # --noauto overrides DIRINDEX_AUTO=1 on non-removable path
        added3 = self.host / "docs" / "blocked_by_noauto.txt"
        added3.write_bytes(b"G" * 2048)
        rc, out, err = self._run_cli(
            ["dirindex", "locate", "--noauto", "-P", str(self.host), "blocked_by_noauto.txt"],
            env_extra={"DIRINDEX_AUTO": "1"},
        )
        self.assertEqual(rc, 1, msg=err)
        self.assertEqual(out.strip(), "")

    def test_update_on_removable_writes_local_dirindex_and_mixed_du(self) -> None:
        # dirindex update <usb> writes to <usb>/.dirindex/dirindex.db
        rc, _out, err = self._run_cli(["dirindex", "update", str(self.usb)])
        self.assertEqual(rc, 0, msg=err)
        self.assertTrue((self.usb / ".dirindex" / "dirindex.db").is_file())
        self.assertFalse((self.datadir / "dirindex.db").exists())

        # Index host into main DB
        rc, _out, err = self._run_cli(["dirindex", "update", str(self.host)])
        self.assertEqual(rc, 0, msg=err)
        self.assertTrue((self.datadir / "dirindex.db").is_file())

        # Mixed du across host and removable disk queries each from its own DB
        rc, out, err = self._run_cli(["dirindex", "du", "-s", str(self.host), str(self.usb)])
        self.assertEqual(rc, 0, msg=err)
        self.assertIn(str(self.host), out)
        self.assertIn(str(self.usb), out)

    def test_config_exclude_removable_setting(self) -> None:
        conf2 = self.tmp / "no_rem.conf"
        conf2.write_text('EXCLUDE_REMOVABLE="no"\n', encoding="utf-8")
        loaded = cfg_mod.load_config(str(conf2))
        self.assertFalse(loaded.exclude_removable)


if __name__ == "__main__":
    unittest.main()
