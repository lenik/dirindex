# Copyright (C) 2026 Lenik <dirindex@bodz.net>
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Pure-Python layout geometry for Baobab Rings (Sunburst) and Squarified Treemap views."""

from __future__ import annotations

import colorsys
from dataclasses import dataclass
from typing import List, Optional, Sequence, Tuple

from .db import DirIndexDB, Entry

# Vibrant GNOME/Baobab-inspired base hue palette
_PALETTE = (
    "#3584e4",  # blue
    "#33d17a",  # green
    "#f6d32d",  # yellow
    "#ff7800",  # orange
    "#e01b24",  # red
    "#9141ac",  # purple
    "#2ec27e",  # emerald
    "#1c71d8",  # deep blue
    "#e66100",  # tangerine
    "#c061cb",  # orchid
    "#26a269",  # forest
    "#f5c211",  # gold
)


def _shade_hex(hex_color: str, depth: int) -> str:
    """Lighten a base palette color slightly for deeper rings/nested levels."""
    hex_color = hex_color.lstrip("#")
    r = int(hex_color[0:2], 16) / 255.0
    g = int(hex_color[2:4], 16) / 255.0
    b = int(hex_color[4:6], 16) / 255.0
    h, l, s = colorsys.rgb_to_hls(r, g, b)
    l = min(0.86, l + depth * 0.08)
    s = max(0.32, s - depth * 0.04)
    nr, ng, nb = colorsys.hls_to_rgb(h, l, s)
    return f"#{int(nr * 255):02x}{int(ng * 255):02x}{int(nb * 255):02x}"


@dataclass
class RingSlice:
    entry: Entry
    depth: int
    start_deg: float
    extent_deg: float
    r_inner: float
    r_outer: float
    color: str
    pct: float


@dataclass
class TreemapRect:
    entry: Entry
    x: float
    y: float
    w: float
    h: float
    color: str
    pct: float


def compute_rings_layout(
    db: DirIndexDB,
    root_entry: Entry,
    *,
    apparent_size: bool = False,
    max_depth: int = 4,
    inner_radius: float = 0.24,
    outer_radius: float = 0.96,
    min_extent_deg: float = 1.2,
) -> List[RingSlice]:
    """Compute concentric sunburst ring slices (normalized radii 0..1) for Baobab Rings view."""
    total = root_entry.total_apparent_size if apparent_size else root_entry.total_size
    if total <= 0 or not root_entry.is_dir:
        return []

    ring_width = (outer_radius - inner_radius) / max(1, max_depth)
    slices: List[RingSlice] = []

    def _metric(e: Entry) -> int:
        return e.total_apparent_size if apparent_size else e.total_size

    def _populate(parent: Entry, depth: int, start_deg: float, span_deg: float, base_color: Optional[str]) -> None:
        if depth > max_depth or span_deg < min_extent_deg:
            return
        kids = db.get_children(
            parent.id,
            sort_by="apparent" if apparent_size else "size",
            descending=True,
        )
        parent_val = _metric(parent)
        if parent_val <= 0 or not kids:
            return

        r_in = inner_radius + (depth - 1) * ring_width
        r_out = r_in + ring_width * 0.94
        cur_angle = start_deg

        for idx, child in enumerate(kids):
            val = _metric(child)
            if val <= 0:
                continue
            extent = span_deg * (val / parent_val)
            if extent < min_extent_deg:
                continue
            if depth == 1:
                col = _PALETTE[idx % len(_PALETTE)]
                next_base = col
            else:
                next_base = base_color or _PALETTE[idx % len(_PALETTE)]
                col = _shade_hex(next_base, depth - 1)

            pct = (val * 100.0) / total
            slices.append(
                RingSlice(
                    entry=child,
                    depth=depth,
                    start_deg=cur_angle,
                    extent_deg=extent,
                    r_inner=r_in,
                    r_outer=r_out,
                    color=col,
                    pct=pct,
                )
            )
            if child.is_dir and depth < max_depth:
                _populate(child, depth + 1, cur_angle, extent, next_base)
            cur_angle += extent

    _populate(root_entry, 1, 90.0, 360.0, None)
    return slices


def compute_treemap_layout(
    entries: Sequence[Entry],
    x: float,
    y: float,
    w: float,
    h: float,
    *,
    apparent_size: bool = False,
) -> List[TreemapRect]:
    """Compute a squarified treemap layout over `entries` inside rectangle (x, y, w, h)."""
    if w <= 1.0 or h <= 1.0 or not entries:
        return []

    def _val(e: Entry) -> float:
        return float(e.total_apparent_size if apparent_size else e.total_size)

    items = [e for e in entries if _val(e) > 0]
    items.sort(key=_val, reverse=True)
    total = sum(_val(e) for e in items)
    if total <= 0:
        return []

    area = w * h
    areas = [(_val(e) / total) * area for e in items]
    rects: List[TreemapRect] = []

    def worst_aspect(row_areas: List[float], side: float) -> float:
        if not row_areas or side <= 0:
            return float("inf")
        s = sum(row_areas)
        if s <= 0:
            return float("inf")
        rmax = max(row_areas)
        rmin = min(row_areas)
        s2 = s * s
        side2 = side * side
        return max((side2 * rmax) / s2, s2 / (side2 * rmin))

    idx = 0
    rx, ry, rw, rh = x, y, w, h
    n = len(items)
    while idx < n and rw > 0.5 and rh > 0.5:
        side = min(rw, rh)
        row_items: List[Tuple[int, Entry, float]] = [(idx, items[idx], areas[idx])]
        row_areas: List[float] = [areas[idx]]
        idx += 1

        while idx < n:
            cand = row_areas + [areas[idx]]
            if worst_aspect(cand, side) <= worst_aspect(row_areas, side):
                row_items.append((idx, items[idx], areas[idx]))
                row_areas.append(areas[idx])
                idx += 1
            else:
                break

        row_sum = sum(row_areas)
        if rw >= rh:
            strip_w = row_sum / rh if rh > 0 else 0.0
            cy = ry
            for orig_i, ent, a in row_items:
                ch = a / strip_w if strip_w > 0 else 0.0
                pct = (_val(ent) * 100.0) / total
                rects.append(
                    TreemapRect(
                        entry=ent,
                        x=rx,
                        y=cy,
                        w=strip_w,
                        h=ch,
                        color=_PALETTE[orig_i % len(_PALETTE)],
                        pct=pct,
                    )
                )
                cy += ch
            rx += strip_w
            rw = max(0.0, rw - strip_w)
        else:
            strip_h = row_sum / rw if rw > 0 else 0.0
            cx = rx
            for orig_i, ent, a in row_items:
                cw = a / strip_h if strip_h > 0 else 0.0
                pct = (_val(ent) * 100.0) / total
                rects.append(
                    TreemapRect(
                        entry=ent,
                        x=cx,
                        y=ry,
                        w=cw,
                        h=strip_h,
                        color=_PALETTE[orig_i % len(_PALETTE)],
                        pct=pct,
                    )
                )
                cx += cw
            ry += strip_h
            rh = max(0.0, rh - strip_h)

    return rects
