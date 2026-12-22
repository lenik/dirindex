# Copyright (C) 2026 Lenik <dirindex@bodz.net>
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Concurrent physical-drive directory scanning with in-memory collection and batched SQLite writes."""

from __future__ import annotations

import gc
import multiprocessing as mp
import os
import queue
import signal
import sqlite3
import stat
import sys
import threading
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from .blob import (
    FileRecord,
    build_dir_fts_text_from_names,
    pack_files_blob,
)
from .config import is_cachedir_tag_dir
from .db import mode_to_ftype
from .drives import (
    BATCH_MAX_BYTES,
    BATCH_MAX_DIRS,
    HARD_DEFAULT_MAX_JOBS,
    INSERT_DIR_FULL_SQL,
    MEM_MIB_PER_WORKER,
    _IdAllocator,
    _LocalIdGen,
    _MpIdAllocator,
    _NewBatch,
    can_use_fork_workers,
    compute_default_jobs,
    detect_mount_drive_map,
    discover_drive_subtrees,
    get_available_memory_mib,
    resolve_drive_key,
)
from .formatters import join_child_path
from .indexer_ops import (
    IndexStats,
    _Agg,
    _clamp_i64,
    _dir_stat_fields,
    _file_record_from_stat,
    _has_surrogates,
    _safe_display_path,
)
from .parallel_inc import update_existing_root_concurrent

__all__ = [
    "HARD_DEFAULT_MAX_JOBS",
    "MEM_MIB_PER_WORKER",
    "BATCH_MAX_DIRS",
    "BATCH_MAX_BYTES",
    "get_available_memory_mib",
    "compute_default_jobs",
    "resolve_drive_key",
    "detect_mount_drive_map",
    "discover_drive_subtrees",
    "index_new_root_batched",
    "update_existing_root_concurrent",
]


def _scan_new_dir_tree(
    *,
    dir_path: str,
    name: str,
    parent_id: Optional[int],
    root_id: int,
    st: os.stat_result,
    root_dev: int,
    one_file_system: bool,
    exclude_caches: bool,
    is_excluded_fn: Callable[[str, str], bool],
    stop_mounts: Set[str],
    mount_parents: Dict[str, int],
    id_gen: _LocalIdGen,
    emit_batch_fn: Callable[[_NewBatch], None],
    batch: _NewBatch,
    stop_event: Any,
) -> Tuple[int, _Agg]:
    """Recursively scan a new directory tree in memory, emitting complete rows in batches."""
    if stop_event.is_set():
        return -1, _Agg(0, 0, 0, 0, 0)

    dir_id = id_gen.next_id()
    (
        own_mode, own_uid, own_gid, own_dev, own_ino, own_nlink,
        own_size, own_app, own_mtime, own_ctime,
    ) = _dir_stat_fields(st)

    batch.stats_added += 1
    batch.stats_dirs_scanned += 1
    batch.last_path = dir_path

    total_size = own_size
    total_app = own_app
    file_count = 0
    dir_count = 0
    deep_mtime = own_mtime

    df_size = df_app = df_cnt = df_mtime = 0
    file_records: List[FileRecord] = []

    try:
        it = os.scandir(dir_path)
    except OSError as exc:
        batch.stats_errors += 1
        batch.warnings.append(f"{dir_path}: {exc}")
        row = (
            dir_id, parent_id, root_id, name,
            own_mode, own_uid, own_gid, own_dev, own_ino, own_nlink,
            own_size, own_app, own_mtime, own_ctime,
            own_size, own_app, 0, 0, own_mtime,
            0, 0, 0, 0, None,
        )
        batch.dir_rows.append(row)
        batch.fts_rows.append((dir_id, dir_path))
        batch.approx_bytes += len(dir_path) + 128
        if len(batch.dir_rows) >= BATCH_MAX_DIRS or batch.approx_bytes >= BATCH_MAX_BYTES:
            emit_batch_fn(batch)
        return dir_id, _Agg(own_size, own_app, 0, 0, own_mtime)

    with it:
        for dent in it:
            if stop_event.is_set():
                return dir_id, _Agg(total_size, total_app, file_count, dir_count, deep_mtime)
            cname = dent.name
            cpath = join_child_path(dir_path, cname)
            if is_excluded_fn(cname, cpath):
                continue
            if _has_surrogates(cname) or _has_surrogates(cpath):
                batch.stats_errors += 1
                batch.warnings.append(
                    f"{_safe_display_path(cpath)}: invalid UTF-8 filename (skipped)"
                )
                continue
            if cpath in stop_mounts:
                mount_parents[cpath] = dir_id
                continue
            try:
                cst = dent.stat(follow_symlinks=False)
            except OSError as exc:
                batch.stats_errors += 1
                batch.warnings.append(f"{cpath}: {exc}")
                continue
            if one_file_system and cst.st_dev != root_dev:
                continue

            if stat.S_ISDIR(cst.st_mode):
                if exclude_caches and is_cachedir_tag_dir(cpath):
                    continue
                _cid, cagg = _scan_new_dir_tree(
                    dir_path=cpath,
                    name=cname,
                    parent_id=dir_id,
                    root_id=root_id,
                    st=cst,
                    root_dev=root_dev,
                    one_file_system=one_file_system,
                    exclude_caches=exclude_caches,
                    is_excluded_fn=is_excluded_fn,
                    stop_mounts=stop_mounts,
                    mount_parents=mount_parents,
                    id_gen=id_gen,
                    emit_batch_fn=emit_batch_fn,
                    batch=batch,
                    stop_event=stop_event,
                )
                total_size += cagg.total_size
                total_app += cagg.total_apparent_size
                file_count += cagg.file_count
                dir_count += 1 + cagg.dir_count
                if cagg.deep_mtime_ns > deep_mtime:
                    deep_mtime = cagg.deep_mtime_ns
            else:
                rec = _file_record_from_stat(cname, cst)
                file_records.append(rec)
                csize = rec.size
                capp = rec.apparent_size
                cmtime = rec.mtime_ns
                batch.stats_added += 1
                df_size += csize
                df_app += capp
                df_cnt += 1
                if cmtime > df_mtime:
                    df_mtime = cmtime
                total_size += csize
                total_app += capp
                file_count += 1
                if cmtime > deep_mtime:
                    deep_mtime = cmtime

    files_blob: Optional[bytes] = None
    file_names: List[str] = []
    if file_records:
        try:
            files_blob = pack_files_blob(
                own_uid, own_gid, own_dev, own_mtime, file_records
            )
            file_names = [r.name for r in file_records]
        except (UnicodeError, ValueError) as exc:
            clean_records: List[FileRecord] = []
            for rec in file_records:
                try:
                    rec.name.encode("utf-8")
                    clean_records.append(rec)
                except UnicodeError:
                    batch.stats_errors += 1
                    batch.stats_added = max(0, batch.stats_added - 1)
                    df_size -= rec.size
                    df_app -= rec.apparent_size
                    df_cnt = max(0, df_cnt - 1)
                    total_size -= rec.size
                    total_app -= rec.apparent_size
                    file_count = max(0, file_count - 1)
                    batch.warnings.append(
                        f"{_safe_display_path(join_child_path(dir_path, rec.name))}: {exc} (skipped)"
                    )
            files_blob = pack_files_blob(
                own_uid, own_gid, own_dev, own_mtime, clean_records
            )
            file_names = [r.name for r in clean_records]

    total_size = _clamp_i64(total_size)
    total_app = _clamp_i64(total_app)
    file_count = _clamp_i64(file_count)
    dir_count = _clamp_i64(dir_count)
    deep_mtime = _clamp_i64(deep_mtime)
    df_size = _clamp_i64(df_size)
    df_app = _clamp_i64(df_app)
    df_cnt = _clamp_i64(df_cnt)
    df_mtime = _clamp_i64(df_mtime)

    fts_txt = build_dir_fts_text_from_names(dir_path, file_names)
    row = (
        dir_id, parent_id, root_id, name,
        own_mode, own_uid, own_gid, own_dev, own_ino, own_nlink,
        own_size, own_app, own_mtime, own_ctime,
        total_size, total_app, file_count, dir_count, deep_mtime,
        df_size, df_app, df_cnt, df_mtime, files_blob,
    )
    batch.dir_rows.append(row)
    batch.fts_rows.append((dir_id, fts_txt))
    batch.approx_bytes += (len(files_blob) if files_blob else 0) + len(fts_txt) + 128

    if len(batch.dir_rows) >= BATCH_MAX_DIRS or batch.approx_bytes >= BATCH_MAX_BYTES:
        emit_batch_fn(batch)

    return dir_id, _Agg(total_size, total_app, file_count, dir_count, deep_mtime)


def _put_with_stop(q: Any, item: Any, stop_event: Any) -> None:
    while not stop_event.is_set():
        try:
            q.put(item, timeout=0.2)
            return
        except queue.Full:
            continue


def _clear_new_batch(b: _NewBatch) -> None:
    b.dir_rows.clear()
    b.fts_rows.clear()
    b.stats_added = 0
    b.stats_dirs_scanned = 0
    b.stats_errors = 0
    b.warnings.clear()
    b.approx_bytes = 0


def index_new_root_batched(
    indexer: Any,
    *,
    root_id: int,
    root_path: str,
    root_st: os.stat_result,
    root_dev: int,
    prunes: Set[str],
    stats: IndexStats,
    jobs: int = 0,
    mount_drive_map: Optional[Dict[str, str]] = None,
) -> int:
    """Index a brand-new root using in-memory collection, batched SQLite writes, and
    concurrent per-physical-drive workers when multiple drives are present.
    """
    is_excl = lambda cname, cpath: indexer._is_excluded(cname, cpath, prunes)
    root_key, child_mounts = discover_drive_subtrees(
        root_path,
        is_excluded_fn=is_excl,
        one_file_system=indexer.one_file_system,
        mount_drive_map=mount_drive_map,
    )

    drive_groups: Dict[str, List[Tuple[str, bool]]] = {root_key: [(root_path, True)]}
    for mp_path, dk in child_mounts:
        drive_groups.setdefault(dk, []).append((mp_path, False))

    worker_count = compute_default_jobs(len(drive_groups), requested_jobs=jobs)
    if worker_count <= 1:
        child_mounts = []
        drive_groups = {root_key: [(root_path, True)]}

    stop_mounts: Set[str] = {mp_path for mp_path, _dk in child_mounts}
    max_id = int(indexer.conn.execute("SELECT COALESCE(MAX(id), 0) FROM dirs").fetchone()[0])

    # Defer FK enforcement to COMMIT so post-order batched inserts succeed cleanly.
    indexer.conn.execute("PRAGMA defer_foreign_keys = ON")

    def _flush_batch_to_db(b: _NewBatch) -> None:
        if b.dir_rows:
            indexer.conn.executemany(INSERT_DIR_FULL_SQL, b.dir_rows)
        if b.fts_rows:
            try:
                indexer.conn.executemany(
                    "INSERT INTO dirs_fts(rowid, txt) VALUES (?, ?)", b.fts_rows
                )
            except (UnicodeError, sqlite3.Error):
                for did, txt in b.fts_rows:
                    try:
                        indexer.conn.execute(
                            "INSERT INTO dirs_fts(rowid, txt) VALUES (?, ?)", (did, txt)
                        )
                    except (UnicodeError, sqlite3.Error) as exc:
                        stats.errors += 1
                        indexer._log_warn(f"FTS index error (dir {did}): {exc}")
        stats.added += b.stats_added
        stats.dirs_scanned += b.stats_dirs_scanned
        stats.errors += b.stats_errors
        for w in b.warnings:
            indexer._log_warn(w)
        if indexer.progress is not None and b.stats_dirs_scanned > 0:
            p = b.last_path
            for _ in range(b.stats_dirs_scanned):
                indexer.progress.tick(stats, p)

    if worker_count <= 1:
        stop_event = threading.Event()
        id_gen = _LocalIdGen(_IdAllocator(max_id + 1))
        batch = _NewBatch()

        def _emit_sync(b: _NewBatch) -> None:
            _flush_batch_to_db(b)
            _clear_new_batch(b)

        root_entry_id, _agg = _scan_new_dir_tree(
            dir_path=root_path,
            name="/" if root_path == "/" else os.path.basename(root_path),
            parent_id=None,
            root_id=root_id,
            st=root_st,
            root_dev=root_dev,
            one_file_system=indexer.one_file_system,
            exclude_caches=indexer.exclude_caches,
            is_excluded_fn=is_excl,
            stop_mounts=set(),
            mount_parents={},
            id_gen=id_gen,
            emit_batch_fn=_emit_sync,
            batch=batch,
            stop_event=stop_event,
        )
        if batch.dir_rows or batch.warnings or batch.stats_added:
            _emit_sync(batch)
        return root_entry_id

    use_fork = can_use_fork_workers()
    if indexer.verbose > 0 and not indexer.quiet:
        groups_desc = ", ".join(f"{dk}({len(tasks)})" for dk, tasks in drive_groups.items())
        mode = "processes" if use_fork else "threads"
        print(
            f"dirindex: concurrent initial scan: {worker_count} {mode} "
            f"across {len(drive_groups)} drive groups [{groups_desc}]",
            file=sys.stderr,
        )

    # Partition drive groups round-robin across workers (each physical drive stays on one worker)
    worker_assignments: List[List[Tuple[str, bool]]] = [[] for _ in range(worker_count)]
    for idx, tasks in enumerate(drive_groups.values()):
        worker_assignments[idx % worker_count].extend(tasks)

    if use_fork:
        ctx = mp.get_context("fork")
        allocator: Any = _MpIdAllocator(ctx, max_id + 1)
        batch_q: Any = ctx.Queue(maxsize=max(4, worker_count * 2))
        stop_event_c: Any = ctx.Event()
    else:
        ctx = None
        allocator = _IdAllocator(max_id + 1)
        batch_q = queue.Queue(maxsize=max(4, worker_count * 2))
        stop_event_c = threading.Event()

    def _run_worker(assigned: List[Tuple[str, bool]], is_proc: bool) -> None:
        if is_proc:
            signal.signal(signal.SIGINT, signal.SIG_IGN)
        id_gen = _LocalIdGen(allocator)
        local_mount_parents: Dict[str, int] = {}
        local_mount_roots: Dict[str, int] = {}
        local_root_eid: Optional[int] = None
        err: Optional[BaseException] = None
        try:
            for target_mp, is_main_root in assigned:
                if stop_event_c.is_set():
                    break
                try:
                    mst = root_st if is_main_root else os.lstat(target_mp)
                except OSError as exc:
                    _put_with_stop(
                        batch_q,
                        ("BATCH", _NewBatch(stats_errors=1, warnings=[f"{target_mp}: {exc}"])),
                        stop_event_c,
                    )
                    continue
                my_stops = stop_mounts - {target_mp}
                cur_batch = _NewBatch()

                def _emit_async(b: _NewBatch) -> None:
                    if stop_event_c.is_set():
                        return
                    out = _NewBatch(
                        dir_rows=list(b.dir_rows),
                        fts_rows=list(b.fts_rows),
                        stats_added=b.stats_added,
                        stats_dirs_scanned=b.stats_dirs_scanned,
                        stats_errors=b.stats_errors,
                        warnings=list(b.warnings),
                        last_path=b.last_path,
                        approx_bytes=b.approx_bytes,
                    )
                    _clear_new_batch(b)
                    _put_with_stop(batch_q, ("BATCH", out), stop_event_c)

                eid, _agg = _scan_new_dir_tree(
                    dir_path=target_mp,
                    name="/" if target_mp == "/" else os.path.basename(target_mp),
                    parent_id=None,
                    root_id=root_id,
                    st=mst,
                    root_dev=mst.st_dev,
                    one_file_system=indexer.one_file_system,
                    exclude_caches=indexer.exclude_caches,
                    is_excluded_fn=is_excl,
                    stop_mounts=my_stops,
                    mount_parents=local_mount_parents,
                    id_gen=id_gen,
                    emit_batch_fn=_emit_async,
                    batch=cur_batch,
                    stop_event=stop_event_c,
                )
                if cur_batch.dir_rows or cur_batch.warnings or cur_batch.stats_added:
                    _emit_async(cur_batch)
                if is_main_root:
                    local_root_eid = eid
                else:
                    local_mount_roots[target_mp] = eid
        except BaseException as exc:
            err = exc
            stop_event_c.set()
        finally:
            batch_q.put(("DONE", (local_root_eid, local_mount_roots, local_mount_parents, err)))
            if is_proc:
                batch_q.close()
                batch_q.join_thread()
                os._exit(0)

    workers: List[Any] = []
    if use_fork and ctx is not None:
        gc.freeze()
        try:
            for i in range(worker_count):
                p = ctx.Process(target=_run_worker, args=(worker_assignments[i], True))
                p.start()
                workers.append(p)
        finally:
            gc.unfreeze()
    else:
        for i in range(worker_count):
            t = threading.Thread(
                target=_run_worker,
                args=(worker_assignments[i], False),
                name=f"dirindex-scan-{i}",
                daemon=True,
            )
            t.start()
            workers.append(t)

    mount_parents: Dict[str, int] = {}
    mount_root_ids: Dict[str, int] = {}
    root_entry_id_res: Optional[int] = None
    worker_err: Optional[BaseException] = None
    done_workers = 0

    try:
        while done_workers < worker_count:
            tag, payload = batch_q.get()
            if tag == "DONE":
                done_workers += 1
                r_eid, m_roots, m_parents, err = payload
                if r_eid is not None:
                    root_entry_id_res = r_eid
                mount_root_ids.update(m_roots)
                mount_parents.update(m_parents)
                if err is not None and worker_err is None:
                    worker_err = err
            else:
                _flush_batch_to_db(payload)
    except KeyboardInterrupt:
        stop_event_c.set()
        if use_fork:
            for w in workers:
                w.terminate()
        raise
    finally:
        for w in workers:
            w.join(timeout=5.0)
            if use_fork and w.is_alive():
                w.kill()
                w.join(timeout=1.0)
        if use_fork:
            batch_q.close()

    if worker_err is not None:
        raise worker_err
    assert root_entry_id_res is not None

    for mp_path in sorted(mount_root_ids.keys(), key=len, reverse=True):
        child_eid = mount_root_ids[mp_path]
        pid = mount_parents.get(mp_path)
        if pid is None:
            indexer.db.delete_subtree(child_eid, root_path=mp_path)
            continue
        indexer.conn.execute("UPDATE dirs SET parent_id = ? WHERE id = ?", (pid, child_eid))
        indexer._rollup_ancestors(pid)

    return root_entry_id_res
