# Copyright (C) 2026 Lenik <dirindex@bodz.net>
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Configuration loading (/etc/dirindex.conf & ~/.config/dirindex/dirindex.conf) and mount helpers."""

from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Set, TextIO, Tuple

SYSTEM_CONF_PATH = "/etc/dirindex.conf"
SYSTEM_DATADIR = "/var/log/dirindex"
DB_FILENAME = "dirindex.db"
LOCAL_META_DIR = ".dirindex"
CONF_FILENAME = "dirindex.conf"
DEFAULT_OUTDATE = "1d"
DEFAULT_OUTDATE_SECONDS = 86400

CACHEDIR_TAG_HEADER = "Signature: 8a477f597d28d172789f06886806bc55"
CACHEDIR_TAG_CONTENT = (
    CACHEDIR_TAG_HEADER + "\n"
    "# This file is a cache directory tag created by dirindex.\n"
    "# For information about cache directory tags see https://bford.info/cachedir/\n"
)

DEFAULT_PRUNEPATHS = (
    "/proc",
    "/sys",
    "/dev",
    "/run",
    "/tmp",
    "/var/tmp",
    "/var/spool",
    "/media",
    "/var/lib/os-prober",
    "/var/lib/ceph",
    "/home/.ecryptfs",
    "/var/lib/schroot",
)

DEFAULT_PRUNEFS = (
    "NFS", "afs", "autofs", "binfmt_misc", "ceph", "cgroup", "cgroup2",
    "cifs", "coda", "configfs", "curlftpfs", "debugfs", "devfs", "devpts",
    "devtmpfs", "ecryptfs", "ftpfs", "fuse.ceph", "fuse.cryfs", "fuse.encfs",
    "fuse.glusterfs", "fuse.gocryptfs", "fuse.gvfsd-fuse", "fuse.mfs",
    "fuse.rclone", "fuse.rozofs", "fuse.sshfs", "fusectl", "fusesmb",
    "hugetlbfs", "iso9660", "lustre", "lustre_lite", "mfs", "mqueue", "ncpfs",
    "nfs", "nfs4", "ocfs", "ocfs2", "overlay", "proc", "pstore", "rpc_pipefs",
    "securityfs", "shfs", "smbfs", "sysfs", "tmpfs", "tracefs", "udev", "udf",
    "usbfs",
)

# Set to True by src/dirindex-bin.py.in / dirindex-update-entry.py.in when running from a build dir.
RUNNING_FROM_BUILD_DIR = False


def user_config_path() -> str:
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg else (Path.home() / ".config")
    return str(base / "dirindex" / "dirindex.conf")


def user_datadir() -> str:
    xdg = os.environ.get("XDG_CACHE_HOME")
    base = Path(xdg) if xdg else (Path.home() / ".cache")
    return str(base / "dirindex")


def _parse_bool(val: str, default: bool = False) -> bool:
    s = val.strip().lower()
    if s in ("1", "yes", "true", "on"):
        return True
    if s in ("0", "no", "false", "off"):
        return False
    return default


def local_db_path(root_dir: str) -> str:
    """Return `<root_dir>/.dirindex/dirindex.db`."""
    return os.path.join(root_dir, LOCAL_META_DIR, DB_FILENAME)


def local_conf_path(root_dir: str) -> str:
    """Return `<root_dir>/.dirindex/dirindex.conf`."""
    return os.path.join(root_dir, LOCAL_META_DIR, CONF_FILENAME)


_DURATION_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([a-zA-Z]*)\s*$")
_DURATION_UNITS = {
    "": 1,
    "s": 1,
    "sec": 1,
    "secs": 1,
    "second": 1,
    "seconds": 1,
    "m": 60,
    "min": 60,
    "mins": 60,
    "minute": 60,
    "minutes": 60,
    "h": 3600,
    "hr": 3600,
    "hrs": 3600,
    "hour": 3600,
    "hours": 3600,
    "d": 86400,
    "day": 86400,
    "days": 86400,
    "w": 604800,
    "wk": 604800,
    "wks": 604800,
    "week": 604800,
    "weeks": 604800,
}


def parse_duration_seconds(val: str, default: int = DEFAULT_OUTDATE_SECONDS) -> int:
    """Parse a human duration string (e.g. '1d', '12h', '30m', '3600') into seconds."""
    if not val:
        return default
    m = _DURATION_RE.match(val)
    if not m:
        return default
    num_s, unit_s = m.group(1), m.group(2).lower()
    mult = _DURATION_UNITS.get(unit_s)
    if mult is None:
        return default
    try:
        return max(0, int(float(num_s) * mult))
    except (ValueError, OverflowError):
        return default


def _parse_int(val: str, default: int = 0) -> int:
    try:
        return int(val.strip())
    except (ValueError, AttributeError):
        return default


def parse_conf_file(path: str) -> Dict[str, str]:
    """Parse shell-style KEY=VALUE config file (compatible with /etc/updatedb.conf)."""
    cfg: Dict[str, str] = {}
    if not path or not os.path.isfile(path):
        return cfg
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for raw in fh:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip().upper()
                v = v.strip()
                if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
                    v = v[1:-1]
                else:
                    # Strip inline unquoted comment
                    if " #" in v:
                        v = v.split(" #", 1)[0].strip()
                cfg[k] = v
    except OSError:
        pass
    return cfg


@dataclass
class DirIndexConfig:
    config_path: Optional[str] = None
    datadir: str = SYSTEM_DATADIR
    roots: List[str] = field(default_factory=lambda: ["/"])
    prune_bind_mounts: bool = True
    prunepaths: List[str] = field(default_factory=lambda: list(DEFAULT_PRUNEPATHS))
    prunenames: List[str] = field(default_factory=list)
    prunefs: List[str] = field(default_factory=lambda: list(DEFAULT_PRUNEFS))
    one_file_system: bool = False
    exclude_caches: bool = False
    exclude_removable: bool = True
    world_readable: bool = True
    jobs: int = 0
    outdate: str = DEFAULT_OUTDATE
    outdate_seconds: int = DEFAULT_OUTDATE_SECONDS

    @property
    def db_path(self) -> str:
        return os.path.join(os.path.expanduser(self.datadir), DB_FILENAME)


def resolve_config_path(
    explicit_conf: Optional[str] = None,
    *,
    system_only: bool = False,
    root_dir: Optional[str] = None,
    mount_point: Optional[str] = None,
) -> Optional[str]:
    """Choose which config file to load.

    Precedence:
      - In setuid / system_only mode: ONLY /etc/dirindex.conf.
      - Explicit -c/--config or DIRINDEX_CONF env var.
      - <root_dir>/.dirindex/dirindex.conf (when root_dir is specified)
      - <mount_point>/.dirindex/dirindex.conf (when on a removable mount point)
      - /.dirindex/dirindex.conf (when neither root_dir nor mount_point is set)
      - Running from build dir or as non-root: ~/.config/dirindex/dirindex.conf,
        falling back to /etc/dirindex.conf.
      - Installed root run: /etc/dirindex.conf, falling back to user config.
    """
    if system_only:
        return SYSTEM_CONF_PATH if os.path.isfile(SYSTEM_CONF_PATH) else None

    if explicit_conf:
        return os.path.abspath(os.path.expanduser(explicit_conf))

    env_conf = os.environ.get("DIRINDEX_CONF")
    if env_conf:
        return os.path.abspath(os.path.expanduser(env_conf))

    if root_dir:
        rconf = local_conf_path(os.path.realpath(os.path.abspath(os.path.expanduser(root_dir))))
        if os.path.isfile(rconf):
            return rconf

    if mount_point:
        mconf = local_conf_path(os.path.realpath(os.path.abspath(os.path.expanduser(mount_point))))
        if os.path.isfile(mconf):
            return mconf

    if not root_dir and not mount_point:
        root_local = local_conf_path("/")
        if os.path.isfile(root_local):
            return root_local

    is_root = hasattr(os, "geteuid") and os.geteuid() == 0
    uconf = user_config_path()

    if RUNNING_FROM_BUILD_DIR or not is_root:
        if os.path.isfile(uconf):
            return uconf
        if os.path.isfile(SYSTEM_CONF_PATH):
            return SYSTEM_CONF_PATH
        return None

    if os.path.isfile(SYSTEM_CONF_PATH):
        return SYSTEM_CONF_PATH
    if os.path.isfile(uconf):
        return uconf
    return None


def load_config(
    explicit_conf: Optional[str] = None,
    *,
    system_only: bool = False,
    root_dir: Optional[str] = None,
    mount_point: Optional[str] = None,
) -> DirIndexConfig:
    """Load effective DirIndexConfig."""
    is_root = hasattr(os, "geteuid") and os.geteuid() == 0
    use_user_defaults = (not system_only) and (RUNNING_FROM_BUILD_DIR or not is_root)

    default_dir = user_datadir() if use_user_defaults else SYSTEM_DATADIR
    default_roots = [str(Path.home())] if use_user_defaults else ["/"]

    conf_path = resolve_config_path(
        explicit_conf,
        system_only=system_only,
        root_dir=root_dir,
        mount_point=mount_point,
    )
    raw = parse_conf_file(conf_path) if conf_path else {}

    # When a non-root/dev user falls back to /etc/dirindex.conf, inherit prune rules
    # but keep user's own DATADIR (~/.cache/dirindex) unless they have their own config
    # or explicitly passed -c.
    inherited_system_conf = (
        use_user_defaults
        and explicit_conf is None
        and not os.environ.get("DIRINDEX_CONF")
        and conf_path == SYSTEM_CONF_PATH
    )

    if "DATADIR" in raw and raw["DATADIR"] and not inherited_system_conf:
        datadir = os.path.expanduser(raw["DATADIR"])
    else:
        datadir = default_dir

    if "ROOTS" in raw and not inherited_system_conf:
        roots = [os.path.expanduser(p) for p in raw["ROOTS"].split() if p]
    else:
        roots = default_roots

    prunepaths = (
        [os.path.expanduser(p) for p in raw["PRUNEPATHS"].split() if p]
        if "PRUNEPATHS" in raw
        else list(DEFAULT_PRUNEPATHS)
    )
    prunenames = (
        [p for p in raw["PRUNENAMES"].split() if p]
        if "PRUNENAMES" in raw
        else []
    )
    prunefs = (
        [p for p in raw["PRUNEFS"].split() if p]
        if "PRUNEFS" in raw
        else list(DEFAULT_PRUNEFS)
    )

    outdate_raw = raw.get("OUTDATE", DEFAULT_OUTDATE).strip() or DEFAULT_OUTDATE
    outdate_seconds = parse_duration_seconds(outdate_raw, DEFAULT_OUTDATE_SECONDS)

    return DirIndexConfig(
        config_path=conf_path,
        datadir=datadir,
        roots=roots,
        prune_bind_mounts=_parse_bool(raw.get("PRUNE_BIND_MOUNTS", "yes"), True),
        prunepaths=prunepaths,
        prunenames=prunenames,
        prunefs=prunefs,
        one_file_system=_parse_bool(raw.get("ONE_FILE_SYSTEM", "no"), False),
        exclude_caches=_parse_bool(raw.get("EXCLUDE_CACHES", "no"), False),
        exclude_removable=_parse_bool(raw.get("EXCLUDE_REMOVABLE", "yes"), True),
        world_readable=_parse_bool(raw.get("WORLD_READABLE", "yes"), True),
        jobs=max(0, _parse_int(raw.get("JOBS", "0"), 0)),
        outdate=outdate_raw,
        outdate_seconds=outdate_seconds,
    )


def ensure_cachedir_tag(datadir: str) -> None:
    """Create a standard CACHEDIR.TAG file inside datadir if missing."""
    tag = os.path.join(datadir, "CACHEDIR.TAG")
    if os.path.exists(tag):
        return
    try:
        os.makedirs(datadir, exist_ok=True)
        with open(tag, "w", encoding="utf-8") as fh:
            fh.write(CACHEDIR_TAG_CONTENT)
    except OSError:
        pass


def is_cachedir_tag_dir(dir_path: str) -> bool:
    """Return True if dir_path contains a valid CACHEDIR.TAG file."""
    tag = os.path.join(dir_path, "CACHEDIR.TAG")
    try:
        with open(tag, "rb") as fh:
            head = fh.read(len(CACHEDIR_TAG_HEADER))
        return head == CACHEDIR_TAG_HEADER.encode("ascii")
    except OSError:
        return False


def _unescape_mount_path(s: str) -> str:
    """Decode octal escapes (e.g. \\040 for space) in /proc/self/mountinfo paths."""
    out: List[str] = []
    i = 0
    n = len(s)
    while i < n:
        if s[i] == "\\" and i + 3 < n and all(c in "01234567" for c in s[i + 1 : i + 4]):
            out.append(chr(int(s[i + 1 : i + 4], 8)))
            i += 4
        else:
            out.append(s[i])
            i += 1
    return "".join(out)


def detect_mount_prunes(
    *,
    prunefs: Sequence[str] = (),
    prune_bind_mounts: bool = False,
    mountinfo_path: str = "/proc/self/mountinfo",
) -> Set[str]:
    """Read /proc/self/mountinfo and return mountpoints to prune for PRUNEFS / PRUNE_BIND_MOUNTS."""
    prunes: Set[str] = set()
    if not prunefs and not prune_bind_mounts:
        return prunes
    if not os.path.isfile(mountinfo_path):
        return prunes

    prune_fs_lower = {fs.lower() for fs in prunefs}
    # Track first-seen (dev_id, mount_root) -> mount_point to detect duplicate bind mounts
    seen_mounts: Dict[Tuple[str, str], str] = {}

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
                dev_id = lfields[2]
                mount_root = _unescape_mount_path(lfields[3])
                mount_point = _unescape_mount_path(lfields[4])
                fstype = rfields[0].lower()

                if mount_point != "/" and mount_point.endswith("/"):
                    mount_point = mount_point.rstrip("/")

                if fstype in prune_fs_lower:
                    prunes.add(mount_point)

                if prune_bind_mounts:
                    key = (dev_id, mount_root)
                    if key in seen_mounts:
                        prunes.add(mount_point)
                    else:
                        seen_mounts[key] = mount_point
                        # Subtree bind mount of an already mounted device (root != '/')
                        if mount_root != "/" and any(
                            k_dev == dev_id and k_root == "/"
                            for (k_dev, k_root) in seen_mounts
                        ):
                            prunes.add(mount_point)
    except OSError:
        pass

    return prunes


def render_user_config_template(datadir: Optional[str] = None, roots: Optional[Sequence[str]] = None) -> str:
    ddir = datadir or user_datadir()
    rstr = " ".join(roots) if roots else str(Path.home())
    return (
        "# dirindex user configuration (cf. /etc/dirindex.conf and /etc/updatedb.conf)\n"
        "\n"
        "# Directory storing dirindex.db\n"
        f'DATADIR="{ddir}"\n'
        "\n"
        "# Space-separated directories to index when no DIR is specified\n"
        f'ROOTS="{rstr}"\n'
        "\n"
        "# Prune duplicate bind mounts (yes/no)\n"
        'PRUNE_BIND_MOUNTS="yes"\n'
        "\n"
        "# Space-separated absolute paths to prune\n"
        f'PRUNEPATHS="{" ".join(DEFAULT_PRUNEPATHS)}"\n'
        "\n"
        "# Space-separated basenames or glob patterns to skip anywhere\n"
        '# PRUNENAMES=".git .bzr .hg .svn node_modules"\n'
        'PRUNENAMES=""\n'
        "\n"
        "# Space-separated filesystem types to prune\n"
        f'PRUNEFS="{" ".join(DEFAULT_PRUNEFS)}"\n'
        "\n"
        "# Stay on the same filesystem as each root (yes/no)\n"
        'ONE_FILE_SYSTEM="no"\n'
        "\n"
        "# Skip directories containing CACHEDIR.TAG (yes/no)\n"
        'EXCLUDE_CACHES="no"\n'
        "\n"
        "# Exclude removable disks (USB drives, SD cards, etc.) by default (yes/no)\n"
        'EXCLUDE_REMOVABLE="yes"\n'
        "\n"
        "# Max concurrent drive scanner workers (0 = auto, capped by RAM & CPU; 1 = sequential)\n"
        'JOBS="0"\n'
        "\n"
        "# Database age threshold for auto-update when --root-dir is specified (default: 1d)\n"
        'OUTDATE="1d"\n'
    )


def run_config_cmd(
    cfg: DirIndexConfig,
    *,
    as_json: bool = False,
    init_user: bool = False,
    force: bool = False,
    out: Optional[TextIO] = None,
    err: Optional[TextIO] = None,
) -> int:
    stream = out or sys.stdout
    err_stream = err or sys.stderr

    if init_user:
        target = user_config_path()
        if os.path.exists(target) and not force:
            err_stream.write(
                f"dirindex config: {target} already exists (use --force to overwrite)\n"
            )
            return 1
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "w", encoding="utf-8") as fh:
            fh.write(render_user_config_template())
        stream.write(f"Wrote {target}\n")
        return 0

    if as_json:
        payload = {
            "config_path": cfg.config_path,
            "running_from_build_dir": RUNNING_FROM_BUILD_DIR,
            "datadir": cfg.datadir,
            "db_path": cfg.db_path,
            "roots": cfg.roots,
            "prune_bind_mounts": cfg.prune_bind_mounts,
            "prunepaths": cfg.prunepaths,
            "prunenames": cfg.prunenames,
            "prunefs": cfg.prunefs,
            "one_file_system": cfg.one_file_system,
            "exclude_caches": cfg.exclude_caches,
            "exclude_removable": cfg.exclude_removable,
            "world_readable": cfg.world_readable,
            "jobs": cfg.jobs,
            "outdate": cfg.outdate,
            "outdate_seconds": cfg.outdate_seconds,
        }
        stream.write(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
        return 0

    stream.write(f"Config file:        {cfg.config_path or '(built-in defaults)'}\n")
    stream.write(f"Run mode:           {'build-dir (user config)' if RUNNING_FROM_BUILD_DIR else 'installed'}\n")
    stream.write(f"DATADIR:            {cfg.datadir}\n")
    stream.write(f"Database path:      {cfg.db_path}\n")
    stream.write(f"ROOTS:              {' '.join(cfg.roots)}\n")
    stream.write(f"PRUNE_BIND_MOUNTS:  {'yes' if cfg.prune_bind_mounts else 'no'}\n")
    stream.write(f"ONE_FILE_SYSTEM:    {'yes' if cfg.one_file_system else 'no'}\n")
    stream.write(f"EXCLUDE_CACHES:     {'yes' if cfg.exclude_caches else 'no'}\n")
    stream.write(f"EXCLUDE_REMOVABLE:  {'yes' if cfg.exclude_removable else 'no'}\n")
    stream.write(f"JOBS:               {cfg.jobs if cfg.jobs > 0 else '0 (auto)'}\n")
    stream.write(f"OUTDATE:            {cfg.outdate} ({cfg.outdate_seconds}s)\n")
    stream.write(f"PRUNENAMES:         {' '.join(cfg.prunenames) or '(none)'}\n")
    stream.write(f"PRUNEPATHS:         {' '.join(cfg.prunepaths) or '(none)'}\n")
    stream.write(f"PRUNEFS:            {len(cfg.prunefs)} types\n")
    return 0
