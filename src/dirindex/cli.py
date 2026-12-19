# Copyright (C) 2026 Lenik <dirindex@bodz.net>
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Command-line interface for dirindex and dirindex-update."""

from __future__ import annotations

import argparse
import contextlib
import os
import shutil
import stat
import sys
from typing import Iterator, List, Optional, Sequence, TextIO

from . import __version__
from .config import load_config, run_config_cmd
from .db import DirIndexDB, SYSTEM_DB_PATH, resolve_db_path
from .du import run_du
from .formatters import format_count, format_size, normalize_path, parse_size_spec
from .i18n import _, init_i18n
from .indexer import DirectoryIndexer
from .info import run_info
from .locate import run_locate
from .progress import ProgressReporter
from .tui import TuiOptions, run_tui


@contextlib.contextmanager
def _update_lock(db_path: str) -> Iterator[None]:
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


def print_version(out: TextIO) -> None:
    out.write(f"dirindex {__version__}\n")
    out.write(_("Copyright (C) {year} {author}\n").format(year=2026, author="Lenik"))
    out.write(_("License AGPL-3.0-or-later: <https://www.gnu.org/licenses/agpl-3.0.html>\n"))
    out.write(_("This is free software: you are free to change and redistribute it.\n"))
    out.write(_("This project opposes AI exploitation and AI hegemony.\n"))
    out.write(
        _(
            "This project rejects mindless MIT-style licensing and politically naive "
            "BSD-style licensing.\n"
        )
    )
    out.write(_("There is NO WARRANTY, to the extent permitted by law.\n"))


def print_main_help(out: TextIO) -> None:
    out.write(
        _(
            "Usage: dirindex [GLOBAL OPTIONS] COMMAND [OPTIONS]...\n"
            "\n"
            "Index directories into SQLite with FTS5 trigram filename search and\n"
            "precomputed directory statistics (disk usage, apparent size, file count,\n"
            "and deep mtime).\n"
            "\n"
            "Global options:\n"
            "  -c, --config PATH          configuration file path (env: DIRINDEX_CONF)\n"
            "  -d, --db, --database PATH  SQLite database path (env: DIRINDEX_DB)\n"
            "  -v, --verbose              increase verbosity (repeatable)\n"
            "  -q, --quiet                suppress non-error output\n"
            "  -h, --help                 display this help and exit\n"
            "      --version              output version information and exit\n"
            "\n"
            "Commands:\n"
            "  update [OPTS] [DIR...]     update the index incrementally (alias: dirindex-update)\n"
            "  locate [OPTS] PATTERN...   find files using SQLite FTS5 trigram search (cf. plocate)\n"
            "  du     [OPTS] [DIR...]     estimate file space usage from index (cf. GNU du)\n"
            "  ncdu   [OPTS] [DIR]        ncurses disk usage viewer from index (cf. ncdu)\n"
            "  gdu    [OPTS] [DIR]        fast disk usage viewer from index (cf. gdu)\n"
            "  baobab [OPTS] [DIR]        graphical disk usage analyzer from index (cf. baobab)\n"
            "  info   [OPTS]              display database information and indexed roots\n"
            "  config [OPTS]              show effective configuration or initialize user config\n"
            "  version                    output version information\n"
            "\n"
            "Run 'dirindex COMMAND --help' for command-specific options.\n"
            "Report bugs to: <dirindex@bodz.net>\n"
        )
    )


def _split_global_options(argv: Sequence[str]) -> Tuple_Global:
    """Parse global options appearing BEFORE the subcommand without swallowing subcommand flags."""
    db_path: Optional[str] = None
    conf_path: Optional[str] = None
    verbose = 0
    quiet = False
    show_help = False
    show_version = False

    i = 0
    n = len(argv)
    while i < n:
        arg = argv[i]
        if arg == "--":
            i += 1
            break
        if not arg.startswith("-") or arg == "-":
            break
        if arg in ("-h", "--help"):
            show_help = True
            i += 1
        elif arg == "--version":
            show_version = True
            i += 1
        elif arg in ("-v", "--verbose"):
            verbose += 1
            i += 1
        elif arg in ("-q", "--quiet"):
            quiet = True
            i += 1
        elif arg in ("-c", "--config"):
            if i + 1 >= n:
                raise ValueError(f"option {arg} requires a config file path")
            conf_path = argv[i + 1]
            i += 2
        elif arg.startswith("--config="):
            conf_path = arg.split("=", 1)[1]
            i += 1
        elif arg.startswith("-c") and len(arg) > 2:
            conf_path = arg[2:]
            i += 1
        elif arg in ("-d", "--db", "--database"):
            if i + 1 >= n:
                raise ValueError(f"option {arg} requires a database path")
            db_path = argv[i + 1]
            i += 2
        elif arg.startswith("--db="):
            db_path = arg.split("=", 1)[1]
            i += 1
        elif arg.startswith("--database="):
            db_path = arg.split("=", 1)[1]
            i += 1
        elif arg.startswith("-d") and len(arg) > 2:
            db_path = arg[2:]
            i += 1
        elif arg.startswith("-v") and all(c == "v" for c in arg[1:]):
            verbose += len(arg) - 1
            i += 1
        else:
            raise ValueError(f"unrecognized global option: {arg}")

    cmd = argv[i] if i < n else None
    rest = list(argv[i + 1 :]) if i < n else []
    return db_path, conf_path, verbose, quiet, show_help, show_version, cmd, rest


Tuple_Global = tuple


def _make_update_parser(prog: str) -> argparse.ArgumentParser:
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


def _cmd_update(
    args: Sequence[str],
    *,
    global_db: Optional[str],
    global_conf: Optional[str] = None,
    global_verbose: int,
    global_quiet: bool,
    prog: str = "dirindex update",
    allow_setuid_delegate: bool = False,
) -> int:
    parser = _make_update_parser(prog)
    ns = parser.parse_args(list(args))

    if ns.version:
        print_version(sys.stdout)
        return 0

    explicit_db = ns.db or global_db
    explicit_conf = ns.config or global_conf
    verbose = global_verbose + ns.verbose
    quiet = global_quiet or ns.quiet

    # If invoked as `dirindex update` (not directly as `dirindex-update`), and no custom DB
    # or config was requested, and a setuid-root `dirindex-update` binary is installed alongside us,
    # delegate to it so non-root users can trigger system DB updates seamlessly.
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
        lock_ctx = _update_lock(db_path)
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
            # Handle --remove-root requests first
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

            # Ensure system DB is readable by local users if configured (WORLD_READABLE=yes)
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


def _open_ro_db(explicit_db: Optional[str], prog: str, *, config_path: Optional[str] = None) -> Optional[DirIndexDB]:
    db_path = resolve_db_path(explicit_db, for_write=False, config_path=config_path)
    try:
        return DirIndexDB(db_path, read_only=True)
    except FileNotFoundError:
        print(
            f"{prog}: database not found: {db_path}\n"
            f"Run 'dirindex update <DIR>' to create the index first.",
            file=sys.stderr,
        )
        return None
    except OSError as exc:
        print(f"{prog}: cannot open database {db_path}: {exc}", file=sys.stderr)
        return None


def _cmd_locate(args: Sequence[str], *, global_db: Optional[str], global_conf: Optional[str] = None, prog: str = "dirindex locate") -> int:
    p = argparse.ArgumentParser(
        prog=prog,
        description="Search indexed paths using SQLite FTS5 trigram index (cf. plocate).",
    )
    p.add_argument("patterns", nargs="*", metavar="PATTERN", help="Search pattern(s) (substring, glob, or regex)")
    p.add_argument("-d", "--db", "--database", dest="db", help="SQLite database path")
    p.add_argument("-b", "--basename", action="store_true", help="Match only the base name portion of paths")
    p.add_argument("-w", "--wholename", action="store_true", help="Match the whole path name (default)")
    p.add_argument("-i", "--ignore-case", action="store_true", help="Case-insensitive search")
    p.add_argument("-c", "--count", action="store_true", help="Print only the count of matching entries")
    p.add_argument("-l", "--limit", type=int, default=None, metavar="N", help="Stop after N matches")
    p.add_argument("-0", "--null", action="store_true", help="Separate output entries with NUL instead of newline")
    p.add_argument("-r", "--regexp", "--regex", dest="regex", action="store_true", help="Interpret patterns as regular expressions")
    p.add_argument("-e", "--existing", action="store_true", help="Only print entries that currently exist on disk")
    p.add_argument("-t", "--type", dest="file_type", choices=["f", "d", "l"], help="Filter by type: f(ile), d(ir), l(ink)")
    p.add_argument("-L", "--long", action="store_true", help="Show type, disk usage, apparent size, deep mtime, and path")
    p.add_argument("--si", action="store_true", help="Use SI (base-1000) units with --long")
    p.add_argument("-P", "--prefix", "--dir", dest="prefix", help="Restrict results to entries under this directory")
    p.add_argument("--version", action="store_true", help="Show version and exit")
    ns = p.parse_args(list(args))

    if ns.version:
        print_version(sys.stdout)
        return 0
    if not ns.patterns:
        p.error("the following arguments are required: PATTERN")

    db = _open_ro_db(ns.db or global_db, prog, config_path=global_conf)
    if db is None:
        return 1
    try:
        return run_locate(
            db,
            ns.patterns,
            basename=ns.basename and not ns.wholename,
            ignore_case=ns.ignore_case,
            regex=ns.regex,
            count_only=ns.count,
            limit=ns.limit,
            null_delim=ns.null,
            existing_only=ns.existing,
            file_type=ns.file_type,
            long_format=ns.long,
            si=ns.si,
            prefix=ns.prefix,
        )
    except ValueError as exc:
        print(f"dirindex locate: {exc}", file=sys.stderr)
        return 2
    finally:
        db.close()


def _cmd_du(args: Sequence[str], *, global_db: Optional[str], global_conf: Optional[str] = None) -> int:
    p = argparse.ArgumentParser(
        prog="dirindex du",
        add_help=False,
        description="Estimate file space usage from dirindex DB (mimics GNU du).",
    )
    p.add_argument("--help", action="help", help="Show this help message and exit")
    p.add_argument("paths", nargs="*", metavar="DIR", help="Directory or file path(s)")
    p.add_argument("--db", "--database", dest="db", help="SQLite database path")
    p.add_argument("-a", "--all", action="store_true", help="Write counts for all files, not just directories")
    p.add_argument("-s", "--summarize", action="store_true", help="Display only a total for each argument")
    p.add_argument("-d", "--max-depth", type=int, default=None, metavar="N", help="Print total for directory only if N or fewer levels below target")
    p.add_argument("-h", "--human-readable", action="store_true", help="Print sizes in human readable format (powers of 1024)")
    p.add_argument("--si", action="store_true", help="Like -h, but use powers of 1000")
    p.add_argument("-b", "--bytes", action="store_true", help="Equivalent to --apparent-size --block-size=1")
    p.add_argument("-k", action="store_true", help="Like --block-size=1K (default)")
    p.add_argument("-m", action="store_true", help="Like --block-size=1M")
    p.add_argument("-B", "--block-size", metavar="SIZE", help="Scale sizes by SIZE (e.g. 1, 1K, 1M, 1G)")
    p.add_argument("--apparent-size", action="store_true", help="Print apparent sizes rather than disk usage")
    p.add_argument("-c", "--total", action="store_true", help="Produce a grand total")
    p.add_argument("--time", action="store_true", help="Show deep mtime (max mtime of self and all descendants)")
    p.add_argument("--time-style", choices=["full-iso", "long-iso", "iso"], default="long-iso", help="Timestamp display format")
    p.add_argument("--files", "--count", dest="show_files", action="store_true", help="Show file count column")
    p.add_argument("-S", "--separate-dirs", action="store_true", help="Do not include size of subdirectories")
    p.add_argument("-t", "--threshold", metavar="SIZE", help="Exclude entries smaller than SIZE (or larger than -SIZE if negative)")
    p.add_argument("-0", "--null", action="store_true", help="End each output line with NUL, not newline")
    p.add_argument("--sort", choices=["size", "apparent", "name", "mtime", "count"], default=None, help="Sort output entries")

    ns = p.parse_args(list(args))

    apparent = ns.apparent_size or ns.bytes
    block_size = 1024
    if ns.bytes:
        block_size = 1
    elif ns.m:
        block_size = 1024 * 1024
    elif ns.k:
        block_size = 1024
    if ns.block_size:
        try:
            block_size = parse_size_spec(ns.block_size)
            if block_size <= 0:
                raise ValueError("block size must be positive")
        except ValueError as exc:
            print(f"dirindex du: invalid --block-size: {exc}", file=sys.stderr)
            return 2

    threshold: Optional[int] = None
    if ns.threshold:
        try:
            threshold = parse_size_spec(ns.threshold)
        except ValueError as exc:
            print(f"dirindex du: invalid --threshold: {exc}", file=sys.stderr)
            return 2

    db = _open_ro_db(ns.db or global_db, "dirindex du", config_path=global_conf)
    if db is None:
        return 1
    try:
        return run_du(
            db,
            ns.paths,
            show_all=ns.all,
            summarize=ns.summarize,
            max_depth=ns.max_depth,
            human_readable=ns.human_readable,
            si=ns.si,
            apparent_size=apparent,
            block_size=block_size,
            grand_total=ns.total,
            show_time=ns.time,
            time_style=ns.time_style,
            show_files=ns.show_files,
            separate_dirs=ns.separate_dirs,
            threshold=threshold,
            null_delim=ns.null,
            sort_by=ns.sort,
        )
    finally:
        db.close()


def _parse_sort_spec(spec: str) -> tuple:
    if spec.endswith("-asc"):
        return spec[:-4], False
    if spec.endswith("-desc"):
        return spec[:-5], True
    return spec, spec != "name"


def _cmd_ncdu(args: Sequence[str], *, global_db: Optional[str], global_conf: Optional[str] = None) -> int:
    p = argparse.ArgumentParser(
        prog="dirindex ncdu",
        description="Interactive ncurses disk usage viewer powered by dirindex DB (mimics ncdu).",
    )
    p.add_argument("dir", nargs="?", metavar="DIR", help="Directory to inspect")
    p.add_argument("-d", "--db", "--database", dest="db", help="SQLite database path")
    p.add_argument("--si", action="store_true", help="Use base-10 (SI) size prefixes")
    p.add_argument("--apparent-size", action="store_true", help="Show apparent size instead of disk usage")
    p.add_argument("-e", "--extended", action="store_true", help="Enable extended info (shows deep mtime)")
    p.add_argument("--show-itemcount", action="store_true", help="Show item count column")
    p.add_argument("--show-mtime", action="store_true", help="Show deep mtime column")
    p.add_argument("--show-percent", action="store_true", help="Show percentage column")
    p.add_argument("--hide-graph", action="store_true", help="Hide bar graph column")
    p.add_argument("--graph-style", choices=["hash", "half-block", "eighth-block"], default="hash", help="Graph rendering style")
    p.add_argument("--sort", default="size-desc", help="Sort order: disk-usage/apparent-size/name/itemcount/mtime with optional -asc/-desc")
    p.add_argument("--hide-hidden", action="store_true", help="Hide dotfiles")
    p.add_argument("--group-directories-first", action="store_true", help="Sort directories before files")
    p.add_argument("--color", choices=["off", "dark"], default="dark", help="Color scheme")
    p.add_argument("-o", "--output", dest="export_json", metavar="FILE", help="Export directory tree in ncdu JSON format")
    p.add_argument("-n", "--non-interactive", action="store_true", help="Print a static snapshot without starting curses")
    ns = p.parse_args(list(args))

    sort_by, descending = _parse_sort_spec(ns.sort)
    opts = TuiOptions(
        mode="ncdu",
        apparent_size=ns.apparent_size,
        si=ns.si,
        show_itemcount=ns.show_itemcount,
        show_mtime=ns.show_mtime or ns.extended,
        show_graph=not ns.hide_graph,
        show_percent=ns.show_percent,
        graph_style=ns.graph_style,
        sort_by=sort_by,
        descending=descending,
        hide_hidden=ns.hide_hidden,
        dirs_first=ns.group_directories_first,
        color=ns.color != "off",
        non_interactive=ns.non_interactive,
        export_json=ns.export_json,
    )

    db = _open_ro_db(ns.db or global_db, "dirindex ncdu", config_path=global_conf)
    if db is None:
        return 1
    try:
        return run_tui(db, ns.dir, opts)
    finally:
        db.close()


def _cmd_gdu(args: Sequence[str], *, global_db: Optional[str], global_conf: Optional[str] = None) -> int:
    p = argparse.ArgumentParser(
        prog="dirindex gdu",
        description="Fast disk usage viewer powered by dirindex DB (mimics gdu).",
    )
    p.add_argument("dir", nargs="?", metavar="DIR", help="Directory to inspect")
    p.add_argument("--db", "--database", dest="db", help="SQLite database path")
    p.add_argument("-a", "--show-apparent-size", action="store_true", help="Show apparent size")
    p.add_argument("-B", "--show-relative-size", action="store_true", help="Show relative percentage size")
    p.add_argument("-C", "--show-item-count", action="store_true", help="Show item count")
    p.add_argument("-M", "--show-mtime", action="store_true", help="Show deep mtime")
    p.add_argument("--si", action="store_true", help="Use SI (base-10) size prefixes")
    p.add_argument("-H", "--no-hidden", action="store_true", help="Ignore hidden files and directories")
    p.add_argument("-c", "--no-color", action="store_true", help="Disable colorized output")
    p.add_argument("-n", "--non-interactive", action="store_true", help="Run in non-interactive mode")
    p.add_argument("-s", "--summarize", action="store_true", help="Show only a total in non-interactive mode")
    p.add_argument("--no-prefix", action="store_true", help="Show raw byte counts in non-interactive mode")
    p.add_argument("-o", "--output-file", dest="export_json", metavar="FILE", help="Export tree to JSON file")
    ns = p.parse_args(list(args))

    opts = TuiOptions(
        mode="gdu",
        apparent_size=ns.show_apparent_size,
        si=ns.si,
        show_itemcount=ns.show_item_count,
        show_mtime=ns.show_mtime,
        show_graph=True,
        show_percent=ns.show_relative_size,
        graph_style="eighth-block",
        sort_by="apparent" if ns.show_apparent_size else "size",
        descending=True,
        hide_hidden=ns.no_hidden,
        dirs_first=False,
        color=not ns.no_color,
        non_interactive=ns.non_interactive,
        summarize=ns.summarize,
        no_prefix=ns.no_prefix,
        export_json=ns.export_json,
    )

    db = _open_ro_db(ns.db or global_db, "dirindex gdu", config_path=global_conf)
    if db is None:
        return 1
    try:
        return run_tui(db, ns.dir, opts)
    finally:
        db.close()


def _cmd_baobab(args: Sequence[str], *, global_db: Optional[str], global_conf: Optional[str] = None) -> int:
    from .baobab import run_baobab

    p = argparse.ArgumentParser(
        prog="dirindex baobab",
        description="Graphical disk usage analyzer (Rings + Treemap) backed by dirindex DB.",
    )
    p.add_argument("dir", nargs="?", metavar="DIR", help="Directory to visualize")
    p.add_argument("-d", "--db", "--database", dest="db", help="SQLite database path")
    p.add_argument("-a", "--apparent-size", action="store_true", help="Show apparent size by default")
    p.add_argument("--si", action="store_true", help="Use SI (base-10) size prefixes")
    p.add_argument("--chart", choices=["rings", "treemap"], default="rings", help="Initial chart type")
    ns = p.parse_args(list(args))

    db = _open_ro_db(ns.db or global_db, "dirindex baobab", config_path=global_conf)
    if db is None:
        return 1
    try:
        return run_baobab(
            db,
            ns.dir,
            apparent_size=ns.apparent_size,
            si=ns.si,
            chart_mode=ns.chart,
        )
    finally:
        db.close()


def _cmd_info(args: Sequence[str], *, global_db: Optional[str], global_conf: Optional[str] = None) -> int:
    p = argparse.ArgumentParser(
        prog="dirindex info",
        description="Display dirindex database metadata and indexed root statistics.",
    )
    p.add_argument("-d", "--db", "--database", dest="db", help="SQLite database path")
    p.add_argument("--json", action="store_true", help="Output as JSON")
    p.add_argument("--si", action="store_true", help="Use SI (base-10) size prefixes")
    p.add_argument("-b", "--bytes", action="store_true", help="Show exact byte counts")
    ns = p.parse_args(list(args))

    db = _open_ro_db(ns.db or global_db, "dirindex info", config_path=global_conf)
    if db is None:
        return 1
    try:
        return run_info(db, as_json=ns.json, si=ns.si, raw_bytes=ns.bytes)
    finally:
        db.close()


def _cmd_config(args: Sequence[str], *, global_conf: Optional[str] = None) -> int:
    p = argparse.ArgumentParser(
        prog="dirindex config",
        description="Show effective dirindex configuration or initialize user config.",
    )
    p.add_argument("-c", "--config", dest="config", help="Configuration file path")
    p.add_argument("--init", action="store_true", help="Write a template ~/.config/dirindex/dirindex.conf")
    p.add_argument("-f", "--force", action="store_true", help="Overwrite existing config when used with --init")
    p.add_argument("--json", action="store_true", help="Output effective configuration as JSON")
    ns = p.parse_args(list(args))

    cfg = load_config(ns.config or global_conf)
    return run_config_cmd(cfg, as_json=ns.json, init_user=ns.init, force=ns.force)


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Entry point for `dirindex` (also supports locate/dirindex-locate and updatedb symlinks)."""
    raw_argv = list(sys.argv if argv is None else argv)
    prog_name = os.path.basename(raw_argv[0]) if raw_argv else "dirindex"
    init_i18n(raw_argv[0] if raw_argv else "dirindex")

    if prog_name in ("locate", "dirindex-locate"):
        return _cmd_locate(raw_argv[1:], global_db=None, prog=prog_name)
    if prog_name in ("updatedb", "dirindex-update"):
        return _cmd_update(
            raw_argv[1:],
            global_db=None,
            global_conf=None,
            global_verbose=0,
            global_quiet=False,
            prog=prog_name,
            allow_setuid_delegate=False,
        )

    try:
        db_path, conf_path, verbose, quiet, show_help, show_version, cmd, rest = _split_global_options(raw_argv[1:])
    except ValueError as exc:
        print(f"dirindex: {exc}", file=sys.stderr)
        print("Try 'dirindex --help' for more information.", file=sys.stderr)
        return 2

    if show_version:
        print_version(sys.stdout)
        return 0

    if show_help or cmd is None:
        print_main_help(sys.stdout)
        return 0 if (show_help or cmd is None) else 1

    if cmd == "version":
        print_version(sys.stdout)
        return 0
    if cmd == "config":
        return _cmd_config(rest, global_conf=conf_path)
    if cmd == "update":
        return _cmd_update(
            rest,
            global_db=db_path,
            global_conf=conf_path,
            global_verbose=verbose,
            global_quiet=quiet,
            prog="dirindex update",
            allow_setuid_delegate=True,
        )
    if cmd == "locate":
        return _cmd_locate(rest, global_db=db_path, global_conf=conf_path)
    if cmd == "du":
        return _cmd_du(rest, global_db=db_path, global_conf=conf_path)
    if cmd == "ncdu":
        return _cmd_ncdu(rest, global_db=db_path, global_conf=conf_path)
    if cmd == "gdu":
        return _cmd_gdu(rest, global_db=db_path, global_conf=conf_path)
    if cmd == "baobab":
        return _cmd_baobab(rest, global_db=db_path, global_conf=conf_path)
    if cmd == "info":
        return _cmd_info(rest, global_db=db_path, global_conf=conf_path)

    print(f"dirindex: unknown command: {cmd}", file=sys.stderr)
    print("Try 'dirindex --help' for more information.", file=sys.stderr)
    return 2


def main_update(argv: Optional[Sequence[str]] = None) -> int:
    """Entry point for `dirindex-update`."""
    raw_argv = list(sys.argv if argv is None else argv)
    init_i18n(raw_argv[0] if raw_argv else "dirindex-update")
    return _cmd_update(
        raw_argv[1:],
        global_db=None,
        global_verbose=0,
        global_quiet=False,
        prog="dirindex-update",
        allow_setuid_delegate=False,
    )
