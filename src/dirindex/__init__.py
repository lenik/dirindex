# Copyright (C) 2026 Lenik <dirindex@bodz.net>
# SPDX-License-Identifier: AGPL-3.0-or-later

"""dirindex - Directory indexer with SQLite trigram search and disk usage tools."""

from __future__ import annotations

from pathlib import Path

__all__ = ["__version__", "get_version"]

_DEFAULT_VERSION = "0.1.0"


def get_version() -> str:
    """Return the package version string."""
    # Prefer version injected by Meson build or VERSION file in source tree.
    here = Path(__file__).resolve()
    for parent in (here.parent.parent.parent, here.parent.parent):
        vf = parent / "VERSION"
        if vf.is_file():
            try:
                text = vf.read_text(encoding="utf-8").strip()
                if text:
                    return text.lstrip("v")
            except OSError:
                pass
    return _DEFAULT_VERSION


__version__ = get_version()
