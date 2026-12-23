# Copyright (C) 2026 Lenik <dirindex@bodz.net>
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Update command, advisory file locking, and CLI parser helpers."""

from __future__ import annotations

import argparse
import contextlib
import os
import shutil
import stat
import sys
from typing import Callable, Iterator, Optional, Sequence, TextIO

from .config import load_config
from .db import DirIndexDB, UnsupportedSchemaError, resolve_db_path
from .formatters import format_count, format_size, normalize_path
from .indexer import DirectoryIndexer
from .progress import ProgressReporter
from .removable import (
    detect_removable_mounts,
    find_removable_mount,
    removable_db_path,
    validate_paths_within_root,
)


@contextlib.contextmanager
def update_lock(db_path: str) -> Iterator[None]:
    """Acquire an advisory flock on `<db_path>.lock` to prevent concurrent updates.

    Removes `<db_path>.lock` cleanly on release while still holding the exclusive lock
    so no stale `.lock` files are left behind (e.g. on removable drives).
    """
    lock_path = db_path + ".lock"
    parent = os.path.dirname(os.path.abspath(lock_path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    try:
        import fcntl
    except ImportError:
        yield
        return

    fh = None
    for _ in range(3):
        cand = open(lock_path, "a+", encoding="utf-8")
        try:
            fcntl.flock(cand.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            cand.close()
            raise BlockingIOError(
                f"another dirindex update is already running (lock held: {lock_path})"
            )
        except OSError:
            cand.close()
            raise
        try:
            st_fd = os.fstat(cand.fileno())
            st_path = os.stat(lock_path)
            if st_fd.st_ino == st_path.st_ino and st_fd.st_dev == st_path.st_dev:
                fh = cand
                break
        except OSError:
            pass
        try:
            fcntl.flock(cand.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        cand.close()

    if fh is None:
        raise BlockingIOError(
            f"another dirindex update is already running (lock contention: {lock_path})"
        )

    try:
        yield
    finally:
        # Unlink while still holding LOCK_EX so we never remove another holder's lock file.
        try:
            st_fd = os.fstat(fh.fileno())
            st_path = os.stat(lock_path)
            if st_fd.st_ino == st_path.st_ino and st_fd.st_dev == st_path.st_dev:
                os.unlink(lock_path)
        except OSError:
            pass
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        fh.close()


def make_update_parser(prog: str) -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog=prog,
        description="Incrementally update the dirindex SQLite database using mtime.",
    )
    p.add_argument("dirs", nargs="*", metavar="DIR", help="Directory path(s) to index or update")
    p.add_argument("-c", "--config", dest="config", help="Configuration file path (default: <root>/.dirindex/dirindex.conf or /etc/dirindex.conf)")
    p.add_argument("-f", "--db-file", "-o", "--output", dest="db", metavar="PATH", help="SQLite database path")
    p.add_argument("-d", "--root-dir", dest="root_dir", metavar="DIR", help="Root directory for index (default: / or mount point for removable)")
    p.add_argument("-U", "--database-root", action="append", default=[], metavar="DIR", help="Directory root to index (updatedb compatibility)")
    p.add_argument("-x", "--one-file-system", action="store_true", help="Stay on the same filesystem")
    p.add_argument("--exclude", action="append", default=[], metavar="PATTERN", help="Exclude entries matching glob pattern")
    p.add_argument("--exclude-caches", action="store_true", help="Skip directories containing a CACHEDIR.TAG file")
    p.add_argument("--prune", action="append", default=[], metavar="PATH", help="Prune directory path")
    p.add_argument("--no-default-prunes", action="store_true", help="Do not apply PRUNEPATHS / default virtual filesystem prunes")
    p.add_argument("--no-prunefs", action="store_true", help="Do not apply PRUNEFS filesystem type prunes")
    p.add_argument("--no-prune-bind-mounts", action="store_true", help="Do not prune duplicate bind mounts")
    p.add_argument("--no-exclude-removable", action="store_true", help="Do not exclude removable disks during indexing")
    p.add_argument("-m", "--fast", "--mtime-skip", dest="fast", action="store_true", help="Skip scandir() on directories whose mtime/ctime is unchanged (default)")
    p.add_argument("--check-files", action="store_true", help="Also stat regular files inside directories whose mtime is unchanged")
    p.add_argument("--full", action="store_true", help="Force full rescan ignoring cached mtime")
    p.add_argument("-j", "--jobs", type=int, default=None, metavar="N", help="Max concurrent drive-scanning workers (0 = auto based on drives/RAM/CPU, 1 = sequential)")
    p.add_argument("--remove-root", action="append", default=[], metavar="DIR", help="Remove an indexed root from the database")
    p.add_argument("--vacuum", action="store_true", help="Optimize FTS5 index and VACUUM SQLite database after update")
    p.add_argument("--progress", action="store_true", help="Show live progress (current directory, counts, elapsed time) on stderr")
    p.add_argument("-v", "--verbose", action="count", default=0, help="Increase verbosity")
    p.add_argument("-q", "--quiet", action="store_true", help="Suppress summary output")
    p.add_argument("--system-db", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--version", action="store_true", help="Show version and exit")
    return p


def auto_update_db(
    db_path: str,
    targets: Sequence[str],
    *,
    config_path: Optional[str] = None,
    root_dir: Optional[str] = None,
    mount_point: Optional[str] = None,
    prog: str = "dirindex",
    verbose: int = 0,
    progress: bool = False,
    quiet: bool = False,
    progress_reporter: Optional[object] = None,
) -> bool:
    """Incrementally update `db_path` before a query (auto-update on access).

    Returns True if the caller may proceed to open `db_path` read-only
    (including when update was skipped due to a read-only filesystem or lock
    contention on an already-existing DB), or False if the DB does not exist
    and could not be created.
    """
    cfg = load_config(
        config_path,
        system_only=False,
        root_dir=root_dir,
        mount_point=mount_point,
    )

    try:
        lock_ctx = update_lock(db_path)
        lock_ctx.__enter__()
    except (BlockingIOError, OSError) as exc:
        if os.path.exists(db_path):
            if not quiet:
                print(
                    f"{prog}: warning: cannot auto-update {db_path}: {exc}; using existing index",
                    file=sys.stderr,
                )
            return True
        print(f"{prog}: cannot acquire lock for {db_path}: {exc}", file=sys.stderr)
        return False

    try:
        try:
            db = DirIndexDB(
                db_path,
                read_only=False,
                verbose=verbose,
                progress=progress,
                quiet=quiet,
            )
        except UnsupportedSchemaError as exc:
            print(f"{prog}: {exc}", file=sys.stderr)
            return False
        except OSError as exc:
            if os.path.exists(db_path):
                if not quiet:
                    print(
                        f"{prog}: warning: cannot auto-update {db_path}: {exc}; using existing index",
                        file=sys.stderr,
                    )
                return True
            print(f"{prog}: cannot open database {db_path}: {exc}", file=sys.stderr)
            return False

        try:
            seen: set[str] = set()
            update_targets: list[str] = []
            for t in targets:
                norm = normalize_path(t)
                if not os.path.isdir(norm):
                    if os.path.exists(norm):
                        norm = os.path.dirname(norm)
                    else:
                        continue
                if norm not in seen and os.path.isdir(norm):
                    seen.add(norm)
                    update_targets.append(norm)

            existing_roots = db.get_roots()
            existing_root_paths = {r.path for r in existing_roots}
            if not update_targets:
                if existing_roots:
                    update_targets = [r.path for r in existing_roots if os.path.isdir(r.path)]
                else:
                    cwd = normalize_path(os.getcwd())
                    if os.path.isdir(cwd):
                        update_targets = [cwd]

            owned_reporter: Optional[ProgressReporter] = None
            eff_reporter: Optional[object] = progress_reporter
            if eff_reporter is None and not quiet and (progress or verbose > 0):
                owned_reporter = ProgressReporter(sys.stderr, label=prog)
                eff_reporter = owned_reporter

            indexer = DirectoryIndexer(
                db,
                one_file_system=cfg.one_file_system,
                exclude_patterns=list(cfg.prunenames),
                prune_paths=list(cfg.prunepaths),
                prune_fs=list(cfg.prunefs),
                prune_bind_mounts=cfg.prune_bind_mounts,
                exclude_caches=cfg.exclude_caches,
                exclude_removable=cfg.exclude_removable,
                default_prunes=True,
                fast_mtime_skip=True,
                full_rescan=False,
                jobs=cfg.jobs,
                verbose=verbose,
                quiet=quiet,
                progress=eff_reporter,
            )

            for target in update_targets:
                verb = "updating index for" if target in existing_root_paths else "indexing"
                if eff_reporter is not None:
                    if hasattr(eff_reporter, "phase"):
                        eff_reporter.phase(f"{verb} {target}...")
                elif not quiet:
                    print(f"{prog}: {verb} {target}...", file=sys.stderr, flush=True)
                try:
                    st = indexer.index_path(target)
                except OSError as exc:
                    if owned_reporter is not None:
                        owned_reporter.finish()
                    if not quiet:
                        print(f"{prog}: warning: auto-update {target}: {exc}", file=sys.stderr)
                    continue
                finally:
                    if owned_reporter is not None:
                        owned_reporter.finish()

                if verbose > 0 and not quiet:
                    print(
                        f"{prog}: auto-updated {st.root_path} in {st.duration_ms} ms "
                        f"(+{st.added} ~{st.updated} -{st.deleted})",
                        file=sys.stderr,
                        flush=True,
                    )

            db.finalize_for_readers()
        finally:
            db.close()
    finally:
        lock_ctx.__exit__(None, None, None)

    return True


def _run_update_for_db(
    db_path: str,
    targets: list[str],
    remove_roots: list[str],
    *,
    ns: argparse.Namespace,
    cfg,
    verbose: int,
    quiet: bool,
    prog: str,
    global_progress: bool = False,
    removable_mount: Optional[str] = None,
) -> int:
    try:
        lock_ctx = update_lock(db_path)
        lock_ctx.__enter__()
    except BlockingIOError as exc:
        print(f"{prog}: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"{prog}: cannot acquire lock for {db_path}: {exc}", file=sys.stderr)
        return 1

    try:
        try:
            db = DirIndexDB(
                db_path,
                read_only=False,
                verbose=verbose,
                progress=bool(ns.progress or global_progress),
                quiet=quiet,
            )
        except UnsupportedSchemaError as exc:
            print(f"{prog}: {exc}", file=sys.stderr)
            return 1
        except OSError as exc:
            print(f"{prog}: cannot open database {db_path}: {exc}", file=sys.stderr)
            return 1

        try:
            for rem in remove_roots:
                norm = normalize_path(rem)
                r = db.get_root_by_path(norm)
                if r is None:
                    print(f"{prog}: root not found in database: {norm}", file=sys.stderr)
                    return 1
                with db.conn:
                    n_del = db.delete_root(r.id)
                if not quiet:
                    print(f"Removed root {norm} ({format_count(n_del)} entries deleted)")

            eff_targets = list(targets)
            if not eff_targets and not remove_roots:
                existing_roots = db.get_roots()
                if existing_roots:
                    eff_targets = [r.path for r in existing_roots]
                elif removable_mount:
                    eff_targets = [removable_mount]
                elif cfg.roots and (
                    cfg.config_path is not None
                    or (hasattr(os, "geteuid") and os.geteuid() == 0)
                ):
                    eff_targets = list(cfg.roots)
                else:
                    print(
                        f"{prog}: database has no indexed roots yet; specify directory path(s), e.g.:\n"
                        f"  {prog} /path/to/dir",
                        file=sys.stderr,
                    )
                    return 1

            conf_prunes = [] if ns.no_default_prunes else list(cfg.prunepaths)
            conf_prunefs = [] if ns.no_prunefs else list(cfg.prunefs)
            conf_bind = False if ns.no_prune_bind_mounts else cfg.prune_bind_mounts
            conf_removable = False if ns.no_exclude_removable else cfg.exclude_removable

            reporter = None
            if (ns.progress or global_progress) and not quiet:
                reporter = ProgressReporter(sys.stderr, label=prog)

            indexer = DirectoryIndexer(
                db,
                one_file_system=ns.one_file_system or cfg.one_file_system,
                exclude_patterns=list(ns.exclude) + list(cfg.prunenames),
                prune_paths=list(ns.prune) + conf_prunes,
                prune_fs=conf_prunefs,
                prune_bind_mounts=conf_bind,
                exclude_caches=ns.exclude_caches or cfg.exclude_caches,
                exclude_removable=conf_removable,
                default_prunes=not ns.no_default_prunes,
                fast_mtime_skip=not ns.check_files,
                full_rescan=ns.full,
                jobs=cfg.jobs if ns.jobs is None else max(0, ns.jobs),
                verbose=verbose,
                quiet=quiet,
                progress=reporter,
            )

            current = ""
            try:
                for target in eff_targets:
                    current = target
                    try:
                        st = indexer.index_path(target)
                    except OSError as exc:
                        if reporter is not None:
                            reporter.finish()
                        print(f"{prog}: {exc}", file=sys.stderr)
                        return 1
                    finally:
                        if reporter is not None:
                            reporter.finish()

                    if not quiet:
                        root_entry = db.get_entry_by_path(st.root_path)
                        size_summary = ""
                        if root_entry is not None:
                            size_summary = (
                                f" | {format_size(root_entry.total_size)} "
                                f"({format_count(root_entry.file_count)} files, "
                                f"{format_count(root_entry.dir_count)} dirs)"
                            )
                        fast_note = f", fast-skipped {st.dirs_skipped_fast}" if st.dirs_skipped_fast else ""
                        print(
                            f"Indexed {st.root_path} in {st.duration_ms} ms "
                            f"(+{st.added} ~{st.updated} -{st.deleted}, "
                            f"unchanged {st.dirs_unchanged}d/{st.files_unchanged}f{fast_note}"
                            f"{', ' + str(st.errors) + ' errors' if st.errors else ''})"
                            f"{size_summary}"
                        )
            except KeyboardInterrupt:
                print(
                    f"\n{prog}: interrupted while indexing {current}. "
                    "Its partial changes were rolled back, so the database is consistent; "
                    "directories completed earlier remain indexed. Run again to continue.",
                    file=sys.stderr,
                )
                return 130

            if ns.vacuum:
                db.optimize_and_vacuum()
                if not quiet:
                    print(f"Optimized and vacuumed {db_path}")

            db.finalize_for_readers()

            if ns.system_db and cfg.world_readable and os.path.exists(db_path):
                try:
                    os.chmod(db_path, 0o644)
                except OSError:
                    pass
        finally:
            db.close()
    finally:
        lock_ctx.__exit__(None, None, None)

    return 0


def cmd_update(
    args: Sequence[str],
    *,
    global_db: Optional[str],
    global_root_dir: Optional[str] = None,
    global_conf: Optional[str] = None,
    global_verbose: int,
    global_quiet: bool,
    global_progress: bool = False,
    print_version_fn: Callable[[TextIO], None],
    prog: str = "dirindex update",
    allow_setuid_delegate: bool = False,
) -> int:
    parser = make_update_parser(prog)
    ns = parser.parse_args(list(args))

    if ns.version:
        print_version_fn(sys.stdout)
        return 0

    explicit_db = ns.db or global_db
    explicit_root_dir = ns.root_dir or global_root_dir
    explicit_conf = ns.config or global_conf
    verbose = global_verbose + ns.verbose
    quiet = global_quiet or ns.quiet

    raw_targets = list(ns.database_root) + list(ns.dirs)

    if explicit_root_dir:
        if not validate_paths_within_root(raw_targets, explicit_root_dir, prog):
            return 2
        if not validate_paths_within_root(ns.remove_root, explicit_root_dir, prog):
            return 2
        norm_root = normalize_path(explicit_root_dir)
        rem_mounts = detect_removable_mounts()
        rem_mount = find_removable_mount(norm_root, removable_mounts=rem_mounts)
        cfg = load_config(
            explicit_conf,
            system_only=bool(ns.system_db),
            root_dir=norm_root,
            mount_point=rem_mount,
        )
        db_path = resolve_db_path(
            explicit_db,
            for_write=True,
            system_only=bool(ns.system_db),
            config_path=explicit_conf,
            datadir=cfg.datadir,
            root_dir=norm_root,
            mount_point=rem_mount,
        )
        if not raw_targets and not ns.remove_root:
            raw_targets = [norm_root]
        return _run_update_for_db(
            db_path,
            raw_targets,
            list(ns.remove_root),
            ns=ns,
            cfg=cfg,
            verbose=verbose,
            quiet=quiet,
            prog=prog,
            global_progress=global_progress,
            removable_mount=rem_mount,
        )

    use_removable_routing = (
        not explicit_db
        and not os.environ.get("DIRINDEX_DB")
        and not ns.system_db
    )
    rem_mounts = detect_removable_mounts() if use_removable_routing else set()
    has_removable_target = False
    if rem_mounts:
        if raw_targets:
            has_removable_target = any(
                find_removable_mount(t, removable_mounts=rem_mounts) is not None
                for t in raw_targets
            )
        elif not ns.remove_root:
            has_removable_target = (
                find_removable_mount(os.getcwd(), removable_mounts=rem_mounts) is not None
            )

    if (
        allow_setuid_delegate
        and not explicit_db
        and not explicit_conf
        and not os.environ.get("DIRINDEX_DB")
        and not os.environ.get("DIRINDEX_CONF")
        and not has_removable_target
    ):
        helper = shutil.which("dirindex-update")
        if helper:
            try:
                st = os.stat(helper)
                if (st.st_mode & stat.S_ISUID) and st.st_uid == 0 and os.geteuid() != 0:
                    os.execv(helper, [helper, *args])
            except OSError:
                pass

    cfg = load_config(explicit_conf, system_only=bool(ns.system_db))
    default_db_path = resolve_db_path(
        explicit_db,
        for_write=True,
        system_only=bool(ns.system_db),
        config_path=explicit_conf,
        datadir=cfg.datadir,
    )

    if not use_removable_routing or not rem_mounts:
        return _run_update_for_db(
            default_db_path,
            raw_targets,
            list(ns.remove_root),
            ns=ns,
            cfg=cfg,
            verbose=verbose,
            quiet=quiet,
            prog=prog,
            global_progress=global_progress,
        )

    if not raw_targets and not ns.remove_root:
        cwd_rem = find_removable_mount(os.getcwd(), removable_mounts=rem_mounts)
        if cwd_rem is not None:
            rem_cfg = load_config(
                explicit_conf,
                system_only=False,
                mount_point=cwd_rem,
            )
            return _run_update_for_db(
                removable_db_path(cwd_rem),
                [],
                [],
                ns=ns,
                cfg=rem_cfg,
                verbose=verbose,
                quiet=quiet,
                prog=prog,
                global_progress=global_progress,
                removable_mount=cwd_rem,
            )
        return _run_update_for_db(
            default_db_path,
            [],
            [],
            ns=ns,
            cfg=cfg,
            verbose=verbose,
            quiet=quiet,
            prog=prog,
            global_progress=global_progress,
        )

    # Group targets and remove_roots by their resolved DB path (local .dirindex/dirindex.db for removable disks)
    groups: dict[str, tuple[list[str], list[str], Optional[str]]] = {}
    for rem in ns.remove_root:
        rm = find_removable_mount(rem, removable_mounts=rem_mounts)
        dbp = removable_db_path(rm) if rm is not None else default_db_path
        t_list, r_list, _ = groups.setdefault(dbp, ([], [], rm))
        r_list.append(rem)
    for t in raw_targets:
        rm = find_removable_mount(t, removable_mounts=rem_mounts)
        dbp = removable_db_path(rm) if rm is not None else default_db_path
        t_list, r_list, _ = groups.setdefault(dbp, ([], [], rm))
        t_list.append(t)

    rc = 0
    for dbp, (t_list, r_list, rm) in groups.items():
        group_cfg = (
            load_config(explicit_conf, system_only=False, mount_point=rm)
            if rm is not None
            else cfg
        )
        sub_rc = _run_update_for_db(
            dbp,
            t_list,
            r_list,
            ns=ns,
            cfg=group_cfg,
            verbose=verbose,
            quiet=quiet,
            prog=prog,
            global_progress=global_progress,
            removable_mount=rm,
        )
        if sub_rc != 0:
            rc = sub_rc
            if sub_rc == 130:
                return 130
    return rc
