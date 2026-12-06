"""
silis/core/mcp/rtl_ast.py
Verilator-backed lint + structural AST / symbol extraction for Verilog, SystemVerilog, VHDL, and Python.
"""

import ast
import hashlib
import os
import re
import shutil
import subprocess
import tempfile
from typing import Any, Dict, List, Optional, Tuple


_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))


def find_verilator_bin() -> Optional[str]:
    cand = os.path.join(_REPO_ROOT, "silis", "third-party", "bin", "verilator")
    if os.path.isfile(cand) and os.access(cand, os.X_OK):
        return cand
    return shutil.which("verilator")


def run_verilator_lint(
    files: List[str],
    strict: bool = False,
    defines: Optional[Dict[str, Any]] = None,
    include_dirs: Optional[List[str]] = None,
    cwd: Optional[str] = None,
) -> Dict[str, Any]:
    vbin = find_verilator_bin()
    if not vbin:
        return {"ok": False, "errors": ["verilator binary not found"], "warnings": [], "raw": ""}
    hdl_files = [f for f in files if os.path.isfile(f) and f.lower().endswith((".v", ".sv", ".vh", ".svh"))]
    if not hdl_files:
        return {"ok": True, "errors": [], "warnings": ["No Verilog/SV files to lint"], "raw": ""}

    cmd = [vbin, "--lint-only", "-sv"]
    if strict:
        cmd.append("-Wall")
    else:
        cmd.extend(["-Wno-TIMESCALEMOD", "-Wno-DECLFILENAME", "-Wno-UNUSEDSIGNAL", "-Wno-UNUSEDPARAM"])
    for k, v in (defines or {}).items():
        cmd.append(f"-D{k}={v}" if v not in (None, "", True) else f"-D{k}")
    for inc in (include_dirs or []):
        if inc and os.path.isdir(inc):
            cmd.append(f"-I{inc}")
    cmd.extend(hdl_files)

    env = os.environ.copy()
    vroot = os.path.join(_REPO_ROOT, "silis", "third-party", "share", "verilator")
    if os.path.isdir(vroot):
        env["VERILATOR_ROOT"] = vroot

    proc = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, timeout=30)
    raw = (proc.stdout + "\n" + proc.stderr).strip()
    errors: List[str] = []
    warnings: List[str] = []
    for line in raw.splitlines():
        ls = line.strip()
        if ls.startswith("%Error"):
            errors.append(ls)
        elif ls.startswith("%Warning"):
            warnings.append(ls)
    ok = (proc.returncode == 0) and not errors
    return {"ok": ok, "errors": errors[:30], "warnings": warnings[:30], "raw": raw[-4000:]}


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _strip_comments(text: str) -> str:
    text = re.sub(r"/\*.*?\*/", lambda m: "\n" * m.group(0).count("\n"), text, flags=re.DOTALL)
    text = re.sub(r"//[^\n]*", "", text)
    return text


def _line_of_offset(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


def _find_matching_end(lines: List[str], start_idx: int, begin_kw: str, end_kw: str) -> int:
    depth = 0
    b_pat = re.compile(rf"\b{begin_kw}\b", re.IGNORECASE)
    e_pat = re.compile(rf"\b{end_kw}\b", re.IGNORECASE)
    for idx in range(start_idx, len(lines)):
        ln = re.sub(r"//.*", "", lines[idx])
        depth += len(b_pat.findall(ln))
        depth -= len(e_pat.findall(ln))
        if depth <= 0 and idx > start_idx:
            return idx + 1
    return min(len(lines), start_idx + 1)


def _parse_ports_from_header(header_body: str) -> List[Dict[str, Any]]:
    ports: List[Dict[str, Any]] = []
    cleaned = re.sub(r"\s+", " ", header_body).strip()
    if not cleaned:
        return ports
    for chunk in cleaned.split(","):
        toks = chunk.strip()
        if not toks:
            continue
        m = re.match(
            r"^(?:(input|output|inout)\s+)?(?:(wire|reg|logic)\s+)?(?:(signed)\s+)?(\[[^\]]+\]\s*)?([A-Za-z_][A-Za-z0-9_$]*)$",
            toks,
        )
        if m:
            ports.append({
                "name": m.group(5),
                "direction": m.group(1) or "port",
                "width": (m.group(4) or "").strip() or "1",
            })
        else:
            last = re.findall(r"[A-Za-z_][A-Za-z0-9_$]*", toks)
            if last:
                ports.append({"name": last[-1], "direction": "port", "width": "1"})
    return ports


def _parse_hdl_structural(path: str, text: str, max_depth: int = 2) -> Dict[str, Any]:
    lines = text.splitlines()
    clean = _strip_comments(text)
    nodes: List[Dict[str, Any]] = []

    # Top-level containers: module / package / interface
    container_pat = re.compile(
        r"\b(module|package|interface)\s+([A-Za-z_][A-Za-z0-9_$]*)\s*(?:#\s*\((.*?)\))?\s*(?:\((.*?)\))?\s*;",
        re.DOTALL,
    )
    end_kw_map = {"module": "endmodule", "package": "endpackage", "interface": "endinterface"}

    for m in container_pat.finditer(clean):
        kind = m.group(1).lower()
        name = m.group(2)
        s_line = _line_of_offset(clean, m.start())
        e_line = _find_matching_end(lines, s_line - 1, kind, end_kw_map[kind])
        ports = _parse_ports_from_header(m.group(4) or "") if kind == "module" else []
        node: Dict[str, Any] = {
            "kind": kind,
            "name": name,
            "start_line": s_line,
            "end_line": e_line,
            "signature": f"{kind} {name}",
            "ports": ports,
            "children": [],
        }

        if max_depth >= 2:
            body_lines = lines[s_line - 1 : e_line]
            body_text = "\n".join(body_lines)
            # Parameters / localparams
            for pm in re.finditer(r"\b(parameter|localparam)\b([^;]*);", body_text):
                p_line = s_line + _line_of_offset(body_text, pm.start()) - 1
                for nm in re.finditer(r"\b([A-Za-z_][A-Za-z0-9_$]*)\s*=", pm.group(2)):
                    node["children"].append({
                        "kind": "param",
                        "name": nm.group(1),
                        "start_line": p_line,
                        "end_line": p_line,
                        "signature": f"{pm.group(1)} {nm.group(1)}",
                    })

            # Functions & Tasks
            for fm in re.finditer(r"\b(function|task)\s+(?:automatic\s+)?(?:[A-Za-z_][A-Za-z0-9_:\[\]\-\+\*\s]*?\s+)?([A-Za-z_][A-Za-z0-9_$]*)\s*\(", body_text):
                fkind = fm.group(1).lower()
                fname = fm.group(2)
                fs = s_line + _line_of_offset(body_text, fm.start()) - 1
                fe = _find_matching_end(lines, fs - 1, fkind, f"end{fkind}")
                node["children"].append({
                    "kind": fkind,
                    "name": fname,
                    "start_line": fs,
                    "end_line": fe,
                    "signature": lines[fs - 1].strip(),
                })

            # Always blocks
            for am in re.finditer(r"\b(always_ff|always_comb|always_latch|always)\b([^\n]*)", body_text):
                as_line = s_line + _line_of_offset(body_text, am.start()) - 1
                if re.search(r"\bbegin\b", lines[as_line - 1]):
                    ae_line = _find_matching_end(lines, as_line - 1, "begin", "end")
                else:
                    ae_line = as_line
                node["children"].append({
                    "kind": "always",
                    "name": f"{am.group(1)}@{as_line}",
                    "start_line": as_line,
                    "end_line": ae_line,
                    "signature": lines[as_line - 1].strip(),
                })

            # Typedefs
            for tm in re.finditer(r"\btypedef\b[^;]*\b([A-Za-z_][A-Za-z0-9_$]*)\s*;", body_text):
                ts = s_line + _line_of_offset(body_text, tm.start()) - 1
                node["children"].append({
                    "kind": "typedef",
                    "name": tm.group(1),
                    "start_line": ts,
                    "end_line": ts,
                    "signature": lines[ts - 1].strip(),
                })

            # Module instances (depth >= 2) with balanced-parenthesis #(...) parameter skip
            _kw_skip = {
                "module", "endmodule", "input", "output", "inout", "wire", "reg", "logic",
                "assign", "always", "always_ff", "always_comb", "always_latch", "begin", "end",
                "if", "else", "for", "while", "case", "casex", "casez", "endcase", "generate",
                "endgenerate", "function", "endfunction", "task", "endtask", "return", "localparam",
                "parameter", "typedef", "struct", "enum", "import", "export", "initial", "final",
            }
            _inst_head_rx = re.compile(r"^[ \t]*([A-Za-z_][A-Za-z0-9_$]*)[ \t]+", re.MULTILINE)
            _inst_name_rx = re.compile(r"([A-Za-z_][A-Za-z0-9_$]*)\s*\(")
            _pos = 0
            _blen = len(body_text)
            while _pos < _blen:
                im = _inst_head_rx.search(body_text, _pos)
                if not im:
                    break
                mod_ref = im.group(1)
                _pos = im.end()
                if mod_ref.lower() in _kw_skip:
                    continue
                cur = im.end()
                # Skip optional whitespace/newlines
                while cur < _blen and body_text[cur].isspace():
                    cur += 1
                # Skip balanced #(...) parameter override block if present
                if cur < _blen and body_text[cur] == "#":
                    cur += 1
                    while cur < _blen and body_text[cur].isspace():
                        cur += 1
                    if cur < _blen and body_text[cur] == "(":
                        pdepth = 1
                        cur += 1
                        while cur < _blen and pdepth > 0:
                            ch = body_text[cur]
                            if ch == "(":
                                pdepth += 1
                            elif ch == ")":
                                pdepth -= 1
                            cur += 1
                        while cur < _blen and body_text[cur].isspace():
                            cur += 1
                    else:
                        continue
                nm = _inst_name_rx.match(body_text, cur)
                if not nm:
                    continue
                inst_name = nm.group(1)
                is_line = s_line + _line_of_offset(body_text, im.start()) - 1
                node["children"].append({
                    "kind": "instance",
                    "name": inst_name,
                    "master": mod_ref,
                    "start_line": is_line,
                    "end_line": is_line,
                    "signature": f"{mod_ref} {inst_name}",
                })
                _pos = nm.end()

        nodes.append(node)

    return {
        "path": path,
        "language": "sv" if path.lower().endswith((".sv", ".svh")) else "verilog",
        "sha256": _sha256_text(text),
        "line_count": len(lines),
        "nodes": nodes,
    }


def _parse_python_ast(path: str, text: str, max_depth: int = 2) -> Dict[str, Any]:
    lines = text.splitlines()
    tree = ast.parse(text, filename=path)
    nodes: List[Dict[str, Any]] = []
    for n in tree.body:
        if isinstance(n, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            kind = "class" if isinstance(n, ast.ClassDef) else "function"
            entry: Dict[str, Any] = {
                "kind": kind,
                "name": n.name,
                "start_line": n.lineno,
                "end_line": getattr(n, "end_lineno", n.lineno),
                "signature": lines[n.lineno - 1].strip(),
                "ports": [],
                "children": [],
            }
            if max_depth >= 2 and isinstance(n, ast.ClassDef):
                for sub in n.body:
                    if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        entry["children"].append({
                            "kind": "function",
                            "name": sub.name,
                            "start_line": sub.lineno,
                            "end_line": getattr(sub, "end_lineno", sub.lineno),
                            "signature": lines[sub.lineno - 1].strip(),
                        })
            nodes.append(entry)
    return {
        "path": path,
        "language": "python",
        "sha256": _sha256_text(text),
        "line_count": len(lines),
        "nodes": nodes,
    }


def parse_file_ast(abs_path: str, max_depth: int = 2) -> Dict[str, Any]:
    with open(abs_path, "r", encoding="utf-8", errors="replace") as f:
        text = f.read()
    if abs_path.lower().endswith(".py"):
        return _parse_python_ast(abs_path, text, max_depth=max_depth)
    return _parse_hdl_structural(abs_path, text, max_depth=max_depth)


def extract_top_ports(proj: Any, top_module: Optional[str] = None) -> List[str]:
    top = top_module or getattr(proj, "top_module", None)
    ports: List[str] = []
    files = list(getattr(proj, "rtl_files", []) or [])
    nl = proj.get_netlist() if hasattr(proj, "get_netlist") else None
    if nl and os.path.isfile(nl):
        files.append(nl)
    for fp in files:
        if not os.path.isfile(fp):
            continue
        try:
            parsed = parse_file_ast(fp, max_depth=1)
        except Exception:
            continue
        for node in parsed.get("nodes", []):
            if node.get("kind") == "module" and (not top or node.get("name") == top):
                for p in node.get("ports", []):
                    if p.get("name") and p["name"] not in ports:
                        ports.append(p["name"])
    return ports


def read_ast(
    files: List[Tuple[str, str]],
    max_depth: int = 2,
    module_filter: Optional[str] = None,
    filter_kinds: Optional[List[str]] = None,
    fmt: str = "tree",
    include_lines: bool = True,
    include_ports: bool = True,
) -> Dict[str, Any]:
    depth = max(1, min(3, int(max_depth)))
    fk = {k.lower() for k in filter_kinds} if filter_kinds else None
    parsed_files: List[Dict[str, Any]] = []
    tree_lines: List[str] = []

    for rel_path, abs_path in files:
        if not os.path.isfile(abs_path):
            continue
        try:
            ast_info = parse_file_ast(abs_path, max_depth=depth)
        except Exception:
            continue
        nodes = []
        for nd in ast_info["nodes"]:
            if module_filter and nd["name"] != module_filter:
                continue
            children = nd.get("children", [])
            if fk:
                children = [c for c in children if c["kind"].lower() in fk]
                if nd["kind"].lower() not in fk and not children:
                    continue
            nd_out: Dict[str, Any] = {
                "kind": nd["kind"],
                "name": nd["name"],
                "signature": nd["signature"],
            }
            if include_lines:
                nd_out["start_line"] = nd["start_line"]
                nd_out["end_line"] = nd["end_line"]
            if include_ports and nd.get("ports"):
                nd_out["ports"] = nd["ports"]
            if depth >= 2:
                nd_out["children"] = [
                    {k: v for k, v in c.items() if include_lines or k not in ("start_line", "end_line")}
                    for c in children
                ]
            nodes.append(nd_out)

            loc = f" [L{nd['start_line']}-L{nd['end_line']}]" if include_lines else ""
            tree_lines.append(f"{rel_path}: {nd['kind']} {nd['name']}{loc}")
            if include_ports and nd.get("ports"):
                pnames = ", ".join(f"{p['direction']}:{p['name']}{p['width'] if p['width'] != '1' else ''}" for p in nd["ports"][:20])
                tree_lines.append(f"  ports: {pnames}")
            for c in nd_out.get("children", []):
                cloc = f" [L{c['start_line']}-L{c['end_line']}]" if include_lines else ""
                tree_lines.append(f"  - {c['kind']} {c['name']}{cloc}")

        if nodes:
            parsed_files.append({
                "path": rel_path,
                "sha256": ast_info["sha256"],
                "line_count": ast_info["line_count"],
                "nodes": nodes,
            })

    out: Dict[str, Any] = {"ok": True, "files": parsed_files}
    if fmt == "tree":
        out["tree"] = "\n".join(tree_lines)
    return out


def read_symbol(
    files: List[Tuple[str, str]],
    symbol: str,
    kind: str = "any",
    context_lines: int = 0,
    with_line_numbers: bool = True,
) -> Dict[str, Any]:
    target_mod: Optional[str] = None
    target_sym = symbol.strip()
    if "::" in target_sym:
        target_mod, target_sym = target_sym.split("::", 1)
    elif "." in target_sym:
        target_mod, target_sym = target_sym.split(".", 1)

    kind_l = (kind or "any").lower()
    matches: List[Dict[str, Any]] = []

    for rel_path, abs_path in files:
        if not os.path.isfile(abs_path):
            continue
        try:
            ast_info = parse_file_ast(abs_path, max_depth=3)
            with open(abs_path, "r", encoding="utf-8", errors="replace") as f:
                lines = f.read().splitlines()
        except Exception:
            continue

        for nd in ast_info["nodes"]:
            if (not target_mod or nd["name"] == target_mod) and nd["name"] == target_sym:
                if kind_l in ("any", nd["kind"].lower()):
                    matches.append((rel_path, ast_info["sha256"], lines, nd))
            if target_mod and nd["name"] != target_mod:
                continue
            for c in nd.get("children", []):
                if c["name"] == target_sym and kind_l in ("any", c["kind"].lower()):
                    matches.append((rel_path, ast_info["sha256"], lines, c))

    if not matches:
        raise KeyError(f"Symbol '{symbol}' (kind='{kind}') not found in workspace.")

    rel_path, sha, lines, node = matches[0]
    ctx = max(0, int(context_lines))
    s_idx = max(1, node["start_line"] - ctx)
    e_idx = min(len(lines), node["end_line"] + ctx)
    slice_lines = lines[s_idx - 1 : e_idx]
    if with_line_numbers:
        rendered = "\n".join(f"{i}: {ln}" for i, ln in enumerate(slice_lines, start=s_idx))
    else:
        rendered = "\n".join(slice_lines)

    return {
        "ok": True,
        "symbol": symbol,
        "kind": node["kind"],
        "name": node["name"],
        "signature": node.get("signature", ""),
        "path": rel_path,
        "sha256": sha,
        "start_line": node["start_line"],
        "end_line": node["end_line"],
        "content": rendered,
        "match_count": len(matches),
    }
