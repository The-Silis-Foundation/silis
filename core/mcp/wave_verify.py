"""
silis/core/mcp/wave_verify.py
Unified RTL verification (Verilator lint + simulation) & VCD/FST waveform debugger for Silis MCP.
"""

import bisect
import fnmatch
import glob
import os
import re
import shutil
import subprocess
import tempfile
from typing import Any, Dict, List, Optional, Tuple

from .rtl_ast import run_verilator_lint
from .workspace import jail_path


_FST_VCD_CACHE: Dict[str, Tuple[float, str]] = {}


def _resolve_wave_path(proj: Any, wave_path: Optional[str] = None) -> str:
    if wave_path:
        p = jail_path(proj.root_dir, wave_path)
        if not os.path.isfile(p):
            raise FileNotFoundError(f"Waveform file not found: {wave_path}")
        return _ensure_vcd(p)

    cands: List[str] = []
    for base in (proj.root_dir, getattr(proj, "results_dir", ""), getattr(proj, "tb_dir", "")):
        if base and os.path.isdir(base):
            cands.extend(glob.glob(os.path.join(base, "*.vcd")))
            cands.extend(glob.glob(os.path.join(base, "*.fst")))
    cands = [c for c in set(cands) if os.path.isfile(c) and os.path.getsize(c) > 0]
    if not cands:
        raise FileNotFoundError("No .vcd or .fst waveform found in workspace. Run rtl_verify(action='simulate') first.")
    latest = max(cands, key=os.path.getmtime)
    return _ensure_vcd(latest)


def _ensure_vcd(path: str) -> str:
    if not path.lower().endswith(".fst"):
        return path
    mtime = os.path.getmtime(path)
    cached = _FST_VCD_CACHE.get(path)
    if cached and cached[0] == mtime and os.path.isfile(cached[1]):
        return cached[1]
    fst2vcd = shutil.which("fst2vcd")
    if not fst2vcd:
        raise RuntimeError("Waveform is .fst and 'fst2vcd' is not installed on PATH; pass trace_format='vcd' or install gtkwave.")
    fd, tmp_vcd = tempfile.mkstemp(prefix="silis_wave_", suffix=".vcd")
    os.close(fd)
    subprocess.run([fst2vcd, path, tmp_vcd], check=True, capture_output=True, text=True, timeout=30)
    _FST_VCD_CACHE[path] = (mtime, tmp_vcd)
    return tmp_vcd


def _load_tracker(vcd_path: str):
    from core.signalpeeker.vcd_tracker import FastVcdTracker
    return FastVcdTracker(vcd_path)


def _parse_time_ps(val: Any, mult: float = 1.0) -> int:
    if isinstance(val, (int, float)):
        return int(round(float(val)))
    s = str(val).strip().lower()
    m = re.match(r"^([0-9]+(?:\.[0-9]+)?)\s*(fs|ps|ns|us|ms|s)?$", s)
    if not m:
        raise ValueError(f"Invalid timestamp '{val}'. Expected integer ps or string like '100ns', '50000ps'.")
    num = float(m.group(1))
    unit = m.group(2)
    scale = {"fs": 1e-3, "ps": 1.0, "ns": 1e3, "us": 1e6, "ms": 1e9, "s": 1e12}
    if unit is None:
        return int(round(num * mult))
    return int(round(num * scale[unit]))


def _format_val(raw_val: str, width: int, radix: str = "hex") -> str:
    v = (raw_val or "x").strip()
    if radix == "bin":
        return v.zfill(max(1, width))
    if any(c in v.lower() for c in ("x", "z", "u")):
        return v
    try:
        iv = int(v, 2)
    except ValueError:
        return v
    if radix == "dec":
        return str(iv)
    if radix == "signed":
        if width > 0 and (iv & (1 << (width - 1))):
            iv -= (1 << width)
        return str(iv)
    # hex
    hex_w = max(1, (width + 3) // 4)
    return f"0x{iv:0{hex_w}x}"


def _parse_expect_int(expect: Any) -> Optional[int]:
    if isinstance(expect, bool):
        return int(expect)
    if isinstance(expect, int):
        return expect
    s = str(expect).strip().lower()
    if s.startswith("0x"):
        return int(s, 16)
    if s.startswith("0b"):
        return int(s, 2)
    if "'h" in s:
        return int(s.split("'h", 1)[1].replace("_", ""), 16)
    if "'b" in s:
        return int(s.split("'b", 1)[1].replace("_", ""), 2)
    if "'d" in s:
        return int(s.split("'d", 1)[1].replace("_", ""), 10)
    try:
        return int(s, 10)
    except ValueError:
        return None


def _val_matches(raw_val: str, expect: Any) -> bool:
    exp_int = _parse_expect_int(expect)
    if exp_int is not None:
        try:
            return int(raw_val, 2) == exp_int
        except ValueError:
            return False
    return str(raw_val).strip().lower() == str(expect).strip().lower()


def _resolve_sig(tracker: Any, sig: str) -> str:
    if sig in tracker.name_history:
        return sig
    low = sig.lower()
    for k in tracker.name_history:
        if k.lower() == low or k.lower().endswith("." + low):
            return k
    raise KeyError(f"Signal '{sig}' not found in waveform.")


def _value_at_ps(tracker: Any, sig_key: str, time_ps: int) -> str:
    hist = tracker.name_history.get(sig_key, [])
    if not hist:
        return "x"
    raw_tick = int(round(time_ps / max(1e-9, tracker.timescale_mult)))
    idx = bisect.bisect_right(hist, (raw_tick, "\uffff")) - 1
    if idx < 0:
        return "x"
    return hist[idx][1]


def _all_times_ps(tracker: Any) -> Tuple[int, int]:
    t_min, t_max = None, 0
    for hist in tracker.name_history.values():
        if hist:
            t0 = int(round(hist[0][0] * tracker.timescale_mult))
            t1 = int(round(hist[-1][0] * tracker.timescale_mult))
            if t_min is None or t0 < t_min:
                t_min = t0
            if t1 > t_max:
                t_max = t1
    return (t_min or 0), t_max


def _eval_simple_expr(expr: str, tracker: Any, sig_keys: List[str], time_ps: int) -> bool:
    clauses = [c.strip() for c in expr.split("&&") if c.strip()]
    for cl in clauses:
        m = re.match(r"^([A-Za-z0-9_.$]+)\s*(==|!=)\s*([A-Za-z0-9_'xXzZ]+)$", cl)
        if not m:
            raise ValueError(f"Unsupported wave_find expr clause: '{cl}'. Use 'sig == val && sig2 != val2'.")
        s_name, op, rhs = m.group(1), m.group(2), m.group(3)
        sk = _resolve_sig(tracker, s_name)
        raw = _value_at_ps(tracker, sk, time_ps)
        matched = _val_matches(raw, rhs)
        if (op == "==" and not matched) or (op == "!=" and matched):
            return False
    return True


def _is_top_module_file(path: str, top_module: str) -> bool:
    if not top_module:
        return False
    stem = os.path.splitext(os.path.basename(path))[0]
    if stem == top_module:
        return True
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            txt = f.read(65536)
        return bool(re.search(rf"\bmodule\s+{re.escape(top_module)}\b", txt))
    except Exception:
        return False


def _filter_default_lint_files(proj: Any) -> List[str]:
    rtl_files = list(getattr(proj, "rtl_files", []) or [])
    if not rtl_files:
        return []
    root_real = os.path.realpath(getattr(proj, "root_dir", "") or ".")
    top_mod = str(getattr(proj, "top_module", "") or "").strip()
    macro_names = {
        str(os.path.splitext(os.path.basename(m))[0]).lower()
        for m in (getattr(proj, "macros", []) or [])
        if m
    }
    kept: List[str] = []
    for fpath in rtl_files:
        if not fpath:
            continue
        is_top = _is_top_module_file(fpath, top_mod)
        if is_top:
            kept.append(fpath)
            continue
        bn = os.path.basename(fpath).lower()
        stem = os.path.splitext(bn)[0]
        if (
            bn.endswith("_tb.v")
            or bn.endswith("_tb.sv")
            or bn.startswith("tb_")
            or "sram" in bn
            or "macro" in bn
            or stem in macro_names
        ):
            continue
        try:
            rel = os.path.relpath(os.path.realpath(fpath), root_real)
        except Exception:
            rel = fpath
        parts = [p.lower() for p in rel.replace("\\", "/").split("/")]
        if any(p in ("tb", "sim", "testbench", "tests") for p in parts[:-1]):
            continue
        try:
            with open(fpath, "r", encoding="utf-8", errors="ignore") as f:
                txt = f.read(65536)
            if re.search(r"\bspecify\b", txt):
                continue
        except Exception:
            pass
        kept.append(fpath)
    return kept if kept else rtl_files


def _match_wave_signal(full: str, short: str, pat: str) -> bool:
    if not pat:
        return True
    leaf = full.rsplit(".", 1)[-1]
    cands = (full, short, leaf)
    p_low = pat.lower()
    has_glob = any(ch in pat for ch in ("*", "?", "["))
    for cand in cands:
        c_low = cand.lower()
        if fnmatch.fnmatchcase(c_low, p_low):
            return True
        if not has_glob and p_low in c_low:
            return True
    try:
        rx = re.compile(pat, re.IGNORECASE)
        if any(rx.search(c) for c in cands):
            return True
    except re.error:
        pass
    return False


def handle_rtl_verify(ctx: Any, proj: Any, pipe: Any, args: Dict[str, Any]) -> Dict[str, Any]:
    action = args["action"]

    if action == "lint":
        if getattr(ctx, "remote_mode", False):
            from .security import sanitize_defines
            sanitize_defines(args.get("defines"))
        files = args.get("files")
        if files:
            abs_files = [jail_path(proj.root_dir, f) for f in files]
        else:
            abs_files = _filter_default_lint_files(proj)
        res = run_verilator_lint(
            abs_files,
            strict=bool(args.get("strict", False)),
            defines=args.get("defines"),
            include_dirs=[proj.rtl_dir, proj.tb_dir],
            cwd=proj.root_dir,
        )
        try:
            rdir = getattr(proj, "reports_dir", None) or os.path.join(proj.root_dir, "reports")
            os.makedirs(rdir, exist_ok=True)
            lint_log = os.path.join(rdir, "lint.log")
            with open(lint_log, "w", encoding="utf-8") as lf:
                lf.write(res.get("raw") or "\n".join(res.get("errors", []) + res.get("warnings", [])) + "\n")
            from .flow_state import record_flow_stage
            from core.sdk.log_scanner import scan_stage_log
            sc = scan_stage_log(proj, "lint")
            record_flow_stage(
                proj, "lint",
                status="PASS" if res.get("ok") else "FAIL",
                summary=f"{sc['error_count']} errors, {sc['warning_count']} warnings",
                error_count=sc["error_count"],
                warning_count=sc["warning_count"],
            )
            if getattr(ctx, "ide", None) is not None and hasattr(ctx.ide, "on_mcp_diagnostics"):
                markers_to_push = [] if sc.get("status") == "CLEAN" else list(sc.get("file_markers") or [])
                ctx._run_gui(lambda _m=markers_to_push: ctx.ide.on_mcp_diagnostics(_m), wait=False)
        except Exception:
            pass
        res = dict(res)
        if "raw" in res:
            res["raw"], _ = truncate_log_payload(res["raw"], max_lines=40, max_chars=3000, log_path="reports/lint.log")
        res["log_path"] = "reports/lint.log"
        gv = ctx._route_gui(0, "log")
        return {"ok": res["ok"], "action": "lint", "lint": res, "log_path": "reports/lint.log", "gui_view": gv}

    if action == "simulate":
        if getattr(ctx, "remote_mode", False):
            from .security import sanitize_cli_args
            sanitize_cli_args(args.get("plusargs"), label="plusargs")
        wait_s = float(args.get("wait_seconds", 20.0 if getattr(ctx, "remote_mode", False) else 45.0))
        if getattr(ctx, "remote_mode", False):
            wait_s = min(wait_s, 20.0)
        timeout_sec = max(5.0, min(600.0, float(args.get("timeout_sec", 120.0))))
        trace_fmt = "vcd" if bool(args.get("trace", True)) else "none"
        cov = bool(args.get("coverage", True))

        def _run(prog, cancel):
            prog(20.0, f"Simulating '{proj.top_module}'")
            sim_res = ctx._run_qt_backend(
                lambda: pipe.simulate(trace_format=trace_fmt, coverage=cov, timeout_sec=timeout_sec)
            )
            try:
                rdir = getattr(proj, "reports_dir", None) or os.path.join(proj.root_dir, "reports")
                os.makedirs(rdir, exist_ok=True)
                sim_log = os.path.join(rdir, "sim.log")
                with open(sim_log, "w", encoding="utf-8") as sf:
                    if isinstance(sim_res, dict):
                        sf.write(str(sim_res.get("stdout") or "") + "\n" + str(sim_res.get("stderr") or ""))
                    else:
                        sf.write(str(sim_res or ""))
                from .flow_state import record_flow_stage
                from core.sdk.log_scanner import scan_stage_log
                sc = scan_stage_log(proj, "sim")
                sim_ok = bool(sim_res.get("ok", True)) if isinstance(sim_res, dict) else bool(sim_res)
                record_flow_stage(
                    proj, "sim",
                    status="PASS" if sim_ok else "FAIL",
                    summary=f"{sc['error_count']} errors, {sc['warning_count']} warnings",
                    error_count=sc["error_count"],
                    warning_count=sc["warning_count"],
                )
                if sim_ok:
                    try:
                        from core.sdk.project_git import tag_milestone
                        tag_milestone(proj.root_dir, "sim")
                    except Exception:
                        pass
                if getattr(ctx, "ide", None) is not None and hasattr(ctx.ide, "on_mcp_diagnostics"):
                    markers_to_push = [] if sc.get("status") == "CLEAN" else list(sc.get("file_markers") or [])
                    ctx._run_gui(lambda _m=markers_to_push: ctx.ide.on_mcp_diagnostics(_m), wait=False)
            except Exception:
                pass
            vcds = proj.get_vcd_files()
            rep_md_path = None
            try:
                rdir = getattr(proj, "reports_dir", None) or os.path.join(proj.root_dir, "reports")
                os.makedirs(rdir, exist_ok=True)
                rep_md_path = os.path.join(rdir, "verification_report.md")
                sim_log_lines = []
                sim_lp = getattr(sim_res, "log_path", None)
                if sim_lp and os.path.isfile(sim_lp):
                    with open(sim_lp, "r", encoding="utf-8", errors="ignore") as _lf:
                        sim_log_lines = _lf.read().splitlines()[-200:]
                try:
                    from core.verification.verificationprt import VerificationReport
                    VerificationReport.generate(
                        project_name=getattr(proj, "name", os.path.basename(proj.root_dir)),
                        top_module=getattr(proj, "top_module", "top"),
                        test_name=args.get("top_tb") or f"{getattr(proj, 'top_module', 'top')}_tb",
                        methodology="Verilator Simulation",
                        sim_logs=sim_log_lines or [f"Status: {getattr(sim_res, 'status', 'DONE')}"],
                        out_path=rep_md_path,
                    )
                except Exception:
                    with open(rep_md_path, "w", encoding="utf-8") as _mf:
                        _mf.write(
                            f"# Verification Report: `{getattr(proj, 'top_module', 'top')}`\n\n"
                            f"- **Status:** {getattr(sim_res, 'status', 'DONE')}\n"
                            f"- **Waveforms:** {', '.join(vcds) if vcds else 'None'}\n"
                        )
            except Exception:
                rep_md_path = None
            if getattr(ctx, "ide", None) is not None:
                _first_vcd = vcds[0] if vcds else None
                if hasattr(ctx.ide, "load_and_show_schematic"):
                    ctx._run_gui(lambda: ctx.ide.load_and_show_schematic(), wait=False)
                if hasattr(ctx.ide, "load_and_show_waveform"):
                    ctx._run_gui(lambda _v=_first_vcd: ctx.ide.load_and_show_waveform(_v), wait=False)
                if rep_md_path and os.path.isfile(rep_md_path):
                    q = getattr(ctx.ide, "queue", None)
                    qt = getattr(ctx.ide, "queue_timer", None)
                    if q is not None and qt is not None and qt.isActive():
                        q.put(("OPEN_REPORT", rep_md_path))
                    elif hasattr(ctx.ide, "open_file_in_editor"):
                        ctx._run_gui(lambda _rp=rep_md_path: ctx.ide.open_file_in_editor(_rp), wait=False)
            gv = ctx._route_gui(0, "verif", artifact_path=vcds[0] if vcds else None)
            compact_sim = sim_res
            if isinstance(sim_res, dict):
                from .workspace import truncate_log_payload
                compact_sim = dict(sim_res)
                if "stdout" in compact_sim:
                    compact_sim["stdout"], _ = truncate_log_payload(compact_sim["stdout"], max_lines=40, max_chars=3000, log_path="reports/sim.log")
                if "stderr" in compact_sim:
                    compact_sim["stderr"], _ = truncate_log_payload(compact_sim["stderr"], max_lines=40, max_chars=3000, log_path="reports/sim.log")
                compact_sim["log_path"] = "reports/sim.log"
            return {
                "ok": True,
                "action": "simulate",
                "simulation": compact_sim,
                "log_path": "reports/sim.log",
                "waveforms": [os.path.relpath(v, os.path.realpath(proj.root_dir)) for v in vcds],
                "gui_view": gv,
            }

        return ctx._submit_qt_job("rtl_verify_sim", _run, wait_seconds=wait_s)

    if action == "patch_and_sim":
        import uuid as _uuid
        from .workspace import handle_workspace_file, truncate_log_payload

        if not args.get("path"):
            raise ValueError("patch_and_sim requires 'path' and ('edits' or 'old_text'/'new_text').")
        if getattr(ctx, "remote_mode", False):
            from .security import sanitize_cli_args
            sanitize_cli_args(args.get("plusargs"), label="plusargs")

        timeout_sec = max(5.0, min(600.0, float(args.get("timeout_sec", 120.0))))
        trace_fmt = "vcd" if bool(args.get("trace", True)) else "none"
        cov = bool(args.get("coverage", True))
        _lock_owner = f"sync_ps_{_uuid.uuid4().hex[:8]}"
        jobs = getattr(ctx, "jobs", None)
        if jobs is not None:
            jobs.acquire_project_lock(proj.root_dir, _lock_owner, "rtl_patch_and_sim", wait_timeout=5.0)
        try:
            patch_res = handle_workspace_file(ctx, proj, {
                "action": "patch",
                "path": args["path"],
                "edits": args.get("edits"),
                "old_text": args.get("old_text"),
                "new_text": args.get("new_text"),
                "replace_all": bool(args.get("replace_all", False)),
                "expected_sha256": args.get("expected_sha256"),
            })
            abs_files = _filter_default_lint_files(proj)
            lint_res = run_verilator_lint(
                abs_files,
                strict=bool(args.get("strict", False)),
                defines=args.get("defines"),
                include_dirs=[proj.rtl_dir, proj.tb_dir],
                cwd=proj.root_dir,
            )
            if not lint_res.get("ok"):
                raw_trunc, _ = truncate_log_payload(lint_res.get("raw", ""), max_lines=40, max_chars=3000, log_path="reports/lint.log")
                return {
                    "ok": False,
                    "action": "patch_and_sim",
                    "patched": patch_res.get("file", {}).get("rel_path", args["path"]),
                    "lint": {
                        "ok": False,
                        "errors": (lint_res.get("errors") or [])[:20],
                        "raw": raw_trunc,
                    },
                    "errors": (lint_res.get("errors") or [])[:20],
                    "log_tail": raw_trunc.splitlines()[-60:],
                    "log_path": "reports/lint.log",
                }

            sim_res = ctx._run_qt_backend(
                lambda: pipe.simulate(trace_format=trace_fmt, coverage=cov, timeout_sec=timeout_sec)
            )
            sim_ok = bool(sim_res.get("ok", True)) if isinstance(sim_res, dict) else bool(sim_res)
            rdir = getattr(proj, "reports_dir", None) or os.path.join(proj.root_dir, "reports")
            os.makedirs(rdir, exist_ok=True)
            sim_log = os.path.join(rdir, "sim.log")
            if isinstance(sim_res, dict):
                full_log = (str(sim_res.get("stdout") or "") + "\n" + str(sim_res.get("stderr") or "")).strip()
            else:
                full_log = str(sim_res or "").strip()
            with open(sim_log, "w", encoding="utf-8") as sf:
                sf.write(full_log + "\n")

            log_lines = [ln for ln in full_log.splitlines() if ln.strip()]
            log_tail = log_lines[-60:]
            err_lines = [
                ln for ln in log_lines
                if any(tok in ln for tok in ("%Error", "ERROR", "FAIL", "Assertion", "Fatal"))
            ][-20:]
            if not sim_ok and not err_lines:
                err_lines = log_tail[-10:]

            compact_sim: Dict[str, Any]
            if isinstance(sim_res, dict):
                compact_sim = dict(sim_res)
                if "stdout" in compact_sim:
                    compact_sim["stdout"], _ = truncate_log_payload(compact_sim["stdout"], log_path="reports/sim.log")
                if "stderr" in compact_sim:
                    compact_sim["stderr"], _ = truncate_log_payload(compact_sim["stderr"], log_path="reports/sim.log")
                compact_sim["log_path"] = "reports/sim.log"
            else:
                compact_sim = {"ok": sim_ok, "log_path": "reports/sim.log"}

            vcds = proj.get_vcd_files() if hasattr(proj, "get_vcd_files") else []
            wave_sample = None
            check_results = None
            if vcds and (not sim_ok or args.get("signals") or args.get("checks")):
                try:
                    tracker = _load_tracker(vcds[0])
                    _, t_max = _all_times_ps(tracker)
                    radix = args.get("radix", "hex")
                    sig_list = list(args.get("signals") or [])
                    if sig_list:
                        wave_sample = {"at_time_ps": t_max, "values": _sample_at(tracker, sig_list, t_max, radix=radix)}
                    if args.get("checks"):
                        chk_out = []
                        for chk in args["checks"]:
                            sig = chk.get("signal")
                            t_chk = int(chk.get("at_time", t_max))
                            exp = chk.get("expect", chk.get("value"))
                            got_map = _sample_at(tracker, [sig], t_chk, radix=radix) if sig else {}
                            got_v = got_map.get(sig)
                            chk_out.append({"signal": sig, "at_time_ps": t_chk, "expect": exp, "got": got_v, "pass": str(got_v) == str(exp)})
                        check_results = chk_out
                except Exception:
                    pass

            gv = ctx._route_gui(0, "verif", artifact_path=vcds[0] if vcds else None)
            out_ps: Dict[str, Any] = {
                "ok": sim_ok,
                "action": "patch_and_sim",
                "patched": patch_res.get("file", {}).get("rel_path", args["path"]),
                "lint": {"ok": True, "error_count": 0, "warning_count": len(lint_res.get("warnings") or [])},
                "simulation": compact_sim,
                "errors": err_lines,
                "log_tail": log_tail,
                "log_path": "reports/sim.log",
                "waveforms": [os.path.relpath(v, os.path.realpath(proj.root_dir)) for v in vcds],
                "gui_view": gv,
            }
            if wave_sample is not None:
                out_ps["wave_sample"] = wave_sample
            if check_results is not None:
                out_ps["checks"] = check_results
            return out_ps
        finally:
            if jobs is not None:
                jobs.release_project_lock(proj.root_dir, _lock_owner)

    # Waveform inspection actions
    vcd_path = _resolve_wave_path(proj, args.get("vcd_path") or args.get("wave_path"))
    tracker = _load_tracker(vcd_path)
    t_min, t_max = _all_times_ps(tracker)
    radix = args.get("radix", "hex")

    if action == "probe_waves":
        all_full: List[str] = []
        seen_f = set()
        for aliases in tracker.var_aliases.values():
            for full, _short, _w in aliases:
                if full not in seen_f:
                    seen_f.add(full)
                    all_full.append(full)

        req_sigs = args.get("signals") or []
        if isinstance(req_sigs, str):
            req_sigs = [req_sigs]
        matched: List[str] = []
        if req_sigs:
            for pat in req_sigs:
                p_low = str(pat).lower()
                for full in all_full:
                    if (full == pat or p_low in full.lower()) and full not in matched:
                        matched.append(full)
        else:
            # Prefer top-level / clock / reset / state / halted signals up to 12
            prio_kw = ("clk", "rst", "halted", "state", "valid", "ready", "err", "done")
            for full in all_full:
                if any(k in full.lower() for k in prio_kw) or full.count(".") <= 1:
                    matched.append(full)
                    if len(matched) >= 12:
                        break
            if not matched:
                matched = all_full[:12]

        trig_time: Optional[int] = None
        trig_expr = (args.get("trigger") or "").strip()
        if trig_expr:
            m_tr = re.match(r"^\s*([A-Za-z0-9_.\[\]]+)\s*==\s*(.+?)\s*$", trig_expr)
            if m_tr:
                tsig_pat, tval_raw = m_tr.group(1), m_tr.group(2)
                tsig_key = next(
                    (f for f in all_full if f == tsig_pat or tsig_pat.lower() in f.lower()),
                    None,
                )
                if tsig_key:
                    for tick, rv in tracker.name_history.get(tsig_key, []):
                        if _val_matches(rv, tval_raw):
                            trig_time = int(round(tick * tracker.timescale_mult))
                            break

        if trig_time is not None and (args.get("window_before") is not None or args.get("window_after") is not None):
            wb = _parse_time_ps(args.get("window_before", 0), tracker.timescale_mult)
            wa = _parse_time_ps(args.get("window_after", 0), tracker.timescale_mult)
            w_start = max(t_min, trig_time - wb)
            w_end = min(t_max, trig_time + wa)
        else:
            w_start = _parse_time_ps(args["t_start"], tracker.timescale_mult) if args.get("t_start") is not None else t_min
            w_end = _parse_time_ps(args["t_end"], tracker.timescale_mult) if args.get("t_end") is not None else t_max

        max_events = max(1, min(500, int(args.get("max_events", 60))))
        events_by_t: Dict[int, Dict[str, str]] = {}
        for sig in matched:
            w = tracker.name_widths.get(sig, 1)
            prev_fmt = None
            for tick, rv in tracker.name_history.get(sig, []):
                tps = int(round(tick * tracker.timescale_mult))
                fmt_v = _format_val(rv, w, radix=radix)
                if tps < w_start:
                    prev_fmt = fmt_v
                    continue
                if tps > w_end:
                    break
                if fmt_v != prev_fmt:
                    events_by_t.setdefault(tps, {})[sig] = fmt_v
                    prev_fmt = fmt_v

        transitions = [
            {"t": t, "changes": events_by_t[t]}
            for t in sorted(events_by_t.keys())[:max_events]
        ]
        return {
            "ok": True,
            "action": "probe_waves",
            "vcd_path": os.path.relpath(vcd_path, os.path.realpath(proj.root_dir)) if os.path.commonpath([os.path.realpath(proj.root_dir), os.path.realpath(vcd_path)]) == os.path.realpath(proj.root_dir) else vcd_path,
            "timescale_ps": tracker.timescale_mult,
            "duration": max(0, t_max - t_min),
            "matched_signals": matched,
            "trigger_time": trig_time,
            "transitions": transitions,
            "available_signal_count": len(all_full),
        }

    if action == "wave_signals":
        scope = (args.get("scope") or "").strip()
        pat = (args.get("pattern") or "").strip()
        max_s = max(1, min(500, int(args.get("max_signals", 100))))
        seen_full = set()
        sigs: List[Dict[str, Any]] = []
        for aliases in tracker.var_aliases.values():
            for full, short, width in aliases:
                if full in seen_full:
                    continue
                seen_full.add(full)
                if scope and not full.startswith(scope):
                    continue
                if pat and not _match_wave_signal(full, short, pat):
                    continue
                sigs.append({"name": full, "short": short, "width": width})
        sigs.sort(key=lambda x: x["name"])
        return {
            "ok": True,
            "action": "wave_signals",
            "wave_path": os.path.relpath(vcd_path, os.path.realpath(proj.root_dir)),
            "timescale_ps_per_tick": tracker.timescale_mult,
            "t_min_ps": t_min,
            "t_max_ps": t_max,
            "total_signals": len(sigs),
            "signals": sigs[:max_s],
        }

    if action == "wave_sample":
        sig_names = args.get("signals") or []
        if not sig_names:
            raise ValueError("wave_sample requires 'signals' list.")
        times_in = args.get("times") or ([args["at_time"]] if args.get("at_time") is not None else [t_max])
        resolved = [(s, _resolve_sig(tracker, s)) for s in sig_names]
        samples = []
        for ts in times_in:
            tps = _parse_time_ps(ts, tracker.timescale_mult)
            row: Dict[str, Any] = {"time_ps": tps, "values": {}}
            for orig, sk in resolved:
                w = tracker.name_widths.get(sk, 1)
                row["values"][orig] = _format_val(_value_at_ps(tracker, sk, tps), w, radix=radix)
            samples.append(row)
        return {"ok": True, "action": "wave_sample", "radix": radix, "samples": samples}

    if action == "wave_find":
        t_start = _parse_time_ps(args["t_start"], tracker.timescale_mult) if args.get("t_start") is not None else t_min
        t_end = _parse_time_ps(args["t_end"], tracker.timescale_mult) if args.get("t_end") is not None else t_max
        occ = args.get("occurrence", "first")
        limit = max(1, min(200, int(args.get("limit", 20))))
        hits_ps: List[int] = []

        if args.get("expr"):
            expr = args["expr"]
            all_ticks = sorted({int(round(t * tracker.timescale_mult)) for h in tracker.name_history.values() for t, _ in h})
            for tps in all_ticks:
                if tps < t_start or tps > t_end:
                    continue
                if _eval_simple_expr(expr, tracker, [], tps):
                    hits_ps.append(tps)
        else:
            sig = args.get("signal")
            if not sig:
                raise ValueError("wave_find requires 'signal' or 'expr'.")
            sk = _resolve_sig(tracker, sig)
            edge = (args.get("edge") or "any").lower()
            target_val = args.get("value")
            hist = tracker.name_history.get(sk, [])
            prev_v = None
            for tick, v in hist:
                tps = int(round(tick * tracker.timescale_mult))
                if tps < t_start:
                    prev_v = v
                    continue
                if tps > t_end:
                    break
                edge_ok = (
                    edge in ("any", "change")
                    or (edge == "posedge" and prev_v in ("0", None) and v == "1")
                    or (edge == "negedge" and prev_v in ("1", None) and v == "0")
                )
                val_ok = True if target_val is None else _val_matches(v, target_val)
                if edge_ok and val_ok:
                    hits_ps.append(tps)
                prev_v = v

        if occ == "first":
            hits_ps = hits_ps[:1]
        elif occ == "last":
            hits_ps = hits_ps[-1:]
        else:
            hits_ps = hits_ps[:limit]

        ctx_sigs = [(s, _resolve_sig(tracker, s)) for s in (args.get("context_signals") or [])]
        ctx_cycles = max(0, min(10, int(args.get("context_cycles", 0))))
        matches = []
        for tps in hits_ps:
            m_entry: Dict[str, Any] = {"time_ps": tps}
            if ctx_sigs:
                m_entry["context"] = {
                    orig: _format_val(_value_at_ps(tracker, sk, tps), tracker.name_widths.get(sk, 1), radix=radix)
                    for orig, sk in ctx_sigs
                }
            matches.append(m_entry)
        return {"ok": True, "action": "wave_find", "count": len(matches), "matches": matches}

    if action == "wave_window":
        sig_names = args.get("signals") or []
        if not sig_names:
            raise ValueError("wave_window requires 'signals' list.")
        resolved = [(s, _resolve_sig(tracker, s)) for s in sig_names]
        t_start = _parse_time_ps(args["t_start"], tracker.timescale_mult) if args.get("t_start") is not None else t_min
        t_end = _parse_time_ps(args["t_end"], tracker.timescale_mult) if args.get("t_end") is not None else t_max
        max_rows = max(1, min(256, int(args.get("max_rows", 64))))
        changes_only = bool(args.get("changes_only", True))

        sample_times: List[int] = []
        clk_spec = args.get("clock")
        if clk_spec:
            edge_dir, clk_name = ("posedge", clk_spec)
            if ":" in clk_spec:
                edge_dir, clk_name = clk_spec.split(":", 1)
            clk_k = _resolve_sig(tracker, clk_name.strip())
            prev_c = None
            for tick, v in tracker.name_history.get(clk_k, []):
                tps = int(round(tick * tracker.timescale_mult))
                if t_start <= tps <= t_end:
                    if (edge_dir.lower() == "posedge" and prev_c == "0" and v == "1") or (
                        edge_dir.lower() == "negedge" and prev_c == "1" and v == "0"
                    ):
                        sample_times.append(tps)
                prev_c = v
        else:
            tick_set = set()
            for _, sk in resolved:
                for tick, _ in tracker.name_history.get(sk, []):
                    tps = int(round(tick * tracker.timescale_mult))
                    if t_start <= tps <= t_end:
                        tick_set.add(tps)
            sample_times = sorted(tick_set)

        rows: List[Dict[str, Any]] = []
        prev_vals: Optional[Dict[str, str]] = None
        for tps in sample_times:
            vals = {
                orig: _format_val(_value_at_ps(tracker, sk, tps), tracker.name_widths.get(sk, 1), radix=radix)
                for orig, sk in resolved
            }
            if changes_only and prev_vals == vals:
                continue
            rows.append({"time_ps": tps, "values": vals})
            prev_vals = vals
            if len(rows) >= max_rows:
                break
        return {"ok": True, "action": "wave_window", "radix": radix, "rows": rows, "row_count": len(rows)}

    if action == "wave_assert":
        checks = args.get("checks") or []
        if not checks:
            raise ValueError("wave_assert requires non-empty 'checks' list.")
        results: List[Dict[str, Any]] = []
        all_pass = True
        for chk in checks:
            sig = chk["signal"]
            if "expect" in chk and chk["expect"] is not None:
                expect = chk["expect"]
            elif "value" in chk and chk["value"] is not None:
                expect = chk["value"]
            else:
                raise ValueError("wave_assert check requires 'expect' (or 'value').")
            sk = _resolve_sig(tracker, sig)
            w = tracker.name_widths.get(sk, 1)
            if chk.get("at_time") is not None:
                tps = _parse_time_ps(chk["at_time"], tracker.timescale_mult)
                raw = _value_at_ps(tracker, sk, tps)
                passed = _val_matches(raw, expect)
                results.append({
                    "signal": sig, "time_ps": tps, "expect": expect,
                    "actual": _format_val(raw, w, radix=radix), "status": "PASS" if passed else "FAIL",
                })
                if not passed:
                    all_pass = False
            elif chk.get("after_edge"):
                edge_str = chk["after_edge"]
                edge_dir, ref_sig = ("posedge", edge_str)
                if ":" in edge_str:
                    edge_dir, ref_sig = edge_str.split(":", 1)
                ref_k = _resolve_sig(tracker, ref_sig.strip())
                within_ps = _parse_time_ps(f"{float(chk.get('within_ns', 100.0))}ns", tracker.timescale_mult)
                ref_tps = None
                prev_r = None
                for tick, v in tracker.name_history.get(ref_k, []):
                    if (edge_dir.lower() == "posedge" and prev_r == "0" and v == "1") or (
                        edge_dir.lower() == "negedge" and prev_r == "1" and v == "0"
                    ):
                        ref_tps = int(round(tick * tracker.timescale_mult))
                        break
                    prev_r = v
                if ref_tps is None:
                    results.append({"signal": sig, "expect": expect, "actual": None, "status": "FAIL", "reason": f"Edge '{edge_str}' never occurred"})
                    all_pass = False
                    continue
                hit_tps = None
                last_raw = "x"
                for tick, v in tracker.name_history.get(sk, []):
                    tps = int(round(tick * tracker.timescale_mult))
                    if ref_tps <= tps <= ref_tps + within_ps:
                        last_raw = v
                        if _val_matches(v, expect):
                            hit_tps = tps
                            break
                if hit_tps is None and _val_matches(_value_at_ps(tracker, sk, ref_tps), expect):
                    hit_tps = ref_tps
                passed = hit_tps is not None
                results.append({
                    "signal": sig, "expect": expect, "time_ps": hit_tps or (ref_tps + within_ps),
                    "actual": _format_val(expect if passed else last_raw, w, radix=radix) if passed else _format_val(last_raw, w, radix=radix),
                    "status": "PASS" if passed else "FAIL",
                })
                if not passed:
                    all_pass = False
            else:
                raw = _value_at_ps(tracker, sk, t_max)
                passed = _val_matches(raw, expect)
                results.append({
                    "signal": sig, "time_ps": t_max, "expect": expect,
                    "actual": _format_val(raw, w, radix=radix), "status": "PASS" if passed else "FAIL",
                })
                if not passed:
                    all_pass = False
        return {"ok": all_pass, "action": "wave_assert", "passed": all_pass, "results": results}

    raise ValueError(f"Unsupported rtl_verify action '{action}'.")
