# Copyright (C) 2026 Lenik <dirindex@bodz.net>
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Progress reporting for `dirindex update --progress`."""

from __future__ import annotations

import os
import shutil
import sys
import time
from typing import Any, Optional, TextIO


def _safe_text(s: str) -> str:
    """Make a path/string safe to write to a UTF-8 or locale stderr stream."""
    if s.isascii():
        return s
    try:
        s.encode("utf-8")
        return s
    except UnicodeEncodeError:
        return os.fsencode(s).decode("utf-8", errors="backslashreplace")


def _fmt_elapsed(seconds: float) -> str:
    s = int(seconds)
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


class ProgressReporter:
    """Writes a single live status line (TTY) or periodic lines (non-TTY) to stderr.

    The indexer calls `tick()` once per visited directory; the reporter throttles
    output itself so the hot path only does a monotonic clock read.
    """

    def __init__(
        self,
        stream: Optional[TextIO] = None,
        *,
        label: str = "update",
        tty_interval: float = 0.1,
        pipe_interval: float = 5.0,
    ) -> None:
        self.stream = stream if stream is not None else sys.stderr
        self.label = label
        self.is_tty = bool(getattr(self.stream, "isatty", lambda: False)())
        self.interval = tty_interval if self.is_tty else pipe_interval
        self.t0 = time.monotonic()
        self.last_draw = 0.0
        self.dirs = 0
        self.drawn = False  # a live line is currently on screen

    def tick(self, stats: Any, path: str) -> None:
        self.dirs += 1
        now = time.monotonic()
        if now - self.last_draw < self.interval:
            return
        self.last_draw = now
        self._draw(stats, path, now - self.t0)

    def phase(self, message: str) -> None:
        """Immediately display a phase message (e.g. loading cache, adopting root)."""
        elapsed = _fmt_elapsed(time.monotonic() - self.t0)
        line = f"{self.label}: {_safe_text(message)} ({elapsed})"
        if self.is_tty:
            width = shutil.get_terminal_size((80, 24)).columns
            self.stream.write(f"\r\033[K{line[: width - 1]}")
            self.stream.flush()
            self.drawn = True
        else:
            self.stream.write(f"{line}\n")
            self.stream.flush()
        self.last_draw = time.monotonic()

    def _summary(self, stats: Any, elapsed: float) -> str:
        return (
            f"{self.label}: {self.dirs:,} dirs, "
            f"+{stats.added:,} ~{stats.updated:,} -{stats.deleted:,}, "
            f"{stats.files_unchanged:,} unchanged, "
            f"{stats.errors:,} errors, {_fmt_elapsed(elapsed)}"
        )

    def _draw(self, stats: Any, path: str, elapsed: float) -> None:
        head = self._summary(stats, elapsed)
        safe_path = _safe_text(path)
        if self.is_tty:
            width = shutil.get_terminal_size((80, 24)).columns
            room = max(0, width - len(head) - 4)
            tail = safe_path if len(safe_path) <= room else "..." + safe_path[-max(0, room - 3):]
            line = f"{head}  {tail}" if room > 0 else head[: width - 1]
            # \r returns to column 0, \033[K clears the rest of the line.
            self.stream.write(f"\r\033[K{line[: width - 1]}")
            self.stream.flush()
            self.drawn = True
        else:
            self.stream.write(f"{head}  {safe_path}\n")
            self.stream.flush()

    def finish(self) -> None:
        """Clear the live line so the following normal output starts clean."""
        if self.is_tty and self.drawn:
            self.stream.write("\r\033[K")
            self.stream.flush()
            self.drawn = False
