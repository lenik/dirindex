# Copyright (C) 2026 Lenik <dirindex@bodz.net>
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Removable disk detection, local .dirindex resolution, and auto-update policy."""

from __future__ import annotations

import argparse
import os
import re
import stat
import sys
import time
from typing import Dict, Optional, Sequence, Set, TextIO, Tuple

from .config import LOCAL_META_DIR, _parse_bool, _unescape_mount_path, local_db_path
from .formatters import normalize_path

REMOVABLE_DB_FILENAME = LOCAL_META_DIR

_USB_BUS_RE = re.compile(r"^usb\d+$")
_FW_BUS_RE = re.compile(r"^fw\d+$")


def _read_sysfs_text(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def _is_sysfs_block_removable(
    dev_dir: str,
    *,
    _visited: Optional[Set[str]] = None,
) -> bool:
    """Return True if a sysfs block device directory represents a removable/external disk."""
    if not os.path.exists(dev_dir):
        return False

    real = os.path.realpath(dev_dir)
    visited = _visited if _visited is not None else set()
    if real in visited:
        return False
    visited.add(real)

    # Partitions have a 'partition' attribute file; inspect the parent whole-disk device.
    if os.path.exists(os.path.join(real, "partition")):
        disk_dir = os.path.dirname(real)
    else:
        disk_dir = real

    # 1. Kernel removable flag (USB flash drives, SD cards, optical media, etc.)
    if _read_sysfs_text(os.path.join(disk_dir, "removable")) == "1":
        return True

    # 2. External buses (many USB HDD/SSD enclosures report removable=0)
    parts = disk_dir.split(os.sep)
    for part in parts:
        if _USB_BUS_RE.match(part) or _FW_BUS_RE.match(part) or part == "ieee1394":
            return True

    # 3. SD cards in MMC/SD card readers (as opposed to internal eMMC whose type is 'MMC')
    if _read_sysfs_text(os.path.join(disk_dir, "device", "type")).upper() == "SD":
        return True

    # 4. Stacked block devices (dm-crypt/LUKS, LVM, mdraid) backed by a removable disk
    slaves_dir = os.path.join(disk_dir, "slaves")
    if os.path.isdir(slaves_dir):
        try:
            for entry in os.listdir(slaves_dir):
                if _is_sysfs_block_removable(
                    os.path.join(slaves_dir, entry), _visited=visited
                ):
                    return True
        except OSError:
            pass

    return False


def detect_removable_mounts(
    *,
    mountinfo_path: str = "/proc/self/mountinfo",
    sysfs_root: str = "/sys",
) -> Set[str]:
    """Return canonical mount points of currently mounted removable/external block devices."""
    mounts: Set[str] = set()
    if not os.path.isfile(mountinfo_path):
        return mounts

    dev_cache: Dict[Tuple[int, int], bool] = {}

    try:
        with open(mountinfo_path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if " - " not in line:
                    continue
                left, right = line.split(" - ", 1)
                lfields = left.split()
                rfields = right.split()
                if len(lfields) < 5 or len(rfields) < 1:
                    continue

                mount_point = _unescape_mount_path(lfields[4])
                if mount_point != "/" and mount_point.endswith("/"):
                    mount_point = mount_point.rstrip("/")
                if mount_point == "/":
                    continue

                dev_str = lfields[2]
                if ":" not in dev_str:
                    continue
                try:
                    maj_s, min_s = dev_str.split(":", 1)
                    major, minor = int(maj_s), int(min_s)
                except ValueError:
                    continue

                if major == 0:
                    mount_source = (
                        _unescape_mount_path(rfields[1]) if len(rfields) >= 2 else ""
                    )
                    if not mount_source.startswith("/dev/"):
                        continue
                    try:
                        st = os.stat(mount_source)
                        if not stat.S_ISBLK(st.st_mode):
                            continue
                        major = os.major(st.st_rdev)
                        minor = os.minor(st.st_rdev)
                    except OSError:
                        continue

                key = (major, minor)
                if key not in dev_cache:
                    dev_sys = os.path.join(sysfs_root, "dev", "block", f"{major}:{minor}")
                    dev_cache[key] = _is_sysfs_block_removable(dev_sys)

                if dev_cache[key]:
                    mounts.add(mount_point)
    except OSError:
        pass

    return mounts


def find_removable_mount(
    path: str,
    *,
    removable_mounts: Optional[Set[str]] = None,
) -> Optional[str]:
    """Return the deepest removable mountpoint enclosing `path`, or None if not on one."""
    mounts = detect_removable_mounts() if removable_mounts is None else removable_mounts
    if not mounts:
        return None

    norm = normalize_path(path)
    best: Optional[str] = None
    for mp in mounts:
        mp_norm = normalize_path(mp)
        if norm == mp_norm or norm.startswith(mp_norm + "/"):
            if best is None or len(mp_norm) > len(best):
                best = mp_norm
    return best


def removable_db_path(mount_point: str) -> str:
    """Return the default local database path (`<mount_point>/.dirindex/dirindex.db`) for a removable disk."""
    return local_db_path(mount_point)


def is_path_within(path: str, root_dir: str) -> bool:
    """Return True if `path` is equal to or inside `root_dir` (after canonical normalization)."""
    norm_path = normalize_path(path)
    norm_root = normalize_path(root_dir)
    if norm_root == "/":
        return norm_path.startswith("/")
    return norm_path == norm_root or norm_path.startswith(norm_root + "/")


def validate_paths_within_root(
    paths: Sequence[str],
    root_dir: Optional[str],
    prog: str,
    err: Optional[TextIO] = None,
) -> bool:
    """Validate that every path in `paths` lies within `root_dir`.

    Prints an error message and returns False on the first offending path.
    """
    if not root_dir or not paths:
        return True
    err_stream = err or sys.stderr
    norm_root = normalize_path(root_dir)
    for raw in paths:
        norm = normalize_path(raw)
        if not is_path_within(norm, norm_root):
            err_stream.write(
                f"{prog}: path '{raw}' ({norm}) is not within root directory '{norm_root}'\n"
            )
            return False
    return True


def is_db_outdated(
    db_path: str,
    max_age_seconds: int,
    *,
    now: Optional[float] = None,
) -> bool:
    """Return True if `db_path` does not exist or its mtime is at least `max_age_seconds` old."""
    try:
        mtime = os.path.getmtime(db_path)
    except OSError:
        return True
    if max_age_seconds <= 0:
        return True
    cur = time.time() if now is None else now
    return (cur - mtime) >= max_age_seconds


def resolve_auto_update(
    cli_auto: Optional[bool],
    *,
    is_removable: bool,
    has_root_dir: bool = False,
    db_outdated: bool = False,
) -> bool:
    """Determine whether auto-update on access is enabled.

    Precedence:
      1. Explicit CLI flag (--auto -> True, --noauto -> False)
      2. DIRINDEX_AUTO environment variable (1/yes/true/on vs 0/no/false/off)
      3. If --root-dir was specified: True when the DB is missing or outdated.
      4. Default: enabled on removable disks, disabled otherwise.
    """
    if cli_auto is not None:
        return cli_auto
    env_val = os.environ.get("DIRINDEX_AUTO")
    if env_val is not None and env_val.strip() != "":
        default = db_outdated if has_root_dir else is_removable
        return _parse_bool(env_val, default=default)
    if has_root_dir:
        return db_outdated
    return is_removable


def add_auto_update_args(parser: argparse.ArgumentParser) -> None:
    """Register --auto and --noauto/--no-auto on a query subcommand parser."""
    grp = parser.add_mutually_exclusive_group()
    grp.add_argument(
        "--auto",
        dest="auto_update",
        action="store_const",
        const=True,
        default=None,
        help="Automatically update index on access (env: DIRINDEX_AUTO=1; default on removable disks)",
    )
    grp.add_argument(
        "--noauto",
        "--no-auto",
        dest="auto_update",
        action="store_const",
        const=False,
        help="Disable automatic index update on access (env: DIRINDEX_AUTO=0)",
    )
