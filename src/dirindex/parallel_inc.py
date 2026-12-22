# Copyright (C) 2026 Lenik <dirindex@bodz.net>
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Concurrent multi-drive incremental directory updater with batched SQLite writes."""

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

from .blob import FileRecord, pack_files_blob, unpack_files_blob
from .config import is_cachedir_tag_dir
from .db import mode_to_ftype
from .drives import (
    BATCH_MAX_BYTES,
    BATCH_MAX_DIRS,
    INSERT_DIR_FULL_SQL,
    _DirtyDirOp,
    _IdAllocator,
    _IncBatch,
    _LocalIdGen,
    _MpIdAllocator,
    _NewBatch,
    _RACY_WINDOW_NS,
    can_use_fork_workers,
    compute_default_jobs,
    discover_drive_subtrees,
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


def _scan_incremental_subtree_worker(
    *,
    existing_row: Tuple,
    dir_path: str,
    st: os.stat_result,
    root_id: int,
    root_dev: int,
    last_scan_ns: int,
    fast_mtime_skip: bool,
    full_rescan: bool,
    one_file_system: bool,
    exclude_caches: bool,
    is_excluded_fn: Callable[[str, str], bool],
    children_cache: Dict[int, List[Tuple]],
    stop_mounts: Set[str],
    id_gen: _LocalIdGen,
    emit_batch_fn: Callable[[_IncBatch], None],
    batch: _IncBatch,
    stop_event: Any,
    scan_new_tree_fn: Callable[..., Tuple[int, _Agg]],
    skip_flush_interval: int,
) -> bool:
    """Walk an existing subtree on a worker, fast-skipping unchanged dirs via `os.lstat()`."""
    if stop_event.is_set():
        return False

    dir_id = existing_row[0]
    (
        own_mode, own_uid, own_gid, own_dev, own_ino, own_nlink,
        own_size, own_app, own_mtime, own_ctime,
    ) = _dir_stat_fields(st)
    batch.last_path = dir_path

    own_changed = (
        full_rescan
        or own_mode != existing_row[3]
        or own_uid != existing_row[4]
        or own_gid != existing_row[5]
        or own_dev != existing_row[6]
        or own_ino != existing_row[7]
        or own_nlink != existing_row[8]
        or own_size != existing_row[9]
        or own_app != existing_row[10]
        or own_mtime != existing_row[11]
        or own_ctime != existing_row[12]
    )

    child_dirs = children_cache.get(dir_id, [])

    if (
        fast_mtime_skip
        and not own_changed
        and last_scan_ns > 0
        and own_mtime < last_scan_ns - _RACY_WINDOW_NS
        and own_ctime < last_scan_ns - _RACY_WINDOW_NS
    ):
        fallback_needed = False
        any_sub_changed = False
        changed_child_ids: List[int] = []
        for crow in child_dirs:
            cpath = join_child_path(dir_path, crow[2])
            if cpath in stop_mounts:
                continue
            if is_excluded_fn(crow[2], cpath):
                fallback_needed = True
                break
            try:
                cst = os.lstat(cpath)
            except OSError:
                fallback_needed = True
                break
            if not stat.S_ISDIR(cst.st_mode):
                fallback_needed = True
                break
            if one_file_system and cst.st_dev != root_dev:
                fallback_needed = True
                break
            cchanged = _scan_incremental_subtree_worker(
                existing_row=crow,
                dir_path=cpath,
                st=cst,
                root_id=root_id,
                root_dev=root_dev,
                last_scan_ns=last_scan_ns,
                fast_mtime_skip=fast_mtime_skip,
                full_rescan=full_rescan,
                one_file_system=one_file_system,
                exclude_caches=exclude_caches,
                is_excluded_fn=is_excluded_fn,
                children_cache=children_cache,
                stop_mounts=stop_mounts,
                id_gen=id_gen,
                emit_batch_fn=emit_batch_fn,
                batch=batch,
                stop_event=stop_event,
                scan_new_tree_fn=scan_new_tree_fn,
                skip_flush_interval=skip_flush_interval,
            )
            if cchanged:
                any_sub_changed = True
                changed_child_ids.append(crow[0])

        if not fallback_needed:
            batch.stats_dirs_skipped_fast += 1
            if not any_sub_changed:
                batch.stats_dirs_unchanged += 1
                if batch.stats_dirs_skipped_fast >= skip_flush_interval:
                    emit_batch_fn(batch)
                return False
            batch.dirty_ops.append(
                _DirtyDirOp(
                    dir_id=dir_id, dir_path=dir_path, existing_row=existing_row,
                    st=st, own_changed=False, own_size=own_size, own_app=own_app,
                    new_files=[], file_names_sorted=[], removed_child_dir_ids=[],
                    new_child_aggs=[], unchanged_child_aggs=[],
                    changed_child_dir_ids=changed_child_ids, seen_stop_mounts=[],
                )
            )
            if len(batch.dirty_ops) >= BATCH_MAX_DIRS:
                emit_batch_fn(batch)
            return True

    batch.stats_dirs_scanned += 1
    db_child_map: Dict[str, Tuple] = {r[2]: r for r in child_dirs}
    seen_dirs: Set[str] = set()
    new_files: List[FileRecord] = []
    seen_stops: List[str] = []

    try:
        it = os.scandir(dir_path)
    except OSError as exc:
        batch.stats_errors += 1
        batch.warnings.append(f"{dir_path}: {exc}")
        return False

    with it:
        for dent in it:
            if stop_event.is_set():
                return False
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
                seen_dirs.add(cname)
                seen_stops.append(cpath)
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
                seen_dirs.add(cname)
                old_dir = db_child_map.get(cname)
                if old_dir is not None:
                    _scan_incremental_subtree_worker(
                        existing_row=old_dir, dir_path=cpath, st=cst,
                        root_id=root_id, root_dev=root_dev, last_scan_ns=last_scan_ns,
                        fast_mtime_skip=fast_mtime_skip, full_rescan=full_rescan,
                        one_file_system=one_file_system, exclude_caches=exclude_caches,
                        is_excluded_fn=is_excluded_fn, children_cache=children_cache,
                        stop_mounts=stop_mounts, id_gen=id_gen,
                        emit_batch_fn=emit_batch_fn, batch=batch,
                        stop_event=stop_event, scan_new_tree_fn=scan_new_tree_fn,
                        skip_flush_interval=skip_flush_interval,
                    )
                else:
                    sub_b = _NewBatch()

                    def _emit_sub(sb: _NewBatch) -> None:
                        batch.new_dir_rows.extend(sb.dir_rows)
                        batch.new_fts_rows.extend(sb.fts_rows)
                        batch.stats_added += sb.stats_added
                        batch.stats_dirs_scanned += sb.stats_dirs_scanned
                        batch.stats_errors += sb.stats_errors
                        batch.warnings.extend(sb.warnings)
                        batch.approx_bytes += sb.approx_bytes
                        sb.dir_rows.clear()
                        sb.fts_rows.clear()
                        sb.stats_added = sb.stats_dirs_scanned = sb.stats_errors = sb.approx_bytes = 0
                        sb.warnings.clear()
                        if len(batch.new_dir_rows) >= BATCH_MAX_DIRS or batch.approx_bytes >= BATCH_MAX_BYTES:
                            emit_batch_fn(batch)

                    scan_new_tree_fn(
                        dir_path=cpath, name=cname, parent_id=dir_id, root_id=root_id,
                        st=cst, root_dev=root_dev, one_file_system=one_file_system,
                        exclude_caches=exclude_caches, is_excluded_fn=is_excluded_fn,
                        stop_mounts=stop_mounts, mount_parents={}, id_gen=id_gen,
                        emit_batch_fn=_emit_sub, batch=sub_b, stop_event=stop_event,
                    )
                    if sub_b.dir_rows or sub_b.warnings or sub_b.stats_added:
                        _emit_sub(sub_b)
            else:
                new_files.append(_file_record_from_stat(cname, cst))

    removed_ids = [old_dir[0] for cname, old_dir in db_child_map.items() if cname not in seen_dirs]
    batch.dirty_ops.append(
        _DirtyDirOp(
            dir_id=dir_id, dir_path=dir_path, existing_row=existing_row,
            st=st, own_changed=own_changed, own_size=own_size, own_app=own_app,
            new_files=new_files, file_names_sorted=sorted(f.name for f in new_files),
            removed_child_dir_ids=removed_ids, new_child_aggs=[],
            unchanged_child_aggs=[], changed_child_dir_ids=[], seen_stop_mounts=seen_stops,
        )
    )
    batch.approx_bytes += len(new_files) * 96 + 128
    if (
        len(batch.dirty_ops) >= BATCH_MAX_DIRS
        or len(batch.new_dir_rows) >= BATCH_MAX_DIRS
        or batch.approx_bytes >= BATCH_MAX_BYTES
    ):
        emit_batch_fn(batch)
    return True


def _apply_inc_batch(indexer: Any, stats: IndexStats, b: _IncBatch) -> None:
    if b.new_dir_rows:
        indexer.conn.executemany(INSERT_DIR_FULL_SQL, b.new_dir_rows)
    if b.new_fts_rows:
        try:
            indexer.conn.executemany(
                "INSERT INTO dirs_fts(rowid, txt) VALUES (?, ?)", b.new_fts_rows
            )
        except (UnicodeError, sqlite3.Error):
            for did, txt in b.new_fts_rows:
                try:
                    indexer.conn.execute(
                        "INSERT INTO dirs_fts(rowid, txt) VALUES (?, ?)", (did, txt)
                    )
                except (UnicodeError, sqlite3.Error) as exc:
                    stats.errors += 1
                    indexer._log_warn(f"FTS index error (dir {did}): {exc}")

    for op in b.dirty_ops:
        (
            _op_mode, op_uid, op_gid, op_dev, _op_ino, _op_nlink,
            _op_size, _op_app, op_mtime, _op_ctime,
        ) = _dir_stat_fields(op.st)
        if (
            op.changed_child_dir_ids
            and not op.own_changed
            and not op.new_files
            and not op.removed_child_dir_ids
        ):
            new_agg = indexer._recompute_dir_agg_sql(
                op.dir_id, op.own_size, op.own_app, op_mtime
            )
            old_agg = _Agg(*op.existing_row[13:18])
            if new_agg.as_tuple() != old_agg.as_tuple():
                indexer.conn.execute(
                    "UPDATE dirs SET total_size=?, total_apparent_size=?, "
                    "file_count=?, dir_count=?, deep_mtime_ns=? WHERE id=?",
                    (*new_agg.as_tuple(), op.dir_id),
                )
            continue

        for rem_id in op.removed_child_dir_ids:
            stats.deleted += indexer.db.delete_subtree(rem_id)

        old_blob = indexer._fetch_dir_files_blob(op.dir_id)
        old_files = {
            f.name: f
            for f in unpack_files_blob(
                op.existing_row[4], op.existing_row[5], op.existing_row[6],
                op.existing_row[11], old_blob,
            )
        }
        files_changed = file_names_changed = False
        seen_files: Set[str] = set()
        df_size = df_app = df_cnt = df_mtime = 0
        for rec in op.new_files:
            seen_files.add(rec.name)
            old_f = old_files.get(rec.name)
            if old_f is None:
                stats.added += 1
                files_changed = file_names_changed = True
            elif indexer.full_rescan or rec != old_f:
                stats.updated += 1
                files_changed = True
            else:
                stats.files_unchanged += 1
            df_size += rec.size
            df_app += rec.apparent_size
            df_cnt += 1
            if rec.mtime_ns > df_mtime:
                df_mtime = rec.mtime_ns

        df_size = _clamp_i64(df_size)
        df_app = _clamp_i64(df_app)
        df_cnt = _clamp_i64(df_cnt)
        df_mtime = _clamp_i64(df_mtime)

        for cname in old_files:
            if cname not in seen_files:
                stats.deleted += 1
                files_changed = file_names_changed = True

        seed_changed = (
            op_uid != op.existing_row[4]
            or op_gid != op.existing_row[5]
            or op_dev != op.existing_row[6]
            or op_mtime != op.existing_row[11]
        )
        need_repack = files_changed or (seed_changed and bool(op.new_files))
        new_blob = old_blob
        if need_repack:
            new_blob = pack_files_blob(
                op_uid, op_gid, op_dev, op_mtime, op.new_files
            )
            indexer.conn.execute(
                "UPDATE dirs SET direct_file_size=?, direct_file_apparent=?, "
                "direct_file_count=?, direct_file_mtime_ns=?, files_blob=? WHERE id=?",
                (df_size, df_app, df_cnt, df_mtime, new_blob, op.dir_id),
            )

        new_agg = indexer._recompute_dir_agg_sql(
            op.dir_id, op.own_size, op.own_app, op_mtime
        )
        old_agg = _Agg(*op.existing_row[13:18])
        if op.own_changed or new_agg.as_tuple() != old_agg.as_tuple() or need_repack:
            indexer._update_dir_row(
                op.dir_id, op.st, op.own_size, op.own_app, new_agg,
                direct_stats=(df_size, df_app, df_cnt, df_mtime) if need_repack else None,
                files_blob_update=(need_repack, new_blob),
            )
            if file_names_changed:
                try:
                    indexer.db.fts_update(op.dir_id, op.dir_path, old_blob, op.dir_path, new_blob)
                except (UnicodeError, sqlite3.Error) as exc:
                    stats.errors += 1
                    indexer._log_warn(f"{_safe_display_path(op.dir_path)}: FTS update error: {exc}")
            if op.own_changed:
                stats.updated += 1
        else:
            stats.dirs_unchanged += 1

    stats.added += b.stats_added
    stats.dirs_scanned += b.stats_dirs_scanned
    stats.dirs_unchanged += b.stats_dirs_unchanged
    stats.dirs_skipped_fast += b.stats_dirs_skipped_fast
    stats.errors += b.stats_errors
    for w in b.warnings:
        indexer._log_warn(w)
    if indexer.progress is not None:
        visited = b.stats_dirs_scanned + b.stats_dirs_skipped_fast
        p = b.last_path
        for _ in range(visited):
            indexer.progress.tick(stats, p)


def _clear_inc_batch(b: _IncBatch) -> None:
    b.new_dir_rows.clear()
    b.new_fts_rows.clear()
    b.dirty_ops.clear()
    b.stats_added = b.stats_dirs_scanned = b.stats_dirs_unchanged = 0
    b.stats_dirs_skipped_fast = b.stats_errors = b.approx_bytes = 0
    b.warnings.clear()


def _put_with_stop(q: Any, item: Any, stop_event: Any) -> None:
    while not stop_event.is_set():
        try:
            q.put(item, timeout=0.2)
            return
        except queue.Full:
            continue


def update_existing_root_concurrent(
    indexer: Any,
    *,
    root_row: Tuple,
    root_id: int,
    root_path: str,
    root_st: os.stat_result,
    root_dev: int,
    last_scan_ns: int,
    prunes: Set[str],
    stats: IndexStats,
    jobs: int = 0,
    mount_drive_map: Optional[Dict[str, str]] = None,
    scan_new_tree_fn: Optional[Callable[..., Tuple[int, _Agg]]] = None,
) -> bool:
    """Concurrently update an existing root across distinct physical drives."""
    if jobs == 1:
        return False
    if scan_new_tree_fn is None:
        from .parallel import _scan_new_dir_tree
        scan_new_tree_fn = _scan_new_dir_tree

    is_excl = lambda cname, cpath: indexer._is_excluded(cname, cpath, prunes)
    root_key, child_mounts = discover_drive_subtrees(
        root_path,
        is_excluded_fn=is_excl,
        one_file_system=indexer.one_file_system,
        mount_drive_map=mount_drive_map,
    )
    if not child_mounts:
        return False

    existing_mounts: List[Tuple[str, str, Tuple]] = []
    for mp_path, dk in child_mounts:
        mrow = indexer._fetch_dir_by_path_raw(mp_path)
        if mrow is not None:
            existing_mounts.append((mp_path, dk, mrow))
    if not existing_mounts:
        return False

    drive_groups: Dict[str, List[Tuple[str, Tuple, bool]]] = {
        root_key: [(root_path, root_row, True)]
    }
    for mp_path, dk, mrow in existing_mounts:
        drive_groups.setdefault(dk, []).append((mp_path, mrow, False))

    worker_count = compute_default_jobs(len(drive_groups), requested_jobs=jobs)
    if worker_count <= 1:
        return False

    use_fork = can_use_fork_workers()
    if indexer.verbose > 0 and not indexer.quiet:
        groups_desc = ", ".join(f"{dk}({len(tasks)})" for dk, tasks in drive_groups.items())
        mode = "processes" if use_fork else "threads"
        print(
            f"dirindex: concurrent incremental update: {worker_count} {mode} "
            f"across {len(drive_groups)} drive groups [{groups_desc}]",
            file=sys.stderr,
        )

    stop_mounts: Set[str] = {mp_path for mp_path, _dk, _mrow in existing_mounts}
    children_cache = indexer._dir_children_cache
    if children_cache is None:
        indexer._preload_dir_children(root_id)
        children_cache = indexer._dir_children_cache or {}

    max_id = int(indexer.conn.execute("SELECT COALESCE(MAX(id), 0) FROM dirs").fetchone()[0])
    indexer.conn.execute("PRAGMA defer_foreign_keys = ON")

    worker_assignments: List[List[Tuple[str, Tuple, bool]]] = [[] for _ in range(worker_count)]
    for idx, tasks in enumerate(drive_groups.values()):
        worker_assignments[idx % worker_count].extend(tasks)

    skip_flush_interval = BATCH_MAX_DIRS * 2 if indexer.progress is not None else BATCH_MAX_DIRS * 8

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

    def _run_worker(assigned: List[Tuple[str, Tuple, bool]], is_proc: bool) -> None:
        if is_proc:
            signal.signal(signal.SIGINT, signal.SIG_IGN)
        id_gen = _LocalIdGen(allocator)
        local_changed: List[Tuple[str, int]] = []
        err: Optional[BaseException] = None
        try:
            for mp_path, mrow, is_main in assigned:
                if stop_event_c.is_set():
                    break
                try:
                    mst = root_st if is_main else os.lstat(mp_path)
                except OSError as exc:
                    _put_with_stop(
                        batch_q,
                        ("BATCH", _IncBatch(stats_errors=1, warnings=[f"{mp_path}: {exc}"])),
                        stop_event_c,
                    )
                    continue
                my_stops = stop_mounts - {mp_path}
                cur_batch = _IncBatch()

                def _emit_async(b: _IncBatch) -> None:
                    if stop_event_c.is_set():
                        return
                    out = _IncBatch(
                        new_dir_rows=list(b.new_dir_rows),
                        new_fts_rows=list(b.new_fts_rows),
                        dirty_ops=list(b.dirty_ops),
                        stats_added=b.stats_added,
                        stats_dirs_scanned=b.stats_dirs_scanned,
                        stats_dirs_unchanged=b.stats_dirs_unchanged,
                        stats_dirs_skipped_fast=b.stats_dirs_skipped_fast,
                        stats_errors=b.stats_errors,
                        warnings=list(b.warnings),
                        last_path=b.last_path,
                        approx_bytes=b.approx_bytes,
                    )
                    _clear_inc_batch(b)
                    _put_with_stop(batch_q, ("BATCH", out), stop_event_c)

                changed = _scan_incremental_subtree_worker(
                    existing_row=mrow, dir_path=mp_path, st=mst,
                    root_id=root_id, root_dev=mst.st_dev, last_scan_ns=last_scan_ns,
                    fast_mtime_skip=indexer.fast_mtime_skip, full_rescan=indexer.full_rescan,
                    one_file_system=indexer.one_file_system, exclude_caches=indexer.exclude_caches,
                    is_excluded_fn=is_excl, children_cache=children_cache,
                    stop_mounts=my_stops, id_gen=id_gen, emit_batch_fn=_emit_async,
                    batch=cur_batch, stop_event=stop_event_c,
                    scan_new_tree_fn=scan_new_tree_fn,
                    skip_flush_interval=skip_flush_interval,
                )
                if (
                    cur_batch.new_dir_rows or cur_batch.dirty_ops or cur_batch.warnings
                    or cur_batch.stats_dirs_skipped_fast or cur_batch.stats_dirs_unchanged
                    or cur_batch.stats_dirs_scanned
                ):
                    _emit_async(cur_batch)
                if changed and not is_main and mrow[1] is not None:
                    local_changed.append((mp_path, mrow[1]))
        except BaseException as exc:
            err = exc
            stop_event_c.set()
        finally:
            batch_q.put(("DONE", (local_changed, err)))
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
                name=f"dirindex-inc-{i}",
                daemon=True,
            )
            t.start()
            workers.append(t)

    changed_mount_parents: List[Tuple[str, int]] = []
    worker_err: Optional[BaseException] = None
    done_workers = 0

    try:
        while done_workers < worker_count:
            tag, payload = batch_q.get()
            if tag == "DONE":
                done_workers += 1
                ch_list, err = payload
                changed_mount_parents.extend(ch_list)
                if err is not None and worker_err is None:
                    worker_err = err
            else:
                _apply_inc_batch(indexer, stats, payload)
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

    for _mp, pid in sorted(changed_mount_parents, key=lambda x: len(x[0]), reverse=True):
        indexer._rollup_ancestors(pid)

    return True
