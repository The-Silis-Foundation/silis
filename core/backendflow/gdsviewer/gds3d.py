"""
silis/core/backendflow/gdsviewer/gds3d.py
Native Qt6 + OpenGL 3.3 Core Instanced 3D IC Layout Viewer
with non-blocking async loading, hierarchical vectorized NumPy GDS extraction,
binary NPZ OpenDB transfer, spatial tiling, frustum culling, and LOD.
"""

import glob
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import warnings

import numpy as np
from PyQt6 import sip
from PyQt6.QtCore import Qt, QThread, pyqtSignal
from PyQt6.QtGui import QFontDatabase
from PyQt6.QtWidgets import (
    QFileDialog, QHBoxLayout, QLabel, QListWidget, QListWidgetItem,
    QPushButton, QSlider, QSplitter, QTabWidget, QVBoxLayout, QWidget,
)

_GDSVIEWER_DIR = os.path.dirname(os.path.abspath(__file__))
if _GDSVIEWER_DIR not in sys.path:
    sys.path.insert(0, _GDSVIEWER_DIR)

try:
    import silis_gds3d_viewer
except ImportError:
    silis_gds3d_viewer = None

# Standard Sky130 / ASIC physical stack: (z_min, z_max, r, g, b, a)
_LAYER_STACK = {
    "diff":  (0.0,  0.3,  0.25, 0.72, 0.42, 0.90),
    "poly":  (0.3,  0.65, 0.85, 0.25, 0.25, 0.95),
    "licon": (0.60, 0.70, 0.75, 0.75, 0.75, 0.95),
    "li1":   (0.70, 0.82, 0.90, 0.55, 0.20, 0.92),
    "mcon":  (0.82, 1.15, 0.80, 0.80, 0.80, 0.95),
    "met1":  (1.15, 1.51, 0.24, 0.54, 0.95, 0.90),
    "via":   (2.3,  2.8,  0.85, 0.85, 0.85, 0.95),
    "met2":  (2.8,  3.4,  0.92, 0.36, 0.66, 0.90),
    "via2":  (3.4,  4.0,  0.85, 0.85, 0.85, 0.95),
    "met3":  (4.0,  4.8,  0.22, 0.80, 0.75, 0.90),
    "via3":  (4.8,  5.5,  0.85, 0.85, 0.85, 0.95),
    "met4":  (5.5,  6.5,  0.94, 0.78, 0.24, 0.90),
    "via4":  (6.5,  7.4,  0.85, 0.85, 0.85, 0.95),
    "met5":  (7.4,  9.0,  0.66, 0.44, 0.94, 0.90),
    "vias":  (2.3,  7.4,  0.85, 0.85, 0.85, 0.90),
}

_SKY130_GDS_MAP = {
    (65, 20): "diff",
    (66, 20): "poly",
    (66, 44): "licon",
    (67, 20): "li1",
    (67, 44): "mcon",
    (68, 20): "met1",
    (68, 44): "via",
    (69, 20): "met2",
    (69, 44): "via2",
    (70, 20): "met3",
    (70, 44): "via3",
    (71, 20): "met4",
    (71, 44): "via4",
    (72, 20): "met5",
}


def _transform_boxes_affine(boxes: np.ndarray, origin, rotation: float, x_reflection: bool, mag: float) -> np.ndarray:
    """Applies a 2D GDS reference transform to an (N, 4) float32 [x, y, w, h] array."""
    if len(boxes) == 0:
        return boxes
    x0 = boxes[:, 0]
    y0 = boxes[:, 1]
    x1 = x0 + boxes[:, 2]
    y1 = y0 + boxes[:, 3]
    if x_reflection:
        y0, y1 = -y1, -y0
    if mag != 1.0:
        x0 = x0 * mag
        x1 = x1 * mag
        y0 = y0 * mag
        y1 = y1 * mag

    ox = float(origin[0])
    oy = float(origin[1])

    # Fast exact orthogonal quadrant path avoids trig & 4-corner broadcasts
    rot_norm = rotation % (2.0 * math.pi)
    q = round(rot_norm / (0.5 * math.pi)) % 4
    if abs(rot_norm - q * 0.5 * math.pi) < 1e-4:
        if q == 0:
            nx0, ny0, nx1, ny1 = x0, y0, x1, y1
        elif q == 1:
            nx0, ny0, nx1, ny1 = -y1, x0, -y0, x1
        elif q == 2:
            nx0, ny0, nx1, ny1 = -x1, -y1, -x0, -y0
        else:
            nx0, ny0, nx1, ny1 = y0, -x1, y1, -x0
    else:
        c = math.cos(rotation)
        s = math.sin(rotation)
        cx = np.stack([x0, x1, x1, x0], axis=1)
        cy = np.stack([y0, y0, y1, y1], axis=1)
        rx = c * cx - s * cy
        ry = s * cx + c * cy
        nx0, nx1 = rx.min(axis=1), rx.max(axis=1)
        ny0, ny1 = ry.min(axis=1), ry.max(axis=1)

    out = np.empty_like(boxes)
    out[:, 0] = nx0 + ox
    out[:, 1] = ny0 + oy
    out[:, 2] = nx1 - nx0
    out[:, 3] = ny1 - ny0
    return out


def _cell_local_boxes(cell) -> dict:
    """Extracts direct local polygons and paths (excluding child refs) keyed by layer name as (K, 4) float32."""
    by_layer_lists = {}
    for (gd_layer, gd_dt), lname in _SKY130_GDS_MAP.items():
        polys = cell.get_polygons(depth=0, layer=gd_layer, datatype=gd_dt)
        if polys:
            by_layer_lists.setdefault(lname, []).extend(polys)

    # Standard cells in Sky130 GDS frequently store VPWR/VGND met1 & li1 power rails as FlexPath objects.
    for path in cell.paths:
        for p in path.to_polygons():
            lname = _SKY130_GDS_MAP.get((p.layer, p.datatype))
            if lname:
                by_layer_lists.setdefault(lname, []).append(p)

    by_layer = {}
    for lname, polys in by_layer_lists.items():
        arr = np.empty((len(polys), 4), dtype=np.float32)
        valid = 0
        for p in polys:
            pts = p.points
            if len(pts) == 0:
                continue
            xmin = float(pts[:, 0].min())
            ymin = float(pts[:, 1].min())
            xmax = float(pts[:, 0].max())
            ymax = float(pts[:, 1].max())
            w = xmax - xmin
            h = ymax - ymin
            if w > 0.0 and h > 0.0:
                arr[valid, 0] = xmin
                arr[valid, 1] = ymin
                arr[valid, 2] = w
                arr[valid, 3] = h
                valid += 1
        if valid > 0:
            by_layer[lname] = arr[:valid]
    return by_layer


def extract_gds_layers_numpy(path: str):
    """
    Hierarchically extracts a GDSII file into per-layer packed (N, 4) float32 [x, y, w, h]
    NumPy arrays by caching unique cell masters once and vectorizing reference placements.
    """
    import gdstk

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        lib = gdstk.read_gds(path)
    tops = lib.top_level()
    if not tops:
        return {}, None
    top = tops[0]

    # Cache cell local geometries once per unique cell master
    local_cache = {}

    def get_local(c):
        cid = id(c)
        res = local_cache.get(cid)
        if res is None:
            res = _cell_local_boxes(c)
            local_cache[cid] = res
        return res

    # Cache flattened subtrees only for small/medium reusable cells (saves O(instances) work)
    flat_cache = {}
    _MAX_CACHE_CELL_SHAPES = 8192

    def gather_cell(c, out_buckets: dict):
        cid = id(c)
        cached = flat_cache.get(cid)
        if cached is not None:
            for lname, arr in cached.items():
                out_buckets.setdefault(lname, []).append(arr)
            return

        # Extract into cell-local lists if candidate for subtree memoization
        can_cache = (c is not top)
        sub = {}
        for lname, arr in get_local(c).items():
            sub.setdefault(lname, []).append(arr)

        for ref in c.references:
            child = ref.cell
            if child is None:
                continue
            child_buckets = {}
            gather_cell(child, child_buckets)
            if not child_buckets:
                continue

            rep = ref.repetition
            offsets = rep.get_offsets() if (rep and rep.size > 1) else [(0.0, 0.0)]
            ox0, oy0 = float(ref.origin[0]), float(ref.origin[1])
            rot = float(ref.rotation)
            xref = bool(ref.x_reflection)
            mag = float(ref.magnification)

            for lname, parts in child_buckets.items():
                base_arr = parts[0] if len(parts) == 1 else np.concatenate(parts, axis=0)
                if len(base_arr) == 0:
                    continue
                if len(offsets) == 1:
                    sub.setdefault(lname, []).append(
                        _transform_boxes_affine(base_arr, (ox0, oy0), rot, xref, mag)
                    )
                else:
                    # Transform once at origin (0,0), then broadcast-translate across repetition array
                    t0 = _transform_boxes_affine(base_arr, (ox0, oy0), rot, xref, mag)
                    off_np = np.asarray(offsets, dtype=np.float32)
                    tiled = np.repeat(t0[None, :, :], len(off_np), axis=0)
                    tiled[:, :, 0] += off_np[:, 0:1]
                    tiled[:, :, 1] += off_np[:, 1:2]
                    sub.setdefault(lname, []).append(tiled.reshape(-1, 4))

        total_boxes = sum(len(a) for plist in sub.values() for a in plist)
        if can_cache and total_boxes <= _MAX_CACHE_CELL_SHAPES:
            merged = {
                ln: (pl[0] if len(pl) == 1 else np.concatenate(pl, axis=0))
                for ln, pl in sub.items()
                if pl
            }
            flat_cache[cid] = merged
            for lname, arr in merged.items():
                out_buckets.setdefault(lname, []).append(arr)
        else:
            for lname, plist in sub.items():
                out_buckets.setdefault(lname, []).extend(plist)

    die_bounds = None
    for poly in top.get_polygons(depth=0):
        if (poly.layer, poly.datatype) in ((235, 4), (235, 0)):
            pts = poly.points
            if len(pts) > 0:
                x1, y1 = float(pts[:, 0].min()), float(pts[:, 1].min())
                x2, y2 = float(pts[:, 0].max()), float(pts[:, 1].max())
                if die_bounds is None:
                    die_bounds = (x1, y1, x2, y2)
                else:
                    die_bounds = (
                        min(die_bounds[0], x1), min(die_bounds[1], y1),
                        max(die_bounds[2], x2), max(die_bounds[3], y2),
                    )

    buckets = {}
    gather_cell(top, buckets)

    layers = {}
    min_x, min_y = 1e12, 1e12
    max_x, max_y = -1e12, -1e12
    for lname, plist in buckets.items():
        if not plist:
            continue
        arr = np.ascontiguousarray(plist[0] if len(plist) == 1 else np.concatenate(plist, axis=0), dtype=np.float32)
        if len(arr) == 0:
            continue
        layers[lname] = arr
        min_x = min(min_x, float(arr[:, 0].min()))
        min_y = min(min_y, float(arr[:, 1].min()))
        max_x = max(max_x, float((arr[:, 0] + arr[:, 2]).max()))
        max_y = max(max_y, float((arr[:, 1] + arr[:, 3]).max()))

    if not layers:
        return {}, die_bounds
    return layers, die_bounds or (min_x, min_y, max_x, max_y)


def _resolve_openroad_bin() -> str:
    found = shutil.which("openroad")
    if found:
        return found
    silis_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    for cand in [
        os.path.join(silis_root, "third-party", "bin", "openroad"),
        os.path.join(silis_root, "bin", "openroad"),
    ]:
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return "openroad"


def _gds_top_has_geometry(gds_path: str) -> bool:
    """Returns True if top cell contains direct polygons or paths (e.g. merged PDN/routes)."""
    try:
        import gdstk
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            lib = gdstk.read_gds(gds_path)
        tops = lib.top_level()
        if not tops:
            return False
        top = tops[0]
        return (len(top.polygons) > 0 or len(top.paths) > 0)
    except Exception:
        return True


def _load_layout_resolved(path: str, fallback_def: str = ""):
    """Loads GDS or DEF cleanly without mixing two designs; falls back to project DEF if GDS lacks top-level PDN or is older."""
    low = path.lower()
    if low.endswith(".def"):
        layers, bounds = extract_def_layers_numpy(path)
        return layers, bounds, os.path.basename(path), ""

    if fallback_def and os.path.isfile(fallback_def):
        def_newer = os.path.getmtime(fallback_def) > os.path.getmtime(path) + 2.0
        if def_newer or not _gds_top_has_geometry(path):
            layers, bounds = extract_def_layers_numpy(fallback_def)
            if layers:
                return layers, bounds, os.path.basename(fallback_def), "PDN+Routes from DEF"

    layers, bounds = extract_gds_layers_numpy(path)
    note = ""
    if layers and not _gds_top_has_geometry(path):
        note = "cell-only GDS (no top-level PDN/routes)"
    return layers, bounds, os.path.basename(path), note


def extract_def_layers_numpy(def_path: str):
    """Extracts 3D multi-layer physical geometry from a DEF file via OpenDB binary NPZ."""
    abs_def = os.path.abspath(def_path)
    proj_dir = os.path.dirname(abs_def)
    if os.path.basename(proj_dir) == "results":
        proj_dir = os.path.dirname(proj_dir)

    home_dir = os.path.expanduser("~")
    silis_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    pdk_base = os.environ.get("PDK_ROOT", os.path.join(home_dir, ".silis", "pdks"))
    if not os.path.isdir(pdk_base):
        bundled_pdk = os.path.join(silis_root, "core", "third-party", "pdks")
        if os.path.isdir(bundled_pdk):
            pdk_base = bundled_pdk

    with tempfile.NamedTemporaryFile(suffix=".npz", delete=False) as tf:
        npz_path = tf.name

    py_script = f"""
import os, sys, json, glob
import numpy as np
import openroad as ord
import odb

db = ord.get_db()
pdk_base = {json.dumps(pdk_base)}
tlef = ""
sc_lef = ""
extra_lefs = []
try:
    from pdkmanagers.pdk.manager import SSAForge
    from core.sdk.opendb_bridge import OpenDBBridge
    _det_pdk = OpenDBBridge.detect_pdk_from_def(os.path.join({json.dumps(proj_dir)}, "results", "temp.def")) if os.path.isfile(os.path.join({json.dumps(proj_dir)}, "results", "temp.def")) else SSAForge.DEFAULT_PDK
    _pp = SSAForge.get_pdk_paths(_det_pdk)
    tlef = _pp.get("tech_lef", "")
    sc_lef = _pp.get("std_cell_lef", "")
    extra_lefs = list(_pp.get("extra_lefs", []))
except Exception:
    pass

try:
    if tlef and os.path.isfile(tlef):
        odb.read_lef(db, tlef)
    if sc_lef and os.path.isfile(sc_lef):
        lib = odb.read_lef(db, sc_lef)
        try:
            _pad_cfg = SSAForge.get_padring_config(_det_pdk)
            _dbu_f = int(SSAForge.get_grid_config(_det_pdk)["dbu_per_micron"])
            if _pad_cfg:
                s1 = odb.dbSite_create(lib, _pad_cfg["site_name"]); s1.setWidth(int(round(float(_pad_cfg["site_w"]) * _dbu_f))); s1.setHeight(int(round(float(_pad_cfg["site_h"]) * _dbu_f)))
                s2 = odb.dbSite_create(lib, _pad_cfg["corner_site_name"]); s2.setWidth(int(round(float(_pad_cfg["corner_w"]) * _dbu_f))); s2.setHeight(int(round(float(_pad_cfg["corner_h"]) * _dbu_f)))
        except Exception:
            pass
except Exception:
    pass

proj_dir = {json.dumps(proj_dir)}
for sdir in [os.path.join(proj_dir, "source"), os.path.join(proj_dir, "rtl"), os.path.join(proj_dir, "constr"), proj_dir]:
    extra_lefs.extend(glob.glob(os.path.join(sdir, "*.lef")))

for f in extra_lefs:
    if os.path.isfile(f):
        try:
            odb.read_lef(db, f)
        except Exception:
            pass

tech = db.getTech()
chip = odb.read_def(tech, {json.dumps(abs_def)})
block = chip.getBlock() if chip else None
if not block:
    sys.exit(0)

inv_dbu = 1.0 / float(tech.getDbUnitsPerMicron())
die_box = block.getDieArea()
bounds = np.array([die_box.xMin() * inv_dbu, die_box.yMin() * inv_dbu, die_box.xMax() * inv_dbu, die_box.yMax() * inv_dbu], dtype=np.float32)

_LAYER_ALIAS = {{
    "li1": "li1", "li": "li1",
    "met1": "met1", "m1": "met1", "metal1": "met1",
    "mcon": "mcon", "via": "via", "via1": "via", "via12": "via",
    "met2": "met2", "m2": "met2", "metal2": "met2",
    "via2": "via2", "via23": "via2",
    "met3": "met3", "m3": "met3", "metal3": "met3",
    "via3": "via3", "via34": "via3",
    "met4": "met4", "m4": "met4", "metal4": "met4",
    "via4": "via4", "via45": "via4",
    "met5": "met5", "m5": "met5", "metal5": "met5",
}}
layers = {{k: [] for k in ("diff", "poly", "licon", "li1", "mcon", "met1", "via", "met2", "via2", "met3", "via3", "met4", "via4", "met5")}}

def add_box(lname, x1, y1, x2, y2):
    if x2 <= x1 or y2 <= y1 or not lname:
        return
    layers[lname].append((x1 * inv_dbu, y1 * inv_dbu, (x2 - x1) * inv_dbu, (y2 - y1) * inv_dbu))

for inst in block.getInsts():
    m = inst.getMaster()
    if not m:
        continue
    mname = m.getName().lower()
    if "decap" in mname or "fill" in mname:
        continue
    bb = inst.getBBox()
    x1, y1, x2, y2 = bb.xMin(), bb.yMin(), bb.xMax(), bb.yMax()
    if m.isBlock() or m.isPad():
        add_box("diff", x1, y1, x2, y2)
        add_box("poly", x1, y1, x2, y2)
        add_box("met1", x1, y1, x2, y2)
    elif ("tap" in mname or "power_switch" in mname or "lsbuf" in mname or "isowell" in mname or "diode" in mname):
        add_box("poly", x1, y1, x2, y2)
    else:
        add_box("diff", x1, y1, x2, y2)

for bt in block.getBTerms():
    for bp in bt.getBPins():
        for b in bp.getBoxes():
            tl = b.getTechLayer()
            ln = _LAYER_ALIAS.get(tl.getName().lower() if tl else "", "met3")
            add_box(ln, b.xMin(), b.yMin(), b.xMax(), b.yMax())

dec = odb.dbWireDecoder()
dbu = float(tech.getDbUnitsPerMicron())
for net in block.getNets():
    for sw in net.getSWires():
        for box in sw.getWires():
            tl = box.getTechLayer()
            if tl:
                ln = _LAYER_ALIAS.get(tl.getName().lower(), "")
                if ln:
                    add_box(ln, box.xMin(), box.yMin(), box.xMax(), box.yMax())
            else:
                via = box.getBlockVia() or box.getTechVia()
                if via:
                    cx = 0.5 * (box.xMin() + box.xMax())
                    cy = 0.5 * (box.yMin() + box.yMax())
                    for vb in via.getBoxes():
                        vtl = vb.getTechLayer()
                        ln = _LAYER_ALIAS.get(vtl.getName().lower() if vtl else "", "via")
                        add_box(ln, cx + vb.xMin(), cy + vb.yMin(), cx + vb.xMax(), cy + vb.yMax())

    w = net.getWire()
    if not w:
        continue
    dec.begin(w)
    pts = []
    cur_layer = None
    prev_pt = None
    while True:
        op = dec.next()
        if op == odb.dbWireDecoder.END_DECODE:
            break
        elif op in (odb.dbWireDecoder.PATH, odb.dbWireDecoder.SHORT, odb.dbWireDecoder.VWIRE):
            cur_layer = dec.getLayer()
            prev_pt = None
        elif op == odb.dbWireDecoder.JUNCTION:
            jid = dec.getJunctionValue()
            if 0 <= jid < len(pts):
                prev_pt = pts[jid]
        elif op in (odb.dbWireDecoder.POINT, odb.dbWireDecoder.POINT_EXT):
            pt = dec.getPoint() if op == odb.dbWireDecoder.POINT else dec.getPoint_ext()
            x, y = pt[0], pt[1]
            ext = pt[2] if (op == odb.dbWireDecoder.POINT_EXT and len(pt) > 2) else 0
            pts.append((x, y))
            if prev_pt is not None and cur_layer is not None:
                ln = _LAYER_ALIAS.get(cur_layer.getName().lower(), "")
                if ln:
                    hw = max(int(cur_layer.getWidth() // 2), int(0.07 * dbu))
                    px, py = prev_pt
                    x1, x2 = (px, x) if px <= x else (x, px)
                    y1, y2 = (py, y) if py <= y else (y, py)
                    add_box(ln, x1 - hw - abs(ext), y1 - hw - abs(ext), x2 + hw + abs(ext), y2 + hw + abs(ext))
            prev_pt = (x, y)
        elif op in (odb.dbWireDecoder.TECH_VIA, odb.dbWireDecoder.VIA):
            via = dec.getTechVia() if op == odb.dbWireDecoder.TECH_VIA else dec.getVia()
            if via and prev_pt is not None:
                px, py = prev_pt
                for vb in via.getBoxes():
                    vtl = vb.getTechLayer()
                    ln = _LAYER_ALIAS.get(vtl.getName().lower() if vtl else "", "via")
                    add_box(ln, px + vb.xMin(), py + vb.yMin(), px + vb.xMax(), py + vb.yMax())
        elif op == odb.dbWireDecoder.RECT:
            pass

payload = {{"__bounds__": bounds}}
for k, v in layers.items():
    if v:
        payload[k] = np.asarray(v, dtype=np.float32)
np.savez({json.dumps(npz_path)}, **payload)
print("___SILIS_GDS3D_NPZ_OK___")
"""
    try:
        proc = subprocess.run(
            [_resolve_openroad_bin(), "-exit", "-python", "-c", py_script],
            capture_output=True, text=True, timeout=120,
        )
        if "___SILIS_GDS3D_NPZ_OK___" in proc.stdout and os.path.isfile(npz_path):
            with np.load(npz_path) as data:
                b = data["__bounds__"] if "__bounds__" in data else None
                bounds = (float(b[0]), float(b[1]), float(b[2]), float(b[3])) if b is not None else None
                layers = {
                    k: np.ascontiguousarray(data[k], dtype=np.float32)
                    for k in data.files if k != "__bounds__" and len(data[k]) > 0
                }
            return layers, bounds
        note = (proc.stderr or proc.stdout).strip()[:300]
        if note:
            print(f"[GDS3D] OpenDB DEF load note: {note}")
    finally:
        try:
            if os.path.isfile(npz_path):
                os.remove(npz_path)
        except Exception:
            pass
    return {}, None


class _GeometryLoadWorker(QThread):
    loaded = pyqtSignal(int, object, object, str, str)
    failed = pyqtSignal(int, str)

    def __init__(self, seq: int, path: str, fallback_def: str = "", parent=None):
        super().__init__(parent)
        self.seq = seq
        self.path = path
        self.fallback_def = fallback_def

    def run(self):
        try:
            layers, bounds, fname, note = _load_layout_resolved(self.path, self.fallback_def)
            self.loaded.emit(self.seq, layers, bounds, fname, note)
        except Exception as e:
            self.failed.emit(self.seq, str(e))


class GDS3DPort(QWidget):
    """Native Qt6 OpenGL 3.3 Core Instanced 3D IC Layout Viewer."""

    def __init__(self, parent_ide=None):
        super().__init__(parent_ide)
        self.ide = parent_ide
        self.core = None
        self.native_widget = None
        self._load_seq = 0
        self._worker = None
        self._retired_workers = []

        root_lay = QVBoxLayout(self)
        root_lay.setContentsMargins(0, 0, 0, 0)
        root_lay.setSpacing(4)

        # Native Qt6 control bar
        bar = QWidget(self)
        h_lay = QHBoxLayout(bar)
        h_lay.setContentsMargins(8, 4, 8, 4)
        h_lay.setSpacing(6)

        h_lay.addWidget(QLabel("Silis 3D Silicon Viewer"))
        self.lbl_status = QLabel("Idle")
        mono = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
        mono.setPointSize(9)
        self.lbl_status.setFont(mono)
        h_lay.addWidget(self.lbl_status)
        h_lay.addStretch()

        for preset, label in [("iso", "Iso"), ("top", "Top"), ("front", "Front")]:
            btn = QPushButton(label, bar)
            btn.clicked.connect(lambda _=False, p=preset: self._set_preset(p))
            h_lay.addWidget(btn)

        btn_fit = QPushButton("Fit", bar)
        btn_fit.clicked.connect(self._fit_view)
        h_lay.addWidget(btn_fit)

        self.btn_xray = QPushButton("X-Ray", bar)
        self.btn_xray.setCheckable(True)
        self.btn_xray.setChecked(False)
        self.btn_xray.toggled.connect(self._on_xray_toggled)
        h_lay.addWidget(self.btn_xray)

        h_lay.addWidget(QLabel("Z-Scale:"))
        self.sld_z = QSlider(Qt.Orientation.Horizontal, bar)
        self.sld_z.setRange(1, 15)
        self.sld_z.setValue(1)
        self.sld_z.setFixedWidth(90)
        self.sld_z.valueChanged.connect(self._on_z_scale)
        h_lay.addWidget(self.sld_z)

        h_lay.addWidget(QLabel("Z-Clip:"))
        self.sld_clip = QSlider(Qt.Orientation.Horizontal, bar)
        self.sld_clip.setRange(1, 100)
        self.sld_clip.setValue(100)
        self.sld_clip.setFixedWidth(90)
        self.sld_clip.valueChanged.connect(self._on_clip_z)
        h_lay.addWidget(self.sld_clip)

        self.btn_load = QPushButton("Load GDS / DEF", bar)
        self.btn_load.clicked.connect(self.prompt_load)
        h_lay.addWidget(self.btn_load)

        self.btn_close = QPushButton("Close", bar)
        self.btn_close.clicked.connect(self.close_viewer)
        h_lay.addWidget(self.btn_close)

        root_lay.addWidget(bar)

        splitter = QSplitter(Qt.Orientation.Horizontal, self)
        self.layer_list = QListWidget(splitter)
        self.layer_list.setMaximumWidth(180)
        self.layer_list.itemChanged.connect(self._on_layer_toggled)

        self.canvas = QWidget(splitter)
        self.canvas_layout = QVBoxLayout(self.canvas)
        self.canvas_layout.setContentsMargins(0, 0, 0, 0)

        splitter.addWidget(self.layer_list)
        splitter.addWidget(self.canvas)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        root_lay.addWidget(splitter, stretch=1)

    def ensure_engine(self):
        if self.core is not None:
            return self.core
        if silis_gds3d_viewer:
            self.core = silis_gds3d_viewer.SilisNative3DViewer(int(sip.unwrapinstance(self.canvas)))
            ptr = self.core.get_ptr()
            self.native_widget = sip.wrapinstance(ptr, QWidget)
            self.canvas_layout.addWidget(self.native_widget)
        else:
            lbl = QLabel("silis_gds3d_viewer native module not compiled.")
            lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self.canvas_layout.addWidget(lbl)
        return self.core

    def showEvent(self, event):
        super().showEvent(event)
        self.ensure_engine()

    def _set_preset(self, preset: str):
        if self.core:
            self.core.set_camera_preset(preset)

    def _fit_view(self):
        if self.core:
            self.core.fit_in_view()

    def _on_z_scale(self, val: int):
        if self.core:
            self.core.set_z_scale(float(val))

    def _on_clip_z(self, val: int):
        if self.core:
            self.core.set_clip_z(15.0 * (val / 100.0))

    def _on_xray_toggled(self, checked: bool):
        if self.core and hasattr(self.core, "set_translucent"):
            self.core.set_translucent(bool(checked))

    def _on_layer_toggled(self, item: QListWidgetItem):
        if self.core:
            self.core.set_layer_visible(item.text(), item.checkState() == Qt.CheckState.Checked)

    def close_viewer(self):
        parent = self.parent()
        while parent:
            if isinstance(parent, QTabWidget):
                parent.setCurrentIndex(0)
                break
            parent = parent.parent()

    def prompt_load(self):
        try:
            proj_root = self.ide.get_proj_root(self.ide.get_context()[0] or "design")
            results_dir = os.path.join(proj_root, "results")
        except AttributeError:
            results_dir = os.getcwd()

        path, _ = QFileDialog.getOpenFileName(
            self, "Select GDS or DEF File for 3D Viewer", results_dir,
            "Layout Files (*.gds *.def *.odb);;All Files (*)"
        )
        if path:
            self.load_gds(path)

    def _populate_layers(self, layers_dict, bounds):
        self.core.clear()
        self.layer_list.blockSignals(True)
        self.layer_list.clear()

        total_shapes = 0
        for lname, arr in layers_dict.items():
            if arr is None or len(arr) == 0:
                continue
            z_min, z_max, r, g, b, a = _LAYER_STACK.get(lname, (1.0, 2.0, 0.6, 0.7, 0.8, 0.9))
            if isinstance(arr, np.ndarray) and hasattr(self.core, "set_layer_array"):
                self.core.set_layer_array(lname, arr, z_min, z_max, r, g, b, a)
            else:
                xs = [float(bx[0]) for bx in arr]
                ys = [float(bx[1]) for bx in arr]
                ws = [float(bx[2]) for bx in arr]
                hs = [float(bx[3]) for bx in arr]
                self.core.set_layer_data(lname, xs, ys, ws, hs, z_min, z_max, r, g, b, a)

            total_shapes += len(arr)
            it = QListWidgetItem(lname)
            it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            it.setCheckState(Qt.CheckState.Checked)
            self.layer_list.addItem(it)

        self.layer_list.blockSignals(False)
        if bounds:
            self.core.set_bounds(float(bounds[0]), float(bounds[1]), float(bounds[2]), float(bounds[3]))
        self.lbl_status.setText(f"{total_shapes:,} shapes")

    def _on_worker_loaded(self, seq: int, layers_dict: dict, bounds, fname: str, note: str = ""):
        if seq != self._load_seq or not self.core:
            return
        if layers_dict:
            self._populate_layers(layers_dict, bounds)
            cnt = sum(len(v) for v in layers_dict.values())
            suffix = f" ({note})" if note else ""
            self.lbl_status.setText(f"{fname} | {cnt:,} shapes{suffix}")
        else:
            self.lbl_status.setText(f"{fname} | No drawable layers")

    def _on_worker_failed(self, seq: int, err: str):
        if seq != self._load_seq:
            return
        self.lbl_status.setText("Load error")
        print(f"[GDS3D] async load note: {err}")

    def wait_loaded(self, timeout_ms: int = 30000) -> bool:
        ok = True
        for rw in list(self._retired_workers):
            if rw.isRunning() and not rw.wait(timeout_ms):
                ok = False
        if self._worker and self._worker.isRunning():
            if not self._worker.wait(timeout_ms):
                ok = False
        return ok

    def load_gds(self, path: str, sync: bool = False, fallback_def: str = ""):
        self.ensure_engine()
        if not os.path.isfile(path) or not self.core:
            return

        low = path.lower()
        if not (low.endswith(".gds") or low.endswith(".def")):
            return

        self._load_seq += 1
        seq = self._load_seq
        self.lbl_status.setText(f"Loading {os.path.basename(path)}...")

        if sync:
            try:
                layers, bounds, fname, note = _load_layout_resolved(path, fallback_def)
                self._on_worker_loaded(seq, layers, bounds, fname, note)
            except Exception as e:
                self._on_worker_failed(seq, str(e))
            return

        if self._worker and self._worker.isRunning():
            old_w = self._worker
            old_w.requestInterruption()
            self._retired_workers.append(old_w)
            old_w.finished.connect(
                lambda w=old_w: self._retired_workers.remove(w) if w in self._retired_workers else None
            )
        w = _GeometryLoadWorker(seq, path, fallback_def, None)
        w.finished.connect(w.deleteLater)
        w.loaded.connect(self._on_worker_loaded)
        w.failed.connect(self._on_worker_failed)
        self._worker = w
        w.start()
