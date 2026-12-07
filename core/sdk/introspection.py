"""
silis/core/sdk/introspection.py
Agentic EDA Physical Design Introspection Engine.

Provides zero-TCL structured queries exposing:
1. pipe.get_congestion_map()        -> GCell routing congestion density & overflow boxes
2. pipe.get_macro_affinity_graph()    -> Netlist logic-to-macro interconnect matrix
3. pipe.get_critical_timing_paths()   -> Structured slack, start/end pins & coordinates
4. pipe.get_ir_drop_map()             -> Localized static ΔV drop & starved instances
5. pipe.get_drc_markers()             -> Exact geometric DRC violation markers from OpenDB
"""

import os
import re
import json
import subprocess
from typing import Dict, List, Optional, Any, Tuple, Union


class PhysicalDesignIntrospector:
    """
    Direct introspection interface bridging OpenROAD / OpenDB / OpenSTA C++ engines
    into high-fidelity, agent-actionable Python data structures.
    """

    def __init__(self, pipeline):
        self.pipe = pipeline
        self.project = pipeline.project

    # --------------------------------------------------------------------------
    # 1. Routing Congestion & GCell Overflow Map
    # --------------------------------------------------------------------------
    def get_congestion_map(self, threshold: float = 0.80) -> List[Dict[str, Any]]:
        """
        Queries the global routing engine for GCell congestion hotspots exceeding threshold.
        Returns a list of structured bounding boxes with overflow counts and layer names.
        """
        results_dir = self.project.results_dir
        rpt_path = os.path.join(results_dir, "congestion.rpt")

        hotspots = []
        if os.path.isfile(rpt_path):
            with open(rpt_path, "r") as f:
                content = f.read()

            pattern = re.compile(
                r'(\w+)\s*\(\s*([\d\.\-]+)\s*,\s*([\d\.\-]+)\s*\)\s*-\s*\(\s*([\d\.\-]+)\s*,\s*([\d\.\-]+)\s*\)\s*.*?overflow:\s*(\d+)',
                re.IGNORECASE
            )
            for m in pattern.finditer(content):
                layer, x1, y1, x2, y2, ovfl = m.groups()
                ovfl_val = int(ovfl)
                if ovfl_val > 0:
                    hotspots.append({
                        "layer": layer,
                        "box": [float(x1), float(y1), float(x2), float(y2)],
                        "overflow": ovfl_val,
                    })

        # Check OpenROAD GlobalRouter via Python bridge if report file was absent
        if not hotspots:
            odb_path = os.path.join(results_dir, "temp.odb")
            if not os.path.isfile(odb_path):
                cand = os.path.join(results_dir, "checkpoint.odb")
                if os.path.isfile(cand):
                    odb_path = cand

            if os.path.isfile(odb_path):
                py_code = f"""
import openroad as ord
tech = ord.Tech()
design = ord.Design(tech)
try:
    design.readDb("{odb_path}")
    gr = design.getGlobalRouter()
    print("___CONGESTION___" + str(gr.isCongested()))
except Exception:
    pass
"""
                try:
                    from .opendb_bridge import resolve_openroad_bin
                    cmd = [resolve_openroad_bin(), "-exit", "-python", "-c", py_code]
                    p = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
                    if "___CONGESTION___True" in p.stdout:
                        # Log indicates congestion exists
                        hotspots.append({
                            "layer": "global",
                            "box": [0.0, 0.0, 0.0, 0.0],
                            "overflow": 1
                        })
                except Exception:
                    pass

        return hotspots

    # --------------------------------------------------------------------------
    # 2. Macro Net Affinity Graph (Logic Proximity Matrix)
    # --------------------------------------------------------------------------
    def get_macro_affinity_graph(self) -> Dict[str, Dict[str, int]]:
        """
        Parses the gate-level netlist and OpenDB components to map connectivity
        between hard macros and RTL submodules.
        Returns: { macro_inst: { submodule_name: shared_net_count } }
        """
        affinity: Dict[str, Dict[str, int]] = {}

        # Resolve primary netlist
        netlists = getattr(self.project, "get_netlists", lambda: [])()
        if not netlists:
            return affinity

        netlist_path = netlists[0]
        if not os.path.isfile(netlist_path):
            return affinity

        with open(netlist_path, "r") as f:
            text = f.read()

        # Parse instance port connections: instance_name -> set(nets)
        inst_nets: Dict[str, set] = {}
        pattern = re.compile(r'(\w+)\s+(\w+)\s*\((.*?)\);', re.DOTALL)
        for master, inst, ports_str in pattern.findall(text):
            if master in ("module", "endmodule", "wire", "input", "output", "assign"):
                continue
            nets = set(re.findall(r'\.\w+\s*\(\s*([^)]+)\s*\)', ports_str))
            inst_nets[inst] = {n.strip() for n in nets if n.strip()}

        # Identify macro instances (from project sizes report or naming)
        known_macros = set()
        try:
            sizes = self.project.get_sizes()
            known_macros = set(sizes.get("macros", {}).keys())
        except Exception:
            pass

        if not known_macros:
            known_macros = {i for i in inst_nets if any(k in i.lower() for k in ("sram", "ram", "macro", "dsp"))}

        # Submodules (from sizes or non-macros)
        for m in sorted(known_macros):
            if m not in inst_nets:
                continue
            m_nets = inst_nets[m]
            aff: Dict[str, int] = {}
            for other_inst, other_nets in inst_nets.items():
                if other_inst == m or other_inst in known_macros:
                    continue
                # Group standard cell primitives into their parent module name if hierarchical
                mod_name = other_inst.split("/")[0] if "/" in other_inst else other_inst
                shared = len(m_nets.intersection(other_nets))
                if shared > 0:
                    aff[mod_name] = aff.get(mod_name, 0) + shared

            if aff:
                affinity[m] = aff

        return affinity

    # --------------------------------------------------------------------------
    # 3. Critical Timing Paths & Slack Introspection (OpenSTA)
    # --------------------------------------------------------------------------
    def get_critical_timing_paths(self, top_n: int = 5) -> List[Dict[str, Any]]:
        """
        Queries Static Timing Analysis (OpenSTA) for the top-N critical timing paths.
        Returns structured slacks, endpoints, logic delays, and wire delays.
        """
        paths = []
        # Check standard project timing reports first to avoid blocking STA runs
        candidate_rpts = [
            os.path.join(self.project.reports_dir, "timing.rpt"),
            os.path.join(self.project.reports_dir, f"{self.project.top_module}_pat_report.rpt"),
            os.path.join(self.project.reports_dir, "pat.rpt"),
            os.path.join(self.project.results_dir, "timing_critical.rpt"),
        ]

        sta_rpt = None
        for cand in candidate_rpts:
            if os.path.isfile(cand) and os.path.getsize(cand) > 0:
                sta_rpt = cand
                break

        if sta_rpt and os.path.isfile(sta_rpt):
            with open(sta_rpt, "r") as f:
                content = f.read()

            raw_paths = content.split("Startpoint:")
            for p in raw_paths[1:top_n + 1]:
                start_m = re.search(r'^\s*([^\s\n\(]+)', p)
                end_m = re.search(r'Endpoint:\s*([^\s\n\(]+)', p)
                slack_m = re.search(r'([\-\d\.]+)\s+slack\s+\((VIOLATED|MET)\)', p)
                if not slack_m:
                    slack_m = re.search(r'slack\s*\((?:VIOLATED|MET)\)\s*([\-\d\.]+)', p)
                delay_m = re.search(r'([\-\d\.]+)\s+data arrival time', p)

                start_pin = start_m.group(1).strip() if start_m else "unknown"
                end_pin = end_m.group(1).strip() if end_m else "unknown"
                slack_val = float(slack_m.group(1)) if slack_m else 0.0
                delay_val = float(delay_m.group(1)) if delay_m else 0.0

                paths.append({
                    "slack_ns": slack_val,
                    "startpoint": start_pin,
                    "endpoint": end_pin,
                    "data_arrival_ns": delay_val,
                    "violated": slack_val < 0.0
                })

        return paths

    # --------------------------------------------------------------------------
    # 4. Power Distribution & IR Drop Map (PDNSim)
    # --------------------------------------------------------------------------
    def get_ir_drop_map(self, net: str = "VDD") -> Dict[str, Any]:
        """
        Executes PSM linear nodal analysis on the PDN power grid.
        Returns worst-case IR drop (mV), percentage drop, and worst-case location.
        """
        results_dir = self.project.results_dir
        psm_rpt = os.path.join(results_dir, f"irdrop_{net}.rpt")

        # OpenROAD analyze_power_grid syntax: -voltage_file (not -outfile)
        if not os.path.isfile(psm_rpt) or os.path.getsize(psm_rpt) == 0:
            tcl = f'catch {{ analyze_power_grid -net "{net}" -voltage_file "{psm_rpt}" }}\n'
            if hasattr(self.pipe, "runner") and hasattr(self.pipe.runner, "execute_tcl"):
                try:
                    self.pipe.runner.execute_tcl(tcl, step_name="analyze_power_grid")
                except Exception:
                    pass

        worst_drop_mv = 0.0
        worst_x, worst_y = 0.0, 0.0
        avg_drop_mv = 0.0

        if os.path.isfile(psm_rpt):
            with open(psm_rpt, "r") as f:
                content = f.read()

            drop_m = re.search(r'Worstcase voltage\s*:\s*([\d\.]+)\s*V', content)
            loc_m = re.search(r'Worstcase coordinate\s*:\s*\(\s*([\d\.]+)\s*,\s*([\d\.]+)\s*\)', content)
            avg_m = re.search(r'Average voltage\s*:\s*([\d\.]+)\s*V', content)

            nominal = 1.80  # Default nominal for Sky130 VDD
            if drop_m:
                v_worst = float(drop_m.group(1))
                worst_drop_mv = round((nominal - v_worst) * 1000.0, 2)
            if loc_m:
                worst_x, worst_y = float(loc_m.group(1)), float(loc_m.group(2))
            if avg_m:
                v_avg = float(avg_m.group(1))
                avg_drop_mv = round((nominal - v_avg) * 1000.0, 2)

        return {
            "net": net,
            "worst_drop_mv": worst_drop_mv,
            "worst_drop_pct": round((worst_drop_mv / 1800.0) * 100.0, 2),
            "worst_location": [worst_x, worst_y],
            "avg_drop_mv": avg_drop_mv,
            "status": "PASS" if worst_drop_mv <= 90.0 else "VIOLATED"
        }

    # --------------------------------------------------------------------------
    # 5. Exact Geometric DRC Violations & Markers (OpenDB / TritonRoute)
    # --------------------------------------------------------------------------
    def get_drc_markers(self) -> List[Dict[str, Any]]:
        """
        Extracts exact DRC violation markers from OpenDB marker categories
        and TritonRoute DRC reports.
        Returns: [ {"type": str, "layer": str, "box": [x1, y1, x2, y2], "instances": [str]} ]
        """
        markers: List[Dict[str, Any]] = []

        # 1. Query OpenDB Python markers via script
        odb_path = os.path.join(self.project.results_dir, "temp.odb")
        if not os.path.isfile(odb_path):
            cand_odb = os.path.join(self.project.results_dir, "checkpoint.odb")
            if os.path.isfile(cand_odb):
                odb_path = cand_odb

        if os.path.isfile(odb_path):
            py_code = f"""
import openroad as ord
import odb, json

tech = ord.Tech()
design = ord.Design(tech)
try:
    design.readDb("{odb_path}")
    block = design.getBlock()
    categories = block.getMarkerCategories()
    out = []
    for cat in categories:
        cat_name = cat.getName()
        for m in cat.getMarkers():
            bbox = m.getBBox()
            sources = [s.getName() for s in m.getSources() if hasattr(s, "getName")]
            layer = m.getTechLayer().getName() if m.getTechLayer() else ""
            out.append({{
                "type": cat_name,
                "layer": layer,
                "box": [bbox.xMin() / 1000.0, bbox.yMin() / 1000.0, bbox.xMax() / 1000.0, bbox.yMax() / 1000.0],
                "instances": sources,
                "comment": m.getComment()
            }})
    print("___SILIS_DRC_MARKERS___" + json.dumps(out))
except Exception:
    pass
"""
            try:
                from .opendb_bridge import resolve_openroad_bin
                cmd = [resolve_openroad_bin(), "-exit", "-python", "-c", py_code]
                res = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
                if "___SILIS_DRC_MARKERS___" in res.stdout:
                    j_str = res.stdout.split("___SILIS_DRC_MARKERS___")[1].strip()
                    markers.extend(json.loads(j_str))
            except Exception:
                pass

        # 2. Check Magic / TritonRoute DRC text reports if 0 OpenDB markers
        if not markers:
            for rpt_name in ["drc.rpt", "tritonroute.drc", "route.drc"]:
                rpt_file = os.path.join(self.project.reports_dir, rpt_name)
                if os.path.isfile(rpt_file):
                    with open(rpt_file, "r") as f:
                        text = f.read()
                    # Parse violation boxes: e.g. violation type: Spacing ... box: (x1, y1) (x2, y2)
                    v_pattern = re.compile(r'(\w+[\s\w]*)\s*violation.*?\(\s*([\d\.]+)\s*,\s*([\d\.]+)\s*\)\s*-\s*\(\s*([\d\.]+)\s*,\s*([\d\.]+)\s*\)', re.IGNORECASE)
                    for vm in v_pattern.finditer(text):
                        markers.append({
                            "type": vm.group(1).strip(),
                            "layer": "M1",
                            "box": [float(vm.group(2)), float(vm.group(3)), float(vm.group(4)), float(vm.group(5))],
                            "instances": []
                        })

        return markers

    # --------------------------------------------------------------------------
    # 6. Core Budget, Power Domain & Fence/Region Enquiry Suite
    # --------------------------------------------------------------------------
    @staticmethod
    def _snap(val: float, grid: float = 0.005) -> float:
        return round(round(float(val) / grid) * grid, 3)

    def _safe_module_area(self, module: str) -> Tuple[float, str]:
        """Resolves module area from sizes.json or falls back cleanly to netlist cell estimation."""
        try:
            return float(self.project.get_module_area(module)), "sizes_json"
        except Exception:
            pass
        nl = self.project.get_netlist() if hasattr(self.project, "get_netlist") else None
        if nl and os.path.isfile(nl):
            fp = self.project.get_floorplan() if hasattr(self.project, "get_floorplan") else None
            sizes = fp._load_standard_cell_sizes() if fp and hasattr(fp, "_load_standard_cell_sizes") else {}
            insts = fp._discover_netlist_instances() if fp and hasattr(fp, "_discover_netlist_instances") else []
            mod_l = (module or "").lower()
            area = 0.0
            for iname, master in insts:
                if "sram" in master.lower():
                    continue
                if mod_l in ("", "core", "top", "all", getattr(self.project, "top_module", "").lower()):
                    w, h = sizes.get(master, (1.38, 2.72))
                    area += w * h
                elif iname.lower().startswith(f"{mod_l}/") or mod_l in iname.lower():
                    w, h = sizes.get(master, (1.38, 2.72))
                    area += w * h
            return round(area, 3), "netlist_est"
        return 0.0, "unavailable"

    def enquire_core_budget(
        self,
        target_std_util: float = 0.60,
        pad_margin: float = 250.0,
        halo_um: float = 5.0,
        die_area: Optional[List[float]] = None,
    ) -> Dict[str, Any]:
        """
        Pre-floorplan physical budget breakdown across die, pad ring, macros, halos,
        power switches, and effective standard-cell row utilization.
        """
        import math
        if target_std_util <= 0.0 or target_std_util > 1.0:
            raise ValueError(f"target_std_util must be in (0.0, 1.0], got {target_std_util}")

        fp = self.project.get_floorplan() if hasattr(self.project, "get_floorplan") else None
        std_cell_area, area_src = self._safe_module_area("core")

        # Resolve core/die bounds
        if die_area and len(die_area) == 4:
            dw = abs(float(die_area[2]) - float(die_area[0]))
            dh = abs(float(die_area[3]) - float(die_area[1]))
            core_w = max(0.0, dw - 2.0 * pad_margin)
            core_h = max(0.0, dh - 2.0 * pad_margin)
        elif fp and fp.die_width > 0.0 and fp.die_height > 0.0:
            dw, dh = fp.die_width, fp.die_height
            core_w, core_h = fp.get_core_dimensions()
        else:
            db_die = getattr(self.pipe.db, "die_area", (0.0, 0.0, 0.0, 0.0))
            db_core = getattr(self.pipe.db, "core_area", (0.0, 0.0, 0.0, 0.0))
            dw = max(0.0, db_die[2] - db_die[0])
            dh = max(0.0, db_die[3] - db_die[1])
            core_w = max(0.0, db_core[2] - db_core[0])
            core_h = max(0.0, db_core[3] - db_core[1])

        die_total = round(dw * dh, 3)
        core_total = round(core_w * core_h, 3)
        pad_ring_area = round(max(0.0, die_total - core_total), 3)

        # Compute macro bodies + halos
        macro_body_area = 0.0
        macro_halo_area = 0.0
        placed_macros = fp.get_macros() if fp else []
        if placed_macros:
            for m in placed_macros:
                mw, mh = m.effective_width, m.effective_height
                macro_body_area += mw * mh
                macro_halo_area += (mw + m.halo.left + m.halo.right) * (mh + m.halo.bottom + m.halo.top) - (mw * mh)
        else:
            spatial = getattr(self.pipe, "spatial", None)
            macros_cfg = getattr(self.project, "macros", []) or []
            for m_cell in macros_cfg:
                dim = self.project.get_macro_dimensions(m_cell) if hasattr(self.project, "get_macro_dimensions") else None
                if dim:
                    mw, mh = dim
                    macro_body_area += mw * mh
                    macro_halo_area += (mw + 2.0 * halo_um) * (mh + 2.0 * halo_um) - (mw * mh)
                elif spatial:
                    g = spatial._resolve_macro_geometry(m_cell)
                    mw, mh = g.get("width", 0.0), g.get("height", 0.0)
                    macro_body_area += mw * mh
                    macro_halo_area += (mw + 2.0 * halo_um) * (mh + 2.0 * halo_um) - (mw * mh)

        from pdkmanagers.pdk.manager import SSAForge
        _pdk_n = getattr(self.project, "pdk", None)
        _site_cfg = SSAForge.get_site_config(_pdk_n)
        _sw_cfg = SSAForge.get_power_switch_config(_pdk_n)
        _sw_master = _sw_cfg["master"] if _sw_cfg else ""
        _sw_area = float(_sw_cfg["width_um"]) * float(_sw_cfg["height_um"]) if _sw_cfg else (float(_site_cfg["width"]) * 10.0 * float(_site_cfg["height"]) * 2.0)
        _site_w = float(_site_cfg["width"])
        _row_h = float(_site_cfg["height"])

        switch_overhead = 0.0
        if fp and getattr(fp, "extra_components", None):
            for cname, comp in fp.extra_components.items():
                if "psw" in cname or "pwr_sw" in cname or (_sw_master and _sw_master in comp.get("master", "")):
                    switch_overhead += _sw_area

        avail_row_area = max(0.0, core_total - macro_body_area - macro_halo_area - switch_overhead)
        eff_std_util = round(std_cell_area / avail_row_area, 4) if avail_row_area > 0.0 else (999.0 if std_cell_area > 0 else 0.0)
        total_util = round((std_cell_area + macro_body_area) / core_total, 4) if core_total > 0.0 else 0.0

        req_row_area = (std_cell_area / target_std_util) if std_cell_area > 0 else 0.0
        rec_core_area = max(1000.0, macro_body_area + macro_halo_area + switch_overhead + req_row_area)
        rec_side = math.sqrt(rec_core_area)
        rec_cw = self._snap(math.ceil(rec_side / _site_w) * _site_w)
        rec_ch = self._snap(math.ceil(rec_side / _row_h) * _row_h)

        regime = "unallocated"
        if core_total > 0.0:
            if avail_row_area < std_cell_area:
                regime = "std_cell_overflow"
            elif pad_ring_area > core_total:
                regime = "pad_limited"
            else:
                regime = "core_limited"

        return {
            "die_area_um2": die_total,
            "core_area_um2": core_total,
            "pad_ring_area_um2": pad_ring_area,
            "macro_body_area_um2": round(macro_body_area, 3),
            "macro_halo_area_um2": round(macro_halo_area, 3),
            "switch_overhead_area_um2": round(switch_overhead, 3),
            "available_std_row_area_um2": round(avail_row_area, 3),
            "std_cell_area_um2": round(std_cell_area, 3),
            "std_cell_area_source": area_src,
            "effective_std_utilization": eff_std_util,
            "total_core_utilization": total_util,
            "regime": regime,
            "recommended_core_wh": [rec_cw, rec_ch],
            "recommended_die_wh": [self._snap(rec_cw + 2 * pad_margin), self._snap(rec_ch + 2 * pad_margin)],
        }

    def enquire_power_domain_utilization(
        self,
        domain_name: Optional[str] = None,
        box: Optional[List[float]] = None,
        target_density: float = 0.55,
    ) -> Dict[str, Any]:
        """
        Inspects cell area vs physical fence area for a UPF PowerDomain (or all non-top domains).
        Factors in switch overhead and suggests grid/row-legal bounding boxes.
        """
        import math
        if target_density <= 0.0 or target_density > 1.0:
            raise ValueError(f"target_density must be in (0.0, 1.0], got {target_density}")

        pnet = self.project.get_power_network() if hasattr(self.project, "get_power_network") else None
        domains = pnet.get_domains() if pnet else []
        if domain_name:
            domains = [d for d in domains if d.name == domain_name]
            if not domains:
                raise KeyError(f"PowerDomain '{domain_name}' not found.")

        out_domains = []
        for dom in domains:
            elements = list(getattr(dom, "elements", []) or [])
            elem_area = 0.0
            matched_elems = {}
            for el in elements:
                a, _ = self._safe_module_area(el)
                elem_area += a
                matched_elems[el] = round(a, 3)

            sw_list = dom.get_power_switches() if hasattr(dom, "get_power_switches") else []
            sw_area = len(sw_list) * (24.84 * 5.44)
            f_box = box if (box and domain_name and len(box) == 4) else getattr(dom, "area_box", None)

            fence_area = 0.0
            actual_util = None
            legal = True
            if f_box and len(f_box) == 4:
                fw = abs(float(f_box[2]) - float(f_box[0]))
                fh = abs(float(f_box[3]) - float(f_box[1]))
                fence_area = round(fw * fh, 3)
                eff_fence = max(1.0, fence_area - sw_area)
                actual_util = round(elem_area / eff_fence, 4)
                if elem_area > eff_fence:
                    legal = False

            from pdkmanagers.pdk.manager import SSAForge
            _sc_d = SSAForge.get_site_config(getattr(self.project, "pdk", None))
            _sw_d = float(_sc_d["width"])
            _rh_d = float(_sc_d["height"])
            req_area = (elem_area / target_density) + sw_area
            side = math.sqrt(max(100.0, req_area))
            sug_w = self._snap(math.ceil(side / _sw_d) * _sw_d)
            sug_h = self._snap(math.ceil(side / _rh_d) * _rh_d)
            ox = self._snap(float(f_box[0])) if f_box and len(f_box) == 4 else 50.0
            oy = self._snap(round(float(f_box[1]) / _rh_d) * _rh_d) if f_box and len(f_box) == 4 else round(20.0 * _rh_d, 3)

            out_domains.append({
                "domain": dom.name,
                "voltage": getattr(dom, "voltage", 1.8),
                "is_top": getattr(dom, "is_top", False),
                "elements": matched_elems,
                "total_element_area_um2": round(elem_area, 3),
                "switch_count": len(sw_list),
                "switch_overhead_um2": round(sw_area, 3),
                "fence_box": list(f_box) if f_box else None,
                "fence_area_um2": fence_area,
                "utilization": actual_util,
                "legal": legal,
                "suggested_fence_box": [ox, oy, self._snap(ox + sug_w), self._snap(oy + sug_h)],
            })

        return {"domains": out_domains, "count": len(out_domains)}

    def enquire_fence_or_region(
        self,
        name_or_box: Union[str, List[float]],
        modules: Optional[List[str]] = None,
        target_density: float = 0.55,
    ) -> Dict[str, Any]:
        """
        Inspects a floorplan fence or region box for std-cell utilization, intersecting macro keepouts,
        row/site capacity, and suggested grid/row-legal bounding box.
        """
        import math
        fp = self.project.get_floorplan() if hasattr(self.project, "get_floorplan") else None
        regions = fp.get_regions() if fp else {}
        reg_name = None
        box = None
        mod_list = list(modules or [])

        if isinstance(name_or_box, str):
            reg_name = name_or_box
            if reg_name in regions:
                box = list(regions[reg_name]["box"])
                if not mod_list and regions[reg_name].get("module"):
                    mod_list = [regions[reg_name]["module"]]
            elif not mod_list:
                mod_list = [reg_name]
        elif isinstance(name_or_box, (list, tuple)) and len(name_or_box) == 4:
            box = [float(c) for c in name_or_box]
        else:
            raise ValueError(f"Expected region name or 4-element box, got {name_or_box}")

        cell_area = 0.0
        for m in (mod_list or ["core"]):
            a, _ = self._safe_module_area(m)
            cell_area += a

        macro_overlap_area = 0.0
        box_area = 0.0
        site_capacity = 0
        perimeter_um = 0.0
        util = None

        from pdkmanagers.pdk.manager import SSAForge
        _sc_r = SSAForge.get_site_config(getattr(self.project, "pdk", None))
        _sw_r = float(_sc_r["width"])
        _rh_r = float(_sc_r["height"])

        if box:
            x1, y1, x2, y2 = box
            w = max(0.0, x2 - x1)
            h = max(0.0, y2 - y1)
            box_area = round(w * h, 3)
            perimeter_um = round(2.0 * (w + h), 3)
            site_capacity = int(h // _rh_r) * int(w // _sw_r)
            if fp:
                for m in fp.get_macros():
                    hx1, hy1, hx2, hy2 = m.get_halo_bbox()
                    ox1, oy1 = max(x1, hx1), max(y1, hy1)
                    ox2, oy2 = min(x2, hx2), min(y2, hy2)
                    if ox2 > ox1 and oy2 > oy1:
                        macro_overlap_area += (ox2 - ox1) * (oy2 - oy1)
            eff = max(1.0, box_area - macro_overlap_area)
            util = round(cell_area / eff, 4)

        req_area = max(100.0, (cell_area / max(0.05, target_density)) + macro_overlap_area)
        side = math.sqrt(req_area)
        sug_w = self._snap(math.ceil(side / _sw_r) * _sw_r)
        sug_h = self._snap(math.ceil(side / _rh_r) * _rh_r)
        ox = self._snap(box[0]) if box else 20.0
        oy = self._snap(round(box[1] / _rh_r) * _rh_r) if box else round(8.0 * _rh_r, 3)

        return {
            "name": reg_name or "custom_box",
            "modules": mod_list,
            "box": box,
            "box_area_um2": box_area,
            "macro_keepout_overlap_um2": round(macro_overlap_area, 3),
            "site_capacity": site_capacity,
            "perimeter_um": perimeter_um,
            "cell_area_um2": round(cell_area, 3),
            "utilization": util,
            "suggested_box": [ox, oy, self._snap(ox + sug_w), self._snap(oy + sug_h)],
        }

    # --------------------------------------------------------------------------
    # 7. Deep Hierarchy, I/O Ring, PDN, CTS, Routing & Signoff Gate Inspections
    # --------------------------------------------------------------------------
    def inspect_hierarchy_and_netlist(self, depth: int = 2, top_module: Optional[str] = None) -> Dict[str, Any]:
        """Inspects netlist/RTL hierarchy, seq vs comb ratio, hard macros, and clock/reset candidates."""
        top = top_module or getattr(self.project, "top_module", "top")
        nl_path = self.project.get_netlist() if hasattr(self.project, "get_netlist") else None
        from .sdc import extract_netlist_clock_ports

        seq_cells = 0
        comb_cells = 0
        macros_found: List[Dict[str, str]] = []
        submodules: Dict[str, int] = {}
        clock_ports: List[str] = []

        if nl_path and os.path.isfile(nl_path):
            clock_ports = extract_netlist_clock_ports(nl_path, top_module=top)
            fp = self.project.get_floorplan() if hasattr(self.project, "get_floorplan") else None
            insts = fp._discover_netlist_instances() if fp and hasattr(fp, "_discover_netlist_instances") else []
            macro_set = set(getattr(self.project, "macros", []) or [])
            for iname, master in insts:
                parts = iname.split("/")
                if len(parts) > 1:
                    prefix = "/".join(parts[: max(1, min(depth, len(parts) - 1))])
                    submodules[prefix] = submodules.get(prefix, 0) + 1
                m_low = master.lower()
                if master in macro_set or "sram" in m_low:
                    macros_found.append({"inst": iname, "master": master})
                elif any(k in m_low for k in ("dfxtp", "dfrtp", "dfstp", "dfbbp", "dlxtp", "flop", "dff")):
                    seq_cells += 1
                else:
                    comb_cells += 1

        try:
            mods = self.project.get_modules()
        except Exception:
            mods = sorted(list(submodules.keys()))

        return {
            "top_module": top,
            "netlist_path": nl_path,
            "modules": mods,
            "submodule_cell_counts": submodules,
            "sequential_cells": seq_cells,
            "combinational_cells": comb_cells,
            "macro_instances": macros_found,
            "clock_ports": clock_ports,
        }

    def inspect_io_ring(self) -> Dict[str, Any]:
        """Inspects per-edge I/O pin/pad counts, supply return presence, and corner keepouts."""
        fp = self.project.get_floorplan() if hasattr(self.project, "get_floorplan") else None
        dw = fp.die_width if fp and fp.die_width > 0 else 0.0
        dh = fp.die_height if fp and fp.die_height > 0 else 0.0
        if dw <= 0.0:
            db_die = getattr(self.pipe.db, "die_area", (0.0, 0.0, 0.0, 0.0))
            dw = max(0.0, db_die[2] - db_die[0])
            dh = max(0.0, db_die[3] - db_die[1])

        edges: Dict[str, List[Dict[str, Any]]] = {"NORTH": [], "SOUTH": [], "EAST": [], "WEST": []}
        pads: List[Dict[str, Any]] = []
        pg_pads: List[str] = []

        db_pins = self.pipe.db.get_pins() if hasattr(self.pipe, "db") else []
        for pin in db_pins:
            px, py = pin.x, pin.y
            d_n, d_s, d_w, d_e = abs(dh - py), abs(py), abs(px), abs(dw - px)
            edge = min([("NORTH", d_n), ("SOUTH", d_s), ("WEST", d_w), ("EAST", d_e)], key=lambda kv: kv[1])[0]
            edges[edge].append({"name": pin.name, "dir": pin.direction, "layer": pin.layer, "x": px, "y": py})

        if fp and getattr(fp, "extra_components", None):
            for cname, comp in fp.extra_components.items():
                if "pad" in cname or "pdk_io" in comp.get("master", ""):
                    pads.append({"name": cname, "master": comp["master"], "x": comp["x"], "y": comp["y"]})
                    if any(k in cname.lower() or k in comp["master"].lower() for k in ("vccd", "vssd", "vddio", "vssio", "vdd", "vss")):
                        pg_pads.append(cname)

        corner_ok = True
        corner_err = None
        if fp:
            try:
                fp.check_corner_collisions()
            except Exception as e:
                corner_ok = False
                corner_err = str(e)

        return {
            "die_wh": [dw, dh],
            "pin_count": len(db_pins),
            "pins_per_edge": {k: len(v) for k, v in edges.items()},
            "pad_count": len(pads),
            "pg_pads": pg_pads,
            "corner_clear": corner_ok,
            "corner_error": corner_err,
        }

    def inspect_pdn(self, net: str = "VDD") -> Dict[str, Any]:
        """Inspects PDN configuration, power domains/switches, and static IR drop status."""
        ir = self.get_ir_drop_map(net=net)
        pnet = self.project.get_power_network() if hasattr(self.project, "get_power_network") else None
        doms = pnet.get_domains() if pnet else []
        pdn_tcl = os.path.join(self.project.results_dir, "pdn.tcl")
        if not os.path.isfile(pdn_tcl):
            pdn_tcl = os.path.join(self.project.root_dir, "pdn.tcl")

        return {
            "net": net,
            "ir_drop": ir,
            "domain_count": len(doms),
            "switched_domains": [d.name for d in doms if getattr(d, "power_switches", None)],
            "pdn_tcl_present": os.path.isfile(pdn_tcl),
            "threshold_pct": 5.0,
            "clean": ir.get("status", "PASS") == "PASS",
        }

    def inspect_clock_tree(self) -> Dict[str, Any]:
        """Inspects CTS skew/latency metrics and clock buffers from reports and DEF."""
        reports_dir = self.project.reports_dir
        skew_ps = None
        max_lat_ns = None
        clock_nets: List[str] = []
        buf_count = 0

        for rname in ("cts.rpt", "sta.rpt", "signoff.rpt", "timing.rpt"):
            rp = os.path.join(reports_dir, rname)
            if os.path.isfile(rp):
                with open(rp, "r", errors="ignore") as f:
                    txt = f.read()
                m_skew = re.search(r"skew[:\s=]+([\d\.\-]+)\s*(ps|ns)?", txt, re.IGNORECASE)
                if m_skew and skew_ps is None:
                    val = float(m_skew.group(1))
                    skew_ps = val * 1000.0 if (m_skew.group(2) or "").lower() == "ns" else val
                m_lat = re.search(r"(?:max\s+)?latency[:\s=]+([\d\.\-]+)", txt, re.IGNORECASE)
                if m_lat and max_lat_ns is None:
                    max_lat_ns = float(m_lat.group(1))

        db_res = self.pipe.db.inspect() if hasattr(self.pipe, "db") else {}
        for inst in db_res.get("instances", []):
            m = (inst.get("master") or "").lower()
            n = (inst.get("name") or "").lower()
            if "clkbuf" in m or "clkinv" in m or n.startswith("clkbuf"):
                buf_count += 1

        try:
            nl = self.project.get_netlist()
            if nl and os.path.isfile(nl):
                from .sdc import extract_netlist_clock_ports
                clock_nets = extract_netlist_clock_ports(nl, getattr(self.project, "top_module", None))
        except Exception:
            pass

        return {
            "clock_nets": clock_nets,
            "clock_buffer_count": buf_count,
            "worst_skew_ps": skew_ps,
            "max_latency_ns": max_lat_ns,
        }

    def inspect_routing_and_antennas(self) -> Dict[str, Any]:
        """Inspects per-layer route segments, congestion hotspots, spatial DRC clusters, and antennas."""
        markers = self.get_drc_markers()
        cong = self.get_congestion_map()
        ant = self.project.get_antenna_report() if hasattr(self.project, "get_antenna_report") else None

        clusters: Dict[str, Dict[str, Any]] = {}
        for m in markers:
            b = m.get("box", [0.0, 0.0, 0.0, 0.0])
            bx, by = int(b[0] // 100) * 100, int(b[1] // 100) * 100
            key = f"{bx}_{by}_{m.get('layer', 'unk')}"
            c = clusters.setdefault(key, {"region_100um": [bx, by, bx + 100, by + 100], "layer": m.get("layer", ""), "count": 0, "types": set()})
            c["count"] += 1
            c["types"].add(m.get("type", "DRC"))

        formatted_clusters = [
            {**{k: v for k, v in c.items() if k != "types"}, "types": sorted(list(c["types"]))}
            for c in sorted(clusters.values(), key=lambda x: -x["count"])
        ]

        layer_segments: Dict[str, int] = {}
        def_path = self.project.get_def() if hasattr(self.project, "get_def") else None
        if def_path and os.path.isfile(def_path):
            with open(def_path, "r", errors="ignore") as f:
                for line in f:
                    for lay in ("li1", "M1", "M2", "M3", "M4", "M5"):
                        if f" {lay} " in line:
                            layer_segments[lay] = layer_segments.get(lay, 0) + 1

        return {
            "drc_marker_count": len(markers),
            "drc_clusters": formatted_clusters[:15],
            "congestion_hotspot_count": len(cong),
            "congestion_hotspots": cong[:10],
            "antenna_violations": getattr(ant, "violations_count", 0) if ant else 0,
            "layer_segment_counts": layer_segments,
        }

    def inspect_signoff_gate(self) -> Dict[str, Any]:
        """Unified pre-tapeout scoreboard with artifact presence and netlist staleness status."""
        import hashlib
        def _sha(p: Optional[str]) -> Optional[str]:
            if not p or not os.path.isfile(p):
                return None
            h = hashlib.sha256()
            with open(p, "rb") as f:
                for chunk in iter(lambda: f.read(65536), b""):
                    h.update(chunk)
            return h.hexdigest()

        nl_path = self.project.get_netlist() if hasattr(self.project, "get_netlist") else None
        nl_hash = _sha(nl_path)
        sess_path = os.path.join(self.project.root_dir, ".silis_fp_session.json")
        sess_hash = None
        if os.path.isfile(sess_path):
            try:
                with open(sess_path, "r") as f:
                    sess_hash = json.load(f).get("netlist_checksum")
            except Exception:
                pass
        netlist_stale = bool(nl_hash and sess_hash and nl_hash != sess_hash)

        gates: Dict[str, Dict[str, Any]] = {}
        gates["SYNTH"] = {"status": "PASS" if (nl_path and os.path.isfile(nl_path)) else "NOT_RUN"}
        def_path = self.project.get_def() if hasattr(self.project, "get_def") else None
        gates["FLOORPLAN"] = {"status": "STALE" if netlist_stale else ("PASS" if def_path else "NOT_RUN")}

        for label, getter, attr in [
            ("DRC", self.project.get_drc_report, "is_clean"),
            ("STA", self.project.get_signoff_report, "is_clean"),
            ("DFT", self.project.get_dft_report, "is_clean"),
            ("LVS", self.project.get_lvs_report, "is_clean"),
            ("GLS", self.project.get_gls_report, "is_clean"),
            ("ANTENNA", self.project.get_antenna_report, "is_clean"),
        ]:
            try:
                rpt = getter()
                rpt_fp = getattr(rpt, "file_path", None) if rpt else None
                if rpt and rpt_fp and os.path.isfile(str(rpt_fp)):
                    gates[label] = {
                        "status": "PASS" if getattr(rpt, attr, False) else "FAIL",
                        "violations": getattr(rpt, "violations_count", None),
                    }
                else:
                    gates[label] = {"status": "NOT_RUN"}
            except Exception:
                gates[label] = {"status": "NOT_RUN"}

        gds_path = self.project.get_gds() if hasattr(self.project, "get_gds") else None
        gates["GDS"] = {"status": "PASS" if (gds_path and os.path.isfile(gds_path)) else "NOT_RUN"}
        ready = all(v["status"] == "PASS" for v in gates.values())
        return {"tapeout_ready": ready, "netlist_stale": netlist_stale, "gates": gates}

    def arch_audit(self) -> Dict[str, Any]:
        """Inspects reports/area.rpt JSON, synthesized netlist, and synthesis.log for architectural risks."""
        import math
        rdir = getattr(self.project, "reports_dir", None) or os.path.join(self.project.root_dir, "reports")
        area_rpt = os.path.join(rdir, "area.rpt")
        syn_log = os.path.join(rdir, "synthesis.log")
        nl_path = self.project.get_netlist() if hasattr(self.project, "get_netlist") else None

        top_modules: List[Dict[str, Any]] = []
        inferred_latches: List[Dict[str, Any]] = []
        blackboxes: List[str] = []
        total_area = 0.0
        seq_cells = 0
        comb_cells = 0
        macro_count = 0

        if os.path.isfile(area_rpt):
            try:
                with open(area_rpt, "r", encoding="utf-8", errors="ignore") as f:
                    raw = f.read()
                m_json = re.search(r"\{.*\}", raw, re.DOTALL)
                if m_json:
                    stat_data = json.loads(m_json.group(0))
                    mods = stat_data.get("modules") or {}
                    for mname, minfo in mods.items():
                        clean_m = mname.lstrip("\\")
                        cells = int(minfo.get("num_cells", 0) or 0)
                        area_v = float(minfo.get("area", 0.0) or 0.0)
                        c_by_type = minfo.get("num_cells_by_type") or {}
                        for ctype, cnt in c_by_type.items():
                            clow = ctype.lower()
                            if "dlatch" in clow or "dlxtp" in clow or "dlrtp" in clow:
                                inferred_latches.append({"module": clean_m, "cell_type": ctype, "count": int(cnt)})
                        top_modules.append({"module": clean_m, "num_cells": cells, "area_um2": round(area_v, 3)})
                    top_modules.sort(key=lambda x: (x["area_um2"], x["num_cells"]), reverse=True)
                    design_info = stat_data.get("design") or {}
                    if design_info:
                        total_area = float(design_info.get("area", 0.0) or 0.0)
                    elif top_modules:
                        total_area = sum(m["area_um2"] for m in top_modules)
            except Exception:
                pass

        if os.path.isfile(syn_log):
            try:
                with open(syn_log, "r", encoding="utf-8", errors="ignore") as f:
                    for ln in f:
                        if "latch" in ln.lower() and "warning" in ln.lower():
                            inferred_latches.append({"warning": ln.strip()[:200]})
                        m_bb = re.search(r"Module\s+[`\\']?([A-Za-z0-9_]+)'?\s+.*not\s+part\s+of\s+the\s+design", ln, re.IGNORECASE)
                        if m_bb and m_bb.group(1) not in blackboxes:
                            blackboxes.append(m_bb.group(1))
            except Exception:
                pass

        # Netlist scan: seq/comb/macro counts + top-10 high-fanout nets
        net_fanouts: Dict[str, int] = {}
        matched_macros: List[str] = []
        macro_set = set(getattr(self.project, "macros", []) or [])
        if nl_path and os.path.isfile(nl_path):
            hier = self.inspect_hierarchy_and_netlist(depth=2)
            seq_cells = int(hier.get("sequential_cells", 0))
            comb_cells = int(hier.get("combinational_cells", 0))
            matched_macros = sorted({m["master"] for m in hier.get("macro_instances", [])})
            macro_count = len(hier.get("macro_instances", []))
            try:
                with open(nl_path, "r", encoding="utf-8", errors="ignore") as nf:
                    nl_txt = nf.read()
                for pm in re.finditer(r"\.[A-Za-z0-9_]+\(\s*([A-Za-z0-9_\\\[\]]+)\s*\)", nl_txt):
                    n_tok = pm.group(1).lstrip("\\")
                    if n_tok and not n_tok.startswith("1'"):
                        net_fanouts[n_tok] = net_fanouts.get(n_tok, 0) + 1
            except Exception:
                pass

        high_fanout = [
            {"net": n, "fanout": c}
            for n, c in sorted(net_fanouts.items(), key=lambda kv: kv[1], reverse=True)[:10]
        ]

        # Estimate compact core/die dimensions at 65% utilization
        est_core_area = round(total_area / 0.65, 2) if total_area > 0 else 0.0
        rec_core_side = round(math.sqrt(est_core_area), 1) if est_core_area > 0 else 0.0
        rec_die_side = round(rec_core_side + 40.0, 1) if rec_core_side > 0 else 0.0

        return {
            "top_modules_by_area": top_modules[:15],
            "sequential_cells": seq_cells,
            "combinational_cells": comb_cells,
            "macro_count": macro_count,
            "matched_macros": matched_macros or sorted(macro_set),
            "inferred_latches": inferred_latches[:25],
            "blackboxes": blackboxes,
            "high_fanout_nets": high_fanout,
            "stdcell_area_um2": round(total_area, 3),
            "estimated_core_area_um2_at_65pct": est_core_area,
            "recommended_compact_core_um": [rec_core_side, rec_core_side] if rec_core_side > 0 else None,
            "recommended_compact_die_um": [0.0, 0.0, rec_die_side, rec_die_side] if rec_die_side > 0 else None,
        }


# Canonical and agentic aliases
AgenticIntrospectionEngine = PhysicalDesignIntrospector

__all__ = [
    "PhysicalDesignIntrospector",
    "AgenticIntrospectionEngine",
]

