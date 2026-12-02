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
    _pdk_paths = SSAForge.get_pdk_lef_paths(getattr(proj, "pdk", None), pdk_root=pdk_base)
    tlef = _pdk_paths.get("tlef") or _pdk_paths.get("tech_lef", "")
    sc_lef = _pdk_paths.get("lef") or _pdk_paths.get("stdcell_lef", "")
else:
    from pdkmanagers.pdk.manager import SSAForge
    _pdk_paths = SSAForge.get_pdk_lef_paths(getattr(proj, "pdk", None), pdk_root=pdk_base)
    sc_lef = _pdk_paths.get("lef") or _pdk_paths.get("stdcell_lef", "")

try:
    odb.read_lef(db, tlef)
    lib = odb.read_lef(db, sc_lef)
    # create default fake IO sites so custom pad rows don't abort reader
    try:
        s1 = odb.dbSite_create(lib, "IO_SITE")
        s1.setWidth(1000); s1.setHeight(200000)
        s2 = odb.dbSite_create(lib, "IO_CSITE")
        s2.setWidth(200000); s2.setHeight(204000)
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
for m in proj_macros:
    m_lef1 = os.path.join(pdk_base, "sky130A", "libs.ref", "sky130_sram_macros", "lef", f"{{m}}.lef")
    m_lef2 = os.path.join(pdk_base, "sky130B", "libs.ref", "sky130_sram_macros", "lef", f"{{m}}.lef")
    for mf in [m_lef1, m_lef2]:
        if os.path.isfile(mf):
            try: odb.read_lef(db, mf)
            except Exception: pass

extra_lefs = {json.dumps(SSAForge.get_pdk_paths(getattr(proj, "pdk", "sky130") or "sky130").get("extra_lefs") or [])}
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
for inst in block.getInsts():
    master = inst.getMaster()
    if not master:
        continue
    m_name = master.getName()
    is_macro = master.isBlock() or master.isPad()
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
    def extract_layout_geometry(cls, def_path: str, pdk_root: Optional[str] = None) -> Dict[str, Any]:
        """
        Extracts verified geometric layout shapes directly from OpenDB via openroad -python.
        Completely eliminates regex parsing and false diagonal artifacts.
        Returns exact DBU bounding boxes for std cells, macros, pins, and power rails.
        """
        if not def_path or not os.path.isfile(def_path):
            return {}

        home_dir = os.path.expanduser("~")
        pdk_base = pdk_root or os.environ.get("PDK_ROOT", os.path.join(home_dir, ".silis", "pdks"))

        # Find project directory for project LEFs
        proj_dir = os.path.dirname(os.path.abspath(def_path))
        if os.path.basename(proj_dir) == "results":
            proj_dir = os.path.dirname(proj_dir)

        py_script = f"""
import os, sys, json, glob
import openroad as ord
import odb

db = ord.get_db()
pdk_base = "{pdk_base}"
tlef = {repr(SSAForge.get_pdk_paths("sky130").get("tech_lef") or "")}
sc_lef = {repr(SSAForge.get_pdk_paths("sky130").get("std_cell_lef") or "")}

try:
    odb.read_lef(db, tlef)
    lib = odb.read_lef(db, sc_lef)
    try:
        s1 = odb.dbSite_create(lib, "IO_SITE")
        s1.setWidth(1000); s1.setHeight(200000)
        s2 = odb.dbSite_create(lib, "IO_CSITE")
        s2.setWidth(200000); s2.setHeight(204000)
    except Exception:
        pass
except Exception:
    pass

io_lefs = {json.dumps(SSAForge.get_pdk_paths("sky130").get("extra_lefs") or [])}
sram_macro_lefs = sorted(glob.glob(os.path.join(os.path.dirname(os.path.dirname("{def_path}")), "macros", "*.lef"))) + glob.glob(os.path.join(pdk_base, "**", "sky130_sram_macros", "lef", "*.lef"), recursive=True)
for f in io_lefs + sram_macro_lefs:
    if os.path.isfile(f):
        try: odb.read_lef(db, f)
        except Exception: pass

proj_dir = "{proj_dir}"
for sdir in [os.path.join(proj_dir, "source"), os.path.join(proj_dir, "rtl"), os.path.join(proj_dir, "constr"), proj_dir]:
    for f in glob.glob(f"{{sdir}}/*.lef"):
        try: odb.read_lef(db, f)
        except Exception: pass

tech = db.getTech()
chip = odb.read_def(tech, "{def_path}")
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

for inst in block.getInsts():
    m = inst.getMaster()
    if not m:
        continue
    is_macro = m.isBlock() or m.isPad()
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
for net in block.getNets():
    for sw in net.getSWires():
        for box in sw.getWires():
            bx = box.xMin()
            by = box.yMin()
            bw = box.xMax() - bx
            bh = box.yMax() - by
            pwr_x.append(bx); pwr_y.append(by); pwr_w.append(bw); pwr_h.append(bh)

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
    "dbu": dbu,
    "die": die,
    "core": core,
    "std_cells": {{"x": std_x, "y": std_y, "w": std_w, "h": std_h, "names": std_names, "is_filler": is_filler_list}},
    "tap_cells": {{"x": tap_x, "y": tap_y, "w": tap_w, "h": tap_h, "names": tap_names}},
    "macros": {{"x": mac_x, "y": mac_y, "w": mac_w, "h": mac_h, "names": mac_names}},
    "pins": {{"x": pin_x, "y": pin_y, "w": pin_w, "h": pin_h, "names": pin_names}},
    "power": {{"x": pwr_x, "y": pwr_y, "w": pwr_w, "h": pwr_h}},
    "regions": {{"x": reg_x, "y": reg_y, "w": reg_w, "h": reg_h, "names": reg_names}},
    "blockages": {{"x": blk_x, "y": blk_y, "w": blk_w, "h": blk_h}}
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
