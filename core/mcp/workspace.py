"""
silis/core/mcp/workspace.py
Symlink-proof jailed atomic workspace authoring & code-intelligence helpers for Silis MCP.
"""

import difflib
import fnmatch
import hashlib
import os
import re
from typing import Any, Callable, Dict, List, Optional, Tuple

from .rtl_ast import (
    extract_top_ports,
    parse_file_ast,
    read_ast,
    read_symbol,
    run_verilator_lint,
)


MAX_WRITE_BYTES = 4 * 1024 * 1024  # 4 MiB
_IGNORE_DIRS = frozenset({"obj_dir", "__pycache__", ".git", ".pytest_cache", ".mypy_cache"})
_ARTIFACT_DIRS = frozenset({"results", "reports", "netlist", "checkpoints"})


def _strip_subdir_prefix(raw_path: str, prefix: str) -> str:
    if raw_path is None:
        return ""
    s = str(raw_path).strip()
    if os.path.isabs(s) or not prefix:
        return s
    norm_s = s.replace("\\", "/")
    while norm_s.startswith("./"):
        norm_s = norm_s[2:]
    norm_p = prefix.strip("/").replace("\\", "/")
    while norm_p and norm_s.startswith(norm_p + "/"):
        norm_s = norm_s[len(norm_p) + 1:]
        while norm_s.startswith("./"):
            norm_s = norm_s[2:]
    return norm_s


def jail_path(proj_root: str, raw_path: str, subdir: str = "", allow_root: bool = False) -> str:
    """Resolve raw_path strictly inside proj_root[/subdir], rejecting .., outside abs paths, and symlink escapes."""
    if raw_path is None:
        raw_path = ""
    raw_str = str(raw_path).strip()
    root_real = os.path.realpath(proj_root)
    if os.path.isabs(raw_str):
        target = os.path.realpath(raw_str)
        if os.path.commonpath([root_real, target]) != root_real:
            raise ValueError(f"Path jail violation: absolute path '{raw_path}' resolves outside project root.")
        if not allow_root and target == root_real:
            raise ValueError("Path jail violation: target cannot be the project root directory itself.")
        return target
    norm_rel = os.path.normpath(raw_str) if raw_str else "."
    if norm_rel == ".." or norm_rel.startswith(".." + os.sep) or (os.sep + ".." + os.sep) in norm_rel:
        raise ValueError(f"Path jail violation: '{raw_path}' escapes project root.")

    base_dir = os.path.realpath(os.path.join(root_real, subdir)) if subdir else root_real
    if os.path.commonpath([root_real, base_dir]) != root_real:
        raise ValueError(f"Path jail violation: base '{subdir}' escapes project root.")

    target = os.path.realpath(os.path.join(base_dir, norm_rel))
    if os.path.commonpath([root_real, target]) != root_real:
        raise ValueError(f"Path jail violation: '{raw_path}' resolves outside project root.")
    if not allow_root and target == root_real:
        raise ValueError("Path jail violation: target cannot be the project root directory itself.")
    return target


def safe_read_text(abs_path: str) -> str:
    if not os.path.isfile(abs_path):
        raise FileNotFoundError(f"File not found: {abs_path}")
    with open(abs_path, "rb") as f:
        raw = f.read()
    if b"\x00" in raw:
        raise ValueError(f"Binary file guard: '{os.path.basename(abs_path)}' contains null bytes.")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"UTF-8 decode error in '{os.path.basename(abs_path)}': {exc}")


def atomic_write_text(proj_root: str, abs_dest: str, content: str, overwrite: bool = True) -> Dict[str, Any]:
    if not isinstance(content, str):
        raise ValueError("content must be a UTF-8 string.")
    if "\x00" in content:
        raise ValueError("Binary/null-byte guard: content must not contain NUL bytes.")
    raw = content.encode("utf-8")
    if len(raw) > MAX_WRITE_BYTES:
        raise ValueError(f"Write size limit exceeded ({len(raw)} > {MAX_WRITE_BYTES} bytes).")
    if not overwrite and os.path.exists(abs_dest):
        raise FileExistsError(f"File already exists and overwrite=False: {os.path.relpath(abs_dest, proj_root)}")

    os.makedirs(os.path.dirname(abs_dest), exist_ok=True)
    tmp = abs_dest + f".silis_{os.getpid()}.tmp"
    with open(tmp, "wb") as f:
        f.write(raw)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, abs_dest)

    rel_path = os.path.relpath(abs_dest, os.path.realpath(proj_root))
    sha = hashlib.sha256(raw).hexdigest()
    return {
        "rel_path": rel_path,
        "abs_path": abs_dest,
        "sha256": sha,
        "bytes": len(raw),
        "line_count": len(content.splitlines()),
    }


def _detect_lang(filename: str, language: str = "auto") -> str:
    if language and language.lower() != "auto":
        return language.lower()
    fn = filename.lower()
    if fn.endswith((".sv", ".svh")):
        return "sv"
    if fn.endswith((".vhd", ".vhdl")):
        return "vhdl"
    if fn.endswith(".py"):
        return "python"
    return "verilog"


def _refresh_ide_workspace(ctx: Any) -> None:
    if ctx is None or getattr(ctx, "ide", None) is None:
        return
    if hasattr(ctx.ide, "schedule_workspace_scan"):
        ctx._run_gui(lambda: ctx.ide.schedule_workspace_scan(), wait=False)
        return
    def _scan():
        exp = getattr(ctx.ide, "explorer_panel", None)
        if exp is not None and hasattr(exp, "scan_workspace"):
            exp.scan_workspace()
    ctx._run_gui(_scan, wait=False)


def _read_prev_text_safe(abs_path: str) -> str:
    if not abs_path or not os.path.isfile(abs_path):
        return ""
    try:
        with open(abs_path, "r", encoding="utf-8", errors="replace") as f:
            return f.read()
    except Exception:
        return ""


def _compute_diff_meta(old_text: str, new_text: str, tool_name: str) -> Dict[str, Any]:
    old_lines = (old_text or "").splitlines()
    new_lines = (new_text or "").splitlines()
    added_lines: List[int] = []
    modified_lines: List[int] = []
    deleted_blocks: List[Dict[str, Any]] = []
    added_count = 0
    removed_count = 0
    sm = difflib.SequenceMatcher(None, old_lines, new_lines)
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "insert":
            added_count += (j2 - j1)
            added_lines.extend(range(j1 + 1, j2 + 1))
        elif tag == "delete":
            removed_count += (i2 - i1)
            if len(deleted_blocks) < 50:
                deleted_blocks.append({
                    "after_line": j1,
                    "old_start_line": i1 + 1,
                    "lines": old_lines[i1:i2][:40],
                })
        elif tag == "replace":
            added_count += (j2 - j1)
            removed_count += (i2 - i1)
            added_lines.extend(range(j1 + 1, j2 + 1))
            modified_lines.extend(range(j1 + 1, j2 + 1))
            if len(deleted_blocks) < 50:
                deleted_blocks.append({
                    "after_line": j1,
                    "old_start_line": i1 + 1,
                    "lines": old_lines[i1:i2][:40],
                })
    return {
        "tool": tool_name,
        "added_lines": added_lines[:250],
        "modified_lines": modified_lines[:250],
        "deleted_blocks": deleted_blocks,
        "added_count": added_count,
        "deleted_count": removed_count,
        "removed_count": removed_count,
        "summary": f"+{added_count} / -{removed_count} lines",
    }


def _notify_ide_file_edit(ctx: Any, abs_path: str, new_text: str, diff_meta: Dict[str, Any]) -> None:
    if ctx is None or getattr(ctx, "ide", None) is None:
        return
    if hasattr(ctx.ide, "on_mcp_file_edited"):
        ctx._run_gui(lambda: ctx.ide.on_mcp_file_edited(abs_path, new_text, diff_meta), wait=False)
    else:
        _refresh_ide_workspace(ctx)


def _auto_commit_mcp(proj: Any, paths: List[str], message: str) -> None:
    try:
        from core.sdk.project_git import commit_source_change
        commit_source_change(proj.root_dir, paths, message)
    except Exception:
        pass


def _normalize_subdir(raw_subdir: str, default_dir: str) -> str:
    s = (raw_subdir or "").strip().replace("\\", "/").strip("/")
    d = default_dir.strip("/")
    if not s or s == d:
        return ""
    while s.startswith(d + "/"):
        s = s[len(d) + 1:]
    return s


def _collect_workspace_files(
    proj_root: str,
    subdir: str = "",
    glob_pat: Optional[str] = None,
    max_depth: int = 3,
    include_artifacts: bool = False,
) -> List[Tuple[str, str]]:
    root_real = os.path.realpath(proj_root)
    start_dir = jail_path(root_real, subdir, allow_root=True) if subdir else root_real
    if not os.path.isdir(start_dir):
        return []
    out: List[Tuple[str, str]] = []
    start_depth = start_dir.rstrip(os.sep).count(os.sep)

    for cur, dirs, files in os.walk(start_dir, followlinks=False):
        depth = cur.rstrip(os.sep).count(os.sep) - start_depth
        dirs[:] = sorted(
            d for d in dirs
            if d not in _IGNORE_DIRS
            and (include_artifacts or d not in _ARTIFACT_DIRS)
            and depth < max_depth
        )
        for fn in sorted(files):
            abs_f = os.path.join(cur, fn)
            rel_f = os.path.relpath(abs_f, root_real)
            if glob_pat and not (fnmatch.fnmatch(fn, glob_pat) or fnmatch.fnmatch(rel_f, glob_pat)):
                continue
            out.append((rel_f, abs_f))
    return out


def truncate_log_payload(
    text: Any,
    max_lines: int = 40,
    max_chars: int = 3000,
    log_path: Optional[str] = None,
) -> Tuple[str, bool]:
    """Keep only the tail of verbose log/stdout/stderr text for compact MCP JSON responses."""
    s = "" if text is None else str(text)
    if not s:
        return "", False
    lines = s.splitlines()
    truncated = False
    if len(lines) > max_lines:
        lines = lines[-max_lines:]
        s = "\n".join(lines)
        truncated = True
    if len(s) > max_chars:
        s = s[-max_chars:]
        truncated = True
    if truncated:
        hint = f"; see {log_path}" if log_path else ""
        s = f"... [truncated{hint}]\n" + s
    return s, truncated


# ---------------------------------------------------------------------------
# Authoring Tool Implementations
# ---------------------------------------------------------------------------

def handle_define_rtl(ctx: Any, proj: Any, args: Dict[str, Any]) -> Dict[str, Any]:
    filename = _strip_subdir_prefix(args["filename"], "rtl")
    content = args["content"]
    if getattr(ctx, "remote_mode", False):
        from .security import sanitize_defines, validate_remote_hdl
        validate_remote_hdl(content, filename=filename)
        sanitize_defines(args.get("defines"))
    lang = _detect_lang(filename, args.get("language", "auto"))
    if bool(args.get("auto_format", True)) and lang in ("verilog", "sv"):
        from .verilog_fmt import format_verilog
        content = format_verilog(content)
    subdir = _normalize_subdir(args.get("subdir") or "", "rtl")
    rel_sub = os.path.join("rtl", subdir) if subdir else "rtl"
    dest = jail_path(proj.root_dir, filename, subdir=rel_sub)
    overwrite = bool(args.get("overwrite", True))
    prev_txt = _read_prev_text_safe(dest)

    wmeta = atomic_write_text(proj.root_dir, dest, content, overwrite=overwrite)
    diff_meta = _compute_diff_meta(prev_txt, content, "define_rtl")

    if bool(args.get("register", True)):
        proj.add_rtl(dest)
    if bool(args.get("set_top", False)) or args.get("top_module"):
        new_top = args.get("top_module")
        if not new_top:
            try:
                ast_info = parse_file_ast(dest, max_depth=1)
                mods = [n["name"] for n in ast_info.get("nodes", []) if n.get("kind") == "module"]
                if mods:
                    new_top = mods[0]
            except Exception:
                pass
        if new_top:
            proj.top_module = new_top
            proj.save()

    lint_res = None
    if bool(args.get("lint", True)):
        inc_dirs = [jail_path(proj.root_dir, d, allow_root=True) for d in (args.get("include_dirs") or [])]
        if proj.rtl_dir not in inc_dirs:
            inc_dirs.append(proj.rtl_dir)
        lint_files = list(getattr(proj, "rtl_files", []) or [])
        if dest not in lint_files:
            lint_files.append(dest)
        lint_res = run_verilator_lint(
            lint_files,
            strict=bool(args.get("lint_strict", False)),
            defines=args.get("defines"),
            include_dirs=inc_dirs,
            cwd=proj.root_dir,
        )

    ast_summary = None
    if bool(args.get("return_ast_summary", False)):
        ast_summary = read_ast([(wmeta["rel_path"], dest)], max_depth=2, fmt="tree")

    _notify_ide_file_edit(ctx, dest, content, diff_meta)
    _auto_commit_mcp(proj, [dest, getattr(proj, "proj_file", "")], f"mcp(rtl:define_rtl): {wmeta['rel_path']} ({diff_meta['summary']})")
    gv = ctx._route_gui(0, "editor", artifact_path=dest)
    return {
        "ok": True,
        "language": lang,
        "registered": bool(args.get("register", True)),
        "top_module": proj.top_module,
        "file": wmeta,
        "lint": lint_res,
        "ast_summary": ast_summary,
        "gui_view": gv,
    }


def handle_define_tb(ctx: Any, proj: Any, args: Dict[str, Any]) -> Dict[str, Any]:
    filename = _strip_subdir_prefix(args["filename"], "tb")
    content = args["content"]
    if getattr(ctx, "remote_mode", False):
        from .security import sanitize_defines, validate_remote_hdl
        validate_remote_hdl(content, filename=filename)
        sanitize_defines(args.get("defines"))
    lang = _detect_lang(filename, args.get("language", "auto"))
    if bool(args.get("auto_format", True)) and lang in ("verilog", "sv"):
        from .verilog_fmt import format_verilog
        content = format_verilog(content)
    subdir = _normalize_subdir(args.get("subdir") or "", "tb")
    rel_sub = os.path.join("tb", subdir) if subdir else "tb"
    dest = jail_path(proj.root_dir, filename, subdir=rel_sub)
    prev_txt = _read_prev_text_safe(dest)
    wmeta = atomic_write_text(proj.root_dir, dest, content, overwrite=bool(args.get("overwrite", True)))
    diff_meta = _compute_diff_meta(prev_txt, content, "define_tb")

    if bool(args.get("register", True)):
        proj.add_tb(dest)

    warnings: List[str] = []
    if bool(args.get("check_dump", True)) and "$dumpfile" not in content and "$dumpvars" not in content:
        warnings.append("No $dumpfile/$dumpvars found in testbench; VCD waveform capture may be empty.")
    if bool(args.get("check_finish", True)) and "$finish" not in content and "$stop" not in content:
        warnings.append("No $finish/$stop found in testbench; simulation may run until timeout_sec.")

    lint_res = None
    if bool(args.get("lint", True)):
        lint_files = list(getattr(proj, "rtl_files", []) or []) + [dest]
        lint_res = run_verilator_lint(
            lint_files,
            strict=False,
            defines=args.get("defines"),
            include_dirs=[proj.rtl_dir, proj.tb_dir],
            cwd=proj.root_dir,
        )

    _notify_ide_file_edit(ctx, dest, content, diff_meta)
    _auto_commit_mcp(proj, [dest, getattr(proj, "proj_file", "")], f"mcp(rtl:define_tb): {wmeta['rel_path']} ({diff_meta['summary']})")
    gv = ctx._route_gui(0, "editor", artifact_path=dest)
    return {
        "ok": True,
        "language": lang,
        "registered": bool(args.get("register", True)),
        "file": wmeta,
        "warnings": warnings,
        "lint": lint_res,
        "gui_view": gv,
    }


def handle_define_batch(ctx: Any, proj: Any, pipe: Any, args: Dict[str, Any]) -> Dict[str, Any]:
    """Atomically write & register multiple RTL/TB/SDC/UPF/IO files and optionally lint/simulate."""
    files = args.get("files")
    if not isinstance(files, list) or not files:
        raise ValueError("define_batch requires a non-empty 'files' list.")

    overwrite = bool(args.get("overwrite", True))
    auto_format = bool(args.get("auto_format", True))
    kind_dir_map = {
        "rtl": "rtl",
        "tb": "tb",
        "sdc": "constr",
        "upf": "power",
        "io_config": "io",
    }

    staged: List[Dict[str, Any]] = []
    for idx, item in enumerate(files):
        if not isinstance(item, dict):
            raise ValueError(f"define_batch files[{idx}] must be an object.")
        raw_fn = item.get("filename") or item.get("path")
        if not raw_fn or "content" not in item:
            raise ValueError(f"define_batch files[{idx}] requires 'filename' (or 'path') and 'content'.")
        kind = str(item.get("kind") or "rtl").lower()
        if kind not in kind_dir_map:
            raise ValueError(f"Unsupported kind '{kind}' in define_batch files[{idx}].")
        base_dir = kind_dir_map[kind]
        filename = _strip_subdir_prefix(str(raw_fn), base_dir)
        subdir = _normalize_subdir(item.get("subdir") or "", base_dir)
        rel_sub = os.path.join(base_dir, subdir) if subdir else base_dir
        dest = jail_path(proj.root_dir, filename, subdir=rel_sub)
        content = str(item["content"])
        lang = _detect_lang(filename, item.get("language", "auto"))
        if getattr(ctx, "remote_mode", False):
            if kind in ("rtl", "tb") or str(dest).lower().endswith((".v", ".sv", ".vh", ".svh")):
                from .security import validate_remote_hdl
                validate_remote_hdl(content, filename=filename)
            elif kind in ("sdc", "upf") or str(dest).lower().endswith((".tcl", ".sdc", ".upf")):
                from .security import validate_remote_tcl
                validate_remote_tcl(content, source=filename)
        if auto_format and kind in ("rtl", "tb") and lang in ("verilog", "sv"):
            from .verilog_fmt import format_verilog
            content = format_verilog(content)
        if not overwrite and os.path.exists(dest):
            raise FileExistsError(f"File already exists and overwrite=False: {os.path.relpath(dest, proj.root_dir)}")
        staged.append({"filename": filename, "kind": kind, "dest": dest, "content": content})

    results: List[Dict[str, Any]] = []
    written_paths: List[str] = []
    for entry in staged:
        dest = entry["dest"]
        content = entry["content"]
        kind = entry["kind"]
        prev_txt = _read_prev_text_safe(dest)
        wmeta = atomic_write_text(proj.root_dir, dest, content, overwrite=overwrite)
        written_paths.append(dest)
        if kind == "rtl":
            proj.add_rtl(dest)
        elif kind == "tb":
            proj.add_tb(dest)
        elif kind == "sdc":
            proj.add_sdc(dest)
        elif kind == "upf":
            if hasattr(proj, "import_upf"):
                proj.import_upf(dest, copy=False)
            else:
                proj.upf_file = dest
                proj.save()
        _notify_ide_file_edit(ctx, dest, content, _compute_diff_meta(prev_txt, content, "define_batch"))
        results.append({
            "filename": entry["filename"],
            "rel_path": wmeta["rel_path"],
            "kind": kind,
            "bytes": wmeta["bytes"],
            "status": "ok",
        })

    if args.get("top_module"):
        proj.top_module = str(args["top_module"])
        proj.save()
    if args.get("top_tb") and hasattr(proj, "top_tb"):
        proj.top_tb = str(args["top_tb"])
        proj.save()

    _auto_commit_mcp(
        proj,
        written_paths + ([getattr(proj, "proj_file", "")] if getattr(proj, "proj_file", "") else []),
        f"mcp(rtl:define_batch): {len(results)} files",
    )

    out: Dict[str, Any] = {
        "ok": True,
        "status": "ok",
        "count": len(results),
        "files": results,
        "top_module": getattr(proj, "top_module", None),
        "top_tb": args.get("top_tb"),
    }

    if bool(args.get("lint", False)):
        lint_files = list(getattr(proj, "rtl_files", []) or [])
        lint_res = run_verilator_lint(
            lint_files,
            strict=bool(args.get("lint_strict", False)),
            defines=args.get("defines"),
            include_dirs=[proj.rtl_dir, proj.tb_dir],
            cwd=proj.root_dir,
        )
        raw_trunc, _ = truncate_log_payload(lint_res.get("raw", ""), max_lines=40, max_chars=3000, log_path="reports/lint.log")
        out["lint"] = {
            "ok": bool(lint_res.get("ok")),
            "error_count": len(lint_res.get("errors") or []),
            "warning_count": len(lint_res.get("warnings") or []),
            "errors": (lint_res.get("errors") or [])[:20],
            "raw": raw_trunc,
        }
        if not lint_res.get("ok"):
            out["ok"] = False

    if bool(args.get("simulate", False)) and out["ok"]:
        timeout_sec = max(5.0, min(600.0, float(args.get("timeout_sec", 120.0))))
        trace_fmt = "vcd" if bool(args.get("trace", True)) else "none"
        cov = bool(args.get("coverage", True))
        sim_res = ctx._run_qt_backend(
            lambda: pipe.simulate(trace_format=trace_fmt, coverage=cov, timeout_sec=timeout_sec)
        )
        sim_ok = bool(sim_res.get("ok", True)) if isinstance(sim_res, dict) else bool(sim_res)
        rdir = getattr(proj, "reports_dir", None) or os.path.join(proj.root_dir, "reports")
        os.makedirs(rdir, exist_ok=True)
        sim_log = os.path.join(rdir, "sim.log")
        with open(sim_log, "w", encoding="utf-8") as sf:
            if isinstance(sim_res, dict):
                sf.write(str(sim_res.get("stdout") or "") + "\n" + str(sim_res.get("stderr") or ""))
            else:
                sf.write(str(sim_res or ""))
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
        out["simulation"] = compact_sim
        out["waveforms"] = [os.path.relpath(v, os.path.realpath(proj.root_dir)) for v in vcds]
        if not sim_ok:
            out["ok"] = False

    gv = ctx._route_gui(0, "editor", artifact_path=written_paths[0] if written_paths else None)
    out["gui_view"] = gv
    return out


def handle_define_sdc(ctx: Any, proj: Any, args: Dict[str, Any]) -> Dict[str, Any]:
    filename = _strip_subdir_prefix(args.get("filename") or f"{proj.top_module}.sdc", "constr")
    dest = jail_path(proj.root_dir, filename, subdir="constr")

    raw_content = args.get("content")
    if raw_content is not None:
        sdc_text = str(raw_content)
        if getattr(ctx, "remote_mode", False):
            from .security import validate_remote_tcl
            validate_remote_tcl(sdc_text, source="define_sdc")
    else:
        from core.sdk.sdc import SDCBuilder
        sdc = SDCBuilder(proj.top_module)
        clocks = list(args.get("clocks") or [])
        if not clocks and args.get("clock_port") and args.get("period_ns") is not None:
            clocks = [{"name": str(args["clock_port"]), "port": str(args["clock_port"]), "period_ns": float(args["period_ns"])}]
        for clk in clocks:
            cport = clk.get("port") or clk.get("pin") or clk.get("name")
            cper = float(clk.get("period_ns") if clk.get("period_ns") is not None else clk["period"])
            sdc.create_clock(
                name=clk["name"],
                period=cper,
                pin=cport,
                waveform=tuple(clk["waveform"]) if clk.get("waveform") else None,
                uncertainty=clk.get("uncertainty_ns", clk.get("uncertainty")),
            )
        if args.get("input_delay_ns") is not None:
            clk_name = clocks[0]["name"] if clocks else (args.get("clock_port") or "clk")
            sdc.inputs(float(args["input_delay_ns"]), "[all_inputs]", clock=clk_name)
        if args.get("output_delay_ns") is not None:
            clk_name = clocks[0]["name"] if clocks else (args.get("clock_port") or "clk")
            sdc.outputs(float(args["output_delay_ns"]), "[all_outputs]", clock=clk_name)
        for fp in args.get("false_paths") or []:
            sdc.set_false_path(from_pins=fp.get("from"), to_pins=fp.get("to"), through=fp.get("through"))
        extra_lines: List[str] = []
        if args.get("max_fanout") is not None:
            extra_lines.append(f"set_max_fanout {int(args['max_fanout'])} [current_design]")
        if args.get("max_transition") is not None:
            extra_lines.append(f"set_max_transition {float(args['max_transition'])} [current_design]")
        if args.get("load_pf") is not None:
            extra_lines.append(f"set_load {float(args['load_pf'])} [all_outputs]")
        for cg in args.get("clock_groups") or []:
            if isinstance(cg, list) and cg:
                grp_str = " ".join(f"-group {{{g}}}" for g in cg)
                extra_lines.append(f"set_clock_groups -asynchronous {grp_str}")
        sdc_text = sdc.render() if hasattr(sdc, "render") else ""
        if not sdc_text:
            tmp_p = dest + ".render_tmp"
            sdc.write(tmp_p)
            sdc_text = safe_read_text(tmp_p)
            try:
                os.remove(tmp_p)
            except OSError:
                pass
        if extra_lines:
            sdc_text = sdc_text.rstrip() + "\n" + "\n".join(extra_lines) + "\n"

    prev_sdc = _read_prev_text_safe(dest)
    wmeta = atomic_write_text(proj.root_dir, dest, sdc_text, overwrite=bool(args.get("overwrite", True)))
    diff_sdc = _compute_diff_meta(prev_sdc, sdc_text, "define_sdc")
    if bool(args.get("set_primary", True)):
        proj.add_sdc(dest)

    port_warnings: List[str] = []
    if bool(args.get("validate_ports", True)):
        known_ports = set(extract_top_ports(proj, proj.top_module))
        if known_ports:
            for m in re.finditer(r"get_ports\s+(?:\{([^}]+)\}|\"([^\"]+)\"|([A-Za-z_][A-Za-z0-9_$]*(?:\[[0-9:]+\])?))", sdc_text):
                raw_grp = (m.group(1) or m.group(2) or m.group(3) or "").strip()
                for tok in raw_grp.split():
                    p = re.sub(r"\[[0-9:]+\]$", "", tok.strip())
                    if p and not p.startswith("[") and "*" not in p and p not in known_ports:
                        port_warnings.append(f"SDC references port '{p}' not found on top module '{proj.top_module}' (known: {sorted(known_ports)[:15]}).")

    _notify_ide_file_edit(ctx, dest, sdc_text, diff_sdc)
    _auto_commit_mcp(proj, [dest, getattr(proj, "proj_file", "")], f"mcp(constraints:define_sdc): {wmeta['rel_path']} ({diff_sdc['summary']})")
    gv = ctx._route_gui(0, "editor", artifact_path=dest)
    return {
        "ok": True,
        "sdc_path": wmeta["rel_path"],
        "file": wmeta,
        "port_warnings": port_warnings,
        "gui_view": gv,
    }


def hydrate_upf_into_flow(proj: Any, pipe: Any, upf_path: str, stage_into_flow: bool = True) -> List[Any]:
    """Parse a UPF file into PowerNetwork, fp.power_domains, domain_areas.tcl, and pipe._configured_power_domains."""
    if not upf_path or not os.path.isfile(upf_path):
        return []
    from core.sdk.def_inspector import DefInspector
    parsed = DefInspector.__new__(DefInspector).parse_upf(upf_path)
    pnet = proj.get_power_network()
    for dname, dinfo in (parsed.get("domains") or {}).items():
        volt = float(dinfo.get("voltage", 1.80) or 1.80)
        elems = list(dinfo.get("elements") or [])
        pd = pnet.get_domain(dname) if hasattr(pnet, "get_domain") else None
        if pd is None:
            pd = pnet.create_domain(dname, primary_voltage=volt, elements=elems)
        else:
            pd.set_primary_voltage(volt)
            for el in elems:
                if el not in getattr(pd, "elements", []):
                    pd.add_element(el)
        if dinfo.get("switched"):
            if hasattr(pd, "enable_physical_power_switches"):
                pd.enable_physical_power_switches(True)
        else:
            pd.enable_physical_switch = False
            pd.power_switch_cell = None
            if hasattr(pd, "power_switch_master"):
                pd.power_switch_master = None
    for iso in parsed.get("isolations") or []:
        dname = iso.get("domain")
        pd = pnet.get_domain(dname) if (dname and hasattr(pnet, "get_domain")) else None
        if pd is not None:
            pd.add_isolation_rule(clamp_value=int(iso.get("clamp", 0)))
    for ls in parsed.get("level_shifters") or []:
        dname = ls.get("domain")
        pd = pnet.get_domain(dname) if (dname and hasattr(pnet, "get_domain")) else None
        if pd is not None:
            rule_txt = str(ls.get("rule") or "")
            dir_val = "output" if "outputs" in rule_txt else ("input" if "inputs" in rule_txt else "both")
            pd.add_level_shifter_rule(sink_domain="PD_TOP", direction=dir_val)

    doms = list(pnet.domains.values()) if isinstance(getattr(pnet, "domains", None), dict) else list(getattr(pnet, "domains", []) or [])
    if stage_into_flow:
        os.makedirs(proj.power_dir, exist_ok=True)
        pnet.export_domain_areas_tcl(os.path.join(proj.power_dir, "domain_areas.tcl"))
        if doms:
            pipe._configured_power_domains = doms
            try:
                fp = proj.get_floorplan()
                if fp is not None:
                    fp.power_domains = doms
            except Exception:
                pass
    return doms


def handle_write_upf(ctx: Any, proj: Any, pipe: Any, args: Dict[str, Any]) -> Dict[str, Any]:
    from core.pdkmanagers.pdk.manager import SSAForge, PDKCapabilityError, PDKConfigError

    filename = _strip_subdir_prefix(args.get("filename") or f"{proj.top_module}.upf", "power")
    dest = jail_path(proj.root_dir, filename, subdir="power")
    pdk_n = getattr(proj, "pdk", None) or SSAForge.DEFAULT_PDK

    if bool(args.get("validate_pdk", True)):
        try:
            if args.get("power_switches") or any(isinstance(d, dict) and d.get("power_switches") for d in (args.get("domains") or [])):
                SSAForge.require_capability("power_switches", pdk_n)
            if args.get("level_shifters") or any(isinstance(d, dict) and d.get("level_shifters") for d in (args.get("domains") or [])):
                SSAForge.require_capability("level_shifters", pdk_n)
        except (PDKCapabilityError, PDKConfigError) as exc:
            return {"ok": False, "tool": "write_upf", "error_code": "PDK_CAPABILITY_UNSUPPORTED", "pdk": pdk_n, "error": str(exc)}

    prev_upf = _read_prev_text_safe(dest)
    raw_content = args.get("content")
    stage_flag = bool(args.get("stage_into_flow", True))
    if raw_content is not None:
        upf_text = str(raw_content)
        if getattr(ctx, "remote_mode", False):
            from .security import validate_remote_tcl
            validate_remote_tcl(upf_text, source="write_upf")
        wmeta = atomic_write_text(proj.root_dir, dest, upf_text, overwrite=bool(args.get("overwrite", True)))
        proj.import_upf(dest, copy=False)
        hydrate_upf_into_flow(proj, pipe, dest, stage_into_flow=stage_flag)
    else:
        pnet = proj.get_power_network()
        for dom in args.get("domains") or []:
            pd = pnet.create_domain(dom["name"], primary_voltage=float(dom.get("voltage", 1.8)), elements=dom.get("elements"))
            pd.set_primary_voltage(float(dom.get("voltage", 1.8)))
            if dom.get("area"):
                pd.set_area(list(dom["area"]))
        for iso in args.get("isolation") or []:
            dname = iso.get("domain")
            if dname and hasattr(pnet, "domains") and dname in pnet.domains:
                pnet.domains[dname].add_isolation_rule(clamp_value=int(iso.get("clamp_value", 0)), applies_to=iso.get("applies_to", "outputs"))
        for ls in args.get("level_shifters") or []:
            dname = ls.get("domain")
            if dname and hasattr(pnet, "domains") and dname in pnet.domains:
                pnet.domains[dname].add_level_shifter_rule(sink_domain=ls["sink_domain"], direction=ls.get("direction", "both"))
        for pst in args.get("psts") or []:
            pnet.create_pst(pst["name"], pst["supplies"])
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        pnet.export_upf(dest)
        upf_text = safe_read_text(dest)
        wmeta = {
            "rel_path": os.path.relpath(dest, os.path.realpath(proj.root_dir)),
            "abs_path": dest,
            "sha256": hashlib.sha256(upf_text.encode("utf-8")).hexdigest(),
            "bytes": len(upf_text.encode("utf-8")),
            "line_count": len(upf_text.splitlines()),
        }
        proj.import_upf(dest, copy=False)
        if stage_flag:
            pnet.export_domain_areas_tcl(os.path.join(proj.power_dir, "domain_areas.tcl"))
            doms = list(pnet.domains.values()) if isinstance(getattr(pnet, "domains", None), dict) else list(getattr(pnet, "domains", []) or [])
            if doms:
                pipe._configured_power_domains = doms
                try:
                    fp = proj.get_floorplan()
                    if fp is not None:
                        fp.power_domains = doms
                except Exception:
                    pass

    inst_warnings: List[str] = []
    if bool(args.get("validate_instances", True)):
        known_insts = set()
        for _, abs_f in _collect_workspace_files(proj.root_dir, subdir="rtl", max_depth=3):
            try:
                ast_i = parse_file_ast(abs_f, max_depth=2)
                for nd in ast_i.get("nodes", []):
                    for c in nd.get("children", []):
                        if c.get("kind") == "instance":
                            known_insts.add(c["name"])
            except Exception:
                pass
        if known_insts:
            for m in re.finditer(r"-elements\s+\{([^}]+)\}", upf_text):
                for tok in m.group(1).split():
                    leaf = tok.split("/")[-1]
                    if leaf != "." and "*" not in leaf and leaf not in known_insts:
                        inst_warnings.append(f"UPF element '{tok}' not found among RTL instances ({sorted(known_insts)[:12]}).")

    _notify_ide_file_edit(ctx, dest, upf_text, _compute_diff_meta(prev_upf, upf_text, "write_upf"))
    _auto_commit_mcp(proj, [dest, getattr(proj, "proj_file", "")], f"mcp(constraints:write_upf): {wmeta['rel_path']}")
    gv = ctx._route_gui(0, "editor", artifact_path=dest)
    return {
        "ok": True,
        "upf_path": wmeta["rel_path"],
        "file": wmeta,
        "instance_warnings": inst_warnings,
        "gui_view": gv,
    }


def handle_write_pin_config(ctx: Any, proj: Any, pipe: Any, args: Dict[str, Any]) -> Dict[str, Any]:
    filename = _strip_subdir_prefix(args.get("filename") or "pin_order.cfg", "io")
    dest = jail_path(proj.root_dir, filename, subdir="io")

    raw_content = args.get("content")
    if raw_content is not None:
        cfg_text = str(raw_content)
    else:
        lines: List[str] = []
        if args.get("bus_sort"):
            lines.append("# @bus_sort")
        if args.get("min_distance") is not None:
            lines.append(f"# @min_distance {float(args['min_distance']):.3f}")
        edges = args.get("edges") or {}
        canon_map = {"N": "#NORTH", "NORTH": "#NORTH", "TOP": "#NORTH",
                     "S": "#SOUTH", "SOUTH": "#SOUTH", "BOTTOM": "#SOUTH",
                     "E": "#EAST", "EAST": "#EAST", "RIGHT": "#EAST",
                     "W": "#WEST", "WEST": "#WEST", "LEFT": "#WEST"}
        for ek, plist in edges.items():
            hdr = canon_map.get(str(ek).upper().strip(), f"#{str(ek).upper().strip()}")
            lines.append(hdr)
            for p in plist or []:
                lines.append(str(p))
            lines.append("")
        for pe in args.get("pad_entries") or []:
            lines.append(str(pe))
        cfg_text = "\n".join(lines).rstrip() + "\n"

    directive_warnings: List[str] = []
    valid_headers = {"#NORTH", "#N", "[NORTH]", "NORTH", "#SOUTH", "#S", "[SOUTH]", "SOUTH",
                     "#EAST", "#E", "[EAST]", "EAST", "#WEST", "#W", "[WEST]", "WEST"}
    listed_pins: List[str] = []
    for idx, ln in enumerate(cfg_text.splitlines(), start=1):
        s = ln.strip()
        if not s:
            continue
        u = s.upper()
        if u in valid_headers:
            continue
        if s.startswith("#") or s.startswith("$") or s.startswith("@") or (s.startswith("[") and s.endswith("]")):
            continue
        if bool(args.get("validate_directives", True)) and any(ch in s for ch in ("=", ";")):
            directive_warnings.append(f"Line {idx}: '{s}' contains '=' or ';'; Silis pin_order.cfg expects '#NORTH/#SOUTH/#EAST/#WEST' headers with one pin name/regex per line.")
        listed_pins.append(s.split()[0])

    port_warnings: List[str] = []
    if bool(args.get("validate_against_ports", True)):
        known_ports = set(extract_top_ports(proj, proj.top_module))
        if known_ports:
            for p in listed_pins:
                base_p = re.sub(r"\[.*\]$", "", p)
                if "*" not in p and p not in known_ports and base_p not in known_ports:
                    port_warnings.append(f"Pin '{p}' not found on top module '{proj.top_module}' (known: {sorted(known_ports)[:15]}).")

    prev_pin = _read_prev_text_safe(dest)
    wmeta = atomic_write_text(proj.root_dir, dest, cfg_text, overwrite=bool(args.get("overwrite", True)))
    proj.import_io_config(dest, copy=False)
    if bool(args.get("stage_into_io", True)):
        if not hasattr(pipe, "_spec_fps"):
            pipe._spec_fps = {}
        prev_io = dict(pipe._spec_fps.get("iopins") or {})
        prev_io["pin_order_file"] = dest
        if args.get("min_distance") is not None:
            prev_io["min_distance"] = float(args["min_distance"])
        pipe._spec_fps.setdefault("iopins", {}).update(prev_io)

    _notify_ide_file_edit(ctx, dest, cfg_text, _compute_diff_meta(prev_pin, cfg_text, "write_pin_config"))
    _auto_commit_mcp(proj, [dest, getattr(proj, "proj_file", "")], f"mcp(constraints:write_pin_config): {wmeta['rel_path']}")
    gv = ctx._route_gui(0, "editor", artifact_path=dest)
    return {
        "ok": True,
        "pin_order_file": wmeta["rel_path"],
        "file": wmeta,
        "directive_warnings": directive_warnings,
        "port_warnings": port_warnings,
        "gui_view": gv,
    }


def handle_workspace_file(ctx: Any, proj: Any, args: Dict[str, Any]) -> Dict[str, Any]:
    action = args["action"]

    if action == "tree":
        files = _collect_workspace_files(
            proj.root_dir,
            subdir=args.get("subdir") or "",
            glob_pat=args.get("glob"),
            max_depth=max(1, min(8, int(args.get("max_depth", 4)))),
            include_artifacts=bool(args.get("include_artifacts", False)),
        )
        root_real = os.path.realpath(proj.root_dir)
        rtl_set = {os.path.realpath(p) for p in (getattr(proj, "rtl_files", []) or []) if p}
        tb_set = {os.path.realpath(p) for p in (getattr(proj, "tb_files", []) or []) if p}
        macro_names = set(getattr(proj, "macros", []) or [])
        tree_entries: List[str] = []
        for rel, absp in files:
            rp = os.path.realpath(absp)
            tags = []
            if rp in rtl_set:
                tags.append("RTL")
            if rp in tb_set:
                tags.append("TB")
            stem = os.path.splitext(os.path.basename(rel))[0]
            if stem in macro_names or stem.endswith("_stub"):
                tags.append("MACRO_STUB")
            tag_str = "".join(f"[{t}]" for t in tags)
            tree_entries.append(f"{tag_str} {rel}".strip())
        return {"ok": True, "action": "tree", "entries": tree_entries, "count": len(tree_entries)}

    if action == "write":
        raw_p = str(args["path"]).replace("\\", "/")
        for _pfx in ("rtl", "tb", "constraints", "constr", "macros"):
            if raw_p.startswith(f"{_pfx}/{_pfx}/"):
                raw_p = f"{_pfx}/" + _strip_subdir_prefix(raw_p, _pfx)
        target = jail_path(proj.root_dir, raw_p)
        content = args["content"]
        if getattr(ctx, "remote_mode", False):
            low_p = str(target).lower()
            if low_p.endswith((".tcl", ".sdc", ".upf")):
                from .security import validate_remote_tcl
                validate_remote_tcl(content, source=raw_p)
            elif low_p.endswith((".v", ".sv", ".vh", ".svh")):
                from .security import validate_remote_hdl
                validate_remote_hdl(content, filename=raw_p)
        prev_txt = _read_prev_text_safe(target)
        wmeta = atomic_write_text(proj.root_dir, target, content, overwrite=bool(args.get("overwrite", True)))
        rel_written = wmeta["rel_path"].replace("\\", "/")
        if bool(args.get("register", True)) and rel_written.lower().endswith((".v", ".sv", ".vh", ".svh")):
            if rel_written.startswith("rtl/") or rel_written.startswith("source/"):
                proj.add_rtl(target)
            elif rel_written.startswith("tb/"):
                proj.add_tb(target)
        _notify_ide_file_edit(ctx, target, content, _compute_diff_meta(prev_txt, content, "workspace.write"))
        _auto_commit_mcp(proj, [target, getattr(proj, "proj_file", "")], f"mcp(workspace:write): {rel_written}")
        return {"ok": True, "action": "write", "file": wmeta}

    if action == "write_batch":
        files = args.get("files")
        if not isinstance(files, list) or not files:
            raise ValueError("write_batch requires a non-empty 'files' list of {path, content} objects.")
        overwrite = bool(args.get("overwrite", True))
        register = bool(args.get("register", True))
        staged_ws: List[Tuple[str, str, str]] = []
        for idx, item in enumerate(files):
            if not isinstance(item, dict) or not item.get("path") or "content" not in item:
                raise ValueError(f"write_batch files[{idx}] requires 'path' and 'content'.")
            raw_p = str(item["path"]).replace("\\", "/")
            for _pfx in ("rtl", "tb", "constraints", "constr", "macros"):
                if raw_p.startswith(f"{_pfx}/{_pfx}/"):
                    raw_p = f"{_pfx}/" + _strip_subdir_prefix(raw_p, _pfx)
            target = jail_path(proj.root_dir, raw_p)
            content = str(item["content"])
            if getattr(ctx, "remote_mode", False):
                low_p = str(target).lower()
                if low_p.endswith((".tcl", ".sdc", ".upf")):
                    from .security import validate_remote_tcl
                    validate_remote_tcl(content, source=raw_p)
                elif low_p.endswith((".v", ".sv", ".vh", ".svh")):
                    from .security import validate_remote_hdl
                    validate_remote_hdl(content, filename=raw_p)
            if not overwrite and os.path.exists(target):
                raise FileExistsError(f"File already exists and overwrite=False: {os.path.relpath(target, proj.root_dir)}")
            staged_ws.append((raw_p, target, content))

        written_rels: List[str] = []
        written_abs: List[str] = []
        for _, target, content in staged_ws:
            prev_txt = _read_prev_text_safe(target)
            wmeta = atomic_write_text(proj.root_dir, target, content, overwrite=overwrite)
            rel_written = wmeta["rel_path"].replace("\\", "/")
            written_rels.append(rel_written)
            written_abs.append(target)
            if register and rel_written.lower().endswith((".v", ".sv", ".vh", ".svh")):
                if rel_written.startswith("rtl/") or rel_written.startswith("source/"):
                    proj.add_rtl(target)
                elif rel_written.startswith("tb/"):
                    proj.add_tb(target)
            _notify_ide_file_edit(ctx, target, content, _compute_diff_meta(prev_txt, content, "workspace.write_batch"))
        _auto_commit_mcp(
            proj,
            written_abs + ([getattr(proj, "proj_file", "")] if getattr(proj, "proj_file", "") else []),
            f"mcp(workspace:write_batch): {len(written_rels)} files",
        )
        return {"ok": True, "status": "ok", "action": "write_batch", "written": written_rels, "count": len(written_rels)}

    if action == "move":
        src_p = jail_path(proj.root_dir, args["src"])
        dst_p = jail_path(proj.root_dir, args["dst"])
        if not os.path.isfile(src_p):
            raise FileNotFoundError(f"Source file not found: {args['src']}")
        if os.path.abspath(src_p) == os.path.abspath(proj.proj_file):
            raise ValueError("Path jail violation: moving silis.silisproj is forbidden.")
        os.makedirs(os.path.dirname(dst_p), exist_ok=True)
        os.replace(src_p, dst_p)
        norm_s = os.path.abspath(src_p)
        norm_d = os.path.abspath(dst_p)
        changed = False
        for attr in ("rtl_files", "tb_files", "sdc_files"):
            lst = getattr(proj, attr, None)
            if isinstance(lst, list):
                new_lst = [norm_d if os.path.abspath(p) == norm_s else p for p in lst]
                if new_lst != lst:
                    setattr(proj, attr, new_lst)
                    changed = True
        if changed:
            proj.save()
        _refresh_ide_workspace(ctx)
        root_real = os.path.realpath(proj.root_dir)
        rel_s = os.path.relpath(src_p, root_real)
        rel_d = os.path.relpath(dst_p, root_real)
        _auto_commit_mcp(proj, [src_p, dst_p, getattr(proj, "proj_file", "")], f"mcp(workspace:move): {rel_s} -> {rel_d}")
        return {
            "ok": True,
            "action": "move",
            "src": rel_s,
            "dst": rel_d,
        }

    if action == "list":
        files = _collect_workspace_files(
            proj.root_dir,
            subdir=args.get("subdir") or "",
            glob_pat=args.get("glob"),
            max_depth=max(1, min(8, int(args.get("max_depth", 3)))),
            include_artifacts=bool(args.get("include_artifacts", False)),
        )
        return {"ok": True, "action": "list", "files": [rel for rel, _ in files], "count": len(files)}

    if action == "read":
        target = jail_path(proj.root_dir, args["path"])
        text = safe_read_text(target)
        lines = text.splitlines()
        total = len(lines)
        start = max(1, int(args.get("start_line", 1)))
        max_l = max(1, min(1000, int(args.get("max_lines", 250))))
        end = int(args["end_line"]) if args.get("end_line") is not None else min(total, start + max_l - 1)
        end = min(total, max(start - 1, end))
        if end - start + 1 > max_l:
            end = start + max_l - 1
        sliced = lines[start - 1 : end]
        rendered = "\n".join(f"{i}: {ln}" for i, ln in enumerate(sliced, start=start)) if bool(args.get("with_line_numbers", True)) else "\n".join(sliced)
        sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
        return {
            "ok": True,
            "action": "read",
            "path": os.path.relpath(target, os.path.realpath(proj.root_dir)),
            "sha256": sha,
            "total_lines": total,
            "start_line": start,
            "end_line": end,
            "truncated": end < total,
            "next_start_line": (end + 1) if end < total else None,
            "content": rendered,
        }

    if action == "patch":
        target = jail_path(proj.root_dir, args["path"])
        old_full = safe_read_text(target)
        cur_sha = hashlib.sha256(old_full.encode("utf-8")).hexdigest()
        exp_sha = args.get("expected_sha256")
        if exp_sha and exp_sha != cur_sha:
            raise ValueError(f"SHA-256 mismatch for '{args['path']}': expected {exp_sha}, actual {cur_sha}.")

        edits = list(args.get("edits") or [])
        if not edits and args.get("old_text") is not None and args.get("new_text") is not None:
            edits = [{"old_text": args["old_text"], "new_text": args["new_text"]}]
        if not edits:
            raise ValueError("patch requires either (old_text, new_text) or edits=[{old_text, new_text}].")

        replace_all = bool(args.get("replace_all", False))
        new_full = old_full
        for idx, ed in enumerate(edits):
            ot = ed["old_text"]
            nt = ed["new_text"]
            cnt = new_full.count(ot)
            if cnt == 0:
                raise ValueError(f"Patch hunk {idx} old_text not found in '{args['path']}'.")
            if cnt > 1 and not replace_all:
                match_lines = [i + 1 for i, ln in enumerate(new_full.splitlines()) if ot.splitlines()[0] in ln][:10]
                raise ValueError(f"Patch hunk {idx} is ambiguous ({cnt} matches around lines {match_lines}); provide more context or set replace_all=True.")
            new_full = new_full.replace(ot, nt) if replace_all else new_full.replace(ot, nt, 1)

        diff_txt = "".join(difflib.unified_diff(
            old_full.splitlines(keepends=True),
            new_full.splitlines(keepends=True),
            fromfile=f"a/{args['path']}",
            tofile=f"b/{args['path']}",
            n=2,
        ))
        if bool(args.get("dry_run", False)):
            return {"ok": True, "action": "patch", "dry_run": True, "diff": diff_txt, "sha256": cur_sha}
        if getattr(ctx, "remote_mode", False):
            low_p = str(target).lower()
            if low_p.endswith((".tcl", ".sdc", ".upf")):
                from .security import validate_remote_tcl
                validate_remote_tcl(new_full, source=args["path"])
            elif low_p.endswith((".v", ".sv", ".vh", ".svh")):
                from .security import validate_remote_hdl
                validate_remote_hdl(new_full, filename=args["path"])
        wmeta = atomic_write_text(proj.root_dir, target, new_full, overwrite=True)
        _patch_meta = _compute_diff_meta(old_full, new_full, "workspace.patch")
        _notify_ide_file_edit(ctx, target, new_full, _patch_meta)
        _auto_commit_mcp(proj, [target], f"mcp(workspace:patch): {wmeta['rel_path']} ({_patch_meta['summary']})")
        return {"ok": True, "action": "patch", "dry_run": False, "diff": diff_txt, "file": wmeta}

    if action == "search":
        pat = args["pattern"]
        use_rx = bool(args.get("regex", False))
        cs = bool(args.get("case_sensitive", True))
        flags = 0 if cs else re.IGNORECASE
        rx = re.compile(pat if use_rx else re.escape(pat), flags)
        ctx_n = max(0, min(5, int(args.get("context_lines", 0))))
        max_hits = max(1, min(200, int(args.get("max_hits", 50))))
        files = _collect_workspace_files(proj.root_dir, subdir=args.get("subdir") or "", glob_pat=args.get("glob"), max_depth=5)
        hits: List[Dict[str, Any]] = []
        for rel_f, abs_f in files:
            try:
                txt = safe_read_text(abs_f)
            except Exception:
                continue
            lines = txt.splitlines()
            for idx, ln in enumerate(lines):
                if rx.search(ln):
                    lo = max(0, idx - ctx_n)
                    hi = min(len(lines), idx + ctx_n + 1)
                    hits.append({
                        "path": rel_f,
                        "line": idx + 1,
                        "text": ln,
                        "context": lines[lo:hi] if ctx_n > 0 else None,
                    })
                    if len(hits) >= max_hits:
                        return {"ok": True, "action": "search", "hits": hits, "truncated": True}
        return {"ok": True, "action": "search", "hits": hits, "truncated": False}

    if action == "stat":
        target = jail_path(proj.root_dir, args["path"])
        exists = os.path.isfile(target)
        if not exists:
            return {"ok": True, "action": "stat", "path": args["path"], "exists": False}
        st = os.stat(target)
        txt = safe_read_text(target)
        return {
            "ok": True,
            "action": "stat",
            "path": os.path.relpath(target, os.path.realpath(proj.root_dir)),
            "exists": True,
            "size": st.st_size,
            "mtime": st.st_mtime,
            "sha256": hashlib.sha256(txt.encode("utf-8")).hexdigest(),
            "line_count": len(txt.splitlines()),
            "language": _detect_lang(target),
        }

    if action == "delete":
        target = jail_path(proj.root_dir, args["path"])
        if os.path.abspath(target) == os.path.abspath(proj.proj_file):
            raise ValueError("Path jail violation: deleting silis.silisproj is forbidden.")
        if not os.path.isfile(target):
            raise FileNotFoundError(f"File not found: {args['path']}")
        os.remove(target)
        norm_t = os.path.abspath(target)
        changed = False
        for attr in ("rtl_files", "tb_files", "sdc_files"):
            lst = getattr(proj, attr, None)
            if isinstance(lst, list):
                new_lst = [p for p in lst if os.path.abspath(p) != norm_t]
                if len(new_lst) != len(lst):
                    setattr(proj, attr, new_lst)
                    changed = True
        if changed:
            proj.save()
        _refresh_ide_workspace(ctx)
        del_rel = os.path.relpath(target, os.path.realpath(proj.root_dir))
        _auto_commit_mcp(proj, [target, getattr(proj, "proj_file", "")], f"mcp(workspace:delete): {del_rel}")
        return {"ok": True, "action": "delete", "deleted": del_rel}

    if action == "read_ast":
        if args.get("path"):
            target = jail_path(proj.root_dir, args["path"])
            files = [(os.path.relpath(target, os.path.realpath(proj.root_dir)), target)]
        else:
            files = _collect_workspace_files(proj.root_dir, subdir="", max_depth=4)
            files = [(r, a) for r, a in files if r.lower().endswith((".v", ".sv", ".vh", ".svh", ".py"))]
        return read_ast(
            files=files,
            max_depth=int(args.get("max_depth", 2)),
            module_filter=args.get("module"),
            filter_kinds=args.get("filter_kinds"),
            fmt=args.get("format", "tree"),
            include_lines=bool(args.get("include_lines", True)),
            include_ports=bool(args.get("include_ports", True)),
        )

    if action == "read_symbol":
        if args.get("path"):
            target = jail_path(proj.root_dir, args["path"])
            files = [(os.path.relpath(target, os.path.realpath(proj.root_dir)), target)]
        else:
            files = _collect_workspace_files(proj.root_dir, subdir="", max_depth=4)
            files = [(r, a) for r, a in files if r.lower().endswith((".v", ".sv", ".vh", ".svh", ".py"))]
        return read_symbol(
            files=files,
            symbol=args["symbol"],
            kind=args.get("kind", "any"),
            context_lines=int(args.get("context_lines", 0)),
            with_line_numbers=bool(args.get("with_line_numbers", True)),
        )

    raise ValueError(f"Unsupported workspace_file action '{action}'.")
