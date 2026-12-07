"""
silis/core/sdk/log_scanner.py
Universal, cached log & report scanner for Silis EDA stages
(Verilator, Yosys, OpenROAD, Magic DRC, Netgen LVS, GLS).
"""

import os
import re
from typing import Any, Dict, List, Optional, Tuple

CRITICAL_WARNING_CODES = frozenset({
    "DPL-0036", "DPL-0034", "DPL-0002", "CTS-0179", "ODB-0186",
    "UPF-0044", "PINMISSING", "PINNOTFOUND", "MULTITOP", "MODMISSING", "LATCH",
})

STAGE_LOG_CANDIDATES: Dict[str, List[str]] = {
    "lint": ["lint.log"],
    "sim": ["sim.log"],
    "synth": ["synthesis.log"],
    "fps": ["floorplan.log"],
    "place": ["place.log"],
    "cts": ["cts.log"],
    "route": ["route.log"],
    "fill": ["fill.log", "fill.rpt"],
    "sta": ["timing.rpt"],
    "drc": ["drc.rpt"],
    "antenna": ["antenna.rpt"],
    "lvs": ["lvs.rpt", "lvs_summary.json"],
    "gls": ["gls.rpt", "gls_summary.json"],
}

_SCAN_CACHE: Dict[Tuple[str, str, Optional[int], int], Dict[str, Any]] = {}

_RX_VERILATOR = re.compile(
    r"^%(Error|Warning)(?:-([A-Z0-9_]+))?:\s*(?:([^:\n]+):(\d+)(?::\d+)?:\s*)?(.*)$"
)
_RX_OPENROAD = re.compile(
    r"^\[(ERROR|WARNING|INFO)\s+([A-Z]+-\d+)\]\s*(.*)$"
)
_RX_YOSYS = re.compile(r"^(ERROR|Warning):\s*(.*)$")
_RX_SILIS_WARN = re.compile(r"^(SILIS_WARN|\[SILIS WARN\]):\s*(.*)$")
_RX_NETGEN_DEV = re.compile(
    r"Device classes:\s*Equiv\s+(\d+)\s+Matched\s+(\d+)\s+Unmatched\s+(\d+)"
)
_RX_NETGEN_NET = re.compile(
    r"Net classes:\s*Equiv\s+(\d+)\s+Matched\s+(\d+)\s+Unmatched\s+(\d+)"
)
_RX_DRC_COUNT = re.compile(r"Total\s+DRC\s+violations?\s*:\s*(\d+)", re.IGNORECASE)
_RX_ANTENNA_VIOL = re.compile(r"\bVIOLATION\b", re.IGNORECASE)


def _resolve_stage_log_path(proj: Any, stage: str) -> Optional[str]:
    rdir = getattr(proj, "reports_dir", None)
    if not rdir and getattr(proj, "root_dir", None):
        rdir = os.path.join(proj.root_dir, "reports")
    if not rdir:
        return None
    for fname in STAGE_LOG_CANDIDATES.get(stage, [f"{stage}.log", f"{stage}.rpt"]):
        cand = os.path.join(rdir, fname)
        if os.path.isfile(cand):
            return cand
    return None


def scan_stage_log(proj: Any, stage: str, max_items: int = 25) -> Dict[str, Any]:
    """Scans a single stage's log/report and returns compact, deduplicated diagnostics."""
    s = (stage or "").lower().strip()
    if s == "all":
        return scan_all_logs(proj, max_items=max_items)

    log_path = _resolve_stage_log_path(proj, s)
    if not log_path or not os.path.isfile(log_path):
        return {
            "stage": s,
            "status": "MISSING",
            "log_path": log_path,
            "error_count": 0,
            "warning_count": 0,
            "critical_warnings": [],
            "errors": [],
            "warnings_grouped": [],
            "file_markers": [],
        }

    try:
        mtime_ns = os.stat(log_path).st_mtime_ns
    except OSError:
        mtime_ns = None
    cap = max(1, min(100, int(max_items)))
    ckey = (s, os.path.realpath(log_path), mtime_ns, cap)
    if ckey in _SCAN_CACHE:
        return _SCAN_CACHE[ckey]

    err_groups: Dict[Tuple[str, str], Dict[str, Any]] = {}
    warn_groups: Dict[Tuple[str, str], Dict[str, Any]] = {}
    file_markers: List[Dict[str, Any]] = []
    crit_found: List[str] = []
    crit_seen = set()
    total_errors = 0
    total_warnings = 0

    def _add_crit(code: str):
        if code in CRITICAL_WARNING_CODES and code not in crit_seen:
            crit_seen.add(code)
            crit_found.append(code)

    def _record_err(code: str, msg: str, fpath: Optional[str] = None, line_no: Optional[int] = None):
        nonlocal total_errors
        total_errors += 1
        norm_msg = msg.strip()[:220]
        gk = (code or "ERROR", re.sub(r"\b\d+\b", "#", norm_msg)[:100])
        if gk not in err_groups:
            err_groups[gk] = {
                "code": code or "ERROR",
                "message": norm_msg,
                "file": fpath,
                "line": line_no,
                "count": 1,
            }
        else:
            err_groups[gk]["count"] += 1
        if fpath and line_no and len(file_markers) < cap * 2:
            file_markers.append({
                "file": fpath,
                "line": line_no,
                "severity": "error",
                "code": code or "ERROR",
                "message": norm_msg,
            })

    def _record_warn(code: str, msg: str, fpath: Optional[str] = None, line_no: Optional[int] = None):
        nonlocal total_warnings
        total_warnings += 1
        norm_msg = msg.strip()[:220]
        if code:
            _add_crit(code)
        for cc in CRITICAL_WARNING_CODES:
            if cc in norm_msg:
                _add_crit(cc)
        gk = (code or "WARN", re.sub(r"\b\d+\b", "#", norm_msg)[:80])
        if gk not in warn_groups:
            warn_groups[gk] = {
                "code": code or "WARN",
                "sample": norm_msg,
                "file": fpath,
                "line": line_no,
                "count": 1,
            }
        else:
            warn_groups[gk]["count"] += 1
        if fpath and line_no and len(file_markers) < cap * 2:
            file_markers.append({
                "file": fpath,
                "line": line_no,
                "severity": "warning",
                "code": code or "WARN",
                "message": norm_msg,
            })

    with open(log_path, "r", encoding="utf-8", errors="ignore") as f:
        for raw_ln in f:
            ln = raw_ln.strip()
            if not ln:
                continue

            m_v = _RX_VERILATOR.match(ln)
            if m_v:
                lvl, vcode, vf, vl, vmsg = m_v.groups()
                if vmsg.startswith("Exiting due to"):
                    continue
                lno = int(vl) if vl else None
                code = vcode or ("VERILATOR_ERR" if lvl == "Error" else "VERILATOR_WARN")
                if lvl == "Error":
                    _record_err(code, vmsg, vf, lno)
                else:
                    _record_warn(code, vmsg, vf, lno)
                continue

            m_or = _RX_OPENROAD.match(ln)
            if m_or:
                lvl, ocode, omsg = m_or.groups()
                if lvl == "ERROR":
                    _record_err(ocode, omsg)
                elif lvl == "WARNING":
                    _record_warn(ocode, omsg)
                elif ocode in ("DPL-0034", "DPL-0036"):
                    _record_warn(ocode, omsg)
                continue

            m_sw = _RX_SILIS_WARN.match(ln)
            if m_sw:
                _, smsg = m_sw.groups()
                _record_warn("SILIS_WARN", smsg)
                continue

            m_y = _RX_YOSYS.match(ln)
            if m_y:
                lvl, ymsg = m_y.groups()
                if lvl == "ERROR":
                    _record_err("YOSYS_ERR", ymsg)
                else:
                    wcode = "LATCH" if "latch" in ymsg.lower() else "YOSYS_WARN"
                    _record_warn(wcode, ymsg)
                continue

            m_nd = _RX_NETGEN_DEV.search(ln)
            if m_nd and int(m_nd.group(3)) > 0:
                _record_err("LVS_DEV_MISMATCH", ln)
                continue

            m_nn = _RX_NETGEN_NET.search(ln)
            if m_nn and int(m_nn.group(3)) > 0:
                _record_err("LVS_NET_MISMATCH", ln)
                continue

            m_drc = _RX_DRC_COUNT.search(ln)
            if m_drc and int(m_drc.group(1)) > 0:
                _record_err("MAGIC_DRC", ln)
                continue

            if s == "antenna" and _RX_ANTENNA_VIOL.search(ln):
                _record_err("ANTENNA_VIOLATION", ln)
                continue

    if total_errors > 0:
        status = "ERROR"
    elif total_warnings > 0 or crit_found:
        status = "WARN"
    else:
        status = "CLEAN"

    out = {
        "stage": s,
        "status": status,
        "log_path": log_path,
        "error_count": total_errors,
        "warning_count": total_warnings,
        "critical_warnings": crit_found,
        "errors": list(err_groups.values())[:cap],
        "warnings_grouped": list(warn_groups.values())[:cap],
        "file_markers": file_markers[:cap],
    }
    if len(_SCAN_CACHE) >= 64:
        _SCAN_CACHE.pop(next(iter(_SCAN_CACHE)))
    _SCAN_CACHE[ckey] = out
    return out


def scan_all_logs(proj: Any, max_items: int = 25) -> Dict[str, Any]:
    """Scans all known stages for a project and aggregates statuses."""
    stages: Dict[str, Any] = {}
    overall = "CLEAN"
    total_e = 0
    total_w = 0
    all_crit: List[str] = []
    for st in STAGE_LOG_CANDIDATES:
        res = scan_stage_log(proj, st, max_items=max_items)
        if res["status"] == "MISSING":
            continue
        stages[st] = {
            "status": res["status"],
            "error_count": res["error_count"],
            "warning_count": res["warning_count"],
            "critical_warnings": res["critical_warnings"],
            "log_path": res["log_path"],
        }
        total_e += res["error_count"]
        total_w += res["warning_count"]
        for c in res["critical_warnings"]:
            if c not in all_crit:
                all_crit.append(c)
        if res["status"] == "ERROR":
            overall = "ERROR"
        elif res["status"] == "WARN" and overall != "ERROR":
            overall = "WARN"

    if not stages:
        overall = "MISSING"
    return {
        "stage": "all",
        "status": overall,
        "error_count": total_e,
        "warning_count": total_w,
        "critical_warnings": all_crit,
        "stages": stages,
    }
