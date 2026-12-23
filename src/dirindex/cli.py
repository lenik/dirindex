# Copyright (C) 2026 Lenik <dirindex@bodz.net>
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Command-line interface for dirindex and dirindex-update."""

from __future__ import annotations

import argparse
import os
import sys
from typing import Optional, Sequence, TextIO

from . import __version__
from .cli_update import (
    auto_update_db,
    cmd_update as _cmd_update_impl,
    update_lock as _update_lock,
)
from .config import load_config, run_config_cmd
from .db import DirIndexDB, LegacySchemaError, UnsupportedSchemaError, resolve_db_path
from .du import run_du
from .formatters import normalize_path, parse_size_spec
from .gui_progress import RoDbPlan
from .i18n import _, init_i18n
from .info import run_info
from .locate import run_locate
from .migrate import migrate_database
from .removable import (
    add_auto_update_args,
    detect_removable_mounts,
    find_removable_mount,
    is_db_outdated,
    is_path_within,
    resolve_auto_update,
    validate_paths_within_root,
)
from .tui import TuiOptions, run_tui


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
            "Usage: dirindex [GLOBAL OPTIONS] [COMMAND] [OPTIONS]...\n"
            "       dirindex [GLOBAL OPTIONS] [DIR]         (default command: gui)\n"
            "\n"
            "Index directories into SQLite with FTS5 trigram filename search and\n"
            "precomputed directory statistics (disk usage, apparent size, file count,\n"
            "and deep mtime).\n"
            "\n"
            "Global options:\n"
            "  -c, --config PATH          configuration file path (env: DIRINDEX_CONF)\n"
            "  -f, --db-file PATH         SQLite database path (env: DIRINDEX_DB)\n"
            "  -d, --root-dir DIR         root directory (default: / or mount point for removable)\n"
            "      --auto                 enable auto update on access (env: DIRINDEX_AUTO=1;\n"
            "                             default on removable disks or outdated --root-dir DB)\n"
            "      --noauto               disable auto update on access (env: DIRINDEX_AUTO=0)\n"
            "      --progress             show live progress / migration animation on stderr\n"
            "  -v, --verbose              increase verbosity (repeatable)\n"
            "  -q, --quiet                suppress non-error output\n"
            "  -h, --help                 display this help and exit\n"
            "      --version              output version information and exit\n"
            "\n"
            "Commands:\n"
            "  update [OPTS] [DIR...]     update the index incrementally (alias: dirindex-update)\n"
            "  locate [OPTS] PATTERN...   find files using SQLite FTS5 trigram search (cf. plocate)\n"
            "  du     [OPTS] [DIR...]     estimate file space usage from index (cf. GNU du)\n"
            "  dust   [OPTS] [DIR...]     visual disk usage tree from index (cf. dust)\n"
            "  duc    <SUBCMD> [OPTS]     duc-compatible disk usage commands (cf. duc)\n"
            "  ncdu   [OPTS] [DIR]        ncurses disk usage viewer from index (cf. ncdu)\n"
            "  gdu    [OPTS] [DIR]        fast disk usage viewer from index (cf. gdu)\n"
            "  baobab [OPTS] [DIR]        graphical disk usage analyzer (Tk, cf. baobab)\n"
            "  gui    [OPTS] [DIR]        graphical disk usage analyzer (wxWidgets, default)\n"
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
    root_dir: Optional[str] = None
    conf_path: Optional[str] = None
    auto_update: Optional[bool] = None
    progress = False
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
        elif arg == "--auto":
            auto_update = True
            i += 1
        elif arg in ("--noauto", "--no-auto"):
            auto_update = False
            i += 1
        elif arg == "--progress":
            progress = True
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
        elif arg in ("-f", "--db-file"):
            if i + 1 >= n:
                raise ValueError(f"option {arg} requires a database path")
            db_path = argv[i + 1]
            i += 2
        elif arg.startswith("--db-file="):
            db_path = arg.split("=", 1)[1]
            i += 1
        elif arg.startswith("-f") and len(arg) > 2:
            db_path = arg[2:]
            i += 1
        elif arg in ("-d", "--root-dir"):
            if i + 1 >= n:
                raise ValueError(f"option {arg} requires a root directory path")
            root_dir = argv[i + 1]
            i += 2
        elif arg.startswith("--root-dir="):
            root_dir = arg.split("=", 1)[1]
            i += 1
        elif arg.startswith("-d") and len(arg) > 2:
            root_dir = arg[2:]
            i += 1
        elif arg.startswith("-v") and all(c == "v" for c in arg[1:]):
            verbose += len(arg) - 1
            i += 1
        else:
            raise ValueError(f"unrecognized global option: {arg}")

    cmd = argv[i] if i < n else None
    rest = list(argv[i + 1 :]) if i < n else []
    return db_path, root_dir, conf_path, auto_update, progress, verbose, quiet, show_help, show_version, cmd, rest


Tuple_Global = tuple


def _cmd_update(
    args: Sequence[str],
    *,
    global_db: Optional[str],
    global_root_dir: Optional[str] = None,
    global_conf: Optional[str] = None,
    global_verbose: int,
    global_quiet: bool,
    global_progress: bool = False,
    prog: str = "dirindex update",
    allow_setuid_delegate: bool = False,
) -> int:
    return _cmd_update_impl(
        args,
        global_db=global_db,
        global_root_dir=global_root_dir,
        global_conf=global_conf,
        global_verbose=global_verbose,
        global_quiet=global_quiet,
        global_progress=global_progress,
        print_version_fn=print_version,
        prog=prog,
        allow_setuid_delegate=allow_setuid_delegate,
    )


def plan_ro_db_access(
    explicit_db: Optional[str],
    *,
    config_path: Optional[str] = None,
    root_dir: Optional[str] = None,
    target_paths: Optional[Sequence[str]] = None,
    auto_update: Optional[bool] = None,
) -> RoDbPlan:
    """Resolve database path and whether auto-update should run before opening RO."""
    norm_root = normalize_path(root_dir) if root_dir else None
    rem_mounts = detect_removable_mounts()
    rem_mount: Optional[str] = None
    if rem_mounts:
        if norm_root:
            rem_mount = find_removable_mount(norm_root, removable_mounts=rem_mounts)
        elif target_paths:
            for tp in target_paths:
                rm = find_removable_mount(tp, removable_mounts=rem_mounts)
                if rm is not None:
                    rem_mount = rm
                    break
        else:
            rem_mount = find_removable_mount(os.getcwd(), removable_mounts=rem_mounts)

    is_removable = rem_mount is not None
    cfg = load_config(
        config_path,
        system_only=False,
        root_dir=norm_root,
        mount_point=rem_mount,
    )
    db_path = resolve_db_path(
        explicit_db,
        for_write=False,
        config_path=config_path,
        root_dir=norm_root,
        mount_point=rem_mount,
    )

    has_root_dir = norm_root is not None
    db_outdated = is_db_outdated(db_path, cfg.outdate_seconds) if has_root_dir else False
    should_auto = resolve_auto_update(
        auto_update,
        is_removable=is_removable,
        has_root_dir=has_root_dir,
        db_outdated=db_outdated,
    )

    use_local_rem_db = (
        is_removable
        and not has_root_dir
        and not explicit_db
        and not os.environ.get("DIRINDEX_DB")
    )
    if norm_root is not None:
        update_targets: list[str] = [norm_root]
    elif use_local_rem_db and rem_mount is not None:
        update_targets = [rem_mount]
    elif target_paths:
        update_targets = list(target_paths)
    else:
        update_targets = []

    return RoDbPlan(
        db_path=db_path,
        is_removable=is_removable,
        should_auto_update=should_auto,
        update_targets=update_targets,
        root_dir=norm_root,
        mount_point=rem_mount,
    )


def _open_ro_db(
    explicit_db: Optional[str],
    prog: str,
    *,
    config_path: Optional[str] = None,
    root_dir: Optional[str] = None,
    target_paths: Optional[Sequence[str]] = None,
    auto_update: Optional[bool] = None,
    verbose: int = 0,
    progress: bool = False,
    quiet: bool = False,
) -> Optional[DirIndexDB]:
    plan = plan_ro_db_access(
        explicit_db,
        config_path=config_path,
        root_dir=root_dir,
        target_paths=target_paths,
        auto_update=auto_update,
    )
    db_path = plan.db_path

    if plan.should_auto_update:
        try:
            ok = auto_update_db(
                db_path,
                plan.update_targets,
                config_path=config_path,
                root_dir=plan.root_dir,
                mount_point=plan.mount_point,
                prog=prog,
                verbose=verbose,
                progress=progress,
                quiet=quiet,
            )
        except KeyboardInterrupt:
            if not quiet:
                print(
                    f"\n{prog}: interrupted while updating {db_path}; partial changes were rolled back.",
                    file=sys.stderr,
                )
            return None
        if not ok:
            return None

    try:
        return DirIndexDB(db_path, read_only=True)
    except FileNotFoundError:
        print(
            f"{prog}: database not found: {db_path}\n"
            f"Run 'dirindex update <DIR>' to create the index first.",
            file=sys.stderr,
        )
        return None
    except UnsupportedSchemaError as exc:
        print(f"{prog}: {exc}", file=sys.stderr)
        return None
    except LegacySchemaError as exc:
        # Auto-migrate older schema databases on access when writable.
        try:
            with _update_lock(db_path):
                migrate_database(
                    db_path,
                    verbose=verbose,
                    show_progress=progress,
                    quiet=quiet,
                )
            return DirIndexDB(db_path, read_only=True)
        except UnsupportedSchemaError as mexc:
            print(f"{prog}: {mexc}", file=sys.stderr)
            return None
        except (BlockingIOError, OSError) as mexc:
            print(
                f"{prog}: {exc}\n"
                f"{prog}: auto-migration failed ({mexc}); run 'dirindex update' with write permissions.",
                file=sys.stderr,
            )
            return None
    except OSError as exc:
        print(f"{prog}: cannot open database {db_path}: {exc}", file=sys.stderr)
        return None


def _cmd_locate(
    args: Sequence[str],
    *,
    global_db: Optional[str],
    global_root_dir: Optional[str] = None,
    global_conf: Optional[str] = None,
    global_auto: Optional[bool] = None,
    global_verbose: int = 0,
    global_progress: bool = False,
    global_quiet: bool = False,
    prog: str = "dirindex locate",
) -> int:
    p = argparse.ArgumentParser(
        prog=prog,
        description="Search indexed paths using SQLite FTS5 trigram index (cf. plocate).",
    )
    p.add_argument("patterns", nargs="*", metavar="PATTERN", help="Search pattern(s) (substring, glob, or regex)")
    if prog in ("locate", "dirindex-locate"):
        # Preserve plocate -d/--database compatibility when invoked via locate symlink
        p.add_argument("-f", "--db-file", "-d", "--database", dest="db", metavar="PATH", help="SQLite database path")
        p.add_argument("--root-dir", dest="root_dir", metavar="DIR", help="Root directory for index")
    else:
        p.add_argument("-f", "--db-file", dest="db", metavar="PATH", help="SQLite database path")
        p.add_argument("-d", "--root-dir", dest="root_dir", metavar="DIR", help="Root directory for index")
    add_auto_update_args(p)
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

    eff_root_dir = ns.root_dir or global_root_dir
    if ns.prefix and not validate_paths_within_root([ns.prefix], eff_root_dir, prog):
        return 2

    eff_auto = ns.auto_update if ns.auto_update is not None else global_auto
    target_paths = [ns.prefix] if ns.prefix else None
    db = _open_ro_db(
        ns.db or global_db,
        prog,
        config_path=global_conf,
        root_dir=eff_root_dir,
        target_paths=target_paths,
        auto_update=eff_auto,
        verbose=global_verbose,
        progress=global_progress,
        quiet=global_quiet,
    )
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


def _cmd_du(
    args: Sequence[str],
    *,
    global_db: Optional[str],
    global_root_dir: Optional[str] = None,
    global_conf: Optional[str] = None,
    global_auto: Optional[bool] = None,
    global_verbose: int = 0,
    global_progress: bool = False,
    global_quiet: bool = False,
) -> int:
    p = argparse.ArgumentParser(
        prog="dirindex du",
        add_help=False,
        description="Estimate file space usage from dirindex DB (mimics GNU du).",
    )
    p.add_argument("--help", action="help", help="Show this help message and exit")
    p.add_argument("paths", nargs="*", metavar="DIR", help="Directory or file path(s)")
    p.add_argument("-f", "--db-file", dest="db", metavar="PATH", help="SQLite database path")
    p.add_argument("--root-dir", dest="root_dir", metavar="DIR", help="Root directory for index")
    add_auto_update_args(p)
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

    eff_root_dir = ns.root_dir or global_root_dir
    if ns.paths and not validate_paths_within_root(ns.paths, eff_root_dir, "dirindex du"):
        return 2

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

    eff_auto = ns.auto_update if ns.auto_update is not None else global_auto
    explicit_db = ns.db or global_db
    du_kwargs = dict(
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

    if (
        not eff_root_dir
        and not explicit_db
        and not os.environ.get("DIRINDEX_DB")
        and len(ns.paths) > 1
    ):
        rem_mounts = detect_removable_mounts()
        if rem_mounts:
            grouped: list[tuple[Optional[str], list[str]]] = []
            for pth in ns.paths:
                rm = find_removable_mount(pth, removable_mounts=rem_mounts)
                if grouped and grouped[-1][0] == rm:
                    grouped[-1][1].append(pth)
                else:
                    grouped.append((rm, [pth]))
            if len({g[0] for g in grouped}) > 1:
                rc = 0
                for _rm, gpaths in grouped:
                    db = _open_ro_db(
                        explicit_db,
                        "dirindex du",
                        config_path=global_conf,
                        target_paths=gpaths,
                        auto_update=eff_auto,
                        verbose=global_verbose,
                        progress=global_progress,
                        quiet=global_quiet,
                    )
                    if db is None:
                        rc = 1
                        continue
                    try:
                        sub_rc = run_du(db, gpaths, **du_kwargs)
                        if sub_rc != 0:
                            rc = sub_rc
                    finally:
                        db.close()
                return rc

    du_paths = list(ns.paths)
    if not du_paths and eff_root_dir and not is_path_within(os.getcwd(), eff_root_dir):
        du_paths = [normalize_path(eff_root_dir)]

    db = _open_ro_db(
        explicit_db,
        "dirindex du",
        config_path=global_conf,
        root_dir=eff_root_dir,
        target_paths=du_paths or None,
        auto_update=eff_auto,
        verbose=global_verbose,
        progress=global_progress,
        quiet=global_quiet,
    )
    if db is None:
        return 1
    try:
        return run_du(db, du_paths, **du_kwargs)
    finally:
        db.close()


def _parse_sort_spec(spec: str) -> tuple:
    if spec.endswith("-asc"):
        return spec[:-4], False
    if spec.endswith("-desc"):
        return spec[:-5], True
    return spec, spec != "name"


def _cmd_ncdu(
    args: Sequence[str],
    *,
    global_db: Optional[str],
    global_root_dir: Optional[str] = None,
    global_conf: Optional[str] = None,
    global_auto: Optional[bool] = None,
    global_verbose: int = 0,
    global_progress: bool = False,
    global_quiet: bool = False,
) -> int:
    p = argparse.ArgumentParser(
        prog="dirindex ncdu",
        description="Interactive ncurses disk usage viewer powered by dirindex DB (mimics ncdu).",
    )
    p.add_argument("dir", nargs="?", metavar="DIR", help="Directory to inspect")
    p.add_argument("-f", "--db-file", dest="db", metavar="PATH", help="SQLite database path")
    p.add_argument("-d", "--root-dir", dest="root_dir", metavar="DIR", help="Root directory for index")
    add_auto_update_args(p)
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

    eff_root_dir = ns.root_dir or global_root_dir
    if ns.dir and not validate_paths_within_root([ns.dir], eff_root_dir, "dirindex ncdu"):
        return 2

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

    eff_auto = ns.auto_update if ns.auto_update is not None else global_auto
    db = _open_ro_db(
        ns.db or global_db,
        "dirindex ncdu",
        config_path=global_conf,
        root_dir=eff_root_dir,
        target_paths=[ns.dir] if ns.dir else None,
        auto_update=eff_auto,
        verbose=global_verbose,
        progress=global_progress,
        quiet=global_quiet,
    )
    if db is None:
        return 1
    try:
        return run_tui(db, ns.dir, opts)
    finally:
        db.close()


def _cmd_gdu(
    args: Sequence[str],
    *,
    global_db: Optional[str],
    global_root_dir: Optional[str] = None,
    global_conf: Optional[str] = None,
    global_auto: Optional[bool] = None,
    global_verbose: int = 0,
    global_progress: bool = False,
    global_quiet: bool = False,
) -> int:
    p = argparse.ArgumentParser(
        prog="dirindex gdu",
        description="Fast disk usage viewer powered by dirindex DB (mimics gdu).",
    )
    p.add_argument("dir", nargs="?", metavar="DIR", help="Directory to inspect")
    p.add_argument("-f", "--db-file", dest="db", metavar="PATH", help="SQLite database path")
    p.add_argument("-d", "--root-dir", dest="root_dir", metavar="DIR", help="Root directory for index")
    add_auto_update_args(p)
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

    eff_root_dir = ns.root_dir or global_root_dir
    if ns.dir and not validate_paths_within_root([ns.dir], eff_root_dir, "dirindex gdu"):
        return 2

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

    eff_auto = ns.auto_update if ns.auto_update is not None else global_auto
    db = _open_ro_db(
        ns.db or global_db,
        "dirindex gdu",
        config_path=global_conf,
        root_dir=eff_root_dir,
        target_paths=[ns.dir] if ns.dir else None,
        auto_update=eff_auto,
        verbose=global_verbose,
        progress=global_progress,
        quiet=global_quiet,
    )
    if db is None:
        return 1
    try:
        return run_tui(db, ns.dir, opts)
    finally:
        db.close()


def _cmd_baobab(
    args: Sequence[str],
    *,
    global_db: Optional[str],
    global_root_dir: Optional[str] = None,
    global_conf: Optional[str] = None,
    global_auto: Optional[bool] = None,
    global_verbose: int = 0,
    global_progress: bool = False,
    global_quiet: bool = False,
) -> int:
    from .baobab import run_baobab

    p = argparse.ArgumentParser(
        prog="dirindex baobab",
        description="Graphical disk usage analyzer (Rings + Treemap) backed by dirindex DB.",
    )
    p.add_argument("dir", nargs="?", metavar="DIR", help="Directory to visualize")
    p.add_argument("-f", "--db-file", dest="db", metavar="PATH", help="SQLite database path")
    p.add_argument("-d", "--root-dir", dest="root_dir", metavar="DIR", help="Root directory for index")
    add_auto_update_args(p)
    p.add_argument("-a", "--apparent-size", action="store_true", help="Show apparent size by default")
    p.add_argument("--si", action="store_true", help="Use SI (base-10) size prefixes")
    p.add_argument("--chart", choices=["rings", "treemap"], default="rings", help="Initial chart type")
    ns = p.parse_args(list(args))

    eff_root_dir = ns.root_dir or global_root_dir
    if ns.dir and not validate_paths_within_root([ns.dir], eff_root_dir, "dirindex baobab"):
        return 2

    eff_auto = ns.auto_update if ns.auto_update is not None else global_auto
    db = _open_ro_db(
        ns.db or global_db,
        "dirindex baobab",
        config_path=global_conf,
        root_dir=eff_root_dir,
        target_paths=[ns.dir] if ns.dir else None,
        auto_update=eff_auto,
        verbose=global_verbose,
        progress=global_progress,
        quiet=global_quiet,
    )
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


def _cmd_info(
    args: Sequence[str],
    *,
    global_db: Optional[str],
    global_root_dir: Optional[str] = None,
    global_conf: Optional[str] = None,
    global_auto: Optional[bool] = None,
    global_verbose: int = 0,
    global_progress: bool = False,
    global_quiet: bool = False,
) -> int:
    p = argparse.ArgumentParser(
        prog="dirindex info",
        description="Display dirindex database metadata and indexed root statistics.",
    )
    p.add_argument("-f", "--db-file", dest="db", metavar="PATH", help="SQLite database path")
    p.add_argument("-d", "--root-dir", dest="root_dir", metavar="DIR", help="Root directory for index")
    add_auto_update_args(p)
    p.add_argument("--json", action="store_true", help="Output as JSON")
    p.add_argument("--si", action="store_true", help="Use SI (base-10) size prefixes")
    p.add_argument("-b", "--bytes", action="store_true", help="Show exact byte counts")
    ns = p.parse_args(list(args))

    eff_root_dir = ns.root_dir or global_root_dir
    eff_auto = ns.auto_update if ns.auto_update is not None else global_auto
    db = _open_ro_db(
        ns.db or global_db,
        "dirindex info",
        config_path=global_conf,
        root_dir=eff_root_dir,
        auto_update=eff_auto,
        verbose=global_verbose,
        progress=global_progress,
        quiet=global_quiet,
    )
    if db is None:
        return 1
    try:
        return run_info(db, as_json=ns.json, si=ns.si, raw_bytes=ns.bytes)
    finally:
        db.close()


def _cmd_config(
    args: Sequence[str],
    *,
    global_conf: Optional[str] = None,
    global_root_dir: Optional[str] = None,
) -> int:
    p = argparse.ArgumentParser(
        prog="dirindex config",
        description="Show effective dirindex configuration or initialize user config.",
    )
    p.add_argument("-c", "--config", dest="config", help="Configuration file path")
    p.add_argument("-d", "--root-dir", dest="root_dir", metavar="DIR", help="Root directory for config resolution")
    p.add_argument("--init", action="store_true", help="Write a template ~/.config/dirindex/dirindex.conf")
    p.add_argument("-f", "--force", action="store_true", help="Overwrite existing config when used with --init")
    p.add_argument("--json", action="store_true", help="Output effective configuration as JSON")
    ns = p.parse_args(list(args))

    eff_root_dir = ns.root_dir or global_root_dir
    rem_mounts = detect_removable_mounts()
    rem_mount = (
        find_removable_mount(eff_root_dir or os.getcwd(), removable_mounts=rem_mounts)
        if rem_mounts
        else None
    )
    cfg = load_config(
        ns.config or global_conf,
        root_dir=eff_root_dir,
        mount_point=rem_mount,
    )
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
        db_path, root_dir, conf_path, auto_update, progress, verbose, quiet, show_help, show_version, cmd, rest = _split_global_options(raw_argv[1:])
    except ValueError as exc:
        print(f"dirindex: {exc}", file=sys.stderr)
        print("Try 'dirindex --help' for more information.", file=sys.stderr)
        return 2

    if show_version:
        print_version(sys.stdout)
        return 0

    if show_help:
        print_main_help(sys.stdout)
        return 0

    if cmd is None:
        from .gui import cmd_gui

        return cmd_gui(
            [],
            global_db=db_path,
            global_root_dir=root_dir,
            global_conf=conf_path,
            global_auto=auto_update,
            global_verbose=verbose,
            global_progress=progress,
            global_quiet=quiet,
            open_ro_db=_open_ro_db,
            plan_ro_db=plan_ro_db_access,
        )

    if cmd == "version":
        print_version(sys.stdout)
        return 0
    if cmd == "config":
        return _cmd_config(rest, global_conf=conf_path, global_root_dir=root_dir)
    if cmd == "update":
        return _cmd_update(
            rest,
            global_db=db_path,
            global_root_dir=root_dir,
            global_conf=conf_path,
            global_verbose=verbose,
            global_progress=progress,
            global_quiet=quiet,
            prog="dirindex update",
            allow_setuid_delegate=True,
        )
    if cmd == "locate":
        return _cmd_locate(
            rest,
            global_db=db_path,
            global_root_dir=root_dir,
            global_conf=conf_path,
            global_auto=auto_update,
            global_verbose=verbose,
            global_progress=progress,
            global_quiet=quiet,
        )
    if cmd == "du":
        return _cmd_du(
            rest,
            global_db=db_path,
            global_root_dir=root_dir,
            global_conf=conf_path,
            global_auto=auto_update,
            global_verbose=verbose,
            global_progress=progress,
            global_quiet=quiet,
        )
    if cmd == "dust":
        from .dust import cmd_dust

        return cmd_dust(
            rest,
            global_db=db_path,
            global_root_dir=root_dir,
            global_conf=conf_path,
            global_auto=auto_update,
            global_verbose=verbose,
            global_progress=progress,
            global_quiet=quiet,
            open_ro_db=_open_ro_db,
        )
    if cmd == "duc":
        from .duc import cmd_duc

        return cmd_duc(
            rest,
            global_db=db_path,
            global_root_dir=root_dir,
            global_conf=conf_path,
            global_auto=auto_update,
            global_verbose=verbose,
            global_progress=progress,
            global_quiet=quiet,
            open_ro_db=_open_ro_db,
            cmd_update_fn=_cmd_update,
        )
    if cmd == "ncdu":
        return _cmd_ncdu(
            rest,
            global_db=db_path,
            global_root_dir=root_dir,
            global_conf=conf_path,
            global_auto=auto_update,
            global_verbose=verbose,
            global_progress=progress,
            global_quiet=quiet,
        )
    if cmd == "gdu":
        return _cmd_gdu(
            rest,
            global_db=db_path,
            global_root_dir=root_dir,
            global_conf=conf_path,
            global_auto=auto_update,
            global_verbose=verbose,
            global_progress=progress,
            global_quiet=quiet,
        )
    if cmd == "baobab":
        return _cmd_baobab(
            rest,
            global_db=db_path,
            global_root_dir=root_dir,
            global_conf=conf_path,
            global_auto=auto_update,
            global_verbose=verbose,
            global_progress=progress,
            global_quiet=quiet,
        )
    if cmd == "gui":
        from .gui import cmd_gui

        return cmd_gui(
            rest,
            global_db=db_path,
            global_root_dir=root_dir,
            global_conf=conf_path,
            global_auto=auto_update,
            global_verbose=verbose,
            global_progress=progress,
            global_quiet=quiet,
            open_ro_db=_open_ro_db,
            plan_ro_db=plan_ro_db_access,
        )
    if cmd == "info":
        return _cmd_info(
            rest,
            global_db=db_path,
            global_root_dir=root_dir,
            global_conf=conf_path,
            global_auto=auto_update,
            global_verbose=verbose,
            global_progress=progress,
            global_quiet=quiet,
        )

    # Default command is `gui` when a path argument (e.g. `.`, `/path`, existing dir) is given.
    if (
        cmd in (".", "..")
        or os.sep in cmd
        or cmd.startswith("~")
        or os.path.exists(os.path.expanduser(cmd))
    ):
        from .gui import cmd_gui

        return cmd_gui(
            [cmd, *rest],
            global_db=db_path,
            global_root_dir=root_dir,
            global_conf=conf_path,
            global_auto=auto_update,
            global_verbose=verbose,
            global_progress=progress,
            global_quiet=quiet,
            open_ro_db=_open_ro_db,
            plan_ro_db=plan_ro_db_access,
        )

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
