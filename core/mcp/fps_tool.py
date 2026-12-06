"""
silis/core/mcp/fps_tool.py
Declarative Floorplan Synthesis (`fps`) MCP tool implementation backed by FullFlowConfig + silis_fp.tcl.
"""

import hashlib
import json
import os
from typing import Any, Dict, List, Optional

from .workspace import atomic_write_text, jail_path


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


def _build_full_flow_config(proj: Any, pipe: Any) -> Dict[str, Any]:
    from core.sdk.flow_schema import FullFlowConfig
    spec = getattr(pipe, "_spec_fps", {}) or {}
    flow_spec = getattr(pipe, "_spec_flow", {}) or {}
    pdk = getattr(proj, "pdk", None)

    fp_raw = dict(spec.get("floorplan") or {})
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

    cfg = FullFlowConfig.from_dict({
        "floorplan": fp_raw,
        "io": io_raw,
        "pdn": pdn_raw,
        "stages": flow_spec,
    }) if hasattr(FullFlowConfig, "from_dict") else FullFlowConfig()
    if not hasattr(FullFlowConfig, "from_dict"):
        from core.sdk.flow_schema import FloorplanSpec, IOSpec, PDNSpec
        cfg = FullFlowConfig(
            floorplan=FloorplanSpec.from_dict(fp_raw),
            io=IOSpec.from_dict(io_raw),
            pdn=PDNSpec.from_dict(pdn_raw),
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
        out_path = os.path.join(proj.root_dir, "run_floorplan.tcl")
        wmeta = atomic_write_text(proj.root_dir, out_path, tcl_text, overwrite=True)
        out: Dict[str, Any] = {
            "target": "fp",
            "tcl_path": wmeta["rel_path"],
            "sha256": wmeta["sha256"],
            "tcl": tcl_text,
        }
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
            if not dry_run:
                fp.save_session()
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
            ctx._t_power_intent(dict(sections["power"] or {}))

        if "stages" in sections:
            if not hasattr(pipe, "_spec_flow"):
                pipe._spec_flow = {}
            for st_k, st_v in (sections["stages"] or {}).items():
                if isinstance(st_v, dict):
                    pipe._spec_flow.setdefault(st_k, {}).update(st_v)

        cfg = _build_full_flow_config(proj, pipe)
        if dry_run:
            return {"dry_run": True, "config": cfg}

        spec_path = jail_path(proj.root_dir, os.path.join("floorplan", "fps_spec.json"))
        atomic_write_text(proj.root_dir, spec_path, json.dumps(cfg, indent=2), overwrite=True)

        pipe._custom_fps_tcl = None
        tcl_text = pipe.render_fps_tcl()
        tcl_meta = atomic_write_text(proj.root_dir, os.path.join(proj.root_dir, "run_floorplan.tcl"), tcl_text, overwrite=True)

        preview_def = os.path.join(proj.results_dir, ".fps_preview.def")
        proj.get_floorplan().export_def(preview_def)
        gv = ctx._route_gui(1, "layout", artifact_path=preview_def)
        return {
            "dry_run": False,
            "spec_path": os.path.relpath(spec_path, os.path.realpath(proj.root_dir)),
            "tcl_path": tcl_meta["rel_path"],
            "preview_def_path": preview_def,
            "config": cfg,
            "gui_view": gv,
        }

    raise ValueError(f"Unsupported fps action '{action}'. Use declare|inspect|emit_tcl|write_tcl|budget.")
