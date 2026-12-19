# Copyright (C) 2026 Lenik <dirindex@bodz.net>
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Formatting utilities for sizes, timestamps, bars, and paths."""

from __future__ import annotations

import datetime
import math
import os
import re
import stat
from typing import Optional

_BINARY_UNITS = ("B", "KiB", "MiB", "GiB", "TiB", "PiB", "EiB")
_SI_UNITS = ("B", "kB", "MB", "GB", "TB", "PB", "EB")
_DU_BINARY_UNITS = ("", "K", "M", "G", "T", "P", "E")
_DU_SI_UNITS = ("", "k", "M", "G", "T", "P", "E")


def format_size(
    num_bytes: int,
    *,
    si: bool = False,
    precision: int = 1,
    space: str = " ",
) -> str:
    """Format byte count as e.g. '1.2 GiB' (binary) or '1.3 GB' (SI)."""
    sign = "-" if num_bytes < 0 else ""
    val = float(abs(num_bytes))
    base = 1000.0 if si else 1024.0
    units = _SI_UNITS if si else _BINARY_UNITS

    idx = 0
    while val >= base and idx < len(units) - 1:
        val /= base
        idx += 1

    if idx == 0:
        return f"{sign}{int(val)}{space}{units[0]}"
    return f"{sign}{val:.{precision}f}{space}{units[idx]}"


def format_size_du(num_bytes: int, *, si: bool = False) -> str:
    """Format byte count in GNU du -h / --si compact style (e.g. 4.0K, 12M, 1.5G)."""
    sign = "-" if num_bytes < 0 else ""
    val = float(abs(num_bytes))
    base = 1000.0 if si else 1024.0
    units = _DU_SI_UNITS if si else _DU_BINARY_UNITS

    if val < base:
        return f"{sign}{int(val)}"

    idx = 0
    while val >= base and idx < len(units) - 1:
        val /= base
        idx += 1

    if val < 10.0:
        return f"{sign}{val:.1f}{units[idx]}"
    return f"{sign}{int(math.ceil(val))}{units[idx]}"


def parse_size_spec(spec: str) -> int:
    """Parse a GNU-style size spec like '1', '1K', '10M', '1KB', '2G', '-5M'."""
    s = spec.strip()
    if not s:
        raise ValueError("empty size specification")

    m = re.fullmatch(r"([+-]?)(\d+)\s*([a-zA-Z]*)", s)
    if not m:
        raise ValueError(f"invalid size specification: {spec!r}")

    sign = -1 if m.group(1) == "-" else 1
    num = int(m.group(2))
    suffix = m.group(3)

    if not suffix:
        return sign * num

    upper = suffix.upper()
    if upper == "B":
        return sign * num

    # Determine base: KB/MB/GB (2 chars ending with B) -> 1000; K/KiB/M/MiB -> 1024
    powers = {"K": 1, "M": 2, "G": 3, "T": 4, "P": 5, "E": 6}
    if len(upper) == 1 and upper in powers:
        return sign * num * (1024 ** powers[upper])
    if len(upper) == 2 and upper[0] in powers and upper[1] == "B":
        return sign * num * (1000 ** powers[upper[0]])
    if len(upper) == 3 and upper[0] in powers and upper[1:] == "IB":
        return sign * num * (1024 ** powers[upper[0]])

    raise ValueError(f"unknown size unit: {spec!r}")


def format_blocks(num_bytes: int, block_size: int) -> str:
    """Format byte count scaled to block_size (ceiling, matching GNU du)."""
    if block_size <= 1:
        return str(num_bytes)
    if num_bytes == 0:
        return "0"
    return str((num_bytes + block_size - 1) // block_size)


def format_mtime_ns(mtime_ns: int, style: str = "long-iso") -> str:
    """Format nanosecond timestamp in GNU du --time-style formats."""
    sec = mtime_ns // 1_000_000_000
    nsec = mtime_ns % 1_000_000_000
    try:
        dt = datetime.datetime.fromtimestamp(sec).astimezone()
    except (OSError, OverflowError, ValueError):
        return "1970-01-01 00:00"

    if style == "iso":
        return dt.strftime("%Y-%m-%d")
    if style == "full-iso":
        tz = dt.strftime("%z")
        return f"{dt.strftime('%Y-%m-%d %H:%M:%S')}.{nsec:09d} {tz}"
    if style == "compact":
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    # default: long-iso
    return dt.strftime("%Y-%m-%d %H:%M")


def format_count(count: int) -> str:
    """Format integer item count with thousand separators."""
    return f"{count:,}"


def format_bar(ratio: float, width: int = 10, style: str = "hash") -> str:
    """Render a proportional ASCII/Unicode progress bar of given width."""
    clamped = max(0.0, min(1.0, ratio))
    if style == "half-block":
        # 2 steps per cell: ' ', '▌', '█'
        steps = int(round(clamped * width * 2))
        full = steps // 2
        half = steps % 2
        return ("█" * full) + ("▌" * half) + (" " * (width - full - half))
    if style == "eighth-block":
        blocks = " ▏▎▍▌▋▊▉█"
        steps = int(round(clamped * width * 8))
        full = steps // 8
        rem = steps % 8
        out = "█" * full
        if full < width:
            out += blocks[rem]
            out += " " * (width - full - 1)
        return out
    # default: classic ncdu hash style
    filled = int(round(clamped * width))
    return ("#" * filled) + (" " * (width - filled))


def mode_to_string(mode: int) -> str:
    """Convert st_mode to ls-style permission string (e.g. drwxr-xr-x)."""
    return stat.filemode(mode)


def normalize_path(path: str) -> str:
    """Return canonical real absolute path without trailing slash (except '/')."""
    real = os.path.realpath(path)
    if real != "/" and real.endswith("/"):
        real = real.rstrip("/")
    return real


def join_child_path(parent_path: str, child_name: str) -> str:
    """Join parent canonical path and child basename cleanly."""
    if parent_path == "/":
        return "/" + child_name
    return parent_path + "/" + child_name


def display_relpath(path: str, base_path: str, base_label: Optional[str] = None) -> str:
    """Display path relative to base_path with base_label prefix (like GNU du)."""
    label = base_label if base_label is not None else base_path
    if path == base_path:
        return label
    prefix = "/" if base_path == "/" else base_path + "/"
    if path.startswith(prefix):
        rel = path[len(prefix):]
        if label == "/":
            return "/" + rel
        if label.endswith("/"):
            return label + rel
        return label + "/" + rel
    return path
