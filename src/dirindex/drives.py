# Copyright (C) 2026 Lenik <dirindex@bodz.net>
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Physical-drive grouping, RAM/CPU concurrency sizing, and batch data structures."""

from __future__ import annotations

import multiprocessing as mp
import os
import stat
import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from .blob import FileRecord
from .config import _unescape_mount_path
from .indexer_ops import _Agg

# Protective bounds for in-memory batching and default parallelism
HARD_DEFAULT_MAX_JOBS = 8
MEM_MIB_PER_WORKER = 256
BATCH_MAX_DIRS = 1000
BATCH_MAX_BYTES = 4 * 1024 * 1024  # 4 MiB of packed blobs + FTS text per batch
_ID_CHUNK_SIZE = 4096
_RACY_WINDOW_NS = 1_000_000_000


def can_use_fork_workers() -> bool:
    """Return True when POSIX fork() multiprocessing is safe and supported."""
    if os.name != "posix":
        return False
    if "fork" not in mp.get_all_start_methods():
        return False
    # Never fork() from a multi-threaded process (POSIX safety).
    return threading.active_count() == 1

INSERT_DIR_FULL_SQL = (
    "INSERT INTO dirs ("
    "id, parent_id, root_id, name, "
    "mode, uid, gid, dev, ino, nlink, "
    "size, apparent_size, mtime_ns, ctime_ns, "
    "total_size, total_apparent_size, file_count, dir_count, deep_mtime_ns, "
    "direct_file_size, direct_file_apparent, direct_file_count, direct_file_mtime_ns, "
    "files_blob"
    ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
)


def _read_text(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def get_available_memory_mib(*, meminfo_path: str = "/proc/meminfo") -> int:
    """Return available system memory in MiB (fallback to total RAM or 1024 MiB)."""
    avail_kb: Optional[int] = None
    total_kb: Optional[int] = None
    if os.path.isfile(meminfo_path):
        try:
            with open(meminfo_path, "r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if line.startswith("MemAvailable:"):
                        avail_kb = int(line.split()[1])
                        break
                    if line.startswith("MemTotal:"):
                        total_kb = int(line.split()[1])
        except (OSError, ValueError, IndexError):
            pass
    if avail_kb is not None:
        return max(64, avail_kb // 1024)
    if total_kb is not None:
        return max(64, total_kb // 1024)
    try:
        pages = os.sysconf("SC_PHYS_PAGES")
        psize = os.sysconf("SC_PAGE_SIZE")
        if pages > 0 and psize > 0:
            return max(64, (pages * psize) // (1024 * 1024))
    except (ValueError, OSError, AttributeError):
        pass
    return 1024


def compute_default_jobs(
    num_drive_groups: int,
    *,
    requested_jobs: int = 0,
    meminfo_path: str = "/proc/meminfo",
    cpu_count: Optional[int] = None,
) -> int:
    """Compute safe concurrent worker count bounded by drive groups, CPUs, and RAM."""
    if num_drive_groups <= 1:
        return 1
    if requested_jobs == 1:
        return 1
    if requested_jobs > 1:
        return max(1, min(requested_jobs, num_drive_groups))

    cpus = cpu_count if cpu_count is not None else (os.cpu_count() or 1)
    avail_mib = get_available_memory_mib(meminfo_path=meminfo_path)
    mem_cap = max(1, avail_mib // MEM_MIB_PER_WORKER)
    return max(1, min(num_drive_groups, cpus, mem_cap, HARD_DEFAULT_MAX_JOBS))


def _collect_leaf_disks(
    dev_dir: str,
    *,
    _visited: Optional[Set[str]] = None,
) -> Tuple[Set[str], bool]:
    """Walk sysfs block device -> parent whole disk and slaves; return (disk_names, is_rotational)."""
    if not os.path.exists(dev_dir):
        return set(), False
    real = os.path.realpath(dev_dir)
    visited = _visited if _visited is not None else set()
    if real in visited:
        return set(), False
    visited.add(real)

    if os.path.exists(os.path.join(real, "partition")):
        disk_dir = os.path.dirname(real)
    else:
        disk_dir = real

    slaves_dir = os.path.join(disk_dir, "slaves")
    if os.path.isdir(slaves_dir):
        try:
            slave_entries = os.listdir(slaves_dir)
        except OSError:
            slave_entries = []
        if slave_entries:
            leaves: Set[str] = set()
            rot = False
            for name in slave_entries:
                sub_leaves, sub_rot = _collect_leaf_disks(
                    os.path.join(slaves_dir, name), _visited=visited
                )
                leaves.update(sub_leaves)
                if sub_rot:
                    rot = True
            if leaves:
                return leaves, rot

    disk_name = os.path.basename(disk_dir)
    rotational = _read_text(os.path.join(disk_dir, "queue", "rotational")) == "1"
    return {disk_name}, rotational


def resolve_drive_key(
    major: int,
    minor: int,
    *,
    mount_source: str = "",
    sysfs_root: str = "/sys",
) -> Tuple[str, bool]:
    """Return `(drive_group_key, is_rotational)` for a mounted block device.

    - Rotational disks (HDD, `rotational=1`): grouped strictly by underlying physical
      disk set (`hdd:sda`, `hdd:sda+sdb`) so partitions on the same spindle never thrash.
    - Non-rotational disks (NVMe/SSD, `rotational=0`): keyed by `(disk_set, major:minor)`
      so separate filesystems/LVs on multi-queue SSDs can scan in parallel as well.
    """
    if major == 0 and mount_source.startswith("/dev/"):
        try:
            st = os.stat(mount_source)
            if stat.S_ISBLK(st.st_mode):
                major = os.major(st.st_rdev)
                minor = os.minor(st.st_rdev)
        except OSError:
            pass

    if major == 0:
        return f"dev:0:{minor}", False

    dev_sys = os.path.join(sysfs_root, "dev", "block", f"{major}:{minor}")
    leaves, rotational = _collect_leaf_disks(dev_sys)
    if not leaves:
        return f"dev:{major}:{minor}", False

    joined = "+".join(sorted(leaves))
    if rotational:
        return f"hdd:{joined}", True
    return f"ssd:{joined}:{major}:{minor}", False


def detect_mount_drive_map(
    *,
    mountinfo_path: str = "/proc/self/mountinfo",
    sysfs_root: str = "/sys",
) -> Dict[str, str]:
    """Return `{mount_point: drive_group_key}` for mounted filesystems in mountinfo."""
    result: Dict[str, str] = {}
    if not os.path.isfile(mountinfo_path):
        return result

    dev_cache: Dict[Tuple[int, int, str], str] = {}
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

                mp = _unescape_mount_path(lfields[4])
                if mp != "/" and mp.endswith("/"):
                    mp = mp.rstrip("/")

                dev_str = lfields[2]
                if ":" not in dev_str:
                    continue
                try:
                    maj_s, min_s = dev_str.split(":", 1)
                    major, minor = int(maj_s), int(min_s)
                except ValueError:
                    continue

                mount_source = (
                    _unescape_mount_path(rfields[1]) if len(rfields) >= 2 else ""
                )
                cache_key = (major, minor, mount_source if major == 0 else "")
                if cache_key not in dev_cache:
                    dkey, _rot = resolve_drive_key(
                        major, minor, mount_source=mount_source, sysfs_root=sysfs_root
                    )
                    dev_cache[cache_key] = dkey
                result[mp] = dev_cache[cache_key]
    except OSError:
        pass
    return result


def _is_path_or_ancestor_excluded(
    path: str,
    root_path: str,
    is_excluded_fn: Callable[[str, str], bool],
) -> bool:
    cur = path
    while cur != root_path:
        if is_excluded_fn(os.path.basename(cur), cur):
            return True
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return False


def discover_drive_subtrees(
    root_path: str,
    *,
    is_excluded_fn: Callable[[str, str], bool],
    one_file_system: bool = False,
    mount_drive_map: Optional[Dict[str, str]] = None,
) -> Tuple[str, List[Tuple[str, str]]]:
    """Find non-pruned child mountpoints under `root_path` on distinct drive groups.

    Returns `(root_drive_key, [(mount_point, drive_key), ...])`.
    """
    mmap = detect_mount_drive_map() if mount_drive_map is None else mount_drive_map

    root_key = "dev:root"
    best_len = -1
    for mp, dkey in mmap.items():
        if root_path == mp or (mp == "/" or root_path.startswith(mp + "/")):
            if len(mp) > best_len:
                best_len = len(mp)
                root_key = dkey

    if one_file_system or not mmap:
        return root_key, []

    prefix = "/" if root_path == "/" else root_path + "/"
    child_mounts: List[Tuple[str, str]] = []
    for mp, dkey in sorted(mmap.items()):
        if mp == root_path or not mp.startswith(prefix):
            continue
        if _is_path_or_ancestor_excluded(mp, root_path, is_excluded_fn):
            continue
        if not os.path.isdir(mp):
            continue
        child_mounts.append((mp, dkey))

    all_keys = {root_key} | {dk for _mp, dk in child_mounts}
    if len(all_keys) < 2:
        return root_key, []

    effective: List[Tuple[str, str]] = []
    mp_to_key: Dict[str, str] = {root_path: root_key}
    for mp, dk in child_mounts:
        mp_to_key[mp] = dk

    for mp, dk in child_mounts:
        parent_key = root_key
        best_p = len(root_path)
        for cand_mp, cand_dk in mp_to_key.items():
            if cand_mp == mp:
                continue
            cprefix = "/" if cand_mp == "/" else cand_mp + "/"
            if mp.startswith(cprefix) and len(cand_mp) > best_p:
                best_p = len(cand_mp)
                parent_key = cand_dk
        if dk != parent_key:
            effective.append((mp, dk))

    return root_key, effective


class _IdAllocator:
    """Thread-safe chunked integer ID allocator for `dirs.id`."""

    def __init__(self, start_id: int) -> None:
        self._lock = threading.Lock()
        self._next = start_id

    def alloc_chunk(self, size: int = _ID_CHUNK_SIZE) -> Tuple[int, int]:
        with self._lock:
            lo = self._next
            self._next += size
            return lo, lo + size


class _MpIdAllocator:
    """Cross-process chunked integer ID allocator backed by shared memory."""

    def __init__(self, ctx: Any, start_id: int) -> None:
        self._val = ctx.Value("q", start_id)

    def alloc_chunk(self, size: int = _ID_CHUNK_SIZE) -> Tuple[int, int]:
        with self._val.get_lock():
            lo = int(self._val.value)
            self._val.value = lo + size
            return lo, lo + size


class _LocalIdGen:
    def __init__(self, allocator: Any) -> None:
        self._alloc = allocator
        self._cur = 0
        self._end = 0

    def next_id(self) -> int:
        if self._cur >= self._end:
            self._cur, self._end = self._alloc.alloc_chunk()
        val = self._cur
        self._cur += 1
        return val


@dataclass
class _NewBatch:
    dir_rows: List[Tuple] = field(default_factory=list)
    fts_rows: List[Tuple[int, str]] = field(default_factory=list)
    stats_added: int = 0
    stats_dirs_scanned: int = 0
    stats_errors: int = 0
    warnings: List[str] = field(default_factory=list)
    last_path: str = ""
    approx_bytes: int = 0


@dataclass
class _DirtyDirOp:
    """Deferred update for an existing directory whose stat/contents changed during incremental scan."""

    dir_id: int
    dir_path: str
    existing_row: Tuple
    st: os.stat_result
    own_changed: bool
    own_size: int
    own_app: int
    new_files: List[FileRecord]
    file_names_sorted: List[str]
    removed_child_dir_ids: List[int]
    new_child_aggs: List[_Agg]
    unchanged_child_aggs: List[_Agg]
    changed_child_dir_ids: List[int]
    seen_stop_mounts: List[str]


@dataclass
class _IncBatch:
    new_dir_rows: List[Tuple] = field(default_factory=list)
    new_fts_rows: List[Tuple[int, str]] = field(default_factory=list)
    dirty_ops: List[_DirtyDirOp] = field(default_factory=list)
    stats_added: int = 0
    stats_dirs_scanned: int = 0
    stats_dirs_unchanged: int = 0
    stats_dirs_skipped_fast: int = 0
    stats_errors: int = 0
    warnings: List[str] = field(default_factory=list)
    last_path: str = ""
    approx_bytes: int = 0
