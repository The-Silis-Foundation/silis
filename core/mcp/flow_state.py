"""
silis/core/mcp/flow_state.py
Deterministic ASIC flow-state DAG computed from disk artifacts, mtimes, staged specs, and SSAForge capabilities.
"""

import os
from typing import Any, Dict, List, Optional, Tuple


def _max_mtime(paths: List[str]) -> float:
    mtimes = [os.path.getmtime(p) for p in paths if p and os.path.isfile(p)]
    return max(mtimes) if mtimes else 0.0


def _detect_def_stage(proj: Any) -> Tuple[str, float]:  # type: ignore[name-defined]
    rdir = getattr(proj, "results_dir", "") or ""
    top = getattr(proj, "top_module", "") or ""
    if not rdir or not os.path.isdir(rdir):
        return "none", 0.0

    # Check milestone DEFs in descending order
    milestones = [
        ("filled", [os.path.join(rdir, f"{top}_filled.def"), os.path.join(rdir, "filled.def")]),
        ("routed", [os.path.join(rdir, f"{top}_routed.def"), os.path.join(rdir, "routed.def"), os.path.join(rdir, "final_routed.def")]),
        ("cts", [os.path.join(rdir, f"{top}_cts.def"), os.path.join(rdir, "cts.def")]),
        ("placed", [os.path.join(rdir, f"{top}_placed.def"), os.path.join(rdir, "placed.def")]),
        ("floorplan", [os.path.join(rdir, f"{top}_floorplan.def"), os.path.join(rdir, "floorplanned.def"), os.path.join(rdir, "floorplan.def")]),
    ]
    best_stage = "none"
    best_mtime = 0.0
    for st_name, cands in milestones:
        for p in cands:
            if os.path.isfile(p) and os.path.getsize(p) > 0:
                mt = os.path.getmtime(p)
                if mt >= best_mtime:
                    best_stage = st_name
                    best_mtime = mt
                break
        if best_stage != "none":
            break

    temp_def = os.path.join(rdir, "temp.def")
    preview_def = os.path.join(rdir, ".fps_preview.def")
    if best_stage == "none":
        if os.path.isfile(temp_def) and os.path.getsize(temp_def) > 0:
            return "floorplan", os.path.getmtime(temp_def)
        if os.path.isfile(preview_def) and os.path.getsize(preview_def) > 0:
            return "preview", os.path.getmtime(preview_def)
        return "none", 0.0

    if os.path.isfile(preview_def) and os.path.getsize(preview_def) > 0:
        pmt = os.path.getmtime(preview_def)
        tmt = os.path.getmtime(temp_def) if os.path.isfile(temp_def) else best_mtime
        if pmt > max(best_mtime, tmt):
            return "preview", pmt

    return best_stage, best_mtime


def compute_flow_state(proj: Any, pipe: Any) -> Dict[str, Any]:
    if proj is None:
        return {
            "pdk": None,
            "phase": "no_project",
            "artifacts": {
                "rtl_count": 0, "tb_count": 0, "has_sdc": False, "has_upf": False,
                "has_pin_config": False, "netlist": "missing", "def_stage": "none", "has_gds": False,
            },
            "completed": [],
            "stale": [],
            "next_step": {"tool": "project", "args": {"action": "create", "name": "<name>", "pdk": "sky130A"}, "reason": "No active project loaded."},
            "optional_steps": [],
            "unsupported_for_pdk": [],
        }

    from core.pdkmanagers.pdk.manager import SSAForge

    pdk = getattr(proj, "pdk", None) or SSAForge.DEFAULT_PDK
    rtl_files = list(proj.get_rtl_files() or [])
    tb_files = list(proj.get_tb_files() or [])
    sdc_files = list(proj.get_sdc_files() or [])
    upf_file = proj.get_upf_file()
    pin_cfg = proj.get_pin_order_file()
    netlist_path = proj.get_netlist()
    gds_path = proj.get_gds()

    rtl_count = len(rtl_files)
    tb_count = len(tb_files)
    has_sdc = len(sdc_files) > 0
    has_upf = bool(upf_file and os.path.isfile(upf_file))
    has_pin_cfg = bool(pin_cfg and os.path.isfile(pin_cfg))
    has_gds = bool(gds_path and os.path.isfile(gds_path) and os.path.getsize(gds_path) > 0)

    rtl_mtime = _max_mtime(rtl_files)
    nl_exists = bool(netlist_path and os.path.isfile(netlist_path) and os.path.getsize(netlist_path) > 0)
    nl_mtime = os.path.getmtime(netlist_path) if nl_exists else 0.0
    if not nl_exists:
        netlist_status = "missing"
    elif rtl_mtime > nl_mtime:
        netlist_status = "stale"
    else:
        netlist_status = "fresh"

    def_stage, def_mtime = _detect_def_stage(proj)

    spec_fps = getattr(pipe, "_spec_fps", {}) or {}
    fp_staged = bool(spec_fps.get("floorplan"))
    io_staged = bool(spec_fps.get("iopins"))
    pdn_staged = bool(spec_fps.get("pdn"))

    # PDK capability & signoff support inspection
    try:
        SSAForge.require_capability("padring", pdk)
        has_padring = True
    except Exception:
        has_padring = False
    family = SSAForge.resolve_pdk_key(pdk)
    cfg = SSAForge._CONFIGS.get(family, {})
    tool_support = cfg.get("tool_support", {}) or {}
    pdk_paths = SSAForge.get_pdk_paths(pdk)
    has_magic_tech = bool(pdk_paths.get("magic_tech") and os.path.isfile(pdk_paths["magic_tech"]))
    has_std_gds = bool(pdk_paths.get("std_cell_gds") and os.path.isfile(pdk_paths["std_cell_gds"]))
    is_foundry_signoff = family in ("sky130a", "sky130b", "gf180mcud") or bool(tool_support.get("magic") or tool_support.get("klayout"))
    unsupported: List[str] = []
    if not has_padring:
        unsupported.append("padring")
    if not (is_foundry_signoff or (has_magic_tech and has_std_gds)):
        unsupported.append("gds")
    if not (is_foundry_signoff or has_magic_tech):
        unsupported.append("drc")

    # Completed & stale tracking
    completed: List[str] = []
    stale: List[str] = []
    if rtl_count > 0:
        completed.append("rtl")
    if netlist_status == "fresh":
        completed.append("synth")
    elif netlist_status == "stale":
        stale.append("synth")

    stage_order = ["floorplan", "placed", "cts", "routed", "filled"]
    if def_stage in stage_order:
        idx = stage_order.index(def_stage)
        for s in stage_order[: idx + 1]:
            if netlist_status == "stale" or (nl_exists and def_mtime < nl_mtime):
                stale.append(s)
            else:
                completed.append(s)
    if has_gds:
        completed.append("gds")

    # Optional steps (never nag when auto_sdc=True or no TB or no UPF)
    optional_steps: List[Dict[str, Any]] = []
    if not has_sdc and not getattr(proj, "auto_sdc", True):
        optional_steps.append({"tool": "constraints", "args": {"action": "define_sdc"}, "reason": "No SDC file present and auto_sdc=False."})
    elif not has_sdc:
        optional_steps.append({"tool": "constraints", "args": {"action": "define_sdc"}, "reason": "Optional: override auto_sdc with explicit timing constraints."})
    if tb_count > 0:
        optional_steps.append({"tool": "rtl_verify", "args": {"action": "simulate"}, "reason": "Testbench present; run RTL simulation + waveform checks."})
    if has_upf or getattr(pipe, "_configured_power_domains", None):
        optional_steps.append({"tool": "constraints", "args": {"action": "write_upf"}, "reason": "UPF multi-voltage intent present."})

    # Strict DAG next_step precedence (10 canonical tools)
    if rtl_count == 0:
        phase = "author_rtl"
        next_step = {"tool": "rtl", "args": {"action": "define_rtl", "filename": f"{proj.top_module}.v"}, "reason": "No RTL files registered in project."}
    elif netlist_status in ("missing", "stale"):
        phase = "synthesis"
        why = "Synthesized netlist is missing." if netlist_status == "missing" else "RTL modified after last synthesis; re-synthesize."
        next_step = {"tool": "flow", "args": {"action": "run", "steps": ["synth"]}, "reason": why}
    elif not fp_staged and def_stage == "none":
        phase = "floorplan_stage"
        next_step = {"tool": "fps", "args": {"action": "declare", "section": "floorplan"}, "reason": "Stage die/margin/macro floorplan configuration."}
    elif not io_staged and def_stage in ("none", "preview"):
        phase = "io_stage"
        io_mode = "chip" if has_padring else "block"
        next_step = {"tool": "fps", "args": {"action": "declare", "section": "io", "spec": {"mode": io_mode}}, "reason": f"Stage IO configuration (mode='{io_mode}' for {pdk})."}
    elif not pdn_staged and def_stage in ("none", "preview"):
        phase = "pdn_stage"
        next_step = {"tool": "fps", "args": {"action": "declare", "section": "pdn", "spec": {"ring": {"enabled": True}}}, "reason": "Stage PDN rings, stripes, and tapcells."}
    elif def_stage in ("none", "preview"):
        phase = "place"
        next_step = {"tool": "flow", "args": {"action": "run", "steps": ["fps", "place"]}, "reason": "Synthesize floorplan and run global/detailed placement."}
    elif def_stage == "floorplan":
        phase = "place"
        next_step = {"tool": "flow", "args": {"action": "run", "steps": ["place"]}, "reason": "Floorplan ready; run placement."}
    elif def_stage == "placed":
        phase = "cts_route"
        next_step = {"tool": "flow", "args": {"action": "run", "steps": ["cts", "route"]}, "reason": "Placement complete; run clock tree synthesis and routing."}
    elif def_stage == "cts":
        phase = "route"
        next_step = {"tool": "flow", "args": {"action": "run", "steps": ["route"]}, "reason": "CTS complete; run detailed routing."}
    elif def_stage == "routed":
        phase = "fill"
        next_step = {"tool": "flow", "args": {"action": "run", "steps": ["fill"]}, "reason": "Routing complete; run decap/filler insertion."}
    else:
        phase = "signoff"
        signoff_steps = []
        if "gds" not in unsupported and not has_gds:
            signoff_steps.append("gds")
        if "drc" not in unsupported:
            signoff_steps.append("drc")
        if not signoff_steps:
            signoff_steps.append("sta")
        signoff_steps.append("lvs")
        next_step = {"tool": "flow", "args": {"action": "run", "steps": signoff_steps}, "reason": f"Layout filled; run supported signoff for {pdk}."}

    return {
        "pdk": pdk,
        "phase": phase,
        "artifacts": {
            "rtl_count": rtl_count,
            "tb_count": tb_count,
            "has_sdc": has_sdc,
            "has_upf": has_upf,
            "has_pin_config": has_pin_cfg,
            "netlist": netlist_status,
            "def_stage": def_stage,
            "has_gds": has_gds,
        },
        "completed": completed,
        "stale": stale,
        "next_step": next_step,
        "optional_steps": optional_steps,
        "unsupported_for_pdk": unsupported,
    }
