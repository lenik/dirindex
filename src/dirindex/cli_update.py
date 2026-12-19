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
from .db import DirIndexDB, resolve_db_path
from .formatters import format_count, format_size, normalize_path
from .indexer import DirectoryIndexer
from .progress import ProgressReporter


@contextlib.contextmanager
def update_lock(db_path: str) -> Iterator[None]:
    """Acquire an advisory flock on `<db_path>.lock` to prevent concurrent updates."""
    lock_path = db_path + ".lock"
    parent = os.path.dirname(os.path.abspath(lock_path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    try:
        import fcntl
    except ImportError:
        yield
        return

    fh = open(lock_path, "a+", encoding="utf-8")
    try:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise BlockingIOError(
                f"another dirindex update is already running (lock held: {lock_path})"
            )
        yield
    finally:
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
    p.add_argument("-c", "--config", dest="config", help="Configuration file path (default: /etc/dirindex.conf or ~/.config/dirindex/dirindex.conf)")
    p.add_argument("-d", "--db", "--database", "-o", "--output", dest="db", help="SQLite database path")
    p.add_argument("-U", "--database-root", action="append", default=[], metavar="DIR", help="Directory root to index (updatedb compatibility)")
    p.add_argument("-x", "--one-file-system", action="store_true", help="Stay on the same filesystem")
    p.add_argument("--exclude", action="append", default=[], metavar="PATTERN", help="Exclude entries matching glob pattern")
    p.add_argument("--exclude-caches", action="store_true", help="Skip directories containing a CACHEDIR.TAG file")
    p.add_argument("--prune", action="append", default=[], metavar="PATH", help="Prune directory path")
    p.add_argument("--no-default-prunes", action="store_true", help="Do not apply PRUNEPATHS / default virtual filesystem prunes")
    p.add_argument("--no-prunefs", action="store_true", help="Do not apply PRUNEFS filesystem type prunes")
    p.add_argument("--no-prune-bind-mounts", action="store_true", help="Do not prune duplicate bind mounts")
    p.add_argument("-m", "--fast", "--mtime-skip", dest="fast", action="store_true", help="Skip scandir() on directories whose mtime/ctime is unchanged (default)")
    p.add_argument("--check-files", action="store_true", help="Also stat regular files inside directories whose mtime is unchanged")
    p.add_argument("-f", "--full", action="store_true", help="Force full rescan ignoring cached mtime")
    p.add_argument("--remove-root", action="append", default=[], metavar="DIR", help="Remove an indexed root from the database")
    p.add_argument("--vacuum", action="store_true", help="Optimize FTS5 index and VACUUM SQLite database after update")
    p.add_argument("--progress", action="store_true", help="Show live progress (current directory, counts, elapsed time) on stderr")
    p.add_argument("-v", "--verbose", action="count", default=0, help="Increase verbosity")
    p.add_argument("-q", "--quiet", action="store_true", help="Suppress summary output")
    p.add_argument("--system-db", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--version", action="store_true", help="Show version and exit")
    return p


def cmd_update(
    args: Sequence[str],
    *,
    global_db: Optional[str],
    global_conf: Optional[str] = None,
    global_verbose: int,
    global_quiet: bool,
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
    explicit_conf = ns.config or global_conf
    verbose = global_verbose + ns.verbose
    quiet = global_quiet or ns.quiet

    if (
        allow_setuid_delegate
        and not explicit_db
        and not explicit_conf
        and not os.environ.get("DIRINDEX_DB")
        and not os.environ.get("DIRINDEX_CONF")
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
    db_path = resolve_db_path(
        explicit_db,
        for_write=True,
        system_only=bool(ns.system_db),
        config_path=explicit_conf,
        datadir=cfg.datadir,
    )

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
            db = DirIndexDB(db_path, read_only=False)
        except OSError as exc:
            print(f"{prog}: cannot open database {db_path}: {exc}", file=sys.stderr)
            return 1

        try:
            for rem in ns.remove_root:
                norm = normalize_path(rem)
                r = db.get_root_by_path(norm)
                if r is None:
                    print(f"{prog}: root not found in database: {norm}", file=sys.stderr)
                    return 1
                with db.conn:
                    n_del = db.delete_root(r.id)
                if not quiet:
                    print(f"Removed root {norm} ({format_count(n_del)} entries deleted)")

            targets = list(ns.database_root) + list(ns.dirs)

            if not targets and not ns.remove_root:
                existing_roots = db.get_roots()
                if existing_roots:
                    targets = [r.path for r in existing_roots]
                elif cfg.roots and (
                    cfg.config_path is not None
                    or (hasattr(os, "geteuid") and os.geteuid() == 0)
                ):
                    targets = list(cfg.roots)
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

            reporter = None
            if ns.progress and not quiet:
                reporter = ProgressReporter(sys.stderr, label=prog)

            indexer = DirectoryIndexer(
                db,
                one_file_system=ns.one_file_system or cfg.one_file_system,
                exclude_patterns=list(ns.exclude) + list(cfg.prunenames),
                prune_paths=list(ns.prune) + conf_prunes,
                prune_fs=conf_prunefs,
                prune_bind_mounts=conf_bind,
                exclude_caches=ns.exclude_caches or cfg.exclude_caches,
                default_prunes=not ns.no_default_prunes,
                fast_mtime_skip=not ns.check_files,
                full_rescan=ns.full,
                verbose=verbose,
                quiet=quiet,
                progress=reporter,
            )

            current = ""
            try:
                for target in targets:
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

            if ns.system_db and cfg.world_readable and os.path.exists(db_path):
                try:
                    os.chmod(db_path, 0o644)
                    for suffix in ("-wal", "-shm"):
                        if os.path.exists(db_path + suffix):
                            os.chmod(db_path + suffix, 0o644)
                except OSError:
                    pass
        finally:
            db.close()
    finally:
        lock_ctx.__exit__(None, None, None)

    return 0
