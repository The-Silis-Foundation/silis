"""
silis/core/mcp/flow_state.py
Deterministic ASIC flow-state DAG computed from disk artifacts, mtimes,
inline log_check:<stage> gates, debug_audits, and SSAForge capabilities.
"""

import json
import os
import time
from typing import Any, Dict, List, Optional, Tuple


ORDERED_FLOW_GATES: List[str] = [
    "lint", "log_check:lint",
    "sim", "log_check:sim",
    "synth", "log_check:synth",
    "fps", "log_check:fps",
    "place", "log_check:place",
    "cts", "log_check:cts",
    "route", "log_check:route",
    "fill", "log_check:fill",
    "sta", "drc", "antenna", "lvs", "gls", "gds", "log_check:signoff",
]

DEBUG_AUDIT_KEYS: Tuple[str, ...] = (
    "def_check", "def_pdn", "def_placement", "def_trace_electrons", "def_verify_all",
)


def _max_mtime(paths: List[str]) -> float:
    mtimes = [os.path.getmtime(p) for p in paths if p and os.path.isfile(p)]
    return max(mtimes) if mtimes else 0.0


def _stat_mtime_ns(path: Optional[str]) -> int:
    if not path or not os.path.isfile(path):
        return 0
    try:
        return int(os.stat(path).st_mtime_ns)
    except OSError:
        return 0


def _flow_state_file(proj: Any) -> Optional[str]:
    root = getattr(proj, "root_dir", None)
    return os.path.join(root, ".silis_flow_state.json") if root else None


def load_persisted_flow_state(proj: Any) -> Dict[str, Any]:
    path = _flow_state_file(proj)
    if not path or not os.path.isfile(path):
        return {"stages": {}, "debug_audits": {}}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            data.setdefault("stages", {})
            data.setdefault("debug_audits", {})
            return data
    except Exception:
        pass
    return {"stages": {}, "debug_audits": {}}


def save_persisted_flow_state(proj: Any, data: Dict[str, Any]) -> None:
    path = _flow_state_file(proj)
    if not path:
        return
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, path)
    except Exception:
        pass


def record_flow_stage(
    proj: Any,
    stage: str,
    status: str,
    summary: str = "",
    error_count: int = 0,
    warning_count: int = 0,
    artifact_mtime: Optional[int] = None,
) -> None:
    """Persists a stage outcome and its artifact_mtime into <project>/.silis_flow_state.json."""
    if proj is None:
        return
    data = load_persisted_flow_state(proj)
    st = (stage or "").lower().strip()
    if artifact_mtime is None:
        if st in ("lint", "sim"):
            artifact_mtime = int(max((_stat_mtime_ns(p) for p in (proj.get_rtl_files() or [])), default=0))
        elif st == "synth":
            artifact_mtime = _stat_mtime_ns(proj.get_netlist() if hasattr(proj, "get_netlist") else None)
        else:
            artifact_mtime = _stat_mtime_ns(proj.get_def() if hasattr(proj, "get_def") else None)
    data["stages"][st] = {
        "status": status,
        "summary": summary,
        "error_count": int(error_count),
        "warning_count": int(warning_count),
        "updated_at": round(time.time(), 3),
        "artifact_mtime": int(artifact_mtime or 0),
    }
    save_persisted_flow_state(proj, data)


def record_debug_audit(
    proj: Any,
    audit_name: str,
    result: Dict[str, Any],
    def_path: Optional[str] = None,
) -> None:
    """Records a DefInspector audit outcome and DEF mtime_ns into .silis_flow_state.json."""
    if proj is None:
        return
    data = load_persisted_flow_state(proj)
    def_mtime = _stat_mtime_ns(def_path)
    pdn = result.get("pdn_check") or result.get("pdn") or result
    fences = len(pdn.get("domain_fence_intrusions", []) or []) if isinstance(pdn, dict) else 0
    overlaps = len(pdn.get("power_rail_shorts", []) or []) if isinstance(pdn, dict) else 0
    pad_c = pdn.get("pad_continuity", {}) if isinstance(pdn, dict) else {}
    unconn = len(pad_c.get("unconnected_pads", []) or []) if isinstance(pad_c, dict) else 0
    elec = result.get("electron_trace") or result
    starved = len(elec.get("starved_domains", []) or []) if isinstance(elec, dict) else 0
    total_v = fences + overlaps + unconn + starved
    if isinstance(result, dict) and isinstance(result.get("total_violations"), int):
        total_v = max(total_v, int(result["total_violations"]))
    status = "PASS" if total_v == 0 else "FAIL"
    data["debug_audits"][audit_name] = {
        "status": status,
        "fence_intrusions": fences,
        "vdd_vss_overlaps": overlaps,
        "unconnected_pads": unconn,
        "starved_domains": starved,
        "total_violations": total_v,
        "updated_at": round(time.time(), 3),
        "artifact_mtime": def_mtime,
    }
    save_persisted_flow_state(proj, data)


def _detect_def_stage(proj: Any) -> Tuple[str, float, Optional[str]]:
    rdir = getattr(proj, "results_dir", "") or ""
    top = getattr(proj, "top_module", "") or ""
    if not rdir or not os.path.isdir(rdir):
        return "none", 0.0, None

    milestones = [
        ("filled", [os.path.join(rdir, f"{top}_filled.def"), os.path.join(rdir, "filled.def")]),
        ("routed", [os.path.join(rdir, f"{top}_routed.def"), os.path.join(rdir, "routed.def"), os.path.join(rdir, "final_routed.def")]),
        ("cts", [os.path.join(rdir, f"{top}_cts.def"), os.path.join(rdir, "cts.def")]),
        ("placed", [os.path.join(rdir, f"{top}_placed.def"), os.path.join(rdir, "placed.def")]),
        ("floorplan", [os.path.join(rdir, f"{top}_floorplan.def"), os.path.join(rdir, "floorplanned.def"), os.path.join(rdir, "floorplan.def")]),
    ]
    best_stage = "none"
    best_mtime = 0.0
    best_path: Optional[str] = None
    for st_name, cands in milestones:
        for p in cands:
            if os.path.isfile(p) and os.path.getsize(p) > 0:
                mt = os.path.getmtime(p)
                if mt >= best_mtime:
                    best_stage = st_name
                    best_mtime = mt
                    best_path = p
                break
        if best_stage != "none":
            break

    temp_def = os.path.join(rdir, "temp.def")
    preview_def = os.path.join(rdir, ".fps_preview.def")
    if best_stage == "none":
        if os.path.isfile(temp_def) and os.path.getsize(temp_def) > 0:
            return "floorplan", os.path.getmtime(temp_def), temp_def
        if os.path.isfile(preview_def) and os.path.getsize(preview_def) > 0:
            return "preview", os.path.getmtime(preview_def), preview_def
        return "none", 0.0, None

    if os.path.isfile(preview_def) and os.path.getsize(preview_def) > 0:
        pmt = os.path.getmtime(preview_def)
        tmt = os.path.getmtime(temp_def) if os.path.isfile(temp_def) else best_mtime
        if pmt > max(best_mtime, tmt):
            return "preview", pmt, preview_def

    return best_stage, best_mtime, best_path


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
            "stages": {},
            "debug_audits": {},
            "next_step": {"tool": "project", "args": {"action": "create", "name": "<name>", "pdk": "sky130A"}, "reason": "No active project loaded."},
            "recommended_next_action": "Call project(action='create' or 'open') to load a project.",
            "optional_steps": [],
            "unsupported_for_pdk": [],
        }

    from core.pdkmanagers.pdk.manager import SSAForge
    from core.sdk.log_scanner import scan_stage_log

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
    rtl_mtime_ns = int(max((_stat_mtime_ns(p) for p in rtl_files), default=0))
    nl_exists = bool(netlist_path and os.path.isfile(netlist_path) and os.path.getsize(netlist_path) > 0)
    nl_mtime = os.path.getmtime(netlist_path) if nl_exists else 0.0
    nl_mtime_ns = _stat_mtime_ns(netlist_path) if nl_exists else 0
    if not nl_exists:
        netlist_status = "missing"
    elif rtl_mtime > nl_mtime:
        netlist_status = "stale"
    else:
        netlist_status = "fresh"

    def_stage, def_mtime, def_path = _detect_def_stage(proj)
    def_mtime_ns = _stat_mtime_ns(def_path) if def_path else 0

    spec_fps = getattr(pipe, "_spec_fps", {}) or {}
    fp_staged = bool(spec_fps.get("floorplan"))
    io_staged = bool(spec_fps.get("iopins"))
    pdn_staged = bool(spec_fps.get("pdn"))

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

    # Legacy completed & stale lists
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

    # Build interleaved stage + log_check gates
    persisted = load_persisted_flow_state(proj)
    p_stages = persisted.get("stages", {}) or {}
    p_audits = persisted.get("debug_audits", {}) or {}
    stages_out: Dict[str, Dict[str, Any]] = {}

    def _mk_entry(st: str, default_art_mtime: int = 0) -> Dict[str, Any]:
        rec = p_stages.get(st)
        if isinstance(rec, dict):
            return dict(rec)
        return {
            "status": "NOT_RUN",
            "summary": "",
            "error_count": 0,
            "warning_count": 0,
            "updated_at": None,
            "artifact_mtime": default_art_mtime,
        }

    # Physical stage artifact statuses
    phys_map = {"fps": "floorplan", "place": "placed", "cts": "cts", "route": "routed", "fill": "filled"}
    for gate_name in ORDERED_FLOW_GATES:
        if gate_name.startswith("log_check:"):
            sub = gate_name.split(":", 1)[1]
            if sub == "signoff":
                # Aggregate signoff log check across sta/drc/antenna/lvs/gls
                scans = [scan_stage_log(proj, sg) for sg in ("sta", "drc", "antenna", "lvs", "gls")]
                present = [x for x in scans if x["status"] != "MISSING"]
                if not present:
                    stages_out[gate_name] = _mk_entry(gate_name)
                else:
                    ec = sum(x["error_count"] for x in present)
                    wc = sum(x["warning_count"] for x in present)
                    st_val = "ERROR" if ec > 0 else ("WARN" if wc > 0 else "CLEAN")
                    if def_mtime_ns and any(
                        _stat_mtime_ns(x.get("log_path")) < def_mtime_ns for x in present if x.get("log_path")
                    ):
                        st_val = "STALE"
                    stages_out[gate_name] = {
                        "status": st_val,
                        "summary": f"{ec} errors, {wc} warnings across {len(present)} signoff reports",
                        "error_count": ec,
                        "warning_count": wc,
                        "updated_at": round(time.time(), 3),
                        "artifact_mtime": def_mtime_ns,
                    }
            else:
                sc = scan_stage_log(proj, sub)
                if sc["status"] == "MISSING":
                    stages_out[gate_name] = _mk_entry(gate_name)
                else:
                    st_val = sc["status"]
                    log_mt = _stat_mtime_ns(sc.get("log_path"))
                    ref_mt = rtl_mtime_ns if sub in ("lint", "sim") else (nl_mtime_ns if sub == "synth" else def_mtime_ns)
                    if ref_mt and log_mt and log_mt < ref_mt:
                        st_val = "STALE"
                    crit = ", ".join(sc.get("critical_warnings") or [])
                    summ = f"{sc['error_count']} errors, {sc['warning_count']} warnings" + (f" ({crit})" if crit else "")
                    stages_out[gate_name] = {
                        "status": st_val,
                        "summary": summ,
                        "error_count": sc["error_count"],
                        "warning_count": sc["warning_count"],
                        "updated_at": round(time.time(), 3),
                        "artifact_mtime": log_mt,
                    }
        elif gate_name == "synth":
            entry = _mk_entry("synth", nl_mtime_ns)
            if netlist_status == "fresh":
                entry["status"] = "PASS"
                entry["artifact_mtime"] = nl_mtime_ns
            elif netlist_status == "stale":
                entry["status"] = "STALE"
                entry["summary"] = "RTL modified after synthesis"
            stages_out["synth"] = entry
        elif gate_name in phys_map:
            m_name = phys_map[gate_name]
            entry = _mk_entry(gate_name, def_mtime_ns)
            if m_name in completed:
                entry["status"] = "PASS"
                entry["artifact_mtime"] = def_mtime_ns
            elif m_name in stale:
                entry["status"] = "STALE"
            stages_out[gate_name] = entry
        elif gate_name == "gds":
            entry = _mk_entry("gds", _stat_mtime_ns(gds_path))
            if has_gds:
                entry["status"] = "STALE" if (def_mtime_ns and _stat_mtime_ns(gds_path) < def_mtime_ns) else "PASS"
            stages_out["gds"] = entry
        else:
            entry = _mk_entry(gate_name)
            sc = scan_stage_log(proj, gate_name)
            if sc["status"] != "MISSING":
                log_mt = _stat_mtime_ns(sc.get("log_path"))
                ref_mt = rtl_mtime_ns if gate_name in ("lint", "sim") else def_mtime_ns
                if ref_mt and log_mt and log_mt < ref_mt:
                    entry["status"] = "STALE"
                elif entry["status"] == "NOT_RUN":
                    entry["status"] = "FAIL" if sc["error_count"] > 0 else "PASS"
                entry["error_count"] = sc["error_count"]
                entry["warning_count"] = sc["warning_count"]
                entry["artifact_mtime"] = log_mt
            stages_out[gate_name] = entry

    # Debug audits + automatic STALE invalidation on DEF mtime_ns bump
    audits_out: Dict[str, Any] = {}
    for ak in DEBUG_AUDIT_KEYS:
        arec = p_audits.get(ak)
        if isinstance(arec, dict):
            acopy = dict(arec)
            if def_mtime_ns and int(acopy.get("artifact_mtime") or 0) < def_mtime_ns:
                acopy["status"] = "STALE"
            audits_out[ak] = acopy

    # Optional steps
    optional_steps: List[Dict[str, Any]] = []
    if not has_sdc and not getattr(proj, "auto_sdc", True):
        optional_steps.append({"tool": "constraints", "args": {"action": "define_sdc"}, "reason": "No SDC file present and auto_sdc=False."})
    elif not has_sdc:
        optional_steps.append({"tool": "constraints", "args": {"action": "define_sdc"}, "reason": "Optional: override auto_sdc with explicit timing constraints."})
    if tb_count > 0:
        optional_steps.append({"tool": "rtl", "args": {"action": "simulate"}, "reason": "Testbench present; run RTL simulation + waveform checks."})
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

    # Deterministic recommended_next_action from gates + audits
    recommended_next_action = f"Run {next_step['tool']} ({next_step['reason']})"
    for gname in ORDERED_FLOW_GATES:
        g = stages_out.get(gname, {})
        gst = g.get("status")
        if gst in ("ERROR", "FAIL"):
            if gname.startswith("log_check:"):
                sub = gname.split(":", 1)[1]
                recommended_next_action = f"Run debug(action='scan_log', stage='{sub}') to inspect {g.get('summary') or 'errors'}"
            else:
                recommended_next_action = f"Fix failed stage '{gname}' via debug(action='scan_log', stage='{gname}')"
            break
        if gst == "STALE":
            recommended_next_action = f"Re-run '{gname}' — upstream artifact updated"
            break
    else:
        for ak, av in audits_out.items():
            if av.get("status") == "FAIL":
                recommended_next_action = f"Fix {av.get('total_violations', 0)} violation(s) flagged by debug(action='{ak}')"
                break
            if av.get("status") == "STALE":
                recommended_next_action = f"Re-run debug(action='{ak}') — DEF updated"
                break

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
        "stages": stages_out,
        "debug_audits": audits_out,
        "next_step": next_step,
        "recommended_next_action": recommended_next_action,
        "optional_steps": optional_steps,
        "unsupported_for_pdk": unsupported,
    }
