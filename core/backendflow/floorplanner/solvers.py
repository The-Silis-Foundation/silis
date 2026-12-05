"""Qt-free floorplan geometry solvers shared by SilisFPStudio and Silis SDK/MCP."""
from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Tuple


def compute_minimum_die_for_pads(
    num_pads: int,
    core_w: float,
    core_h: float,
    pad_margin: float = 250.0,
    min_pitch: float = 80.0,
) -> Tuple[float, float]:
    """Compute minimum (die_w, die_h) accommodating core + peripheral IO pad ring."""
    perim_needed = max(0, int(num_pads)) * float(min_pitch) + 4.0 * float(pad_margin)
    min_side = max(core_w + 2.0 * pad_margin, core_h + 2.0 * pad_margin)
    side_from_perim = perim_needed / 4.0
    die_w = max(min_side, core_w + 2.0 * pad_margin, side_from_perim)
    die_h = max(min_side, core_h + 2.0 * pad_margin, side_from_perim)
    return round(die_w, 3), round(die_h, 3)


def check_corner_collisions(
    pads: List[Tuple[float, float, float, float]],
    die_w: float,
    die_h: float,
    corner_width: float = 200.0,
    corner_height: float = 204.0,
) -> bool:
    """Return True if any pad box overlaps the 4 die corner keepouts."""
    corners = [
        (0.0, 0.0, corner_width, corner_height),
        (die_w - corner_width, 0.0, die_w, corner_height),
        (0.0, die_h - corner_height, corner_width, die_h),
        (die_w - corner_width, die_h - corner_height, die_w, die_h),
    ]
    for px1, py1, px2, py2 in pads:
        for cx1, cy1, cx2, cy2 in corners:
            if min(px2, cx2) > max(px1, cx1) and min(py2, cy2) > max(py1, cy1):
                return True
    return False


def compute_peripheral_macro_placement(
    macros: List[Dict[str, Any]],
    die_w: float = 1400.0,
    die_h: float = 1400.0,
    margins: Tuple[float, float, float, float] = (20.0, 20.0, 20.0, 20.0),
    macro_sizes: Optional[Dict[str, Tuple[float, float]]] = None,
    is_pad_mode: bool = False,
    existing_obstacles: Optional[List[Any]] = None,
    pdk_name: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Place macros inside the core cavity with site-aligned origins and halo clearance."""
    from pdkmanagers.pdk.manager import SSAForge
    site_cfg = SSAForge.get_site_config(pdk_name)
    _row_h = float(site_cfg["height"])
    _site_w = float(site_cfg["width"])
    ml, mb, mr, mt = margins
    cx1, cy1 = float(ml), float(mb)
    cx2, cy2 = float(die_w) - float(mr), float(die_h) - float(mt)

    obstacles: List[Tuple[float, float, float, float]] = []
    for obs in existing_obstacles or []:
        if hasattr(obs, "left"):
            obstacles.append((obs.left(), obs.top(), obs.right(), obs.bottom()))
        elif isinstance(obs, (list, tuple)) and len(obs) == 4:
            obstacles.append((float(obs[0]), float(obs[1]), float(obs[2]), float(obs[3])))

    if is_pad_mode and min(ml, mb, mr, mt) < 204.0:
        obstacles.extend([
            (0.0, 0.0, 200.0, 204.0),
            (die_w - 200.0, 0.0, die_w, 204.0),
            (0.0, die_h - 204.0, 200.0, die_h),
            (die_w - 200.0, die_h - 204.0, die_w, die_h),
        ])

    def _overlaps(ax1, ay1, ax2, ay2, bx1, by1, bx2, by2):
        return not (ax2 <= bx1 + 1e-6 or ax1 >= bx2 - 1e-6 or ay2 <= by1 + 1e-6 or ay1 >= by2 - 1e-6)

    placed: List[Dict[str, Any]] = []
    placed_boxes: List[Tuple[float, float, float, float]] = []

    for m in macros:
        master = str(m.get("master") or m.get("name") or m.get("cell") or "")
        mw, mh = (macro_sizes or {}).get(master, (float(m.get("w", 100.0)), float(m.get("h", 100.0))))
        halo = m.get("halo", [10.0, 10.0, 10.0, 10.0])
        hl, hb, hr, ht = [float(x) for x in halo] if len(halo) == 4 else [10.0, 10.0, 10.0, 10.0]

        found = None
        for orient, rw, rh in ((m.get("orient", "R0"), mw, mh), ("R90", mh, mw)):
            y = cy1 + hb
            while y + rh + ht <= cy2 + 1e-6:
                sy = round(round(y / _row_h) * _row_h, 3)
                if sy < cy1 + hb - 1e-6:
                    sy = round(sy + _row_h, 3)
                if sy + rh + ht > cy2 + 1e-6:
                    break
                x = cx1 + hl
                while x + rw + hr <= cx2 + 1e-6:
                    sx = round(round(x / _site_w) * _site_w, 3)
                    if sx < cx1 + hl - 1e-6:
                        sx = round(sx + _site_w, 3)
                    if sx + rw + hr > cx2 + 1e-6:
                        break
                    bx1, by1, bx2, by2 = sx - hl, sy - hb, sx + rw + hr, sy + rh + ht
                    if not any(_overlaps(bx1, by1, bx2, by2, ox1, oy1, ox2, oy2) for ox1, oy1, ox2, oy2 in obstacles) and \
                       not any(_overlaps(bx1, by1, bx2, by2, px1, py1, px2, py2) for px1, py1, px2, py2 in placed_boxes):
                        found = (sx, sy, rw, rh, orient, bx1, by1, bx2, by2)
                        break
                    x += 20.0
                if found:
                    break
                y += _row_h
            if found:
                break

        if not found:
            inst = m.get("inst_name") or master
            raise ValueError(
                f"Placement capacity overflow: macro '{inst}' ({mw}x{mh} um) cannot fit in core cavity "
                f"({cx2 - cx1:.1f}x{cy2 - cy1:.1f} um) without overlap."
            )
        sx, sy, rw, rh, orient, bx1, by1, bx2, by2 = found
        placed_boxes.append((bx1, by1, bx2, by2))
        placed.append({**m, "name": master, "w": rw, "h": rh, "x": sx, "y": sy, "orient": orient, "orientation": orient})
    return placed
