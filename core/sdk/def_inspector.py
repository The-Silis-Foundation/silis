#!/usr/bin/env python3
"""
DEF Inspection & Physical Collision Diagnostic Engine (Token-Lean)
Authoritative verification tool for physical design data integrity:
- Summary & Units
- Macro & Standard Cell bounding box extraction
- Pairwise physical collision / overlap detection
- Halo boundary violation detection
- Die and Core margin containment checks
- Site row alignment validation
- Channel routing track clearance checks
- Net routing trace
"""

import sys
import os
import re
import json
import math
import glob
import argparse
from pathlib import Path
from typing import Dict, List, Any, Optional, Tuple


def _discover_pdk_ssa_manifests() -> Dict[str, Dict[str, Any]]:
    """Loads SSA manifests from $SILIS_HOME/ssa/pdks, bundled assets, and silis-pdk-configs without core imports."""
    manifests: Dict[str, Dict[str, Any]] = {}
    silis_home = Path(os.environ.get("SILIS_HOME") or os.path.expanduser("~/.silis")).resolve()
    here = Path(__file__).resolve()
    repo_root = here.parents[4] if len(here.parents) > 4 else Path.cwd()
    cand_roots = [
        repo_root / "silis" / "assets" / "ssa" / "pdks",
        repo_root / "silis-pdk-configs" / "pdks",
        silis_home / "ssa" / "pdks",
    ]
    for root in cand_roots:
        if not root.is_dir():
            continue
        for cfg_path in sorted(root.glob("*/config.json")):
            try:
                raw = json.loads(cfg_path.read_text())
                if isinstance(raw, dict):
                    pdk_id = str(raw.get("id") or cfg_path.parent.name)
                    manifests[pdk_id] = raw
            except Exception:
                continue
    return manifests


class DefInspector:
    def __init__(self, def_path: str, lef_paths: Optional[List[str]] = None, pdk_name: Optional[str] = None):
        self.def_path = def_path
        if not os.path.exists(def_path):
            raise FileNotFoundError(f"DEF file not found: {def_path}")
        self.units: int = 0
        self.die_area_um: Optional[Tuple[float, float, float, float]] = None
        self.core_area_um: Optional[Tuple[float, float, float, float]] = None
        self.row_height_um: float = 0.0
        self.site_width_um: float = 0.0
        self.double_row_height_um: float = 0.0
        self.site_name: str = ""
        self.pdk_id: str = ""
        self.rail_layer: str = ""
        self.trunk_layer: str = ""
        self.top_layer: str = ""
        self.low_metal_layers: Tuple[str, ...] = ()
        self.pwr_master_rx: str = ""
        self.gnd_master_rx: str = ""
        self.switch_master: str = ""
        self.regions: Dict[str, Dict[str, Any]] = {} # name -> {"boxes": [(x1, y1, x2, y2)], "type": str}
        self.groups: Dict[str, Dict[str, Any]] = {} # group_name -> {"region": str, "members": set()}
        self.master_dims: Dict[str, Tuple[float, float]] = {}
        self.master_classes: Dict[str, str] = {}

        self._bootstrap_pdk_from_def(pdk_name=pdk_name)

        if lef_paths:
            for lp in lef_paths:
                self.load_lef(lp)
        else:
            silis_home = Path(os.environ.get("SILIS_HOME") or os.path.expanduser("~/.silis")).resolve()
            lef_dirs: List[str] = []
            if self.pdk_id:
                pdk_dir = silis_home / "pdks" / self.pdk_id
                if pdk_dir.is_dir():
                    lef_dirs.extend(str(p) for p in pdk_dir.glob("**/lef"))
                mc_dir = silis_home / "macrocache" / self.pdk_id
                if mc_dir.is_dir():
                    lef_dirs.extend(str(p) for p in mc_dir.glob("**/lef"))
            def_parent = Path(os.path.abspath(def_path)).parent.parent
            if (def_parent / "macros").is_dir():
                lef_dirs.append(str(def_parent / "macros"))
            for ldir in lef_dirs:
                if os.path.isdir(ldir):
                    for f in os.listdir(ldir):
                        if f.endswith(".lef"):
                            self.load_lef(os.path.join(ldir, f))
            if self.pdk_id:
                for mc_lef in (silis_home / "macrocache" / self.pdk_id).glob("*/*.lef"):
                    self.load_lef(str(mc_lef))

            # Auto-discover local project LEFs in sibling source/, lef/, or rtl/ directories
            cand_dirs = [
                os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(self.def_path))), "source"),
                os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(self.def_path))), "lef"),
                os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(self.def_path))), "rtl"),
                os.path.join(os.path.dirname(os.path.abspath(self.def_path)), "source"),
                os.path.join(os.path.dirname(os.path.abspath(self.def_path)), "lef"),
            ]
            for cdir in cand_dirs:
                if os.path.isdir(cdir):
                    for f in os.listdir(cdir):
                        if f.endswith(".lef"):
                            self.load_lef(os.path.join(cdir, f))

        self._parse_headers()

    def _bootstrap_pdk_from_def(self, pdk_name: Optional[str] = None) -> None:
        """Detects PDK from explicit override, DEF site/masters, or DBU and loads SSA manifest."""
        manifests = _discover_pdk_ssa_manifests()
        if not manifests:
            self.units = 1000
            return

        def_sites: List[str] = []
        def_units = 0
        sample_masters: List[str] = []
        with open(self.def_path, "r", errors="ignore") as f:
            in_comps = False
            for idx, raw_line in enumerate(f):
                line = raw_line.strip()
                if not line:
                    continue
                if line.startswith("UNITS DISTANCE MICRONS"):
                    parts = line.split()
                    if len(parts) >= 4 and parts[3].isdigit():
                        def_units = int(parts[3])
                elif line.startswith("ROW "):
                    parts = line.split()
                    if len(parts) >= 3 and parts[2] not in def_sites:
                        def_sites.append(parts[2])
                elif line.startswith("COMPONENTS "):
                    in_comps = True
                elif in_comps:
                    if line.startswith("END COMPONENTS") or len(sample_masters) >= 120:
                        in_comps = False
                    elif line.startswith("- "):
                        parts = line.split()
                        if len(parts) >= 3:
                            sample_masters.append(parts[2].lower())
                if idx > 5000 and not in_comps and sample_masters:
                    break

        chosen_id: Optional[str] = None
        if pdk_name:
            req = pdk_name.strip().lower()
            for pid, m in manifests.items():
                aliases = [str(a).lower() for a in (m.get("aliases") or [])]
                if pid.lower() == req or req in aliases:
                    chosen_id = pid
                    break
        if not chosen_id and def_sites:
            def_sites_low = {s.lower() for s in def_sites}
            for pid, m in manifests.items():
                ssa = m.get("ssa") or {}
                sites = ssa.get("site_config") or {}
                sname = str(sites.get("name") or sites.get("site_name") or "").lower()
                if sname and sname in def_sites_low:
                    chosen_id = pid
                    break
        if not chosen_id and sample_masters:
            for pid, m in manifests.items():
                ssa = m.get("ssa") or {}
                tap_def = str(((ssa.get("cells") or {}).get("tapcells") or {}).get("default", "")).lower()
                pfx = tap_def.split("__")[0] if "__" in tap_def else ""
                if (pfx and any(pfx in ms for ms in sample_masters)) or any(pid.lower() in ms for ms in sample_masters):
                    chosen_id = pid
                    break
        if not chosen_id and def_units:
            for pid, m in manifests.items():
                ssa = m.get("ssa") or {}
                sites = ssa.get("site_config") or {}
                dbu = int(sites.get("dbu") or (ssa.get("grid") or {}).get("dbu_per_micron") or 0)
                if dbu == def_units:
                    chosen_id = pid
                    break
        if not chosen_id:
            chosen_id = next(iter(manifests.keys()))

        m = manifests[chosen_id]
        ssa = m.get("ssa") or {}
        sites = ssa.get("site_config") or {}
        pdn = ssa.get("pdn_defaults") or {}
        ic = ssa.get("interconnect") or {}
        padring = ssa.get("padring") or {}
        pad_pins = padring.get("pins") or {}
        psw = ssa.get("power_switches") or {}
        mstack = [str(x.get("name", "")) for x in (ssa.get("metal_stack") or []) if x.get("name")]

        self.pdk_id = chosen_id
        self.units = int(def_units or sites.get("dbu") or (ssa.get("grid") or {}).get("dbu_per_micron") or 1000)
        self.row_height_um = float(sites.get("height", 0.0) or 0.0)
        self.site_width_um = float(sites.get("width", 0.0) or 0.0)
        self.double_row_height_um = float(sites.get("double_height", 0.0) or 0.0)
        self.site_name = str(sites.get("name") or sites.get("site_name") or (def_sites[0] if def_sites else ""))
        self.rail_layer = str(pdn.get("rail_layer") or ic.get("rail_layer") or "")
        self.trunk_layer = str(ic.get("trunk_layer") or pdn.get("ring_v_layer") or "")
        self.top_layer = str(pdn.get("ring_h_layer") or pdn.get("h_layer") or ic.get("h_stripe_layer") or "")
        self.low_metal_layers = tuple(mstack[:2]) if mstack else ((self.rail_layer,) if self.rail_layer else ())
        self.pwr_master_rx = str(pad_pins.get("pwr_master_regex", ""))
        self.gnd_master_rx = str(pad_pins.get("gnd_master_regex", ""))
        self.switch_master = str(psw.get("master", ""))

    def load_lef(self, lef_path: str):
        """Extracts MACRO size specifications from LEF."""
        if not os.path.exists(lef_path):
            return
        curr_macro = None
        with open(lef_path, 'r', errors='ignore') as f:
            for line in f:
                line_str = line.strip()
                if line_str.startswith("MACRO"):
                    parts = line_str.split()
                    if len(parts) >= 2:
                        curr_macro = parts[1]
                elif curr_macro and line_str.startswith("CLASS"):
                    self.master_classes[curr_macro] = line_str[5:].rstrip(";").strip().upper()
                elif curr_macro and line_str.startswith("SIZE"):
                    # SIZE 479.78 BY 397.5 ;
                    m = re.search(r'SIZE\s+([0-9\.]+)\s+BY\s+([0-9\.]+)', line_str)
                    if m:
                        w, h = float(m.group(1)), float(m.group(2))
                        self.master_dims[curr_macro] = (w, h)
                elif line_str.startswith("END") and curr_macro and curr_macro in line_str:
                    curr_macro = None

    def _parse_headers(self):
        """Scans DEF for units, diearea, rows, regions, and groups."""
        with open(self.def_path, 'r', errors='ignore') as f:
            in_regions = False
            in_groups = False
            current_group = None
            for line in f:
                line_str = line.strip()
                if not line_str or line_str.startswith("#"):
                    continue

                if line_str.startswith("UNITS DISTANCE MICRONS"):
                    parts = line_str.split()
                    if len(parts) >= 4:
                        self.units = int(parts[3])
                elif line_str.startswith("DIEAREA"):
                    pts = [int(p) for p in re.findall(r'-?\d+', line_str)]
                    if len(pts) >= 4:
                        self.die_area_um = (
                            pts[0] / self.units,
                            pts[1] / self.units,
                            pts[2] / self.units,
                            pts[3] / self.units
                        )
                elif line_str.startswith("ROW"):
                    parts = line_str.split()
                    if len(parts) >= 3:
                        self.site_name = parts[2]

                # Parse REGIONS
                elif line_str.startswith("REGIONS"):
                    in_regions = True
                elif in_regions:
                    if line_str.startswith("END REGIONS"):
                        in_regions = False
                    elif line_str.startswith("-"):
                        # - region_name ( x1 y1 ) ( x2 y2 ) ... + TYPE FENCE/GUIDE ;
                        parts = line_str.split()
                        reg_name = parts[1]
                        # Extract all coordinate pairs: ( x1 y1 ) ( x2 y2 )
                        coords = [int(p) for p in re.findall(r'-?\d+', line_str)]
                        boxes = []
                        # Every 4 numbers represent (x1, y1, x2, y2)
                        for k in range(0, len(coords) - 3, 4):
                            bx1 = coords[k] / self.units
                            by1 = coords[k+1] / self.units
                            bx2 = coords[k+2] / self.units
                            by2 = coords[k+3] / self.units
                            boxes.append((min(bx1, bx2), min(by1, by2), max(bx1, bx2), max(by1, by2)))
                        reg_type = "FENCE" if "FENCE" in line_str else ("GUIDE" if "GUIDE" in line_str else "UNKNOWN")
                        self.regions[reg_name] = {"boxes": boxes, "type": reg_type}

                # Parse GROUPS
                elif line_str.startswith("GROUPS"):
                    in_groups = True
                elif in_groups:
                    if line_str.startswith("END GROUPS"):
                        in_groups = False
                    elif line_str.startswith("-"):
                        parts = line_str.split()
                        grp_name = parts[1]
                        current_group = grp_name
                        if grp_name not in self.groups:
                            self.groups[grp_name] = {"region": None, "members": set()}
                        # Add tokens on same line
                        for tok in parts[2:]:
                            if tok == "+":
                                break
                            self.groups[grp_name]["members"].add(tok)
                        if "+ REGION" in line_str:
                            reg_match = re.search(r'\+\s+REGION\s+([a-zA-Z0-9_]+)', line_str)
                            if reg_match:
                                self.groups[grp_name]["region"] = reg_match.group(1)
                    elif current_group:
                        # Continuation line in GROUPS
                        tokens = line_str.split()
                        for tok in tokens:
                            if tok in ("+", ";"):
                                break
                            self.groups[current_group]["members"].add(tok)
                        if "+ REGION" in line_str:
                            reg_match = re.search(r'\+\s+REGION\s+([a-zA-Z0-9_]+)', line_str)
                            if reg_match:
                                self.groups[current_group]["region"] = reg_match.group(1)

    def get_summary(self) -> Dict[str, Any]:
        """Provides full token-lean geometric and capacity breakdown."""
        summary = {
            "file": os.path.basename(self.def_path),
            "size_mb": round(os.path.getsize(self.def_path) / (1024 * 1024), 2),
            "units_dbu": self.units,
            "die_area_um": self.die_area_um,
            "die_width_um": (self.die_area_um[2] - self.die_area_um[0]) if self.die_area_um else None,
            "die_height_um": (self.die_area_um[3] - self.die_area_um[1]) if self.die_area_um else None,
            "components_count": 0,
            "pins_count": 0,
            "nets_count": 0,
            "special_nets_count": 0,
            "macro_count": 0,
            "io_pad_count": 0,
            "standard_cell_count": 0,
            "regions_count": len(self.regions),
            "groups_count": len(self.groups)
        }
        with open(self.def_path, 'r', errors='ignore') as f:
            for line in f:
                s = line.strip()
                if s.startswith("COMPONENTS"):
                    p = s.split()
                    if len(p) >= 2: summary["components_count"] = int(p[1])
                elif s.startswith("PINS"):
                    p = s.split()
                    if len(p) >= 2: summary["pins_count"] = int(p[1])
                elif s.startswith("NETS") and not s.startswith("SPECIALNETS"):
                    p = s.split()
                    if len(p) >= 2: summary["nets_count"] = int(p[1])
                elif s.startswith("SPECIALNETS"):
                    p = s.split()
                    if len(p) >= 2: summary["special_nets_count"] = int(p[1])
        return summary

    def get_placed_instances(self, filter_macros: bool = False) -> List[Dict[str, Any]]:
        """Parses placed instances (including multi-line COMPONENTS records) and computes bounding boxes."""
        instances = []
        in_components = False
        buf = []
        warned_zero = set()

        def _flush_comp(rec: str):
            tokens = rec.split()
            if len(tokens) < 3 or tokens[0] != "-":
                return
            inst_name = tokens[1]
            master = tokens[2]
            is_placed = "+ PLACED" in rec or "+ FIXED" in rec or "+ COVER" in rec or "+ FIRM" in rec
            if not is_placed:
                return
            m_low = master.lower()
            m_cls = self.master_classes.get(master, "").upper()
            m_dims = self.master_dims.get(master)
            is_std_height = bool(
                m_dims and self.row_height_um > 0
                and m_dims[1] <= (self.double_row_height_um or (self.row_height_um * 2.0)) + 0.01
            )
            is_std_infra = (
                m_cls.startswith("CORE")
                or m_cls == "ENDCAP"
                or is_std_height
                or any(k in m_low for k in ("_fd_sc_", "sc_hd", "power_switch", "lpflow", "lsbuf", "tap", "fill", "decap"))
            )
            is_macro = (not is_std_infra) and (
                m_cls.startswith("BLOCK")
                or "sram" in m_low
                or "ram" in m_low
                or (master in self.master_dims and "io" not in m_low)
            )
            is_io = ("io" in master.lower() or "pad" in master.lower())
            if filter_macros and not is_macro and not is_io:
                return
            coord_m = re.search(r'\(\s*(-?\d+)\s+(-?\d+)\s*\)\s*([NESWFN]+)', rec)
            if not coord_m:
                return
            x_um = int(coord_m.group(1)) / self.units
            y_um = int(coord_m.group(2)) / self.units
            orient = coord_m.group(3)
            w_um, h_um = self.master_dims.get(master, (0.0, 0.0))
            if (is_macro or is_io) and (w_um == 0.0 or h_um == 0.0) and master not in warned_zero:
                warned_zero.add(master)
                print(f"[DEF_INSPECTOR WARN] Master '{master}' ({'MACRO' if is_macro else 'PAD'}) resolved to (0.0, 0.0) — LEF missing?", file=sys.stderr)
            if orient in ("E", "W", "FE", "FW"):
                w_box, h_box = h_um, w_um
            else:
                w_box, h_box = w_um, h_um
            instances.append({
                "name": inst_name,
                "master": master,
                "type": "MACRO" if is_macro else ("PAD" if is_io else "STDCELL"),
                "x1": x_um,
                "y1": y_um,
                "x2": x_um + w_box,
                "y2": y_um + h_box,
                "width": w_box,
                "height": h_box,
                "orient": orient,
                "fixed": "+ FIXED" in rec
            })

        with open(self.def_path, 'r', errors='ignore') as f:
            for line in f:
                s = line.strip()
                if s.startswith("COMPONENTS"):
                    in_components = True
                    continue
                if in_components:
                    if s.startswith("END COMPONENTS"):
                        if buf:
                            _flush_comp(" ".join(buf))
                        break
                    if s.startswith("-") and buf:
                        _flush_comp(" ".join(buf))
                        buf = [s]
                    elif s.startswith("-") or buf:
                        buf.append(s)
                    if buf and s.endswith(";"):
                        _flush_comp(" ".join(buf))
                        buf = []
        return instances

    def check_collisions_and_drc(self, halo_um: float = 10.0, channel_tracks_um: float = 15.0) -> Dict[str, Any]:
        """
        Rigorous Physical Verification:
        1. Pairwise Hard Collision (Macro overlap, Pad overlap)
        2. Halo Margin Encroachment (Channel width < 2 * Halo + Routing tracks)
        3. Die Boundary Containment
        4. Site Row Grid Quantization / Alignment
        """
        instances = self.get_placed_instances(filter_macros=True)
        violations = {
            "hard_collisions": [],
            "halo_violations": [],
            "die_out_of_bounds": [],
            "site_misalignments": [],
            "region_macro_collisions": [],
            "total_violations": 0
        }

        min_channel = 2 * halo_um + channel_tracks_um

        # 1. Die boundary containment
        if self.die_area_um:
            dx1, dy1, dx2, dy2 = self.die_area_um
            for inst in instances:
                if inst["x1"] < dx1 or inst["y1"] < dy1 or inst["x2"] > dx2 or inst["y2"] > dy2:
                    violations["die_out_of_bounds"].append({
                        "instance": inst["name"],
                        "master": inst["master"],
                        "bbox": (inst["x1"], inst["y1"], inst["x2"], inst["y2"]),
                        "die": (dx1, dy1, dx2, dy2)
                    })

        # 2. Region / Power Domain Fence Collision Check
        # Build mapping of component -> assigned region (from GROUPS)
        inst_to_region = {}
        for grp_name, grp_data in self.groups.items():
            target_region = grp_data.get("region") or grp_name
            for member in grp_data.get("members", set()):
                inst_to_region[member] = target_region

        for inst in instances:
            if inst["type"] != "MACRO":
                continue
            inst_name = inst["name"]
            assigned_region = inst_to_region.get(inst_name)
            
            # Check interaction against each region fence
            for reg_name, reg_data in self.regions.items():
                if reg_data.get("type") not in ("FENCE", "UNKNOWN"):
                    continue
                for rbox in reg_data["boxes"]:
                    rx1, ry1, rx2, ry2 = rbox
                    # Overlap between macro bounding box and region fence
                    ov_x = max(0.0, min(inst["x2"], rx2) - max(inst["x1"], rx1))
                    ov_y = max(0.0, min(inst["y2"], ry2) - max(inst["y1"], ry1))
                    
                    if ov_x > 0.001 and ov_y > 0.001:
                        # Overlap exists!
                        is_member = (assigned_region == reg_name)
                        # Check complete containment: macro inside region
                        is_contained = (inst["x1"] >= rx1 - 0.001 and inst["y1"] >= ry1 - 0.001 and
                                        inst["x2"] <= rx2 + 0.001 and inst["y2"] <= ry2 + 0.001)
                        
                        if is_member:
                            # Macro is assigned to this region, but does it protrude outside the fence?
                            if not is_contained:
                                violations["region_macro_collisions"].append({
                                    "instance": inst_name,
                                    "master": inst["master"],
                                    "region": reg_name,
                                    "assigned": True,
                                    "violation_type": "PROTRUDING_FROM_ASSIGNED_FENCE",
                                    "macro_bbox": (inst["x1"], inst["y1"], inst["x2"], inst["y2"]),
                                    "region_bbox": rbox,
                                    "overlap_area_um2": round(ov_x * ov_y, 3)
                                })
                        else:
                            # Macro is NOT assigned to this region (e.g. Core macro or other domain macro)
                            # but physically intersects/overlaps the foreign voltage fence!
                            violations["region_macro_collisions"].append({
                                "instance": inst_name,
                                "master": inst["master"],
                                "region": reg_name,
                                "assigned": False,
                                "violation_type": "FOREIGN_MACRO_ENCROACHMENT",
                                "macro_bbox": (inst["x1"], inst["y1"], inst["x2"], inst["y2"]),
                                "region_bbox": rbox,
                                "overlap_area_um2": round(ov_x * ov_y, 3)
                            })

        # 2. Pairwise Collision & Channel Checks
        n = len(instances)
        for i in range(n):
            a = instances[i]
            for j in range(i + 1, n):
                b = instances[j]

                # Check if both have known positive bounding boxes
                if a["width"] == 0 or b["width"] == 0:
                    continue

                # Hard Overlap: (x1 < x2' and x2 > x1') and (y1 < y2' and y2 > y1')
                overlap_x = max(0.0, min(a["x2"], b["x2"]) - max(a["x1"], b["x1"]))
                overlap_y = max(0.0, min(a["y2"], b["y2"]) - max(a["y1"], b["y1"]))

                if overlap_x > 0.001 and overlap_y > 0.001:
                    violations["hard_collisions"].append({
                        "inst_a": a["name"],
                        "inst_b": b["name"],
                        "master_a": a["master"],
                        "master_b": b["master"],
                        "overlap_area_um2": round(overlap_x * overlap_y, 3),
                        "bbox_a": (a["x1"], a["y1"], a["x2"], a["y2"]),
                        "bbox_b": (b["x1"], b["y1"], b["x2"], b["y2"])
                    })
                elif a["type"] == "MACRO" and b["type"] == "MACRO":
                    # Check Channel Spacing & Halo Clearance
                    dist_x = max(0.0, max(a["x1"], b["x1"]) - min(a["x2"], b["x2"]))
                    dist_y = max(0.0, max(a["y1"], b["y1"]) - min(a["y2"], b["y2"]))
                    spacing = max(dist_x, dist_y)

                    if spacing < min_channel:
                        violations["halo_violations"].append({
                            "inst_a": a["name"],
                            "inst_b": b["name"],
                            "spacing_um": round(spacing, 3),
                            "required_min_channel_um": min_channel,
                            "deficit_um": round(min_channel - spacing, 3)
                        })

        # 3. Site Snapping check for macros
        if self.row_height_um > 0:
            for inst in instances:
                if inst["type"] == "MACRO":
                    # Check site row alignment against manifest row height
                    rem = round(inst["y1"] % self.row_height_um, 3)
                    if 0.005 < rem < (self.row_height_um - 0.005):
                        violations["site_misalignments"].append({
                            "instance": inst["name"],
                            "y_origin_um": inst["y1"],
                            "row_height_um": self.row_height_um,
                            "residual_um": rem
                        })

        violations["total_violations"] = (
            len(violations["hard_collisions"]) +
            len(violations["halo_violations"]) +
            len(violations["die_out_of_bounds"]) +
            len(violations["site_misalignments"]) +
            len(violations["region_macro_collisions"])
        )
        return violations

    # =========================================================================
    # IEEE 1801 / UPF Multi-Domain & PDN Physical Verification Engine
    # =========================================================================
    def parse_upf(self, upf_path: str) -> Dict[str, Any]:
        """Extracts power domains, nominal voltages, elements, and level shifters from UPF."""
        upf_data = {
            "domains": {},          # name -> {"voltage": float, "elements": list, "switched": bool}
            "level_shifters": [],   # list of {"name": str, "domain": str, "rule": str}
            "isolations": []        # list of {"name": str, "domain": str, "clamp": int}
        }
        if not os.path.exists(upf_path):
            return upf_data

        with open(upf_path, "r", errors="ignore") as f:
            content = f.read()

        # Parse create_power_domain
        # e.g. create_power_domain PD_NPU -elements {u_npu}
        # e.g. create_power_domain PD_TOP -include_scope
        dom_matches = re.finditer(r'create_power_domain\s+([a-zA-Z0-9_]+)(.*?)(?=(?:create_power_domain|set_domain_supply_net|create_power_switch|set_level_shifter|set_isolation|add_power_state|\Z))', content, re.DOTALL)
        for dm in dom_matches:
            dname = dm.group(1)
            body = dm.group(2)
            elems = []
            elem_m = re.search(r'-elements\s+\{([^}]+)\}', body)
            if elem_m:
                elems = elem_m.group(1).split()
            upf_data["domains"][dname] = {
                "name": dname,
                "elements": elems,
                "voltage": 1.80, # default fallback
                "switched": False
            }

        # Parse power switches (switched domains)
        sw_matches = re.finditer(r'create_power_switch\s+[a-zA-Z0-9_]+\s+-domain\s+([a-zA-Z0-9_]+)', content)
        for sw in sw_matches:
            dname = sw.group(1)
            if dname in upf_data["domains"]:
                upf_data["domains"][dname]["switched"] = True

        # Parse voltages from set_domain_supply_net ... -voltage <val> and add_power_state
        for vm in re.finditer(r'set_domain_supply_net\s+([a-zA-Z0-9_]+)[^\n]*?-voltage\s+([0-9\.]+)', content):
            dname, v_val = vm.group(1), float(vm.group(2))
            if dname in upf_data["domains"]:
                upf_data["domains"][dname]["voltage"] = v_val
        state_matches = re.finditer(r'add_power_state\s+([a-zA-Z0-9_]+)[^\n]*?-state\s+\w+\s+\{([0-9\.]+)\}', content)
        for sm in state_matches:
            dname = sm.group(1)
            v_val = float(sm.group(2))
            if dname in upf_data["domains"]:
                upf_data["domains"][dname]["voltage"] = v_val

        # Fallback heuristic only for generic top/lowpwr names
        for dname, dinfo in upf_data["domains"].items():
            if "lowpwr" in dname.lower():
                dinfo["voltage"] = 0.95
            elif "top" in dname.lower():
                dinfo["voltage"] = 1.80

        # Parse level shifters
        ls_matches = re.finditer(r'set_level_shifter\s+([a-zA-Z0-9_]+)\s+-domain\s+([a-zA-Z0-9_]+)(.*?)(?=(?:set_level_shifter|\Z|\n\s*\n))', content, re.DOTALL)
        for lm in ls_matches:
            upf_data["level_shifters"].append({
                "name": lm.group(1),
                "domain": lm.group(2),
                "rule": lm.group(3).strip()
            })

        return upf_data

    def get_special_nets_geometry(self) -> Dict[str, List[Dict[str, Any]]]:
        """
        Parses multi-line SPECIALNETS with DEF '*' coordinate inheritance into structured geometry.
        Returns: net_name -> list of {"layer": str, "shape": str, "box": (x1, y1, x2, y2), "is_via": bool}
        """
        special_nets: Dict[str, List[Dict[str, Any]]] = {}
        in_sn = False
        buf: List[str] = []

        def _flush_sn(rec: str):
            parts = rec.split()
            if len(parts) < 2 or parts[0] != "-":
                return
            net_name = parts[1]
            special_nets.setdefault(net_name, [])
            # Split into ROUTED / NEW sub-clauses
            clauses = re.split(r'(?=\+\s*ROUTED|\bNEW\b)', rec)
            for cl in clauses:
                lay_m = re.search(r'(?:ROUTED|NEW)\s+([a-zA-Z0-9_]+)\s+(\d+)', cl)
                if not lay_m or "+ SHAPE DRCFILL" in cl:
                    continue
                layer = lay_m.group(1)
                width_um = int(lay_m.group(2)) / self.units
                shape_type = "STRIPE"
                sm = re.search(r'\+\s+SHAPE\s+([a-zA-Z0-9_]+)', cl)
                if sm:
                    shape_type = sm.group(1)

                raw_pts = re.findall(r'\(\s*(-?\d+|\*)\s+(-?\d+|\*)\s*\)', cl)
                resolved_pts: List[Tuple[float, float]] = []
                prev_x, prev_y = None, None
                for rx, ry in raw_pts:
                    px = prev_x if rx == "*" else int(rx) / self.units
                    py = prev_y if ry == "*" else int(ry) / self.units
                    if px is not None and py is not None:
                        resolved_pts.append((px, py))
                        prev_x, prev_y = px, py

                hw = max(0.1, width_um / 2.0)
                if len(resolved_pts) >= 2:
                    for k in range(len(resolved_pts) - 1):
                        x1_um, y1_um = resolved_pts[k]
                        x2_um, y2_um = resolved_pts[k + 1]
                        special_nets[net_name].append({
                            "layer": layer,
                            "shape": shape_type,
                            "box": (min(x1_um, x2_um) - hw, min(y1_um, y2_um) - hw,
                                    max(x1_um, x2_um) + hw, max(y1_um, y2_um) + hw),
                            "is_via": False,
                        })
                elif len(resolved_pts) == 1:
                    vx, vy = resolved_pts[0]
                    special_nets[net_name].append({
                        "layer": layer,
                        "shape": "VIA",
                        "box": (vx - 0.2, vy - 0.2, vx + 0.2, vy + 0.2),
                        "point": (vx, vy),
                        "is_via": True,
                    })

        with open(self.def_path, "r", errors="ignore") as f:
            for line in f:
                s = line.strip()
                if s.startswith("SPECIALNETS"):
                    in_sn = True
                    continue
                if not in_sn:
                    continue
                if s.startswith("END SPECIALNETS"):
                    if buf:
                        _flush_sn(" ".join(buf))
                    break
                if s.startswith("-") and buf:
                    _flush_sn(" ".join(buf))
                    buf = [s]
                elif s.startswith("-") or buf:
                    buf.append(s)
                if buf and s.endswith(";"):
                    _flush_sn(" ".join(buf))
                    buf = []
        return special_nets

    def check_pdn_continuity_and_domains(self, upf_path: Optional[str] = None) -> Dict[str, Any]:
        """
        Deep Physical Power Integrity & Multi-Domain Audit:
        1. Multi-Voltage Short Circuit Detector (Geometric overlap between VDD_A and VDD_B)
        2. Supply-to-Ground Shorts (VDD vs VSS)
        3. Power Pad to Core Mesh Continuity (Trunk bridge verification)
        4. Cross-Domain Level-Shifter Placement Audit (Detection & fence proximity)
        """
        # Discover UPF if not given
        if not upf_path:
            import glob
            power_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(self.def_path))), "power")
            upfs = sorted(glob.glob(os.path.join(power_dir, "*.upf")))
            if upfs:
                upf_path = upfs[0]

        upf_data = self.parse_upf(upf_path) if upf_path else {"domains": {}, "level_shifters": [], "isolations": []}
        special_nets = self.get_special_nets_geometry()
        instances = self.get_placed_instances(filter_macros=False)

        results = {
            "domains": upf_data["domains"],
            "power_shorts": [],
            "pdn_macro_collisions": [],
            "domain_fence_intrusions": [],
            "pad_continuity": {
                "total_power_pads": 0,
                "connected_pads": 0,
                "unconnected_pads": [],
            },
            "level_shifter_audit": {
                "total_shifters": 0,
                "displaced_shifters": [],
                "missing_shifters": [],
            },
            "power_switch_audit": {
                "total_switches": 0,
                "displaced_switches": [],
                "missing_domains": [],
            },
            "total_power_violations": 0
        }

        # --- 1. DETECT VOLTAGE SHORTS (Spatial Bucket Intersect) ---
        # Group shapes by layer and spatial grid bucket (100um x 100um) for O(N) performance
        bucket_size = 100.0
        layer_buckets: Dict[str, Dict[Tuple[int, int], List[Tuple[str, Tuple[float, float, float, float]]]]] = {}

        pwr_ground_nets = [n for n in special_nets.keys() if any(k in n.upper() for k in ("VDD", "VSS", "VCCD", "VSSD", "VPWR", "VGND"))]

        for net_name in pwr_ground_nets:
            for sbox in special_nets[net_name]:
                if sbox["is_via"]:
                    continue
                layer = sbox["layer"]
                bx1, by1, bx2, by2 = sbox["box"]
                if layer not in layer_buckets:
                    layer_buckets[layer] = {}

                # Insert into overlapping grid buckets
                gx1 = int(math.floor(bx1 / bucket_size))
                gx2 = int(math.floor(bx2 / bucket_size))
                gy1 = int(math.floor(by1 / bucket_size))
                gy2 = int(math.floor(by2 / bucket_size))

                entry = (net_name, sbox["box"])
                for gx in range(gx1, gx2 + 1):
                    for gy in range(gy1, gy2 + 1):
                        bkey = (gx, gy)
                        if bkey not in layer_buckets[layer]:
                            layer_buckets[layer][bkey] = []
                        layer_buckets[layer][bkey].append(entry)

        # Cross check only shapes within same bucket
        seen_pairs = set()
        for layer, buckets in layer_buckets.items():
            for bkey, items in buckets.items():
                n_items = len(items)
                if n_items < 2:
                    continue
                for i in range(n_items):
                    net_a, box_a = items[i]
                    for j in range(i + 1, n_items):
                        net_b, box_b = items[j]
                        if net_a == net_b:
                            continue

                        is_vss_a = "VSS" in net_a.upper() or "VGND" in net_a.upper()
                        is_vss_b = "VSS" in net_b.upper() or "VGND" in net_b.upper()
                        if is_vss_a and is_vss_b:
                            continue

                        pair_id = (min(id(box_a), id(box_b)), max(id(box_a), id(box_b)))
                        if pair_id in seen_pairs:
                            continue
                        seen_pairs.add(pair_id)

                        ax1, ay1, ax2, ay2 = box_a
                        bx1, by1, bx2, by2 = box_b
                        ov_x = max(0.0, min(ax2, bx2) - max(ax1, bx1))
                        ov_y = max(0.0, min(ay2, by2) - max(ay1, by1))
                        if ov_x > 0.005 and ov_y > 0.005:
                            results["power_shorts"].append({
                                "net_a": net_a,
                                "net_b": net_b,
                                "layer": layer,
                                "overlap_um2": round(ov_x * ov_y, 4),
                                "overlap_box": (max(ax1, bx1), max(ay1, by1), min(ax2, bx2), min(ay2, by2)),
                                "type": "SUPPLY_TO_GROUND_SHORT" if (is_vss_a != is_vss_b) else "CROSS_DOMAIN_VOLTAGE_SHORT"
                            })

        # --- 2. PDN-MACRO & DOMAIN-PDN COLLISION / INTRUSION DETECTION ---
        # A. PDN Followpin / Low-Metal Macro Collisions
        # Standard macros (SRAMs) internally reserve low routing/followpin metals.
        # Core followpins or local low-metal straps must NEVER penetrate macro interiors!
        macros = [inst for inst in instances if inst["type"] == "MACRO"]
        for m in macros:
            mx1, my1, mx2, my2 = m["x1"], m["y1"], m["x2"], m["y2"]
            for net_name, shapes in special_nets.items():
                for sa in shapes:
                    if sa["is_via"]:
                        continue
                    # Followpins on low-level metals
                    if self.low_metal_layers and sa["layer"] in self.low_metal_layers:
                        sx1, sy1, sx2, sy2 = sa["box"]
                        ov_x = max(0.0, min(mx2, sx2) - max(mx1, sx1))
                        ov_y = max(0.0, min(my2, sy2) - max(my1, sy1))
                        if ov_x > 0.01 and ov_y > 0.01:
                            results["pdn_macro_collisions"].append({
                                "macro": m["name"],
                                "master": m["master"],
                                "net": net_name,
                                "layer": sa["layer"],
                                "shape": sa["shape"],
                                "overlap_um2": round(ov_x * ov_y, 3),
                                "macro_box": (mx1, my1, mx2, my2),
                                "shape_box": sa["box"],
                                "type": "FOLLOWPIN_MACRO_INTERIOR_COLLISION"
                            })

        # B. Domain-to-Domain PDN Grid Intrusion
        # If net belongs to Domain A (e.g. VDD_PD_NPU), its followpins and local straps
        # must NOT escape Domain A's voltage fence or intrude into Domain B's fence!
        for dname, rdata in self.regions.items():
            if rdata.get("type") not in ("FENCE", "UNKNOWN"):
                continue
            for rbox in rdata["boxes"]:
                rx1, ry1, rx2, ry2 = rbox
                for net_name, shapes in special_nets.items():
                    # Identify if this net is dedicated to a DIFFERENT domain
                    is_foreign_domain = False
                    for other_dname in self.regions.keys():
                        if other_dname != dname and other_dname.lower() in net_name.lower():
                            is_foreign_domain = True
                            break

                    if is_foreign_domain:
                        for sa in shapes:
                            if sa["is_via"]:
                                continue
                            sx1, sy1, sx2, sy2 = sa["box"]
                            ov_x = max(0.0, min(rx2, sx2) - max(rx1, sx1))
                            ov_y = max(0.0, min(ry2, sy2) - max(ry1, sy1))
                            if ov_x > 0.01 and ov_y > 0.01:
                                results["domain_fence_intrusions"].append({
                                    "region": dname,
                                    "foreign_net": net_name,
                                    "layer": sa["layer"],
                                    "shape": sa["shape"],
                                    "overlap_um2": round(ov_x * ov_y, 3),
                                    "region_box": rbox,
                                    "shape_box": sa["box"],
                                    "type": "FOREIGN_PDN_FENCE_INTRUSION"
                                })

        # --- 2B. DOMAIN PDN ESCAPE INTO PD_TOP & RING INTEGRITY ---
        for dname, rdata in self.regions.items():
            if not dname.startswith("PD_") or dname == "PD_TOP" or not rdata.get("boxes"):
                continue
            rbox = rdata["boxes"][0]
            rx1, ry1, rx2, ry2 = rbox
            d_net = f"VDD_{dname}"
            d_shapes = special_nets.get(d_net, [])
            dom_pads = [
                inst for inst in instances
                if inst["type"] == "PAD" and f"pad_vdd_{dname.lower()}" in inst["name"].lower()
            ]
            def _in_pad_trunk_corridor(bx1: float, by1: float, bx2: float, by2: float) -> bool:
                for dp in dom_pads:
                    px1, py1, px2, py2 = dp["x1"], dp["y1"], dp["x2"], dp["y2"]
                    cx_ok = (bx1 >= px1 - 15.0 and bx2 <= px2 + 15.0)
                    cy_ok = (by1 >= min(py1, ry1) - 15.0 and by2 <= max(py2, ry2) + 15.0)
                    if cx_ok and cy_ok:
                        return True
                return False
            ring_cnt = sum(1 for sa in d_shapes if sa.get("shape") == "RING")
            if ring_cnt == 0:
                results["domain_fence_intrusions"].append({
                    "region": dname,
                    "foreign_net": d_net,
                    "layer": f"{self.trunk_layer}/{self.top_layer}" if self.trunk_layer else self.top_layer,
                    "shape": "RING",
                    "overlap_um2": 0.0,
                    "region_box": rbox,
                    "shape_box": rbox,
                    "type": "MISSING_DOMAIN_RING"
                })
            for sa in d_shapes:
                sx1, sy1, sx2, sy2 = sa["box"]
                if _in_pad_trunk_corridor(sx1, sy1, sx2, sy2):
                    continue
                if sa["is_via"]:
                    if sx1 < rx1 - 10.0 or sy1 < ry1 - 10.0 or sx2 > rx2 + 10.0 or sy2 > ry2 + 10.0:
                        results["domain_fence_intrusions"].append({
                            "region": dname,
                            "foreign_net": d_net,
                            "layer": sa["layer"],
                            "shape": sa["shape"],
                            "overlap_um2": 0.0,
                            "region_box": rbox,
                            "shape_box": sa["box"],
                            "type": "DOMAIN_ORPHAN_VIA"
                        })
                    continue
                tol = 10.0 if sa.get("shape") in ("RING", "STRIPE") else 1.0
                if sx1 < rx1 - tol or sy1 < ry1 - tol or sx2 > rx2 + tol or sy2 > ry2 + tol:
                    results["domain_fence_intrusions"].append({
                        "region": dname,
                        "foreign_net": d_net,
                        "layer": sa["layer"],
                        "shape": sa["shape"],
                        "overlap_um2": 0.0,
                        "region_box": rbox,
                        "shape_box": sa["box"],
                        "type": "DOMAIN_PDN_ESCAPE"
                    })

        # --- 3. POWER PAD TO CORE CONTINUITY (Trunk Bridge Verification) ---
        _pwr_keys = ("vdd", "vss") + ((self.pwr_master_rx.lower(),) if self.pwr_master_rx else ()) + ((self.gnd_master_rx.lower(),) if self.gnd_master_rx else ())
        _vdd_keys = ("vdd",) + ((self.pwr_master_rx.lower(),) if self.pwr_master_rx else ())
        power_pads = [
            inst for inst in instances
            if inst["type"] == "PAD"
            and any(k in inst["name"].lower() for k in _pwr_keys)
            and not any(k in inst["name"].lower() for k in ("vddio", "vssio"))
        ]
        results["pad_continuity"]["total_power_pads"] = len(power_pads)
        dx1, dy1, dx2, dy2 = self.die_area_um or (0.0, 0.0, 2000.0, 2000.0)

        # Build domain power net candidates (e.g. PD_ALU -> ("alu", "VDD_PD_ALU"))
        _dom_net_map = {}
        for dname in list(self.regions.keys()) + list((upf_data.get("domains") or {}).keys()):
            if not dname or dname.upper() == "PD_TOP":
                continue
            cand_net = f"VDD_{dname}"
            if cand_net not in special_nets:
                for sn in special_nets:
                    if sn.upper().startswith("VDD_") and dname.lower() in sn.lower():
                        cand_net = sn
                        break
            short = dname[3:].lower() if dname.upper().startswith("PD_") else dname.lower()
            if short:
                _dom_net_map[short] = cand_net
            _dom_net_map[dname.lower()] = cand_net
        for sn in special_nets:
            if sn.upper().startswith("VDD_PD_"):
                short = sn[7:].lower()
                if short:
                    _dom_net_map.setdefault(short, sn)
                _dom_net_map.setdefault(sn[4:].lower(), sn)

        # Check if pad terminal has overlapping SBox or trunk
        for pad in power_pads:
            pad_name = pad["name"]
            p_low = pad_name.lower()
            if "vddio" in p_low:
                target_net = "VDDIO" if "VDDIO" in special_nets else "VDD"
            elif "vssio" in p_low:
                target_net = "VSSIO" if "VSSIO" in special_nets else "VSS"
            elif any(k in p_low for k in _vdd_keys):
                target_net = "VDD"
                for dom_tok, dom_net in sorted(_dom_net_map.items(), key=lambda kv: len(kv[0]), reverse=True):
                    if re.search(rf"(?:^|_){re.escape(dom_tok)}(?:_|\d|$)", p_low):
                        target_net = dom_net
                        break
            else:
                target_net = "VSS"

            px1, py1, px2, py2 = pad["x1"], pad["y1"], pad["x2"], pad["y2"]
            if py1 < dy1 + 250.0:  # South pad
                pad_search_box = (px1 - 10.0, py1 - 5.0, px2 + 10.0, py2 + 25.0)
            elif py2 > dy2 - 250.0:  # North pad
                pad_search_box = (px1 - 10.0, py1 - 25.0, px2 + 10.0, py2 + 5.0)
            elif px1 < dx1 + 250.0:  # West pad
                pad_search_box = (px1 - 5.0, py1 - 10.0, px2 + 25.0, py2 + 10.0)
            else:  # East pad
                pad_search_box = (px1 - 25.0, py1 - 10.0, px2 + 5.0, py2 + 10.0)

            # Search if any shape of target_net overlaps with pad terminal area
            connected = False
            bx1_s, by1_s, bx2_s, by2_s = pad_search_box
            for sbox in special_nets.get(target_net, []):
                sx1, sy1, sx2, sy2 = sbox["box"]
                ov_x = max(0.0, min(bx2_s, sx2) - max(bx1_s, sx1))
                ov_y = max(0.0, min(by2_s, sy2) - max(by1_s, sy1))
                if ov_x > 0.01 and ov_y > 0.01:
                    connected = True
                    break

            if connected:
                results["pad_continuity"]["connected_pads"] += 1
            else:
                results["pad_continuity"]["unconnected_pads"].append({
                    "pad_name": pad_name,
                    "target_net": target_net,
                    "location": (pad["x1"], pad["y1"])
                })

        # --- 3. LEVEL SHIFTER CELL AUDIT ---
        # Find all instantiated level shifters
        ls_cells = [inst for inst in instances if "lpflow_lsbuf" in inst["master"].lower() or "level_shifter" in inst["master"].lower()]
        results["level_shifter_audit"]["total_shifters"] = len(ls_cells)

        # Audit physical placement relative to domain fences
        for ls in ls_cells:
            ls_x = (ls["x1"] + ls["x2"]) / 2.0
            ls_y = (ls["y1"] + ls["y2"]) / 2.0

            # Distance to nearest region fence boundary
            min_fence_dist = 999999.0
            nearest_region = None
            for rname, rdata in self.regions.items():
                for rbox in rdata["boxes"]:
                    rx1, ry1, rx2, ry2 = rbox
                    # Distance to rectangle perimeter
                    dx = max(0.0, max(rx1 - ls_x, ls_x - rx2))
                    dy = max(0.0, max(ry1 - ls_y, ls_y - ry2))
                    dist = math.hypot(dx, dy)
                    if dist < min_fence_dist:
                        min_fence_dist = dist
                        nearest_region = rname

            # Level shifters should be placed within 50um of domain fence
            if min_fence_dist > 50.0:
                results["level_shifter_audit"]["displaced_shifters"].append({
                    "cell_name": ls["name"],
                    "master": ls["master"],
                    "location": (ls["x1"], ls["y1"]),
                    "nearest_region": nearest_region,
                    "distance_um": round(min_fence_dist, 2)
                })

        # --- 4. POWER SWITCH CELL AUDIT (Switched Domains) ---
        # Find all physical power switches using manifest switch master or generic keywords
        _sw_master = (self.switch_master or "").lower()
        ps_cells = [
            inst for inst in instances
            if "power_switch" in inst["master"].lower()
            or "power_switch" in inst["name"].lower()
            or (_sw_master and inst["master"].lower() == _sw_master)
        ]
        results["power_switch_audit"]["total_switches"] = len(ps_cells)

        # Check that switched UPF domains have power switches physically inside or on perimeter
        for dname, dinfo in upf_data.get("domains", {}).items():
            if dinfo.get("switched", False):
                # Switched domain must have power switches!
                rdata = self.regions.get(dname)
                if not rdata:
                    continue
                # Count power switches inside or adjacent (<= 15um) to region fence
                switches_in_domain = 0
                for rbox in rdata["boxes"]:
                    rx1, ry1, rx2, ry2 = rbox
                    for ps in ps_cells:
                        px = (ps["x1"] + ps["x2"]) / 2.0
                        py = (ps["y1"] + ps["y2"]) / 2.0
                        # Is switch inside or on boundary?
                        if (rx1 - 15.0 <= px <= rx2 + 15.0) and (ry1 - 15.0 <= py <= ry2 + 15.0):
                            switches_in_domain += 1

                if switches_in_domain == 0:
                    results["power_switch_audit"]["missing_domains"].append(dname)

        # Switched domains mandate at least one power switch per domain
        missing_sw_count = len(results["power_switch_audit"]["missing_domains"])

        # Check for rogue/displaced switches placed far away from any switched domain
        for ps in ps_cells:
            px = (ps["x1"] + ps["x2"]) / 2.0
            py = (ps["y1"] + ps["y2"]) / 2.0
            min_dist = 999999.0
            nearest_d = None
            for dname, rdata in self.regions.items():
                for rbox in rdata["boxes"]:
                    rx1, ry1, rx2, ry2 = rbox
                    dx = max(0.0, max(rx1 - px, px - rx2))
                    dy = max(0.0, max(ry1 - py, py - ry2))
                    dist = math.hypot(dx, dy)
                    if dist < min_dist:
                        min_dist = dist
                        nearest_d = dname

            if min_dist > 30.0:
                results["power_switch_audit"]["displaced_switches"].append({
                    "cell_name": ps["name"],
                    "master": ps["master"],
                    "location": (ps["x1"], ps["y1"]),
                    "nearest_region": nearest_d,
                    "distance_um": round(min_dist, 2)
                })

        results["total_power_violations"] = (
            len(results["power_shorts"]) +
            len(results["pdn_macro_collisions"]) +
            len(results["domain_fence_intrusions"]) +
            len(results["pad_continuity"]["unconnected_pads"]) +
            len(results["level_shifter_audit"]["displaced_shifters"]) +
            len(results["power_switch_audit"]["displaced_switches"]) +
            missing_sw_count
        )
        # --- 7. HARD MACRO PG CONTINUITY & TOP-METAL INTERIOR CROSSINGS ---
        hard_macros = [m for m in instances if m["type"] == "MACRO"]
        unpowered_macros = []
        top_crossings = 0
        m5_shapes = [
            s for net_shapes in special_nets.values() for s in net_shapes
            if (not self.top_layer or s.get("layer") == self.top_layer) and s.get("shape") == "STRIPE"
        ]
        all_pg_shapes = [s for net_name, net_shapes in special_nets.items() if net_name.startswith(("VDD", "VSS")) for s in net_shapes]
        for hm in hard_macros:
            mx1, my1, mx2, my2 = hm["x1"], hm["y1"], hm["x2"], hm["y2"]
            for s in m5_shapes:
                sx1, sy1, sx2, sy2 = s["box"]
                if sx1 < mx2 and sx2 > mx1 and sy1 < my2 and sy2 > my1:
                    top_crossings += 1
            has_pg_touch = any(
                s["box"][0] <= mx2 + 2.0 and s["box"][2] >= mx1 - 2.0 and s["box"][1] <= my2 + 2.0 and s["box"][3] >= my1 - 2.0
                for s in all_pg_shapes
            )
            if not has_pg_touch:
                unpowered_macros.append(hm["name"])
        results["macro_pg_audit"] = {
            "total_hard_macros": len(hard_macros),
            "powered_hard_macros": len(hard_macros) - len(unpowered_macros),
            "unpowered_hard_macros": unpowered_macros,
            "macro_top_crossings": top_crossings,
        }
        results["total_power_violations"] += len(unpowered_macros)
        return results


    # =========================================================================
    # Standard Cell Placement, Fence Confinement & Density Heatmap Engine
    # =========================================================================
    def audit_standard_cell_placement(self, upf_path: Optional[str] = None) -> Dict[str, Any]:
        """Audits component placement status (detects unplaced netlist cells),
        verifies mathematical enclosure of UPF power domain gates inside fences,
        and computes localized bin utilization heatmaps."""
        if not upf_path:
            import glob
            power_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(self.def_path))), "power")
            upfs = sorted(glob.glob(os.path.join(power_dir, "*.upf")))
            if upfs:
                upf_path = upfs[0]
        upf_data = self.parse_upf(upf_path) if upf_path else {}
        domain_elements = {}
        for dname, dinfo in upf_data.get("domains", {}).items():
            if dinfo.get("elements"):
                domain_elements[dname] = dinfo["elements"]

        results = {
            "total_components": 0,
            "placed_components": 0,
            "unplaced_components": 0,
            "placed_std_cells": 0,
            "unplaced_std_cells": [],
            "fence_violations": [],
            "density_heatmap": [],
            "density_hotspots": [],
            "total_placement_violations": 0
        }

        placed = []
        unplaced = []

        def _flush_audit_comp(rec: str):
            if any(st in rec for st in ("+ PLACED", "+ FIXED", "+ COVER", "+ FIRM")):
                m = re.search(r'-\s+(\S+)\s+(\S+)\s+.*?\+\s+(PLACED|FIXED|COVER|FIRM)\s*\(\s*(-?\d+)\s+(-?\d+)\s*\)\s*(\S+)', rec)
                if m:
                    placed.append({
                        "name": m.group(1),
                        "master": m.group(2),
                        "status": m.group(3),
                        "x": int(m.group(4)) / self.units,
                        "y": int(m.group(5)) / self.units,
                        "orient": m.group(6)
                    })
            elif rec.endswith(";"):
                toks = rec[1:-1].strip().split()
                if len(toks) >= 2:
                    unplaced.append({"name": toks[0], "master": toks[1]})

        with open(self.def_path, 'r', errors='ignore') as f:
            in_comps = False
            buf = []
            for line in f:
                s = line.strip()
                if s.startswith("COMPONENTS"):
                    in_comps = True
                    continue
                if in_comps:
                    if s.startswith("END COMPONENTS"):
                        if buf:
                            _flush_audit_comp(" ".join(buf))
                        break
                    if s.startswith("-") and buf:
                        _flush_audit_comp(" ".join(buf))
                        buf = [s]
                    elif s.startswith("-") or buf:
                        buf.append(s)
                    if buf and s.endswith(";"):
                        _flush_audit_comp(" ".join(buf))
                        buf = []

        results["total_components"] = len(placed) + len(unplaced)
        results["placed_components"] = len(placed)
        results["unplaced_components"] = len(unplaced)
        results["unplaced_std_cells"] = unplaced

        # Confinement check for standard cells
        for c in placed:
            cname = c["name"]
            cx, cy = c["x"], c["y"]
            # Exclude macro, pad, tap, switch, and level-shifter from pure logic cell fence audit
            is_infrastructure = any(k in cname.lower() for k in ("pad_", "sw_", "ls_", "tap_")) or \
                                any(k in c["master"].lower() for k in ("sram", "pad", "power_switch", "tap", "lsbuf"))
            if is_infrastructure:
                continue

            results["placed_std_cells"] += 1

            for dname, elems in domain_elements.items():
                rdata = self.regions.get(dname, {})
                boxes = rdata.get("boxes", [])
                if not boxes:
                    continue
                in_box = any(bx1 <= cx <= bx2 and by1 <= cy <= by2 for bx1, by1, bx2, by2 in boxes)
                belongs_to_domain = any(el in cname for el in elems)

                if belongs_to_domain and not in_box:
                    results["fence_violations"].append({
                        "cell": cname,
                        "master": c["master"],
                        "domain": dname,
                        "location": (round(cx, 3), round(cy, 3)),
                        "type": "DOMAIN_CELL_LEAKAGE_OUTSIDE_FENCE"
                    })
                elif not belongs_to_domain and in_box:
                    results["fence_violations"].append({
                        "cell": cname,
                        "master": c["master"],
                        "domain": dname,
                        "location": (round(cx, 3), round(cy, 3)),
                        "type": "FOREIGN_CELL_INTRUSION_INSIDE_FENCE"
                    })

        # Localized 10x10 Bin Density Heatmap Engine
        if self.die_area_um:
            dx1, dy1, dx2, dy2 = self.die_area_um
            dw = dx2 - dx1
            dh = dy2 - dy1
            nx, ny = 10, 10
            bin_w = dw / nx
            bin_h = dh / ny
            bin_area = bin_w * bin_h

            bin_cell_area = [[0.0 for _ in range(nx)] for _ in range(ny)]
            for c in placed:
                if "pad" in c["master"].lower() or "sram" in c["master"].lower():
                    continue
                bx = int((c["x"] - dx1) / bin_w)
                by = int((c["y"] - dy1) / bin_h)
                if 0 <= bx < nx and 0 <= by < ny:
                    _default_dims = (
                        (self.site_width_um * 3.0) if self.site_width_um > 0 else 1.0,
                        self.row_height_um if self.row_height_um > 0 else 1.0,
                    )
                    cell_w, cell_h = self.master_dims.get(c["master"], _default_dims)
                    bin_cell_area[by][bx] += (cell_w * cell_h)

            for by in range(ny):
                row = []
                for bx in range(nx):
                    util = (bin_cell_area[by][bx] / bin_area) * 100.0
                    row.append(round(util, 1))
                    if util > 70.0:
                        results["density_hotspots"].append({
                            "bin": (bx, by),
                            "utilization_pct": round(util, 1),
                            "box_um": (round(dx1 + bx * bin_w, 2), round(dy1 + by * bin_h, 2),
                                       round(dx1 + (bx + 1) * bin_w, 2), round(dy1 + (by + 1) * bin_h, 2))
                        })
                results["density_heatmap"].append(row)

        results["total_placement_violations"] = (
            len(results["unplaced_std_cells"]) +
            len(results["fence_violations"]) +
            len(results["density_hotspots"])
        )
        return results

    # =========================================================================
    # Electron Traceback Simulator (ETS) Engine
    # =========================================================================
    def trace_electrons(self, upf_path: Optional[str] = None) -> Dict[str, Any]:
        """Traces electrical continuity from peripheral supply pads through pad trunks,
        core rings, top power meshes, header power switch cells, down to regional followpins."""
        if not upf_path:
            import glob
            power_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(self.def_path))), "power")
            upfs = sorted(glob.glob(os.path.join(power_dir, "*.upf")))
            if upfs:
                upf_path = upfs[0]
        upf_data = self.parse_upf(upf_path) if upf_path else {}
        instances = self.get_placed_instances()
        special_nets = self.get_special_nets_geometry()

        trace_results = {
            "pad_injection": {},       # net -> {"pads": list, "injected_pads": int}
            "core_mesh_continuity": {},# net -> {"has_ring": bool, "has_stripes": bool, "segments": int}
            "power_switch_matrix": {}, # domain -> {"switches": int, "switched_rail": str, "connected": bool}
            "trace_tree": [],          # list of human-readable trace hops
            "starved_domains": [],     # domains with missing or disconnected power feeds
            "total_trace_violations": 0
        }

        # 1. Supply Pad Injection & Geometric Pad-to-Ring Bridge Verification (VDD + VSS)
        _pwr_keys = ("vdd", "vss") + ((self.pwr_master_rx.lower(),) if self.pwr_master_rx else ()) + ((self.gnd_master_rx.lower(),) if self.gnd_master_rx else ())
        _vdd_keys = ("vdd",) + ((self.pwr_master_rx.lower(),) if self.pwr_master_rx else ())
        power_pads = [
            inst for inst in instances
            if inst["type"] == "PAD"
            and any(k in inst["name"].lower() for k in _pwr_keys)
            and not any(k in inst["name"].lower() for k in ("vddio", "vssio"))
        ]
        dx1, dy1, dx2, dy2 = self.die_area_um or (0.0, 0.0, 2000.0, 2000.0)
        for pad in power_pads:
            pname = pad["name"]
            p_low = pname.lower()
            is_vdd = any(k in p_low for k in _vdd_keys)
            target_net = "VDD" if is_vdd else "VSS"
            for dname in upf_data.get("domains", {}).keys():
                if dname != "PD_TOP" and dname.lower() in p_low:
                    cand_net = f"{target_net}_{dname}"
                    if cand_net in special_nets:
                        target_net = cand_net
                    break
            px1, py1, px2, py2 = pad["x1"], pad["y1"], pad["x2"], pad["y2"]
            if py1 < dy1 + 250.0:
                pad_search_box = (px1 - 10.0, py1 - 5.0, px2 + 10.0, py2 + 25.0)
            elif py2 > dy2 - 250.0:
                pad_search_box = (px1 - 10.0, py1 - 25.0, px2 + 10.0, py2 + 5.0)
            elif px1 < dx1 + 250.0:
                pad_search_box = (px1 - 5.0, py1 - 10.0, px2 + 25.0, py2 + 10.0)
            else:
                pad_search_box = (px1 - 25.0, py1 - 10.0, px2 + 5.0, py2 + 10.0)
            bx1_s, by1_s, bx2_s, by2_s = pad_search_box
            pad_connected = False
            for sbox in special_nets.get(target_net, []):
                sx1, sy1, sx2, sy2 = sbox["box"]
                if min(bx2_s, sx2) - max(bx1_s, sx1) > 0.01 and min(by2_s, sy2) - max(by1_s, sy1) > 0.01:
                    pad_connected = True
                    break
            grp_key = "VDD" if is_vdd else "VSS"
            if grp_key not in trace_results["pad_injection"]:
                trace_results["pad_injection"][grp_key] = {"pads": [], "injected_pads": 0}
            trace_results["pad_injection"][grp_key]["pads"].append({
                "name": pname,
                "target_net": target_net,
                "connected": pad_connected,
                "location": (pad["x1"], pad["y1"])
            })
            if pad_connected:
                trace_results["pad_injection"][grp_key]["injected_pads"] += 1
            else:
                trace_results["starved_domains"].append({
                    "domain": target_net,
                    "reason": f"Unconnected supply pad {pname} ({target_net}) at ({pad['x1']:.2f}, {pad['y1']:.2f}) has no geometric bridge to ring"
                })

        # 2. Core Grid Continuity & Special Net Shape Tracing
        for net_name, shapes in special_nets.items():
            has_ring = any(s.get("shape") == "RING" for s in shapes)
            has_stripes = any(s.get("shape") == "STRIPE" for s in shapes)
            has_followpins = any(s.get("shape") == "FOLLOWPIN" for s in shapes)
            trace_results["core_mesh_continuity"][net_name] = {
                "has_ring": has_ring,
                "has_stripes": has_stripes,
                "has_followpins": has_followpins,
                "shape_count": len(shapes)
            }

        # Check Top Supply Mesh Continuity (BOTH VDD and VSS)
        top_vdd_ok = (
            "VDD" in trace_results["core_mesh_continuity"]
            and (trace_results["core_mesh_continuity"]["VDD"]["has_stripes"] or trace_results["core_mesh_continuity"]["VDD"]["shape_count"] > 10)
        )
        top_vss_ok = (
            "VSS" in trace_results["core_mesh_continuity"]
            and (trace_results["core_mesh_continuity"]["VSS"]["has_stripes"] or trace_results["core_mesh_continuity"]["VSS"]["shape_count"] > 10)
        )

        vdd_info = trace_results["pad_injection"].get("VDD", {"pads": [], "injected_pads": 0})
        vss_info = trace_results["pad_injection"].get("VSS", {"pads": [], "injected_pads": 0})
        vdd_total, vdd_conn = len(vdd_info["pads"]), vdd_info["injected_pads"]
        vss_total, vss_conn = len(vss_info["pads"]), vss_info["injected_pads"]
        is_block_mode = (len(power_pads) == 0)

        vdd_mesh = trace_results["core_mesh_continuity"].get("VDD", {})
        vss_mesh = trace_results["core_mesh_continuity"].get("VSS", {})
        vdd_block_ok = bool(vdd_mesh and (vdd_mesh.get("has_ring") or vdd_mesh.get("has_stripes") or vdd_mesh.get("has_followpins")))
        vss_block_ok = bool(vss_mesh and (vss_mesh.get("has_ring") or vss_mesh.get("has_stripes") or vss_mesh.get("has_followpins")))

        if is_block_mode:
            if vdd_block_ok:
                trace_results["trace_tree"].append(
                    f"[BLOCK MESH - VDD] Core Ring/Stripes/Followpins verified ({vdd_mesh.get('shape_count', 0)} shapes)"
                )
            else:
                trace_results["starved_domains"].append({
                    "domain": "PD_TOP (VDD)",
                    "reason": "Block-mode Top VDD Mesh missing ring/stripes/followpins"
                })
            if vss_block_ok:
                trace_results["trace_tree"].append(
                    f"[BLOCK MESH - VSS] Core Ring/Stripes/Followpins verified ({vss_mesh.get('shape_count', 0)} shapes)"
                )
            else:
                trace_results["starved_domains"].append({
                    "domain": "PD_TOP (VSS)",
                    "reason": "Block-mode Top VSS Mesh missing ring/stripes/followpins"
                })
        else:
            if top_vdd_ok and vdd_total > 0 and vdd_conn == vdd_total:
                trace_results["trace_tree"].append(
                    f"[PAD INJECTION - VDD] {vdd_conn}/{vdd_total} Peripheral VDD Pads ===(Pad Trunks)===> Core Ring ===> Top VDD Mesh"
                )
            elif not top_vdd_ok or vdd_total == 0:
                trace_results["starved_domains"].append({
                    "domain": "PD_TOP (VDD)",
                    "reason": "Top VDD Mesh has no connected pads or missing stripes"
                })

            if top_vss_ok and vss_total > 0 and vss_conn == vss_total:
                trace_results["trace_tree"].append(
                    f"[PAD INJECTION - VSS] {vss_conn}/{vss_total} Peripheral VSS Pads ===(Pad Trunks)===> Core Ring ===> Top VSS Mesh"
                )
            elif not top_vss_ok or vss_total == 0:
                trace_results["starved_domains"].append({
                    "domain": "PD_TOP (VSS)",
                    "reason": "Top VSS Mesh has no connected pads or missing stripes"
                })

        # 3. Power Switch Header Matrix & Switched Rail Tracing
        _sw_master = (self.switch_master or "").lower()
        switches = [
            inst for inst in instances
            if "power_switch" in inst["master"].lower()
            or "sw_" in inst["name"].lower()
            or (_sw_master and inst["master"].lower() == _sw_master)
        ]
        switched_domains = [dname for dname, dinfo in upf_data.get("domains", {}).items() if dinfo.get("switched", False)]

        for dname in switched_domains:
            dboxes = self.regions.get(dname, {}).get("boxes", [])
            if dboxes:
                sw_in_domain = [
                    s for s in switches
                    if any(bx1 - 5.0 <= ((s["x1"] + s["x2"]) / 2.0) <= bx2 + 5.0 and
                           by1 - 5.0 <= ((s["y1"] + s["y2"]) / 2.0) <= by2 + 5.0
                           for bx1, by1, bx2, by2 in dboxes)
                ]
            else:
                sw_in_domain = [s for s in switches if dname in s["name"]]
            switched_rail = f"VDD_{dname}"
            has_rail_mesh = switched_rail in special_nets and len(special_nets[switched_rail]) > 0
            connected = (len(sw_in_domain) > 0) and has_rail_mesh and top_vdd_ok

            trace_results["power_switch_matrix"][dname] = {
                "switches": len(sw_in_domain),
                "switched_rail": switched_rail,
                "connected": connected,
                "rail_shapes": len(special_nets.get(switched_rail, []))
            }

            if connected:
                trace_results["trace_tree"].append(
                    f"[SWITCH MATRIX] Top VDD Mesh ===> {len(sw_in_domain)} Header Switches ({dname}) ===(VPWR)===> Switched Rail {switched_rail} ({len(special_nets[switched_rail])} followpins/stripes)"
                )
            else:
                reason = []
                if len(sw_in_domain) == 0: reason.append("Zero power switches placed")
                if not has_rail_mesh: reason.append(f"Missing regional {switched_rail} PDN stripes")
                if not top_vdd_ok: reason.append("Top VDD feed unavailable")
                trace_results["starved_domains"].append({
                    "domain": dname,
                    "reason": ", ".join(reason)
                })

        # 4. Always-On Sub-Domain Dedicated Pad Tracing (e.g. PD_ALU)
        always_on_subdomains = [
            dname for dname, dinfo in upf_data.get("domains", {}).items()
            if not dinfo.get("switched", False) and dname != "PD_TOP"
        ]
        for dname in always_on_subdomains:
            rail = f"VDD_{dname}"
            dom_pads = [p for p in power_pads if f"pad_vdd_{dname.lower()}" in p["name"].lower()]
            rail_shapes = special_nets.get(rail, [])
            has_ring = any(s.get("shape") == "RING" for s in rail_shapes)
            if dom_pads and rail_shapes and has_ring:
                trace_results["trace_tree"].append(
                    f"[DEDICATED PAD] {dom_pads[0]['name']} ===(Pad Trunk {self.trunk_layer}/{self.top_layer})===> {rail} Ring/Stripes ({len(rail_shapes)} shapes)"
                )
            else:
                reason = []
                if not dom_pads: reason.append(f"Missing dedicated pad_vdd_{dname.lower()}")
                if not rail_shapes: reason.append(f"Missing {rail} PDN shapes")
                elif not has_ring: reason.append(f"Missing {rail} PDN ring")
                trace_results["starved_domains"].append({
                    "domain": dname,
                    "reason": ", ".join(reason)
                })

        # 5. Hard Macro Power Continuity
        hard_macros = [m for m in instances if m["type"] == "MACRO"]
        if hard_macros:
            all_pg_shapes = [s for net_name, net_shapes in special_nets.items() if net_name.startswith(("VDD", "VSS")) for s in net_shapes]
            powered_cnt = sum(
                1 for hm in hard_macros
                if any(s["box"][0] <= hm["x2"] + 2.0 and s["box"][2] >= hm["x1"] - 2.0 and s["box"][1] <= hm["y2"] + 2.0 and s["box"][3] >= hm["y1"] - 2.0 for s in all_pg_shapes)
            )
            if powered_cnt == len(hard_macros):
                trace_results["trace_tree"].append(
                    f"[MACRO POWER] {powered_cnt}/{len(hard_macros)} Hard Macros physically connected to VDD/VSS PG pins"
                )
            else:
                trace_results["starved_domains"].append({
                    "domain": "MACROS",
                    "reason": f"{len(hard_macros) - powered_cnt}/{len(hard_macros)} Hard Macros unpowered"
                })

        trace_results["total_trace_violations"] = len(trace_results["starved_domains"])
        return trace_results

    # =========================================================================
    # Terminal ASCII Floorplan & Topographic Renderer
    # =========================================================================
    def render_ascii_floorplan(self, width_chars: int = 64, height_chars: int = 30) -> str:
        """Renders a terminal-friendly ASCII floorplan showing macro placements,
        power domain fences, power switch arrays, and peripheral pads."""
        if not self.die_area_um:
            return "No DIEAREA defined in DEF."
        dx1, dy1, dx2, dy2 = self.die_area_um
        dw = dx2 - dx1
        dh = dy2 - dy1

        grid = [[" " for _ in range(width_chars)] for _ in range(height_chars)]

        # Outer die boundary
        for x in range(width_chars):
            grid[0][x] = "-"
            grid[height_chars - 1][x] = "-"
        for y in range(height_chars):
            grid[y][0] = "|"
            grid[y][width_chars - 1] = "|"
        grid[0][0] = "+"
        grid[0][width_chars - 1] = "+"
        grid[height_chars - 1][0] = "+"
        grid[height_chars - 1][width_chars - 1] = "+"

        def to_grid(x_um, y_um):
            gx = int(((x_um - dx1) / dw) * (width_chars - 1))
            gy = int(((y_um - dy1) / dh) * (height_chars - 1))
            gy = height_chars - 1 - gy
            gx = max(1, min(width_chars - 2, gx))
            gy = max(1, min(height_chars - 2, gy))
            return gx, gy

        # Render Power Domain Fences
        for rname, rdata in self.regions.items():
            for box in rdata.get("boxes", []):
                bx1, by1, bx2, by2 = box
                gx1, gy2 = to_grid(bx1, by1)
                gx2, gy1 = to_grid(bx2, by2)
                for y in range(gy1, gy2 + 1):
                    for x in range(gx1, gx2 + 1):
                        if y == gy1 or y == gy2:
                            grid[y][x] = "="
                        elif x == gx1 or x == gx2:
                            grid[y][x] = "#"
                tag = f" {rname} "
                ty = (gy1 + gy2) // 2
                tx = max(1, (gx1 + gx2 - len(tag)) // 2)
                for i, c in enumerate(tag):
                    if 0 <= tx + i < width_chars - 1:
                        grid[ty][tx + i] = c

        # Render Placed Components
        instances = self.get_placed_instances()
        for inst in instances:
            gx, gy = to_grid(inst["x1"], inst["y1"])
            mname = inst["master"].lower()
            iname = inst["name"].lower()
            if "sram" in mname:
                grid[gy][gx] = "M"
            elif "power_switch" in mname or "sw_" in iname:
                grid[gy][gx] = "S"
            elif "pad" in mname or "pad_" in iname:
                if grid[gy][gx] in (" ", "-", "|"):
                    grid[gy][gx] = "P"
            elif not "tap" in iname and grid[gy][gx] == " ":
                grid[gy][gx] = "."

        header = f"CHIP TOPOLOGY ASCII MAP (Die: {dw:.1f} x {dh:.1f} um)\nLegend: [P]=Pad, [M]=Macro SRAM, [S]=Power Switch, [=/#]=Domain Fence, [.]=Standard Cell\n"
        return header + "\n".join("".join(row) for row in grid)

def main():
    parser = argparse.ArgumentParser(description="Silis DEF Physical Design Verification & Electron Traceback Engine")
    parser.add_argument("def_file", help="Path to .def file")
    parser.add_argument("--pdk", type=str, default=None, help="Optional PDK ID override (auto-detected from DEF/macros when omitted)")
    subparsers = parser.add_subparsers(dest="command", help="Command")

    # summary
    subparsers.add_parser("summary", help="Print overall DEF summary")

    # check / verify
    chk_p = subparsers.add_parser("check", help="Run physical collision, halo, placement, and boundary verification")
    chk_p.add_argument("--halo", type=float, default=10.0, help="Macro halo margin in um (default: 10.0)")
    chk_p.add_argument("--channel", type=float, default=15.0, help="Minimum routing channel width in um (default: 15.0)")
    chk_p.add_argument("--verify-pdn", action="store_true", help="Also verify multi-voltage shorts and pad continuity")
    chk_p.add_argument("--verify-placement", action="store_true", help="Verify 100% standard cell placement and fence confinement")
    chk_p.add_argument("--trace-electrons", action="store_true", help="Run Electron Traceback Simulation from pads to switches")
    chk_p.add_argument("--verify-all", action="store_true", help="Run exhaustive physical, PDN, placement, and electron signoff")
    chk_p.add_argument("--upf", type=str, default="", help="Path to UPF power intent file")

    # pdn / power domain inspection
    pdn_p = subparsers.add_parser("pdn", help="Deep IEEE 1801 multi-voltage short, pad continuity & level shifter audit")
    pdn_p.add_argument("--upf", type=str, default="", help="Path to UPF power intent file")

    # placement audit
    audit_p = subparsers.add_parser("audit-placement", help="Standard cell placement status, UPF fence confinement, and density heatmap")
    audit_p.add_argument("--upf", type=str, default="", help="Path to UPF power intent file")

    # electron traceback
    trace_p = subparsers.add_parser("trace-electrons", help="Trace electrical continuity from peripheral pads to standard cells")
    trace_p.add_argument("--upf", type=str, default="", help="Path to UPF power intent file")

    # map / topology
    map_p = subparsers.add_parser("map", help="Render ASCII chip topology and power domain map")
    map_p.add_argument("-w", "--width", type=int, default=64, help="Map width in characters")
    map_p.add_argument("-H", "--height", type=int, default=26, help="Map height in characters")

    # components
    c_p = subparsers.add_parser("components", help="Search components")
    c_p.add_argument("-p", "--pattern", default="", help="Regex pattern")
    c_p.add_argument("-l", "--limit", type=int, default=50, help="Maximum entries")
    c_p.add_argument("--placed", action="store_true", help="Only placed components")
    c_p.add_argument("--macros", action="store_true", help="Only macros and IO pads")

    args = parser.parse_args()
    if not args.command:
        parser.print_help()
        sys.exit(1)

    inspector = DefInspector(args.def_file, pdk_name=args.pdk)

    if args.command == "summary":
        s = inspector.get_summary()
        print(f"DEF File: {s['file']} ({s['size_mb']} MB)")
        print(f"Units Distance: {s['units_dbu']} DBU/um")
        if s['die_area_um']:
            d = s['die_area_um']
            print(f"Die Area: ({d[0]:.3f}, {d[1]:.3f}) -> ({d[2]:.3f}, {d[3]:.3f}) um [Width: {s['die_width_um']:.3f} um, Height: {s['die_height_um']:.3f} um]")
        print(f"Total Components:   {s['components_count']}")
        print(f"I/O Pins:           {s['pins_count']}")
        print(f"Standard Nets:      {s['nets_count']}")
        print(f"Special Nets (PDN): {s['special_nets_count']}")
        print(f"Regions (Fences):   {s['regions_count']}")
        print(f"Groups:             {s['groups_count']}")

    elif args.command == "map":
        print(inspector.render_ascii_floorplan(width_chars=args.width, height_chars=args.height))

    elif args.command == "trace-electrons":
        upf_f = args.upf if hasattr(args, "upf") and args.upf else None
        tr = inspector.trace_electrons(upf_path=upf_f)
        print("=" * 70)
        print("SILIS ELECTRON TRACEBACK SIMULATION (ETS) REPORT")
        print("=" * 70)
        print("[ELECTRICAL SUPPLY CONTINUITY TREE]:")
        for hop in tr["trace_tree"]:
            print(f"  • {hop}")
        print("-" * 70)
        print(f"Total Trace Violations / Starvations: {tr['total_trace_violations']}")
        if tr["starved_domains"]:
            print("\n[CRITICAL POWER STARVATION WARNINGS]:")
            for sd in tr["starved_domains"]:
                print(f"  [STARVED DOMAIN] '{sd['domain']}': {sd['reason']}")
            sys.exit(1)
        else:
            print("\nPASSED: 100% electrical continuity verified from pads through switches to domains.")
            sys.exit(0)

    elif args.command == "audit-placement":
        upf_f = args.upf if hasattr(args, "upf") and args.upf else None
        aud = inspector.audit_standard_cell_placement(upf_path=upf_f)
        print("=" * 70)
        print("SILIS STANDARD CELL PLACEMENT & CONFINEMENT AUDIT")
        print("=" * 70)
        print(f"Total Components:       {aud['total_components']}")
        print(f"Placed Components:      {aud['placed_components']}")
        print(f"Unplaced Components:    {aud['unplaced_components']}")
        print(f"Placed Logic Gates:     {aud['placed_std_cells']}")
        print(f"UPF Fence Violations:   {len(aud['fence_violations'])}")
        print(f"Congestion Hotspots:    {len(aud['density_hotspots'])} (>70% utilization)")
        print(f"Total Placement Faults: {aud['total_placement_violations']}")
        print("-" * 70)

        if aud["unplaced_components"] > 0:
            print(f"\n[UNPLACED GATES DETECTED: {aud['unplaced_components']} components]:")
            for unp in aud["unplaced_std_cells"][:10]:
                print(f"  Unplaced: '{unp['name']}' ({unp['master']})")
            if aud["unplaced_components"] > 10:
                print(f"  ... and {aud['unplaced_components'] - 10} more unplaced instances.")

        if aud["fence_violations"]:
            print(f"\n[VOLTAGE DOMAIN FENCE CONFINEMENT VIOLATIONS]:")
            for fv in aud["fence_violations"][:10]:
                print(f"  [{fv['type']}] Cell '{fv['cell']}' ({fv['master']}) at {fv['location']} relative to '{fv['domain']}'")

        if aud["total_placement_violations"] == 0:
            print("\nPASSED: 100% netlist placed, zero fence violations, no congestion hotspots.")
            sys.exit(0)
        else:
            sys.exit(1)

    elif args.command == "check":
        v = inspector.check_collisions_and_drc(halo_um=args.halo, channel_tracks_um=args.channel)
        print("=" * 70)
        print("PHYSICAL DESIGN DATA-INTEGRITY & COLLISION REPORT")
        print("=" * 70)
        print(f"Hard Collisions:      {len(v['hard_collisions'])}")
        print(f"Halo / Channel Deficit: {len(v['halo_violations'])}")
        print(f"Out of Die Bounds:    {len(v['die_out_of_bounds'])}")
        print(f"Site Misalignments:   {len(v['site_misalignments'])}")
        print(f"Region-Macro Collisions: {len(v['region_macro_collisions'])}")
        print(f"Total DRC Infractions: {v['total_violations']}")
        print("-" * 70)

        if v["region_macro_collisions"]:
            print("\n[REGION-MACRO FENCE VIOLATIONS]:")
            for r in v["region_macro_collisions"]:
                vtype = r["violation_type"]
                print(f"  {r['instance']} ({r['master']}) <-> Region {r['region']} [{vtype}]")
                print(f"    Overlap Area: {r['overlap_area_um2']} um²")
                print(f"    Macro BBox: {r['macro_bbox']} | Region BBox: {r['region_bbox']}")

        if v["hard_collisions"]:
            print("\n[CRITICAL HARD COLLISIONS]:")
            for c in v["hard_collisions"]:
                print(f"  Overlap between {c['inst_a']} ({c['master_a']}) and {c['inst_b']} ({c['master_b']})")
                print(f"    Overlap Area: {c['overlap_area_um2']} um²")
                print(f"    BBox A: {c['bbox_a']} | BBox B: {c['bbox_b']}")

        if v["halo_violations"]:
            print("\n[HALO / CHANNEL CORRIDOR WARNINGS]:")
            for h in v["halo_violations"]:
                print(f"  Macros {h['inst_a']} <-> {h['inst_b']}: spacing {h['spacing_um']} um (required: {h['required_min_channel_um']} um, deficit: {h['deficit_um']} um)")

        if v["die_out_of_bounds"]:
            print("\n[OUT OF DIE BOUNDS]:")
            for o in v["die_out_of_bounds"]:
                print(f"  {o['instance']} ({o['master']}) outside die {o['die']}: bbox {o['bbox']}")

        if v["site_misalignments"]:
            print("\n[SITE ROW MISALIGNMENTS]:")
            for m in v["site_misalignments"]:
                print(f"  {m['instance']} y-origin {m['y_origin_um']} um not divisible by row height {m['row_height_um']} um (residual: {m['residual_um']} um)")

        upf_f = args.upf if hasattr(args, "upf") and args.upf else None
        verify_placement_flag = getattr(args, "verify_placement", False) or getattr(args, "verify_all", False)
        trace_flag = getattr(args, "trace_electrons", False) or getattr(args, "verify_all", False)
        pdn_flag = getattr(args, "verify_pdn", False) or getattr(args, "verify_all", False)

        has_placement_errors = False
        if verify_placement_flag:
            aud = inspector.audit_standard_cell_placement(upf_path=upf_f)
            print("\n" + "=" * 70)
            print("STANDARD CELL PLACEMENT & CONFINEMENT STATUS")
            print("=" * 70)
            print(f"Total Components:    {aud['total_components']}")
            print(f"Placed Components:   {aud['placed_components']}")
            print(f"Unplaced Components: {aud['unplaced_components']}")
            print(f"Placed Logic Gates:  {aud['placed_std_cells']}")
            print(f"UPF Fence Faults:    {len(aud['fence_violations'])}")
            if aud['unplaced_components'] > 0:
                print(f"\n[CRITICAL ERROR] DEF contains {aud['unplaced_components']} unplaced gates!")
                has_placement_errors = True
            if aud['fence_violations']:
                print(f"\n[CRITICAL ERROR] {len(aud['fence_violations'])} gates outside their assigned power domain fence!")
                has_placement_errors = True

        has_trace_errors = False
        if trace_flag:
            tr = inspector.trace_electrons(upf_path=upf_f)
            print("\n" + "=" * 70)
            print("ELECTRON TRACEBACK SIMULATION (ETS) CONTINUITY")
            print("=" * 70)
            for hop in tr["trace_tree"]:
                print(f"  • {hop}")
            if tr["starved_domains"]:
                print("\n[CRITICAL POWER STARVATION DETECTED]:")
                for sd in tr["starved_domains"]:
                    print(f"  [STARVED DOMAIN] '{sd['domain']}': {sd['reason']}")
                has_trace_errors = True

        if v["total_violations"] == 0 and not has_placement_errors and not has_trace_errors:
            if not pdn_flag:
                print("\nPASSED: Physical verification passed.")
                sys.exit(0)
        else:
            if not pdn_flag:
                sys.exit(1)

        if pdn_flag:
            args.command = "pdn"

    if args.command == "pdn":
        p = inspector.check_pdn_continuity_and_domains(upf_path=args.upf if hasattr(args, "upf") and args.upf else None)
        print("\n" + "=" * 70)
        print("SILIS MULTI-DOMAIN POWER INTEGRITY & CONTINUITY REPORT")
        print("=" * 70)
        if p["domains"]:
            print("[OPERATING VOLTAGES (IEEE 1801 UPF)]:")
            for dname, dinfo in p["domains"].items():
                sw_str = " [SWITCHED]" if dinfo.get("switched") else " [ALWAYS-ON]"
                print(f"  • {dname:<15}: {dinfo['voltage']:.3f} V{sw_str} (Elements: {dinfo.get('elements', [])})")
            print("-" * 70)

        print(f"Power Shorts / Overlaps:    {len(p['power_shorts'])}")
        print(f"PDN-Macro Interior Shorts:  {len(p['pdn_macro_collisions'])}")
        print(f"Foreign Domain Intrusions:  {len(p['domain_fence_intrusions'])}")
        print(f"Total Power Pads:           {p['pad_continuity']['total_power_pads']}")
        print(f"Connected Power Pads:       {p['pad_continuity']['connected_pads']}")
        print(f"Unconnected Power Pads:     {len(p['pad_continuity']['unconnected_pads'])}")
        print(f"Total Level Shifter Cells:  {p['level_shifter_audit']['total_shifters']}")
        print(f"Displaced Level Shifters:   {len(p['level_shifter_audit']['displaced_shifters'])}")
        print(f"Total Power Switch Cells:   {p['power_switch_audit']['total_switches']}")
        print(f"Displaced Power Switches:   {len(p['power_switch_audit']['displaced_switches'])}")
        _tot_sw = p['power_switch_audit']['total_switches']
        _unstr_sw = p['power_switch_audit'].get('unstrapped_switches', 0)
        _str_sw = p['power_switch_audit'].get('strapped_switches', _tot_sw - _unstr_sw)
        print(f"Strapped Power Switches:    {_str_sw}/{_tot_sw}")
        print(f"Unstrapped Power Switches:  {_unstr_sw}")
        _mpga = p.get("macro_pg_audit", {})
        print(f"Total Hard Macros:          {_mpga.get('total_hard_macros', 0)}")
        print(f"Powered Hard Macros:        {_mpga.get('powered_hard_macros', 0)}")
        print(f"Unpowered Hard Macros:      {len(_mpga.get('unpowered_hard_macros', []))}")
        print(f"Macro {inspector.top_layer or 'Top'} Interior Crossings: {_mpga.get('macro_top_crossings', 0)}")
        print(f"Total Power DRC Violations: {p['total_power_violations']}")
        print("-" * 70)

        if p["power_shorts"]:
            print("\n[CRITICAL POWER / GROUND SHORTS]:")
            for ps in p["power_shorts"]:
                print(f"  [{ps['type']}] Net '{ps['net_a']}' <-> Net '{ps['net_b']}' on layer {ps['layer']}")
                print(f"    Overlap Area: {ps['overlap_um2']} um² at box {ps['overlap_box']}")

        if p["pdn_macro_collisions"]:
            print("\n[PDN-MACRO INTERIOR PENETRATIONS]:")
            for pm in p["pdn_macro_collisions"][:10]:
                print(f"  Macro '{pm['macro']}' ({pm['master']}) intersected by {pm['net']} {pm['shape']} on {pm['layer']}")
                print(f"    Overlap Area: {pm['overlap_um2']} um² | Shape Box: {pm['shape_box']}")
            if len(p["pdn_macro_collisions"]) > 10:
                print(f"  ... and {len(p['pdn_macro_collisions']) - 10} more macro interior violations.")

        if p["domain_fence_intrusions"]:
            print("\n[FOREIGN POWER DOMAIN FENCE INTRUSIONS]:")
            for df in p["domain_fence_intrusions"][:10]:
                print(f"  Region '{df['region']}' invaded by foreign rail '{df['foreign_net']}' ({df['shape']} on {df['layer']})")
                print(f"    Overlap Area: {df['overlap_um2']} um² | Region Box: {df['region_box']}")
            if len(p["domain_fence_intrusions"]) > 10:
                print(f"  ... and {len(p['domain_fence_intrusions']) - 10} more foreign domain intrusions.")

        if p["pad_continuity"]["unconnected_pads"]:
            print("\n[UNCONNECTED SUPPLY PADS (FLOATING CORE MESH)]: ")
            for up in p["pad_continuity"]["unconnected_pads"]:
                print(f"  Pad '{up['pad_name']}' targeting rail '{up['target_net']}' has NO geometric metal bridge to Core Grid at {up['location']}")

        if p["level_shifter_audit"]["displaced_shifters"]:
            print("\n[DISPLACED LEVEL SHIFTERS (>50um from Fence)]: ")
            for ds in p["level_shifter_audit"]["displaced_shifters"]:
                print(f"  Cell '{ds['cell_name']}' ({ds['master']}) is {ds['distance_um']} um away from fence '{ds['nearest_region']}' at {ds['location']}")

        if p["power_switch_audit"]["displaced_switches"]:
            print("\n[DISPLACED POWER SWITCHES (>30um from Switched Fence)]: ")
            for dsw in p["power_switch_audit"]["displaced_switches"]:
                print(f"  Switch '{dsw['cell_name']}' ({dsw['master']}) is {dsw['distance_um']} um away from fence '{dsw['nearest_region']}' at {dsw['location']}")

        if p["power_switch_audit"]["missing_domains"]:
            print("\n[MISSING POWER SWITCHES IN SWITCHED DOMAIN]: ")
            for md in p["power_switch_audit"]["missing_domains"]:
                print(f"  Switched domain '{md}' has NO power switches placed inside or on its fence!")

        if p["total_power_violations"] == 0:
            print("\nPASSED: Zero power shorts, power pads connected, level shifters validated.")
            sys.exit(0)
        else:
            sys.exit(1)

    elif args.command == "components":
        instances = inspector.get_placed_instances(filter_macros=args.macros)
        regex = re.compile(args.pattern, re.IGNORECASE) if args.pattern else None
        count = 0
        for inst in instances:
            if regex and not (regex.search(inst["name"]) or regex.search(inst["master"])):
                continue
            fixed_str = "[FIXED]" if inst["fixed"] else "[PLACED]"
            print(f"  {inst['name']:<25} {inst['master']:<35} {fixed_str:<8} ({inst['x1']:.3f}, {inst['y1']:.3f}) -> ({inst['x2']:.3f}, {inst['y2']:.3f}) [{inst['orient']}]")
            count += 1
            if count >= args.limit:
                break
        print(f"\nDisplayed {count} components.")

if __name__ == '__main__':
    main()
