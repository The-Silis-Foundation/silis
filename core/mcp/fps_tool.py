"""
silis/core/mcp/fps_tool.py
Declarative Floorplan Synthesis (`fps`) MCP tool implementation backed by FullFlowConfig + silis_fp.tcl.
"""

import glob
import hashlib
import json
import math
import os
import re
from typing import Any, Dict, List, Optional, Tuple

from .workspace import atomic_write_text, hydrate_upf_into_flow, jail_path


def _check_tcl_syntax(tcl_text: str) -> Optional[str]:
    depth = 0
    in_quote = False
    escaped = False
    for idx, ch in enumerate(tcl_text):
        if escaped:
            escaped = False
            continue
        if ch == "\\":
            escaped = True
            continue
        if ch == '"':
            in_quote = not in_quote
            continue
        if not in_quote:
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth < 0:
                    return f"Unbalanced closing '}}' at character {idx}."
    if in_quote:
        return "Unterminated double quote '\"' in Tcl script."
    if depth != 0:
        return f"Unbalanced braces in Tcl script (net depth={depth})."
    return None


def _auto_hydrate_upf(proj: Any, pipe: Any) -> List[Any]:
    doms = list(getattr(pipe, "_configured_power_domains", None) or [])
    if doms:
        return doms
    upf_p = proj.get_upf_file() if hasattr(proj, "get_upf_file") else None
    if upf_p and os.path.isfile(upf_p):
        return hydrate_upf_into_flow(proj, pipe, upf_p, stage_into_flow=True)
    return []


def _parse_lef_sizes(proj: Any, masters: List[str]) -> Dict[str, Tuple[float, float]]:
    sizes: Dict[str, Tuple[float, float]] = {}
    if not masters:
        return sizes
    pdk = getattr(proj, "pdk", None) or "sky130A"
    search_dirs = [
        getattr(proj, "rtl_dir", ""),
        getattr(proj, "macros_dir", "") if hasattr(proj, "macros_dir") else os.path.join(proj.root_dir, "macros"),
        os.path.join(proj.root_dir, "source"),
        os.path.expanduser(f"~/.silis/macrocache/{pdk}"),
        os.path.expanduser("~/.silis/macrocache"),
    ]
    lef_files: List[str] = []
    for sd in search_dirs:
        if sd and os.path.isdir(sd):
            lef_files.extend(sorted(glob.glob(os.path.join(sd, "**", "*.lef"), recursive=True)))
    target_set = set(masters)
    for lf in lef_files:
        try:
            with open(lf, "r", errors="ignore") as f:
                txt = f.read()
            for m in re.finditer(r"\bMACRO\s+([A-Za-z0-9_$]+)(.*?)\bEND\s+\1\b", txt, re.DOTALL):
                mname = m.group(1)
                if mname not in target_set or mname in sizes:
                    continue
                sm = re.search(r"\bSIZE\s+([0-9.]+)\s+BY\s+([0-9.]+)\s*;", m.group(2))
                if sm:
                    sizes[mname] = (float(sm.group(1)), float(sm.group(2)))
        except Exception:
            pass
    return sizes


def discover_netlist_macros(proj: Any) -> List[Dict[str, Any]]:
    """Scan synthesized netlist (with hierarchical path walk) for declared/LEF hard macro instances."""
    nl_path = proj.get_netlist() if hasattr(proj, "get_netlist") else None
    if not nl_path or not os.path.isfile(nl_path):
        return []
    declared_macros = set(getattr(proj, "macros", []) or [])
    if not declared_macros:
        return []
    try:
        with open(nl_path, "r", errors="ignore") as f:
            txt = f.read()
    except Exception:
        return []

    mod_insts: Dict[str, List[Tuple[str, str]]] = {}
    for mm in re.finditer(r"\bmodule\s+([A-Za-z_][A-Za-z0-9_$]*)\b(.*?)\bendmodule\b", txt, re.DOTALL):
        mname, body = mm.group(1), mm.group(2)
        inst_list: List[Tuple[str, str]] = []
        for im in re.finditer(r"^\s*([A-Za-z_][A-Za-z0-9_$]*)\s+([A-Za-z_][A-Za-z0-9_$]*)\s*\(", body, re.MULTILINE):
            cell_t, inst_n = im.group(1), im.group(2)
            if cell_t not in ("module", "wire", "input", "output", "inout", "reg", "assign", "parameter", "localparam"):
                inst_list.append((cell_t, inst_n))
        mod_insts[mname] = inst_list

    top = getattr(proj, "top_module", "") or ""
    if top not in mod_insts and mod_insts:
        top = next(iter(mod_insts.keys()))

    found: List[Dict[str, Any]] = []
    def _walk(mod: str, prefix: str, depth: int):
        if depth > 12:
            return
        for cell_t, inst_n in mod_insts.get(mod, []):
            hpath = f"{prefix}/{inst_n}" if prefix else inst_n
            if cell_t in declared_macros:
                found.append({"inst": hpath, "master": cell_t})
            elif cell_t in mod_insts:
                _walk(cell_t, hpath, depth + 1)

    _walk(top, "", 0)
    sizes = _parse_lef_sizes(proj, [f["master"] for f in found])
    for f_item in found:
        wh = sizes.get(f_item["master"])
        if wh:
            f_item["width_um"] = wh[0]
            f_item["height_um"] = wh[1]
    return found


def _count_top_signal_ports(proj: Any) -> int:
    nl_path = proj.get_netlist() if hasattr(proj, "get_netlist") else None
    top = getattr(proj, "top_module", "") or ""
    if nl_path and os.path.isfile(nl_path):
        try:
            with open(nl_path, "r", errors="ignore") as f:
                txt = f.read()
            mm = re.search(rf"\bmodule\s+{re.escape(top)}\b(.*?)\bendmodule\b", txt, re.DOTALL)
            if mm:
                body = mm.group(1)
                total = 0
                for pm in re.finditer(r"\b(?:input|output|inout)\s+(?:wire\s+|reg\s+)?(?:\[(\d+):(\d+)\]\s*)?([A-Za-z_][A-Za-z0-9_$]*)\s*;", body):
                    if pm.group(1) is not None and pm.group(2) is not None:
                        total += abs(int(pm.group(1)) - int(pm.group(2))) + 1
                    else:
                        total += 1
                if total > 0:
                    return total
        except Exception:
            pass
    try:
        from .rtl_ast import extract_top_ports
        return max(1, len(extract_top_ports(proj, top)))
    except Exception:
        return 16


def _compute_io_perimeter_budget(proj: Any, pipe: Any, pdk: Optional[str]) -> Dict[str, Any]:
    from core.pdkmanagers.pdk.manager import SSAForge
    doms = _auto_hydrate_upf(proj, pipe)
    non_top = [d for d in doms if getattr(d, "name", "").upper() != "PD_TOP"]
    sig_ports = _count_top_signal_ports(proj)
    rec_pwr_pads = 16 + (2 * len(non_top))
    total_pads = sig_ports + rec_pwr_pads
    pad_pitch = float(SSAForge.get(pdk, "pad_pitch", default=80.0) or 80.0)
    pad_w = float(SSAForge.get(pdk, "pad_width", default=75.0) or 75.0)
    spec_io = (getattr(pipe, "_spec_fps", {}) or {}).get("iopins", {}) or {}
    pad_margin = float(spec_io.get("pad_ring_margin", 250.0) or 250.0)
    corner_clear = max(260.0, pad_margin)
    # Worst-case edge overhead: 4 core/io power pads + up to 2*len(non_top) domain pads + corner/end clearance
    pwr_per_edge_um = (3.0 * pad_w + pad_pitch) + (len(non_top) * (pad_w + pad_pitch))
    sig_per_edge = math.ceil(sig_ports / 4.0)
    raw_min_die = (2.0 * corner_clear) + pad_pitch + pwr_per_edge_um + (sig_per_edge * max(pad_w, pad_pitch))
    min_chip_die = float(math.ceil(raw_min_die / 50.0) * 50.0)
    fp = proj.get_floorplan()
    cur_side = min(float(getattr(fp, "die_width", 0.0) or 0.0), float(getattr(fp, "die_height", 0.0) or 0.0))
    usable_edge = max(0.0, cur_side - (2.0 * corner_clear) - pad_pitch - pwr_per_edge_um) if cur_side > 0 else 0.0
    max_per_edge = int(usable_edge // pad_w) + 1 if usable_edge > 0 else 0
    return {
        "signal_port_count": sig_ports,
        "recommended_power_pads": rec_pwr_pads,
        "total_chip_pads": total_pads,
        "pad_pitch_um": pad_pitch,
        "pad_ring_margin_um": pad_margin,
        "min_chip_die_um": min_chip_die,
        "max_pads_at_current_die": 4 * max_per_edge,
    }


def _build_full_flow_config(proj: Any, pipe: Any) -> Dict[str, Any]:
    from core.sdk.flow_schema import FullFlowConfig
    if hasattr(pipe, "_hydrate_fps_from_disk"):
        pipe._hydrate_fps_from_disk()
    spec = getattr(pipe, "_spec_fps", {}) or {}
    flow_spec = getattr(pipe, "_spec_flow", {}) or {}
    pdk = getattr(proj, "pdk", None)
    doms = _auto_hydrate_upf(proj, pipe)

    fp_raw = dict(spec.get("floorplan") or {})
    if fp_raw.get("target_util") is None and hasattr(proj, "get_floorplan"):
        try:
            fp_obj = proj.get_floorplan()
            if getattr(fp_obj, "target_utilization", None) is not None:
                fp_raw["target_util"] = float(fp_obj.target_utilization)
        except Exception:
            pass
    if "macros" in fp_raw and isinstance(fp_raw["macros"], list):
        fp_raw["macros"] = [dict(m) for m in fp_raw["macros"]]
    io_raw = dict(spec.get("iopins") or {})
    pdn_raw = dict(spec.get("pdn") or {})
    taps_raw = dict(spec.get("tapcells") or {})
    if taps_raw:
        pdn_raw.setdefault("tap_distance", taps_raw.get("distance"))
        pdn_raw.setdefault("tapcell_master", taps_raw.get("tapcell_master"))
        pdn_raw.setdefault("endcap_cpp", taps_raw.get("endcap_cpp"))
        pdn_raw.setdefault("endcap_master", taps_raw.get("endcap_master"))
        pdn_raw.setdefault("domain_tapcells", taps_raw.get("domain_tapcells") or {})

    power_domains_list = []
    for d in doms:
        area_val = getattr(d, "area", None)
        power_domains_list.append({
            "name": getattr(d, "name", "PD_TOP"),
            "voltage": float(getattr(d, "primary_voltage", getattr(d, "voltage", 1.8)) or 1.8),
            "elements": list(getattr(d, "elements", []) or []),
            "area": list(area_val) if area_val else None,
        })

    cfg = FullFlowConfig.from_dict({
        "floorplan": fp_raw,
        "io": io_raw,
        "pdn": pdn_raw,
        "power": {"domains": power_domains_list},
        "stages": flow_spec,
    }) if hasattr(FullFlowConfig, "from_dict") else FullFlowConfig()
    if not hasattr(FullFlowConfig, "from_dict"):
        from core.sdk.flow_schema import FloorplanSpec, IOSpec, PDNSpec, PowerDomainSpec, PowerIntentSpec
        cfg = FullFlowConfig(
            floorplan=FloorplanSpec.from_dict(fp_raw),
            io=IOSpec.from_dict(io_raw),
            pdn=PDNSpec.from_dict(pdn_raw),
            power=PowerIntentSpec(domains=[
                PowerDomainSpec(
                    name=d["name"],
                    voltage=d["voltage"],
                    elements=d["elements"],
                    area=d["area"],
                )
                for d in power_domains_list
            ]),
        )
    cfg.resolve_defaults(pdk)
    return cfg.to_dict()


def handle_fps(ctx: Any, proj: Any, pipe: Any, args: Dict[str, Any]) -> Dict[str, Any]:
    action = args["action"]
    pdk = getattr(proj, "pdk", None)

    if action == "inspect":
        section = (args.get("section") or "all").lower()
        cfg = _build_full_flow_config(proj, pipe)
        if section != "all":
            if section not in cfg:
                raise ValueError(f"Unknown fps section '{section}'. Use all|floorplan|io|power|pdn|stages.")
            return {"section": section, "config": cfg[section]}
        return {"section": "all", "config": cfg}

    if action == "emit_tcl":
        tcl_text = pipe.render_fps_tcl()
        dry_run = bool(args.get("dry_run", False))
        out: Dict[str, Any] = {
            "target": "fp",
            "dry_run": dry_run,
            "tcl": tcl_text,
        }
        if not dry_run:
            out_path = os.path.join(proj.root_dir, "run_floorplan.tcl")
            wmeta = atomic_write_text(proj.root_dir, out_path, tcl_text, overwrite=True)
            out["tcl_path"] = wmeta["rel_path"]
            out["sha256"] = wmeta["sha256"]
        stage_t = (args.get("target") or "fp").lower()
        if stage_t in ("place", "cts", "route", "fill"):
            spec_flow = getattr(pipe, "_spec_flow", {}) or {}
            out["stage_options"] = spec_flow.get(stage_t, {})
        return out

    if action == "write_tcl":
        if getattr(ctx, "remote_mode", False):
            if not getattr(ctx, "allow_remote_tcl", False):
                raise PermissionError(
                    "fps(action='write_tcl') is disabled in remote MCP mode unless --allow-remote-tcl is set; "
                    "use declarative fps(action='declare') instead."
                )
            from .security import validate_remote_tcl
            validate_remote_tcl(str(args.get("content") or ""), source="fps.write_tcl")
        target = (args.get("target") or "fp").lower()
        if target not in ("fp", "place", "cts", "route", "fill", "dft"):
            raise ValueError(f"Unsupported write_tcl target '{target}'. Use fp|place|cts|route|fill|dft.")
        content = args.get("content")
        if not content or not isinstance(content, str):
            raise ValueError("fps(action='write_tcl') requires non-empty 'content' Tcl string.")
        err = _check_tcl_syntax(content)
        if err:
            raise ValueError(f"Tcl syntax error: {err}")

        rel_map = {
            "fp": os.path.join("floorplan", "custom_fp.tcl"),
            "place": os.path.join("floorplan", "custom_place.tcl"),
            "cts": os.path.join("floorplan", "custom_cts.tcl"),
            "route": os.path.join("floorplan", "custom_route.tcl"),
            "fill": os.path.join("floorplan", "custom_fill.tcl"),
            "dft": os.path.join("floorplan", "custom_dft.tcl"),
        }
        dest = jail_path(proj.root_dir, rel_map[target])
        wmeta = atomic_write_text(proj.root_dir, dest, content, overwrite=True)
        if target == "fp":
            pipe._custom_fps_tcl = content
        else:
            if not hasattr(pipe, "_spec_flow"):
                pipe._spec_flow = {}
            pipe._spec_flow.setdefault(target, {})["tcl"] = content
        return {"target": target, "bound": True, "file": wmeta}

    if action == "budget":
        kind = (args.get("kind") or "core_budget").lower()
        if kind == "density":
            return ctx._t_enquire_density(args)
        if kind == "core_budget":
            res = ctx._t_enquire_core_budget(args)
            from core.sdk.flow_schema import PDNSpec
            pdn_def = PDNSpec().resolve_defaults(pdk)
            max_pitch = max([float(getattr(s, "pitch", 0.0) or 0.0) for s in (pdn_def.stripes or [])] or [30.0])
            max_width = max([float(getattr(s, "width", 0.0) or 0.0) for s in (pdn_def.stripes or [])] or [1.6])
            ring_off = (
                float(getattr(pdn_def.ring, "core_offset", 0.0) or 2.0)
                + float(getattr(pdn_def.ring, "width", 0.0) or 1.6)
                + float(getattr(pdn_def.ring, "spacing", 0.0) or 1.6)
            )
            min_pdn_safe = round(max(60.0, max_pitch + 2.0 * max_width + 2.0 * ring_off), 2)
            budget_d = res.get("budget") if isinstance(res.get("budget"), dict) else res
            req_core_w = float(budget_d.get("recommended_core_w", 0.0) or 0.0)
            req_core_h = float(budget_d.get("recommended_core_h", 0.0) or 0.0)
            safe_side = round(max(min_pdn_safe, req_core_w, req_core_h) + 50.0, 2)
            budget_d["min_pdn_safe_core_um"] = min_pdn_safe
            budget_d["recommended_die_area"] = [0.0, 0.0, safe_side, safe_side]
            budget_d["io_perimeter_budget"] = _compute_io_perimeter_budget(proj, pipe, pdk)
            return res
        if kind == "domain_util":
            return ctx._t_enquire_power_domain(args)
        if kind == "fence_region":
            return ctx._t_enquire_fence_or_region(args)
        if kind == "spatial":
            return ctx._t_spatial_inspect(args)
        raise ValueError(f"Unsupported fps budget kind '{kind}'. Use density|core_budget|domain_util|fence_region|spatial.")

    if action == "declare":
        from core.sdk.flow_schema import FloorplanSpec, IOSpec, PDNSpec
        from core.pdkmanagers.pdk.manager import SSAForge

        section = (args.get("section") or "").lower().strip()
        spec_in = dict(args.get("spec") or {})
        dry_run = bool(args.get("dry_run", False))
        declare_warnings: List[str] = []
        _auto_hydrate_upf(proj, pipe)

        if section in ("floorplan", "io", "power", "pdn", "stages"):
            sections = {section: spec_in}
        elif any(k in spec_in for k in ("floorplan", "io", "power", "pdn", "stages")):
            sections = spec_in
        else:
            # Treat flat spec as floorplan section
            sections = {"floorplan": spec_in}

        # Validate & stage floorplan
        if "floorplan" in sections:
            fp_d = dict(sections["floorplan"] or {})
            fp_spec = FloorplanSpec.from_dict(fp_d).resolve_defaults(pdk)
            fp_spec.validate(pdk)
            fp = proj.get_floorplan()
            from core.sdk.floorplan import Margins, Halo, Orientation
            import copy as _copy
            _saved_macros = _copy.deepcopy(fp.macros)
            _saved_die = (fp.die_width, fp.die_height, _copy.deepcopy(fp.margins))
            try:
                if fp_d.get("die_area") and len(fp_d["die_area"]) == 4:
                    da = fp_d["die_area"]
                    dw, dh = float(da[2]) - float(da[0]), float(da[3]) - float(da[1])
                    cm = fp_d.get("core_margin", 20.0)
                    margins = Margins(*cm) if isinstance(cm, (list, tuple)) and len(cm) == 4 else Margins(float(cm), float(cm), float(cm), float(cm))
                    fp.set_die_dimensions(dw, dh, margins=margins)
                elif fp_d.get("die_width") and fp_d.get("die_height"):
                    cm = fp_d.get("core_margin", fp_d.get("margins", 20.0))
                    margins = Margins(*cm) if isinstance(cm, (list, tuple)) and len(cm) == 4 else Margins(float(cm), float(cm), float(cm), float(cm))
                    fp.set_die_dimensions(float(fp_d["die_width"]), float(fp_d["die_height"]), margins=margins)

                for m in fp_d.get("macros") or []:
                    m_name = m.get("name") or m.get("inst")
                    m_cell = m.get("master") or m.get("cell")
                    pos = m.get("pos") or m.get("loc") or [m.get("x", 0.0), m.get("y", 0.0)]
                    orient = Orientation(m.get("orient", "R0"))
                    h_raw = m.get("halo", 5.0)
                    halo = Halo(h_raw, h_raw, h_raw, h_raw) if isinstance(h_raw, (int, float)) else Halo(*h_raw)
                    inst = fp.get_macro(m_name)
                    if inst:
                        inst.set_orientation(orient)
                        inst.set_halo(halo.left, halo.bottom, halo.right, halo.top)
                        inst.move_to(float(pos[0]), float(pos[1]))
                    else:
                        fp.add_macro(m_name, m_cell, float(pos[0]), float(pos[1]), orientation=orient, halo=halo)
                fp.verify_legal_placement()
            except Exception:
                fp.macros = _saved_macros
                fp.die_width, fp.die_height, fp.margins = _saved_die
                raise

            _target_util = fp_d.get("target_util") if fp_d.get("target_util") is not None else fp_d.get("placement_density")
            if _target_util is not None:
                fp.target_utilization = float(_target_util)
            pipe.spec_floorplan(
                die_area=[0.0, 0.0, fp.die_width, fp.die_height],
                core_margin=(fp.margins.left, fp.margins.right, fp.margins.bottom, fp.margins.top),
                macros=[
                    {"inst": m.name, "cell": m.master, "pos": [m.x, m.y], "loc": [m.x, m.y],
                     "orient": m.orientation.value, "halo": [m.halo.left, m.halo.right, m.halo.bottom, m.halo.top]}
                    for m in fp.get_macros()
                ],
                site=fp_spec.site,
                macro_halo=(fp_spec.macro_halo, fp_spec.macro_halo),
                macro_channel=(fp_spec.macro_channel, fp_spec.macro_channel),
                target_util=float(_target_util) if _target_util is not None else getattr(fp_spec, "target_util", None),
            )

        if "io" in sections:
            io_d = dict(sections["io"] or {})
            io_spec = IOSpec.from_dict(io_d).resolve_defaults(pdk)
            io_spec.validate(pdk)
            if pipe._normalize_iopins_mode(io_spec.mode) == "chip":
                SSAForge.require_capability("padring", pdk)
            pipe.spec_iopins(
                mode=io_spec.mode,
                pad_strategy=io_spec.pad_strategy,
                pad_ring_margin=io_spec.pad_ring_margin,
                upf_aware=io_spec.upf_aware,
                supply_pairs_per_edge=io_spec.supply_pairs_per_edge,
                edge_assignments=io_spec.edge_assignments,
                pin_target=io_spec.pin_target,
                hor_layers=io_spec.hor_layers,
                ver_layers=io_spec.ver_layers,
                corner_avoidance=io_spec.corner_avoidance,
                min_distance=io_spec.min_distance,
                pin_constraints=io_spec.pin_constraints,
                pin_order_file=io_spec.pin_order_file,
            )

        # Chip-mode auto-consistency (fixes PDN-0189 & core-pad overlap)
        staged_io = (getattr(pipe, "_spec_fps", {}) or {}).get("iopins") or {}
        if str(staged_io.get("mode", "")).lower() == "chip":
            fp = proj.get_floorplan()
            fp.is_pad_mode = True
            pad_m = float(staged_io.get("pad_ring_margin", 250.0) or 250.0)
            cur_m = getattr(fp, "margins", None)
            min_cur_m = min(cur_m.left, cur_m.right, cur_m.bottom, cur_m.top) if cur_m else 20.0
            if min_cur_m <= 20.0 and pad_m > min_cur_m:
                from core.sdk.floorplan import Margins
                new_dw = max(float(fp.die_width), 2.0 * pad_m + 100.0)
                new_dh = max(float(fp.die_height), 2.0 * pad_m + 100.0)
                fp.set_die_dimensions(new_dw, new_dh, margins=Margins(pad_m, pad_m, pad_m, pad_m))
                pipe.spec_floorplan(
                    die_area=[0.0, 0.0, fp.die_width, fp.die_height],
                    core_margin=(pad_m, pad_m, pad_m, pad_m),
                    macros=[
                        {"inst": m.name, "cell": m.master, "pos": [m.x, m.y], "loc": [m.x, m.y],
                         "orient": m.orientation.value, "halo": [m.halo.left, m.halo.right, m.halo.bottom, m.halo.top]}
                        for m in fp.get_macros()
                    ],
                )
                declare_warnings.append(
                    f"Chip mode active: auto-expanded core_margin from {min_cur_m:.1f} µm to pad_ring_margin {pad_m:.1f} µm and set fp.is_pad_mode=True."
                )

        if "pdn" in sections:
            pdn_d = dict(sections["pdn"] or {})
            pdn_spec = PDNSpec.from_dict(pdn_d).resolve_defaults(pdk)
            user_ring = dict(pdn_d.get("ring") or {})
            if user_ring.get("v_layer") or user_ring.get("h_layer") or pdn_d.get("stripes"):
                pdn_spec.validate(pdk)
            else:
                for lyr in (pdn_spec.ring.v_layer, pdn_spec.ring.h_layer, pdn_spec.rail_layer, pdn_spec.trunk_layer):
                    if lyr:
                        SSAForge.validate_layer(pdk, lyr)
            ring = pdn_spec.ring
            rw = ring.widths[0] if isinstance(ring.widths, list) and ring.widths else (ring.widths if isinstance(ring.widths, (int, float)) else None)
            rs = ring.spacings[0] if isinstance(ring.spacings, list) and ring.spacings else (ring.spacings if isinstance(ring.spacings, (int, float)) else None)
            ro = ring.core_offsets[0] if isinstance(ring.core_offsets, list) and ring.core_offsets else (ring.core_offsets if isinstance(ring.core_offsets, (int, float)) else None)
            pipe.spec_pdn(
                enable_ring=ring.enabled,
                ring_width=rw,
                ring_spacing=rs,
                ring_offset=ro,
                ring_v_layer=ring.v_layer,
                ring_h_layer=ring.h_layer,
                rail_layer=pdn_spec.rail_layer,
                rail_width=pdn_spec.rail_width,
                enable_trunks=(pdn_spec.trunk_mode != "off"),
                trunk_layer=pdn_spec.trunk_layer,
                trunk_width=pdn_spec.trunk_width,
            )
            if pdn_spec.tap_distance is not None or pdn_spec.tapcell_master is not None or pdn_spec.endcap_cpp is not None:
                pipe.spec_tapcells(
                    distance=pdn_spec.tap_distance,
                    tapcell_master=pdn_spec.tapcell_master,
                    endcap_cpp=pdn_spec.endcap_cpp,
                    endcap_master=pdn_spec.endcap_master,
                    domain_tapcells=pdn_spec.domain_tapcells,
                )

        if "power" in sections:
            _pwr_d = dict(sections["power"] or {})
            _pwr_d["_skip_lock"] = True
            ctx._t_power_intent(_pwr_d)

        if "stages" in sections:
            if not hasattr(pipe, "_spec_flow"):
                pipe._spec_flow = {}
            for st_k, st_v in (sections["stages"] or {}).items():
                if isinstance(st_v, dict):
                    st_dst = pipe._spec_flow.setdefault(st_k, {})
                    for opt_k, opt_v in st_v.items():
                        if opt_v is None:
                            st_dst.pop(opt_k, None)
                            st_dst[opt_k] = None
                        else:
                            st_dst[opt_k] = opt_v

        cfg = _build_full_flow_config(proj, pipe)
        if dry_run:
            return {"dry_run": True, "config": cfg, "warnings": declare_warnings}

        stages_only = (section == "stages") or (set(sections.keys()) <= {"stages"})
        rdir_cur = getattr(proj, "results_dir", "") or ""
        top_cur = getattr(proj, "top_module", "") or ""
        has_downstream_def = any(
            os.path.isfile(os.path.join(rdir_cur, fn)) and os.path.getsize(os.path.join(rdir_cur, fn)) > 0
            for fn in (
                f"{top_cur}_placed.def", "placed.def",
                f"{top_cur}_cts.def", "cts.def",
                f"{top_cur}_routed.def", "routed.def", "final_routed.def",
                f"{top_cur}_filled.def", "filled.def",
            )
        ) if rdir_cur else False
        skip_preview_export = stages_only or (
            has_downstream_def and not any(k in sections for k in ("floorplan", "io", "power", "pdn"))
        )

        # Build Tcl & spec payload in memory BEFORE touching disk so failed generation never mutates session
        pipe._custom_fps_tcl = None
        tcl_text = "" if skip_preview_export else pipe.render_fps_tcl()
        cfg_json = json.dumps(cfg, indent=2)

        fp_cur = proj.get_floorplan()
        if not skip_preview_export:
            fp_cur.save_session()
            if getattr(ctx, "ide", None) is not None:
                for attr_n in ("floorplanner_dialog", "_fps_dialog", "fp_dialog"):
                    dlg = getattr(ctx.ide, attr_n, None)
                    if dlg is not None and hasattr(dlg, "reload_from_session"):
                        ctx._run_gui(lambda _d=dlg: _d.reload_from_session(), wait=False)

        spec_path = jail_path(proj.root_dir, os.path.join("floorplan", "fps_spec.json"))
        atomic_write_text(proj.root_dir, spec_path, cfg_json, overwrite=True)
        changed_files = [spec_path]
        tcl_meta = {"rel_path": "run_floorplan.tcl"}
        if not skip_preview_export:
            tcl_meta = atomic_write_text(proj.root_dir, os.path.join(proj.root_dir, "run_floorplan.tcl"), tcl_text, overwrite=True)
            changed_files.extend([os.path.join(proj.root_dir, ".silis_fp_session.json"), getattr(proj, "proj_file", ""), os.path.join(proj.root_dir, "run_floorplan.tcl")])

        preview_def = os.path.join(proj.results_dir, ".fps_preview.def")
        if not skip_preview_export:
            fp_cur.export_def(preview_def)
        try:
            from core.sdk.project_git import commit_source_change
            commit_source_change(
                proj.root_dir,
                changed_files,
                "mcp(fps:declare): updated stage config" if skip_preview_export else "mcp(fps:declare): updated floorplan/PDN/IO spec",
            )
        except Exception:
            pass
        if skip_preview_export:
            return {
                "dry_run": False,
                "spec_path": os.path.relpath(spec_path, os.path.realpath(proj.root_dir)),
                "config": cfg,
                "warnings": declare_warnings,
            }
        gv = ctx._route_gui(1, "layout", artifact_path=preview_def)
        if getattr(ctx, "ide", None) is not None and hasattr(ctx.ide, "refresh_layout_viewers"):
            ctx._run_gui(lambda _d=preview_def: ctx.ide.refresh_layout_viewers(def_path=_d), wait=False)
        return {
            "dry_run": False,
            "spec_path": os.path.relpath(spec_path, os.path.realpath(proj.root_dir)),
            "session_path": ".silis_fp_session.json",
            "tcl_path": tcl_meta["rel_path"],
            "preview_def_path": preview_def,
            "config": cfg,
            "warnings": declare_warnings,
            "gui_view": gv,
        }

    if action == "auto_plan":
        from core.pdkmanagers.pdk.manager import SSAForge
        from core.sdk.def_inspector import DefInspector

        req_mode = str(args.get("mode") or "auto").lower().strip()
        target_util = float(args.get("target_util", 0.35) or 0.35)
        halo_um = float(args.get("halo_um", 10.0) or 10.0)
        pad_margin = float(args.get("pad_ring_margin", 250.0) or 250.0)
        apply_flag = bool(args.get("apply", True))

        if req_mode == "auto":
            has_pad = SSAForge.has_capability("padring", pdk)
            resolved_mode = "chip" if has_pad else "block"
        else:
            resolved_mode = req_mode

        margin = pad_margin if resolved_mode == "chip" else 25.0
        row_h = float(SSAForge.get(pdk, "site_height", default=2.72) or 2.72)
        site_w = float(SSAForge.get(pdk, "site_width", default=0.46) or 0.46)

        def _snap_row(y_val: float) -> float:
            return round(math.ceil(y_val / row_h) * row_h, 3)

        def _snap_site_x(x_val: float) -> float:
            return round(math.ceil(x_val / site_w) * site_w, 3)

        def _snap_grid(v: float, g: float = 0.005) -> float:
            return round(round(v / g) * g, 3)

        # 1. Discover macros & UPF domains
        macros_found = discover_netlist_macros(proj)
        doms = _auto_hydrate_upf(proj, pipe)
        non_top_doms = [d for d in doms if str(getattr(d, "name", "")).upper() != "PD_TOP"]

        # 2. Compute core & die sizing
        io_budget = _compute_io_perimeter_budget(proj, pipe, pdk)
        core_budget_res = ctx._t_enquire_core_budget({"target_std_util": target_util, "pad_margin": pad_margin, "halo_um": halo_um})
        b_dict = core_budget_res.get("budget") if isinstance(core_budget_res.get("budget"), dict) else core_budget_res
        req_core_w = float(b_dict.get("recommended_core_w", 120.0) or 120.0)
        req_core_h = float(b_dict.get("recommended_core_h", 120.0) or 120.0)

        macro_row_w = sum(float(m.get("width_um", 150.0)) + 2.0 * halo_um + 20.0 for m in macros_found)
        macro_max_h = max([float(m.get("height_um", 150.0)) + 2.0 * halo_um for m in macros_found] or [0.0])
        fence_h_each = 160.0 if non_top_doms else 0.0
        fence_w_each = 200.0 if non_top_doms else 0.0
        total_fence_w = len(non_top_doms) * (fence_w_each + 30.0)

        min_core_w = max(120.0, req_core_w, macro_row_w + 40.0, total_fence_w + 40.0)
        min_core_h = max(120.0, req_core_h, macro_max_h + (fence_h_each + 60.0 if non_top_doms else 40.0))
        min_die_for_core = max(min_core_w, min_core_h) + 2.0 * margin
        min_die_chip = float(io_budget["min_chip_die_um"]) if resolved_mode == "chip" else 0.0
        die_side = float(math.ceil(max(min_die_for_core, min_die_chip, 200.0) / 50.0) * 50.0)

        core_x1 = _snap_site_x(margin)
        core_y1 = _snap_row(margin)
        core_x2 = _snap_site_x(die_side - margin - site_w)
        core_y2 = _snap_row(die_side - margin - row_h)

        # 3. Place macros along bottom core band
        placed_macros: List[Dict[str, Any]] = []
        cur_x = _snap_site_x(core_x1 + halo_um + 10.0)
        cur_y = _snap_row(core_y1 + halo_um + 10.0)
        row_top_y = cur_y
        for m in macros_found:
            mw = float(m.get("width_um", 150.0))
            mh = float(m.get("height_um", 150.0))
            if cur_x + mw + halo_um > core_x2 - 10.0:
                cur_x = _snap_site_x(core_x1 + halo_um + 10.0)
                cur_y = _snap_row(row_top_y + halo_um + 30.0)
            placed_macros.append({
                "inst": m["inst"],
                "cell": m["master"],
                "pos": [cur_x, cur_y],
                "orient": "R0",
                "halo": [halo_um, halo_um, halo_um, halo_um],
            })
            row_top_y = max(row_top_y, cur_y + mh + halo_um)
            cur_x = _snap_site_x(cur_x + mw + 2.0 * halo_um + 30.0)

        # 4. Place non-overlapping fenced regions for UPF domains in upper core band
        # Snap domain y-bounds to odd-row offsets from core_y1 so boundaries land on power rails
        # rather than shared VSS followpins (prevents OpenROAD PDN-0178 channel repair errors).
        def _snap_odd_row(y_val: float) -> float:
            k = max(1, int(math.ceil((y_val - core_y1) / row_h)))
            if k % 2 == 0:
                k += 1
            return round(core_y1 + k * row_h, 3)

        power_domains_spec: List[Dict[str, Any]] = []
        for d in doms:
            if str(getattr(d, "name", "")).upper() == "PD_TOP":
                power_domains_spec.append({
                    "name": d.name,
                    "voltage": float(getattr(d, "primary_voltage", 1.80) or 1.80),
                    "elements": list(getattr(d, "elements", []) or []),
                })
        fence_y1 = _snap_odd_row(max(core_y1 + 10.0, row_top_y + 30.0))
        fence_y2 = _snap_odd_row(min(core_y2 - 10.0, fence_y1 + max(140.0, (core_y2 - fence_y1) * 0.65)))
        if fence_y2 <= fence_y1 + row_h * 4:
            fence_y2 = _snap_odd_row(fence_y1 + 120.0)
        n_nt = len(non_top_doms)
        if n_nt > 0:
            avail_w = max(120.0, (core_x2 - core_x1 - 20.0) - (n_nt - 1) * 30.0)
            slot_w = _snap_site_x(avail_w / n_nt)
            fx = _snap_site_x(core_x1 + 10.0)
            for d in non_top_doms:
                fx2 = _snap_site_x(min(core_x2 - 10.0, fx + slot_w))
                v_val = float(getattr(d, "primary_voltage", 1.80) or 1.80)
                is_sw = bool(getattr(d, "switches", None) or getattr(d, "_physical_switches_enabled", False) or "disp" in d.name.lower())
                dom_entry: Dict[str, Any] = {
                    "name": d.name,
                    "voltage": v_val,
                    "elements": list(getattr(d, "elements", []) or []),
                    "area": [fx, fence_y1, fx2, fence_y2],
                }
                if is_sw:
                    dom_entry["power_switches"] = [{"control_port": "sleep", "output_net": f"VDD_{d.name}_SW"}]
                dom_entry["isolation_rules"] = [{"clamp_value": 0, "applies_to": "outputs"}]
                ls_list = []
                for other_d in doms:
                    if getattr(other_d, "name", "") != d.name:
                        ov = float(getattr(other_d, "primary_voltage", 1.80) or 1.80)
                        if abs(v_val - ov) > 0.05:
                            ls_list.append({"sink_domain": other_d.name, "direction": "both"})
                if ls_list:
                    dom_entry["level_shifters"] = ls_list
                power_domains_spec.append(dom_entry)
                fx = _snap_site_x(fx2 + 30.0)

        plan_spec: Dict[str, Any] = {
            "floorplan": {
                "die_area": [0.0, 0.0, die_side, die_side],
                "core_margin": [core_x1, core_y1, core_x1, core_y1],
                "macros": placed_macros,
                "macro_halo": halo_um,
            },
            "io": {
                "mode": resolved_mode,
                "pad_ring_margin": margin,
                "upf_aware": True,
            },
            "pdn": {"ring": {"enabled": True}},
        }
        if power_domains_spec:
            plan_spec["power"] = {"domains": power_domains_spec}

        if not apply_flag:
            return {
                "applied": False,
                "mode": resolved_mode,
                "spec": plan_spec,
                "macros_discovered": len(placed_macros),
                "domains_planned": len(power_domains_spec),
                "io_perimeter_budget": io_budget,
            }

        dec_res = handle_fps(ctx, proj, pipe, {"action": "declare", "spec": plan_spec, "dry_run": False})
        preview_def = dec_res.get("preview_def_path")
        chk_res = {}
        if preview_def and os.path.isfile(preview_def):
            chk_res = DefInspector(preview_def, pdk_name=pdk).check_collisions_and_drc(halo_um=halo_um)
        return {
            "applied": True,
            "mode": resolved_mode,
            "spec": plan_spec,
            "macros_placed": placed_macros,
            "domains_planned": power_domains_spec,
            "io_perimeter_budget": io_budget,
            "collision_check": chk_res,
            **{k: v for k, v in dec_res.items() if k not in ("config",)},
        }

    raise ValueError(f"Unsupported fps action '{action}'. Use declare|inspect|emit_tcl|write_tcl|budget|auto_plan.")
