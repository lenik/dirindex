# dirindex

`dirindex` indexes specified directories into a **SQLite** database with an
**FTS5 trigram** index for fast filename search (cf. `plocate`) and precomputed
recursive directory statistics (**disk usage**, **apparent size**, **file/dir
count**, and **deep mtime** = `max(mtime)` across all descendants).

Updates are incremental using `mtime`, and familiar disk-usage tools (`du`,
`ncdu`, `gdu`, `baobab`) run instantaneously against the index instead of
re-walking the filesystem.

## Features

- **SQLite + FTS5 trigram search** (`dirindex locate`): fast substring, glob,
  and regex matching with `plocate`-compatible flags (`-b`, `-w`, `-i`, `-c`,
  `-l`, `-0`, `-r/--regex`, `-e`, `-t`, `-L`, `-P`).
- **Precomputed directory statistics**:
  - `size` (allocated disk usage, `st_blocks * 512`)
  - `apparent_size` (`st_size`)
  - `file_count` and `dir_count`
  - `deep_mtime` (`max { mtime of self and all descendants }`)
- **Incremental `mtime`-based updates** (`dirindex update` / `dirindex-update`):
  - Skips SQLite & FTS5 writes for unchanged files and directories.
  - `--fast` (`-m`) skips `scandir()` on directories whose `mtime`/`ctime` has
    not changed since the last scan.
  - **Concurrent multi-drive scanning & in-memory batching** (`-j` / `--jobs`,
    `JOBS` in `dirindex.conf`): discovers mounted filesystems and their
    underlying physical disks via `/proc/self/mountinfo` + `/sys/dev/block`.
    Partitions on the same rotational HDD spindle are serialized to prevent
    seek thrashing, while distinct drives (and separate filesystems/LVs on
    multi-queue NVMe/SSDs) are scanned concurrently in forked worker processes
    (with threading fallback on non-POSIX platforms). Workers collect complete
    directory rows, compressed file blobs, and FTS5 texts in bounded memory
    batches (`<= 1,000` dirs or `<= 4 MiB` per batch) and feed a single SQLite
    writer using `executemany()`. Default concurrency (`-j 0`) is
    automatically capped by `min(drive_groups, cpu_count, avail_ram_MiB // 256, 8)`.
  - Subtree updates inside an already indexed root roll up aggregates to
    ancestor directories automatically.
- **Setuid-root `dirindex-update`**: compiled C launcher that sanitizes the
  environment, executes Python in isolated mode (`python3 -I`), restricts
  elevated updates to `/var/lib/dirindex/dirindex.db`, and drops privileges
  irreversibly when a custom `-d/--db` path is given.
- **Instant `du`, `ncdu`, `gdu`, and `baobab` views**:
  - `dirindex du` — mimics GNU `du` (including `--time` showing `deep_mtime`,
    `--apparent-size`, `-h`/`--si`, `-d`, `-s`, `-S`, `-t`, `--files`).
  - `dirindex ncdu` — interactive curses TUI mimicking `ncdu` + ncdu JSON export (`-o`).
  - `dirindex gdu` — interactive TUI and `-n` non-interactive mode mimicking `gdu`.
  - `dirindex baobab` — graphical Rings (Sunburst) + Squarified Treemap +
    sortable folder table using `tkinter`.
  - `dirindex info` — database metadata and per-root statistics (`--json` supported).

## Usage

```bash
# Index or incrementally update one or more directories
dirindex update /path/to/dir
dirindex -d ~/my.db update /path/to/dir1 /path/to/dir2

# Ultra-fast incremental update skipping unchanged directory mtimes
dirindex update --fast /path/to/dir

# Control concurrent physical-drive workers (0 = auto [default], 1 = sequential)
dirindex update -j 0 /
dirindex update -j 1 /

# Show live progress (current directory, counts, elapsed time) on stderr
dirindex update --progress /path/to/dir

# Search files with SQLite FTS5 trigram index (cf. plocate)
dirindex locate pattern
dirindex locate -ib '*.py'
dirindex locate -r 'src/.*\.c$'

# Launch wxWidgets GUI directly (`gui` is the default command; shows a
# progress dialog first if indexing/updating is needed)
dirindex .
dirindex gui /path/to/dir

# Instant disk usage alternatives backed by the database
dirindex du -sh /path/to/dir
dirindex du -d 1 -h --time --files /path/to/dir
dirindex ncdu /path/to/dir
dirindex gdu /path/to/dir
dirindex gdu -n /path/to/dir
dirindex baobab /path/to/dir

# Database info & version
dirindex info
dirindex info --json
dirindex version
```

### Configuration & periodic updates (cf. `plocate` / `updatedb.conf`)

- **System configuration**: `/etc/dirindex.conf` (modeled on `/etc/updatedb.conf`),
  configuring `DATADIR` (default `/var/lib/dirindex`), `ROOTS`, `PRUNE_BIND_MOUNTS`,
  `PRUNEPATHS`, `PRUNENAMES`, `PRUNEFS`, `ONE_FILE_SYSTEM`, `EXCLUDE_CACHES`,
  `EXCLUDE_REMOVABLE`, `WORLD_READABLE`, and `JOBS` (default `0` = auto).
- **User / build-dir configuration**: running from a Meson build directory or as
  a non-root user automatically reads `~/.config/dirindex/dirindex.conf` and
  defaults `DATADIR` to `~/.cache/dirindex` (run `dirindex config --init` to
  scaffold one, or `dirindex config` to inspect effective settings).
- **Periodic updates**: installs `/etc/cron.daily/dirindex` (runs with `flock`,
  `ionice -c3`, `nice -n 19`, and `on_ac_power` check, auto-yielding when
  systemd's timer is enabled) alongside `dirindex-update.service` and
  `dirindex-update.timer`.
- **Database safety**: creates `CACHEDIR.TAG` inside `DATADIR` and holds an
  advisory `flock` (`<db>.lock`) during updates to prevent concurrent runs.

### System-wide setuid-root indexing

When installed with setuid root on `dirindex-update` (`4755 root:root`):

```bash
dirindex-update
```

To enable setuid root during manual Meson install:

```bash
meson setup /build -Dsetuid=true
ninja -C /build
sudo meson install -C /build
```

## Performance Benchmarks

Measured on a real multi-filesystem Linux server (`s1`: Intel Xeon Gold 6248,
80 CPUs, 125 GiB RAM, Python 3.13.5, SQLite 3.46.1) indexing `/` across
**9,332,000 entries** (**8,125,934 files** + **1,206,034 directories**,
**1.1 TiB** total allocated data) spanning 7 detected drive groups (`/`, `/var`,
`/home` on Intel NVMe `nvme1n1` + `/mnt/large` on 2× SATA SSD LVM `sda+sdb` +
`/boot/efi`, `/etc/pve`, `/var/lib/lxcfs`):

### Initial Full Index (`/`, 9.33M entries, 1.1 TiB)

| Version / Mode | Wall Time | Speedup vs v0.3.1 | Peak RSS (parent) | DB Size |
|---|---:|---:|---:|---:|
| `v0.3.1` (baseline: sequential, per-dir SQL) | `335.57 s` (5m 36s) | `1.00×` | `113.0 MiB` | `548 MiB` |
| `v0.5.0 -j 1` (single worker + in-memory batching) | `286.35 s` (4m 46s) | `1.17×` (`-14.7%`) | `108.0 MiB` | `558 MiB` |
| `v0.5.0 -j 0` (7 threads, GIL-limited) | `220.72 s` (3m 41s) | `1.52×` (`-34.2%`) | `177.1 MiB` | `558 MiB` |
| **`v0.5.0 -j 0` (auto: 7 forked processes + batching)** | **`173.41 s` (2m 53s)** | **`1.94×` (`-48.3%`)** | **`108.2 MiB`** | `555 MiB` |

### Incremental Fast-Skip Update (`/`, 1.21M dirs, ~800 modified entries)

| Version / Mode | Wall Time (warm) | Speedup vs v0.3.1 | Speedup vs `-j 1` | Peak RSS |
|---|---:|---:|---:|---:|
| `v0.3.1` (baseline: sequential) | `15.62 s` | `1.00×` | — | `985.7 MiB` |
| `v0.5.0 -j 1` (single worker) | `16.15 s` | `0.97×` | `1.00×` | `985.9 MiB` |
| `v0.5.0 -j 0` (7 threads, GIL contention) | `21.23 s` | `0.74×` | `0.76×` | `989.5 MiB` |
| **`v0.5.0 -j 0` (auto: 7 forked processes + batching)** | **`10.23 s`** | **`1.53×` (`-34.5%`)** | **`1.58×` (`-36.7%`)** | `995.6 MiB` |
| `v0.5.0 -j 4` (4 forked processes + batching) | `10.19 s` | `1.53×` (`-34.8%`) | `1.59×` (`-36.9%`) | `996.2 MiB` |

Notes:
- **In-memory batching alone (`-j 1`)** cuts initial index wall time by **14.7%**
  and lowers peak RSS by eliminating per-directory `UPDATE dirs` round-trips,
  skipping redundant `zlib.decompress()` when building FTS5 trigram text, and
  writing via `executemany()`.
- **Forked per-drive processes (`-j 0`, default)** avoid CPython GIL contention
  across both `scandir()`/`pack_files_blob()` (initial scan) and `os.lstat()`
  (incremental fast-skip), achieving **1.94×** faster full indexing (**-162 s**)
  and **1.53×** faster warm incremental updates (**10.2 s** total, of which
  `4.6 s` is the single sequential SQLite directory-cache preload).
- Schema `v2 → v3` auto-migration on the 548 MiB / 9.33M-entry database
  completed in **0.5 s**.

## Build and test

### Build dependencies (Debian)

```bash
sudo apt install gcc meson ninja-build python3 python3-tk gettext asciidoctor
```

### Configure, build, and test

```bash
meson setup /build
ninja -C /build
meson test -C /build -v
```

### Install

```bash
sudo meson install -C /build
```

### Debian package

```bash
dpkg-buildpackage -us -uc
```

The Debian package sets `4755 root:root` on `/usr/bin/dirindex-update` via
`dpkg-statoverride` in `debian/postinst`.

## License

Copyright (C) 2026 Lenik <dirindex@bodz.net>

Licensed under **AGPL-3.0-or-later**.
This project explicitly opposes AI exploitation and AI hegemony, and rejects
mindless MIT-style licensing and politically naive BSD-style licensing.
See `LICENSE` for the full text and supplemental project terms.
