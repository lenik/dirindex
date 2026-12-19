# Copyright (C) 2026 Lenik <dirindex@bodz.net>
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Gettext internationalization helper."""

from __future__ import annotations

import builtins
import gettext
import locale
import os
from pathlib import Path

TEXT_DOMAIN = "dirindex"


def init_i18n(argv0: str = "dirindex") -> gettext.NullTranslations:
    """Initialize gettext translation domain and install _() into builtins."""
    try:
        locale.setlocale(locale.LC_ALL, "")
    except locale.Error:
        pass

    localedir = os.environ.get("DIRINDEX_LOCALEDIR")
    if not localedir and "/" in argv0:
        build_po = Path(argv0).resolve().parent / "po"
        if build_po.is_dir():
            localedir = str(build_po)

    trans = gettext.translation(TEXT_DOMAIN, localedir=localedir, fallback=True)
    trans.install()
    return trans


def _(message: str) -> str:
    """Translate message using installed gettext function if available."""
    fn = getattr(builtins, "_", None)
    if callable(fn) and fn is not _:
        return fn(message)
    return message
