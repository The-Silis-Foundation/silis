"""
silis/core/sdk/opendb_bridge.py
Zero-TCL OpenDB / OpenROAD programmatic inspection and query engine.
Wraps the embedded OpenROAD python/OpenDB environment to query die boundaries,
cells, macros, placed instances, routing layers, pins, and exact utilization.
"""

import os, shutil, json
from core.pdkmanagers.pdk.manager import SSAForge

def resolve_openroad_bin() -> str:
    """Returns bundled third-party/bin/openroad if present, else PATH openroad."""
    bundled = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "third-party", "bin", "openroad")
    return bundled if os.path.isfile(bundled) else (shutil.which("openroad") or "openroad")
import sys
import json
import subprocess
from typing import Dict, List, Optional, Tuple, Any


class OpenDBInstance:
    """Represents a placed component instance inside OpenDB."""
    def __init__(self, name: str, master: str, x: float, y: float, orientation: str = "R0", is_macro: bool = False):
        self.name = name
        self.master = master
        self.x = x
        self.y = y
        self.orientation = orientation
        self.is_macro = is_macro

    def __repr__(self):
        return f"<OpenDBInstance {self.name} master={self.master} loc=({self.x:.3f}, {self.y:.3f}) macro={self.is_macro}>"


class OpenDBPin:
    """Represents a top-level block boundary pin / I/O terminal."""
    def __init__(self, name: str, direction: str, layer: str, x: float, y: float):
        self.name = name
        self.direction = direction
        self.layer = layer
        self.x = x
        self.y = y

    def __repr__(self):
        return f"<OpenDBPin {self.name} dir={self.direction} layer={self.layer} loc=({self.x:.3f}, {self.y:.3f})>"


class OpenDBBridge:
    """
    Programmatic OpenROAD OpenDB Inspector.
    Dispatches python queries into OpenROAD's native runtime or parses .def via odb library.
    """
    def __init__(self, pipeline_or_project):
        self.pipe = pipeline_or_project
        self._cached_data = None

    def _resolve_paths(self):
        proj = getattr(self.pipe, "project", self.pipe)
        results_dir = getattr(proj, "results_dir", "")
        def_path = None
        cand = getattr(proj, "get_def", lambda: None)()
        if cand and os.path.isfile(cand):
            def_path = cand
        elif results_dir:
            cand2 = os.path.join(results_dir, "temp.def")
            if os.path.isfile(cand2):
                def_path = cand2
        return proj, def_path

    def inspect(self, force_refresh: bool = False) -> Dict[str, Any]:
        """Runs OpenROAD python script to query all design properties into clean JSON."""
        if self._cached_data and not force_refresh:
            return self._cached_data

        proj, def_path = self._resolve_paths()
        if not def_path or not os.path.isfile(def_path):
            return {
                "die_area": [0.0, 0.0, 0.0, 0.0],
                "core_area": [0.0, 0.0, 0.0, 0.0],
                "utilization": 0.0,
                "instances": [],
                "pins": [],
                "nets_count": 0,
            }

        # Query OpenROAD via self-contained python script
        py_script = f"""
import sys, os, json
import openroad as ord
import odb

db = ord.get_db()

# Read LEFs
tlef = "{getattr(proj, 'pdk_paths', {}).get('tlef', '')}"
home_dir = os.path.expanduser("~")
pdk_base = os.environ.get("PDK_ROOT", os.path.join(home_dir, ".silis", "pdks"))
if not tlef:
    from pdkmanagers.pdk.manager import SSAForge
    _pdk_paths = SSAForge.get_pdk_lef_paths({repr(getattr(proj, "pdk", None))}, pdk_root=pdk_base)
    tlef = _pdk_paths.get("tlef") or _pdk_paths.get("tech_lef", "")
    sc_lef = _pdk_paths.get("lef") or _pdk_paths.get("stdcell_lef", "")
else:
    from pdkmanagers.pdk.manager import SSAForge
    _pdk_paths = SSAForge.get_pdk_lef_paths({repr(getattr(proj, "pdk", None))}, pdk_root=pdk_base)
    sc_lef = _pdk_paths.get("lef") or _pdk_paths.get("stdcell_lef", "")

try:
    odb.read_lef(db, tlef)
    lib = odb.read_lef(db, sc_lef)
    # create default fake IO sites from SSAForge so custom pad rows don't abort reader
    try:
        from pdkmanagers.pdk.manager import SSAForge as _SsaF
        _pad_cfg = _SsaF.get_padring_config({repr(getattr(proj, "pdk", None))})
        _dbu_f = int(_SsaF.get_grid_config({repr(getattr(proj, "pdk", None))})["dbu_per_micron"])
        if _pad_cfg:
            s1 = odb.dbSite_create(lib, _pad_cfg["site_name"])
            s1.setWidth(int(round(float(_pad_cfg["site_w"]) * _dbu_f))); s1.setHeight(int(round(float(_pad_cfg["site_h"]) * _dbu_f)))
            s2 = odb.dbSite_create(lib, _pad_cfg["corner_site_name"])
            s2.setWidth(int(round(float(_pad_cfg["corner_w"]) * _dbu_f))); s2.setHeight(int(round(float(_pad_cfg["corner_h"]) * _dbu_f)))
    except Exception:
        pass
except Exception as e:
    pass

# Additional LEFs in rtl/, constr/, or legacy source/
import glob, os
for sdir in ["{proj.root_dir}/rtl", "{proj.root_dir}/constr", "{proj.root_dir}/source", "{proj.root_dir}"]:
    for f in glob.glob(f"{{sdir}}/*.lef"):
        try: odb.read_lef(db, f)
        except: pass

# Project macro LEFs
for mf in sorted(glob.glob(os.path.join("{getattr(proj, 'root_dir', '')}", "macros", "*.lef"))):
    try: odb.read_lef(db, mf)
    except Exception: pass
proj_macros = {repr(getattr(proj, "macros", []))}
_canon_pdk = {repr(SSAForge.resolve_pdk_key(getattr(proj, "pdk", SSAForge.DEFAULT_PDK) or SSAForge.DEFAULT_PDK) or "sky130A")}
for m in proj_macros:
    for mf in (
        os.path.expanduser(f"~/.silis/macrocache/{{_canon_pdk}}/openram/{{m}}/{{m}}.lef"),
        os.path.expanduser(f"~/.silis/macrocache/{{_canon_pdk}}/{{m}}/{{m}}.lef"),
        os.path.expanduser(f"~/.silis/macrocache/{{_canon_pdk}}/{{m}}.lef"),
    ):
        if os.path.isfile(mf):
            try: odb.read_lef(db, mf)
            except Exception: pass

extra_lefs = {json.dumps(SSAForge.get_pdk_paths(getattr(proj, "pdk", SSAForge.DEFAULT_PDK) or SSAForge.DEFAULT_PDK).get("extra_lefs") or [])}
for f in extra_lefs:
    if os.path.isfile(f):
        try: odb.read_lef(db, f)
        except: pass

tech = db.getTech()
chip = odb.read_def(tech, "{def_path}")
if not chip:
    sys.exit(0)
block = chip.getBlock()
if not block:
    sys.exit(0)
dbu = float(tech.getDbUnitsPerMicron())

die_box = block.getDieArea()
die = [die_box.xMin()/dbu, die_box.yMin()/dbu, die_box.xMax()/dbu, die_box.yMax()/dbu]

core_box = block.getCoreArea()
core = [core_box.xMin()/dbu, core_box.yMin()/dbu, core_box.xMax()/dbu, core_box.yMax()/dbu]

insts = []
total_std_area = 0.0
unplaced_count = 0
for inst in block.getInsts():
    master = inst.getMaster()
    if not master:
        continue
    _is_placed = inst.isPlaced() if hasattr(inst, "isPlaced") else (str(inst.getPlacementStatus()) not in ("NONE", "UNPLACED"))
    m_name = master.getName()
    is_macro = master.isBlock() or master.isPad()
    if not _is_placed:
        unplaced_count += 1
        if not is_macro:
            continue
    mw = master.getWidth() / dbu
    mh = master.getHeight() / dbu
    if not is_macro:
        total_std_area += (mw * mh)
    origin = inst.getOrigin()
    insts.append({{
        "name": inst.getName(),
        "master": m_name,
        "x": origin[0] / dbu,
        "y": origin[1] / dbu,
        "orient": inst.getOrient(),
        "is_macro": is_macro
    }})

core_area = (core[2] - core[0]) * (core[3] - core[1])
util = (total_std_area / core_area) if core_area > 0 else 0.0

pins = []
for bt in block.getBTerms():
    b_name = bt.getName()
    b_dir = bt.getIoType()
    b_layer = ""
    bx, by = 0.0, 0.0
    for bp in bt.getBPins():
        for b_box in bp.getBoxes():
            bx = b_box.xMin() / dbu
            by = b_box.yMin() / dbu
            tl = b_box.getTechLayer()
            b_layer = tl.getName() if tl else "vias"
            break
        if b_layer: break
    pins.append({{"name": b_name, "dir": b_dir, "layer": b_layer, "x": bx, "y": by}})

rows = block.getRows() if hasattr(block, "getRows") else []
site_height = 0.0
site_width = 0.0
if rows and len(rows) > 0:
    first_site = rows[0].getSite() if hasattr(rows[0], "getSite") else None
    if first_site:
        site_height = float(first_site.getHeight()) / dbu if hasattr(first_site, "getHeight") else 0.0
        site_width = float(first_site.getWidth()) / dbu if hasattr(first_site, "getWidth") else 0.0

res = {{
    "die_area": die,
    "core_area": core,
    "utilization": util,
    "instances": insts,
    "pins": pins,
    "nets_count": len(block.getNets()),
    "mfg_grid": float(tech.getManufacturingGrid()) / dbu if hasattr(tech, "getManufacturingGrid") and tech.getManufacturingGrid() > 0 else (5.0 / dbu),
    "site_height": site_height,
    "site_width": site_width,
    "unplaced_count": unplaced_count,
}}

print("___SILIS_OPENDB_JSON_START___")
print(json.dumps(res))
print("___SILIS_OPENDB_JSON_END___")
"""
        cmd = [resolve_openroad_bin(), "-exit", "-python", "-c", py_script]
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
            if "___SILIS_OPENDB_JSON_START___" in p.stdout:
                j_str = p.stdout.split("___SILIS_OPENDB_JSON_START___")[1].split("___SILIS_OPENDB_JSON_END___")[0].strip()
                self._cached_data = json.loads(j_str)
                return self._cached_data
            if p.returncode != 0 or p.stderr:
                sys.stderr.write(f"[OpenDBBridge WARN] inspect({def_path}) rc={p.returncode}: {(p.stderr or '').strip()[-300:]}\n")
        except Exception as e:
            sys.stderr.write(f"[OpenDBBridge WARN] inspect({def_path}) exception: {e}\n")

        return {
            "die_area": [0.0, 0.0, 0.0, 0.0],
            "core_area": [0.0, 0.0, 0.0, 0.0],
            "utilization": 0.0,
            "instances": [],
            "pins": [],
            "nets_count": 0,
        }

    @property
    def die_area(self) -> Tuple[float, float, float, float]:
        """Returns die bounds in micrometers (x1, y1, x2, y2)."""
        d = self.inspect().get("die_area", [0.0, 0.0, 0.0, 0.0])
        return tuple(d)

    @property
    def core_area(self) -> Tuple[float, float, float, float]:
        """Returns core boundary in micrometers (x1, y1, x2, y2)."""
        c = self.inspect().get("core_area", [0.0, 0.0, 0.0, 0.0])
        return tuple(c)

    @property
    def utilization(self) -> float:
        """Returns calculated standard-cell core utilization [0.0 .. 1.0]."""
        return float(self.inspect().get("utilization", 0.0))

    @property
    def site_height(self) -> float:
        """Returns standard cell site row height in micrometers queried directly from OpenDB."""
        return float(self.inspect().get("site_height", 0.0))

    @property
    def site_width(self) -> float:
        """Returns standard cell site width in micrometers queried directly from OpenDB."""
        return float(self.inspect().get("site_width", 0.0))

    @property
    def mfg_grid(self) -> float:
        """Returns manufacturing grid resolution in micrometers queried directly from OpenDB."""
        return float(self.inspect().get("mfg_grid", 0.005))

    def get_instances(self, macro_only: bool = False) -> List[OpenDBInstance]:
        """Returns placed instances from OpenDB."""
        data = self.inspect().get("instances", [])
        res = []
        for i in data:
            if macro_only and not i.get("is_macro", False):
                continue
            res.append(OpenDBInstance(
                name=i["name"],
                master=i["master"],
                x=i["x"],
                y=i["y"],
                orientation=i.get("orient", "R0"),
                is_macro=i.get("is_macro", False)
            ))
        return res

    def get_pins(self) -> List[OpenDBPin]:
        """Returns top-level design boundary pins / I/O terminals."""
        data = self.inspect().get("pins", [])
        return [
            OpenDBPin(name=p["name"], direction=p["dir"], layer=p["layer"], x=p["x"], y=p["y"])
            for p in data
        ]

    @classmethod
    def _detect_pdk_from_def(cls, def_path: str) -> Optional[str]:
        """Resolves PDK name from nearest silis.silisproj or DEF header (ROW site / TRACKS / DBU) via SSAForge."""
        import re
        # 1. Walk up from def_path looking for silis.silisproj
        cur = os.path.dirname(os.path.abspath(def_path))
        for _ in range(6):
            proj_file = os.path.join(cur, "silis.silisproj")
            if os.path.isfile(proj_file):
                try:
                    with open(proj_file, "r", encoding="utf-8", errors="ignore") as f:
                        pdata = json.load(f)
                    pdk_val = pdata.get("pdk") or pdata.get("pdk_lock") or pdata.get("active_pdk")
                    if pdk_val:
                        return str(pdk_val)
                except Exception:
                    pass
            parent = os.path.dirname(cur)
            if parent == cur:
                break
            cur = parent

        # 2. Standalone DEF header auto-detection against registered SSAForge PDKs
        SSAForge._ensure_initialized()
        row_sites = set()
        track_layers = set()
        def_dbu = None
        try:
            with open(def_path, "r", encoding="utf-8", errors="ignore") as f:
                for i, line in enumerate(f):
                    if i > 1500:
                        break
                    s = line.strip()
                    if s.startswith("COMPONENTS ") or s.startswith("PINS "):
                        break
                    if s.startswith("UNITS DISTANCE MICRONS"):
                        parts = s.split()
                        if len(parts) >= 4:
                            try:
                                def_dbu = int(float(parts[3]))
                            except Exception:
                                pass
                    elif s.startswith("ROW "):
                        parts = s.split()
                        if len(parts) >= 3:
                            row_sites.add(parts[2])
                    elif s.startswith("TRACKS "):
                        m_lyr = re.search(r'\bLAYER\s+(\S+)', s)
                        if m_lyr:
                            track_layers.add(m_lyr.group(1).rstrip(";"))
        except Exception:
            return None

        best_pdk = None
        best_score = 0
        for k in SSAForge._CONFIGS.keys():
            score = 0
            site_cfg = SSAForge.get_site_config(k) or {}
            site_name = str(site_cfg.get("name") or site_cfg.get("site_name") or "")
            if site_name and site_name in row_sites:
                score += 100
            stack_layers = {str(l.get("name")) for l in (SSAForge.get_metal_stack(k) or []) if l.get("name")}
            if track_layers and stack_layers:
                overlap = len(track_layers & stack_layers)
                score += overlap * 10
            cfg_dbu = site_cfg.get("dbu") or site_cfg.get("dbu_per_micron")
            if def_dbu and cfg_dbu and int(cfg_dbu) == def_dbu:
                score += 2
            if score > best_score:
                best_score = score
                best_pdk = k
        return best_pdk

    @classmethod
    def extract_layout_geometry(
        cls,
        def_path: str,
        pdk_root: Optional[str] = None,
        pdk_name: Optional[str] = None,
        extra_lefs: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """
        Extracts verified geometric layout shapes directly from OpenDB via openroad -python.
        Completely eliminates regex parsing and false diagonal artifacts.
        Returns exact DBU bounding boxes for std cells, macros, pins, power rails, and signal wires.
        """
        if not def_path or not os.path.isfile(def_path):
            return {}

        resolved_pdk = pdk_name or cls._detect_pdk_from_def(def_path)
        if not resolved_pdk:
            return {}

        pdk_paths = SSAForge.get_pdk_paths(resolved_pdk, pdk_base=pdk_root)
        tlef = pdk_paths.get("tech_lef") or ""
        sc_lef = pdk_paths.get("std_cell_lef") or ""
        if not tlef or not os.path.isfile(tlef) or not sc_lef or not os.path.isfile(sc_lef):
            return {}

        home_dir = os.path.expanduser("~")
        pdk_base = pdk_root or pdk_paths.get("pdk_root") or os.environ.get("PDK_ROOT", os.path.join(home_dir, ".silis", "pdks"))
        family = pdk_paths.get("family") or resolved_pdk

        # Find project directory for project LEFs
        proj_dir = os.path.dirname(os.path.abspath(def_path))
        if os.path.basename(proj_dir) == "results":
            proj_dir = os.path.dirname(proj_dir)

        io_lefs = list(pdk_paths.get("extra_lefs") or []) + list(extra_lefs or [])
        macrocache_dir = os.path.join(home_dir, ".silis", "macrocache", str(family))

        py_script = f"""
import os, sys, json, glob
import openroad as ord
import odb

db = ord.get_db()
pdk_base = {repr(pdk_base)}
tlef = {repr(tlef)}
sc_lef = {repr(sc_lef)}

odb.read_lef(db, tlef)
lib = odb.read_lef(db, sc_lef)
try:
    from pdkmanagers.pdk.manager import SSAForge as _SsaF
    _pad_cfg = _SsaF.get_padring_config({repr(pdk_name)})
    _dbu_f = int(_SsaF.get_grid_config({repr(pdk_name)})["dbu_per_micron"])
    if _pad_cfg:
        s1 = odb.dbSite_create(lib, _pad_cfg["site_name"])
        s1.setWidth(int(round(float(_pad_cfg["site_w"]) * _dbu_f))); s1.setHeight(int(round(float(_pad_cfg["site_h"]) * _dbu_f)))
        s2 = odb.dbSite_create(lib, _pad_cfg["corner_site_name"])
        s2.setWidth(int(round(float(_pad_cfg["corner_w"]) * _dbu_f))); s2.setHeight(int(round(float(_pad_cfg["corner_h"]) * _dbu_f)))
except Exception:
    pass

io_lefs = {json.dumps(io_lefs)}
proj_macro_lefs = sorted(glob.glob(os.path.join({repr(proj_dir)}, "macros", "*.lef")))
mc_lefs = sorted(glob.glob(os.path.join({repr(macrocache_dir)}, "**", "*.lef"), recursive=True)) if os.path.isdir({repr(macrocache_dir)}) else []
seen_lefs = {{tlef, sc_lef}}
for f in io_lefs + proj_macro_lefs + mc_lefs:
    if f and f not in seen_lefs and os.path.isfile(f):
        seen_lefs.add(f)
        try: odb.read_lef(db, f)
        except Exception: pass

proj_dir = {repr(proj_dir)}
for sdir in [os.path.join(proj_dir, "source"), os.path.join(proj_dir, "rtl"), os.path.join(proj_dir, "constr"), proj_dir]:
    for f in sorted(glob.glob(f"{{sdir}}/*.lef")):
        if f not in seen_lefs:
            seen_lefs.add(f)
            try: odb.read_lef(db, f)
            except Exception: pass

tech = db.getTech()
chip = odb.read_def(tech, {repr(def_path)})
if not chip:
    sys.exit(0)
block = chip.getBlock()
if not block:
    sys.exit(0)
dbu = float(tech.getDbUnitsPerMicron())

die_box = block.getDieArea()
die = [die_box.xMin(), die_box.yMin(), die_box.xMax(), die_box.yMax()]
core_box = block.getCoreArea()
core = [core_box.xMin(), core_box.yMin(), core_box.xMax(), core_box.yMax()]

std_x, std_y, std_w, std_h, std_names = [], [], [], [], []
mac_x, mac_y, mac_w, mac_h, mac_names = [], [], [], [], []
tap_x, tap_y, tap_w, tap_h, tap_names = [], [], [], [], []
is_filler_list = []
unplaced_count = 0

for inst in block.getInsts():
    m = inst.getMaster()
    if not m:
        continue
    _is_placed = inst.isPlaced() if hasattr(inst, "isPlaced") else (str(inst.getPlacementStatus()) not in ("NONE", "UNPLACED"))
    is_macro = m.isBlock() or m.isPad()
    if not _is_placed:
        unplaced_count += 1
        if not is_macro:
            continue
    bbox = inst.getBBox()
    bx = bbox.xMin()
    by = bbox.yMin()
    bw = bbox.xMax() - bx
    bh = bbox.yMax() - by
    m_name = m.getName().lower()
    m_type = str(m.getType())
    is_power = bool(
        "tap" in m_name or "fill" in m_name or "decap" in m_name or
        "power_switch" in m_name or "pwron" in m_name or "isowell" in m_name or
        "lsbuf" in m_name or "isobuf" in m_name or
        m_type in ["CORE_WELLTAP", "CORE_SPACER", "ENDCAP"]
    )
    if is_macro:
        mac_x.append(bx); mac_y.append(by); mac_w.append(bw); mac_h.append(bh)
        mac_names.append(inst.getName())
    elif is_power:
        tap_x.append(bx); tap_y.append(by); tap_w.append(bw); tap_h.append(bh)
        tap_names.append(inst.getName())
    else:
        std_x.append(bx); std_y.append(by); std_w.append(bw); std_h.append(bh)
        std_names.append(inst.getName())
        is_filler_list.append(False)

pin_x, pin_y, pin_w, pin_h, pin_names = [], [], [], [], []
for bt in block.getBTerms():
    b_name = bt.getName()
    for bp in bt.getBPins():
        for b_box in bp.getBoxes():
            bx = b_box.xMin()
            by = b_box.yMin()
            bw = b_box.xMax() - bx
            bh = b_box.yMax() - by
            pin_x.append(bx); pin_y.append(by); pin_w.append(bw); pin_h.append(bh)
            pin_names.append(b_name)
            break

pwr_x, pwr_y, pwr_w, pwr_h = [], [], [], []
sig_x1, sig_y1, sig_x2, sig_y2, sig_w, sig_layers = [], [], [], [], [], []
for net in block.getNets():
    for sw in net.getSWires():
        for box in sw.getWires():
            bx = box.xMin()
            by = box.yMin()
            bw = box.xMax() - bx
            bh = box.yMax() - by
            pwr_x.append(bx); pwr_y.append(by); pwr_w.append(bw); pwr_h.append(bh)
    if net.isSpecial() or str(net.getSigType()) in ("POWER", "GROUND"):
        continue
    w = net.getWire()
    if w:
        dec = odb.dbWireDecoder()
        dec.begin(w)
        prev = None
        while True:
            op = dec.next()
            if op == odb.dbWireDecoder.END_DECODE:
                break
            if op in (odb.dbWireDecoder.PATH, odb.dbWireDecoder.SHORT, odb.dbWireDecoder.VWIRE):
                prev = None
            elif op == odb.dbWireDecoder.POINT:
                pt = dec.getPoint()
                if prev is not None:
                    lyr = dec.getLayer()
                    sig_x1.append(prev[0]); sig_y1.append(prev[1])
                    sig_x2.append(pt[0]); sig_y2.append(pt[1])
                    sig_w.append(lyr.getWidth() if lyr else 0)
                    sig_layers.append(lyr.getName() if lyr else "")
                prev = pt
            elif op == odb.dbWireDecoder.POINT_EXT:
                pt = dec.getPoint_ext()
                if prev is not None:
                    lyr = dec.getLayer()
                    sig_x1.append(prev[0]); sig_y1.append(prev[1])
                    sig_x2.append(pt[0]); sig_y2.append(pt[1])
                    sig_w.append(lyr.getWidth() if lyr else 0)
                    sig_layers.append(lyr.getName() if lyr else "")
                prev = (pt[0], pt[1])
            elif op == odb.dbWireDecoder.JUNCTION:
                prev = None

reg_x, reg_y, reg_w, reg_h, reg_names = [], [], [], [], []
try:
    for r in block.getRegions():
        rname = r.getName()
        for b in r.getBoundaries():
            bx = b.xMin(); by = b.yMin()
            bw = b.xMax() - bx; bh = b.yMax() - by
            reg_x.append(bx); reg_y.append(by); reg_w.append(bw); reg_h.append(bh)
            reg_names.append(rname)
except Exception:
    pass

blk_x, blk_y, blk_w, blk_h = [], [], [], []
try:
    for blk in block.getBlockages():
        b = blk.getBBox()
        bx = b.xMin(); by = b.yMin()
        bw = b.xMax() - bx; bh = b.yMax() - by
        blk_x.append(bx); blk_y.append(by); blk_w.append(bw); blk_h.append(bh)
except Exception:
    pass

out = {{
    "pdk": {repr(resolved_pdk)},
    "dbu": dbu,
    "die": die,
    "core": core,
    "std_cells": {{"x": std_x, "y": std_y, "w": std_w, "h": std_h, "names": std_names, "is_filler": is_filler_list}},
    "tap_cells": {{"x": tap_x, "y": tap_y, "w": tap_w, "h": tap_h, "names": tap_names}},
    "macros": {{"x": mac_x, "y": mac_y, "w": mac_w, "h": mac_h, "names": mac_names}},
    "pins": {{"x": pin_x, "y": pin_y, "w": pin_w, "h": pin_h, "names": pin_names}},
    "power": {{"x": pwr_x, "y": pwr_y, "w": pwr_w, "h": pwr_h}},
    "signals": {{"x1": sig_x1, "y1": sig_y1, "x2": sig_x2, "y2": sig_y2, "w": sig_w, "layers": sig_layers}},
    "regions": {{"x": reg_x, "y": reg_y, "w": reg_w, "h": reg_h, "names": reg_names}},
    "blockages": {{"x": blk_x, "y": blk_y, "w": blk_w, "h": blk_h}},
    "unplaced_count": unplaced_count
}}

print("___SILIS_LAYOUT_JSON_START___")
print(json.dumps(out))
print("___SILIS_LAYOUT_JSON_END___")
"""
        cmd = [resolve_openroad_bin(), "-exit", "-python", "-c", py_script]
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
            if "___SILIS_LAYOUT_JSON_START___" in p.stdout:
                j_str = p.stdout.split("___SILIS_LAYOUT_JSON_START___")[1].split("___SILIS_LAYOUT_JSON_END___")[0].strip()
                return json.loads(j_str)
            if p.returncode != 0 or p.stderr:
                sys.stderr.write(f"[OpenDBBridge WARN] extract_layout_geometry({def_path}) rc={p.returncode}: {(p.stderr or '').strip()[-300:]}\n")
        except Exception as e:
            sys.stderr.write(f"[OpenDBBridge WARN] extract_layout_geometry({def_path}) exception: {e}\n")
        return {}
