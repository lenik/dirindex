# Copyright (C) 2026 Lenik <dirindex@bodz.net>
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Compact delta-varint + zlib serialization for per-directory child file lists."""

from __future__ import annotations

import zlib
from typing import Iterable, List, NamedTuple, Optional, Sequence, Tuple

_CODEC_RAW = 0
_CODEC_ZLIB = 1
_ZLIB_LEVEL = 3

# Default mode seed for delta encoding (regular file 0644)
_DEFAULT_FILE_MODE = 0o100644


class FileRecord(NamedTuple):
    """Compact metadata for one non-directory entry stored inside a directory's files_blob."""

    name: str
    ftype: int
    mode: int
    uid: int
    gid: int
    dev: int
    ino: int
    nlink: int
    size: int
    apparent_size: int
    mtime_ns: int
    ctime_ns: int


def synthetic_file_id(dir_id: int, index: int) -> int:
    """Return a deterministic negative Entry.id for the index-th file in `dir_id`."""
    return -((dir_id << 24) | (index + 1))


def _put_uvarint(buf: bytearray, n: int) -> None:
    if n < 0:
        n = 0
    while n >= 0x80:
        buf.append((n & 0x7F) | 0x80)
        n >>= 7
    buf.append(n)


def _put_svarint(buf: bytearray, n: int) -> None:
    u = (n << 1) if n >= 0 else ((-n << 1) - 1)
    while u >= 0x80:
        buf.append((u & 0x7F) | 0x80)
        u >>= 7
    buf.append(u)


def _get_uvarint(data: memoryview, pos: int) -> Tuple[int, int]:
    val = 0
    shift = 0
    while True:
        b = data[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if b < 0x80:
            return val, pos
        shift += 7


def _get_svarint(data: memoryview, pos: int) -> Tuple[int, int]:
    u, pos = _get_uvarint(data, pos)
    val = -(u >> 1) - 1 if (u & 1) else (u >> 1)
    return val, pos


def _decompress_blob(blob: bytes) -> memoryview:
    if not blob:
        return memoryview(b"")
    codec = blob[0]
    body = blob[1:]
    if codec == _CODEC_RAW:
        return memoryview(body)
    if codec == _CODEC_ZLIB:
        return memoryview(zlib.decompress(body))
    raise ValueError(f"Unsupported files_blob codec: {codec}")


def pack_files_blob(
    dir_uid: int,
    dir_gid: int,
    dir_dev: int,
    dir_mtime_ns: int,
    files: Sequence[FileRecord],
) -> Optional[bytes]:
    """Serialize a directory's child files into a compact compressed BLOB (or None if empty)."""
    if not files:
        return None

    ordered = sorted(files, key=lambda f: f.name)
    buf = bytearray()
    _put_uvarint(buf, len(ordered))

    # Store all filenames contiguously at the front for better compression & fast name-only reads.
    names_bytes = "\0".join(f.name for f in ordered).encode("utf-8")
    _put_uvarint(buf, len(names_bytes))
    buf.extend(names_bytes)

    p_mode = _DEFAULT_FILE_MODE
    p_uid = dir_uid
    p_gid = dir_gid
    p_dev = dir_dev
    p_ino = 0
    p_mtime = dir_mtime_ns

    for f in ordered:
        _put_uvarint(buf, f.ftype)
        _put_svarint(buf, f.mode - p_mode)
        p_mode = f.mode
        _put_svarint(buf, f.uid - p_uid)
        p_uid = f.uid
        _put_svarint(buf, f.gid - p_gid)
        p_gid = f.gid
        _put_svarint(buf, f.dev - p_dev)
        p_dev = f.dev
        _put_svarint(buf, f.ino - p_ino)
        p_ino = f.ino
        _put_uvarint(buf, f.nlink)
        _put_uvarint(buf, f.size)
        _put_svarint(buf, f.apparent_size - f.size)
        _put_svarint(buf, f.mtime_ns - p_mtime)
        p_mtime = f.mtime_ns
        _put_svarint(buf, f.ctime_ns - f.mtime_ns)

    raw = bytes(buf)
    if len(raw) >= 48:
        comp = zlib.compress(raw, _ZLIB_LEVEL)
        if len(comp) < len(raw):
            return bytes((_CODEC_ZLIB,)) + comp
    return bytes((_CODEC_RAW,)) + raw


def unpack_file_names(blob: Optional[bytes]) -> List[str]:
    """Fast path: decode only the filenames from a files_blob without decoding stat integers."""
    if not blob:
        return []
    mv = _decompress_blob(blob)
    if not mv:
        return []
    count, pos = _get_uvarint(mv, 0)
    if count == 0:
        return []
    names_len, pos = _get_uvarint(mv, pos)
    names_raw = bytes(mv[pos : pos + names_len]).decode("utf-8")
    return names_raw.split("\0")


def unpack_files_blob(
    dir_uid: int,
    dir_gid: int,
    dir_dev: int,
    dir_mtime_ns: int,
    blob: Optional[bytes],
) -> List[FileRecord]:
    """Decode all FileRecord entries from a directory's files_blob."""
    if not blob:
        return []
    mv = _decompress_blob(blob)
    if not mv:
        return []
    count, pos = _get_uvarint(mv, 0)
    if count == 0:
        return []
    names_len, pos = _get_uvarint(mv, pos)
    names = bytes(mv[pos : pos + names_len]).decode("utf-8").split("\0")
    pos += names_len

    p_mode = _DEFAULT_FILE_MODE
    p_uid = dir_uid
    p_gid = dir_gid
    p_dev = dir_dev
    p_ino = 0
    p_mtime = dir_mtime_ns

    out: List[FileRecord] = []
    for i in range(count):
        ftype, pos = _get_uvarint(mv, pos)
        d_mode, pos = _get_svarint(mv, pos)
        p_mode += d_mode
        d_uid, pos = _get_svarint(mv, pos)
        p_uid += d_uid
        d_gid, pos = _get_svarint(mv, pos)
        p_gid += d_gid
        d_dev, pos = _get_svarint(mv, pos)
        p_dev += d_dev
        d_ino, pos = _get_svarint(mv, pos)
        p_ino += d_ino
        nlink, pos = _get_uvarint(mv, pos)
        size, pos = _get_uvarint(mv, pos)
        d_app, pos = _get_svarint(mv, pos)
        apparent_size = size + d_app
        d_mtime, pos = _get_svarint(mv, pos)
        p_mtime += d_mtime
        d_ctime, pos = _get_svarint(mv, pos)
        ctime_ns = p_mtime + d_ctime

        out.append(
            FileRecord(
                name=names[i],
                ftype=ftype,
                mode=p_mode,
                uid=p_uid,
                gid=p_gid,
                dev=p_dev,
                ino=p_ino,
                nlink=nlink,
                size=size,
                apparent_size=apparent_size,
                mtime_ns=p_mtime,
                ctime_ns=ctime_ns,
            )
        )
    return out


def build_dir_fts_text(dir_path: str, files_blob: Optional[bytes]) -> str:
    """Build the directory-level FTS5 text document from `dir_path` and its child filenames."""
    names = unpack_file_names(files_blob)
    if not names:
        return dir_path
    return dir_path + "\n" + "\n".join(names)


def build_dir_fts_text_from_names(dir_path: str, file_names: Iterable[str]) -> str:
    """Build the directory-level FTS5 text document directly from an iterable of filenames."""
    names = sorted(file_names)
    if not names:
        return dir_path
    return dir_path + "\n" + "\n".join(names)
