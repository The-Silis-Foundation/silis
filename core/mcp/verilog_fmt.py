"""
silis/core/mcp/verilog_fmt.py
Deterministic, idempotent 2-space Verilog / SystemVerilog formatter for compressed LLM RTL.
"""

import re
from typing import List, Tuple


_BLOCK_OPEN_KEYWORDS = frozenset({
    "begin", "case", "casex", "casez", "function", "task", "generate",
})
_BLOCK_CLOSE_KEYWORDS = frozenset({
    "end", "endcase", "endfunction", "endtask", "endgenerate", "endmodule",
})
_INDENT = "  "


def _protect_literals_and_comments(src: str) -> Tuple[str, List[str]]:
    """Replace comments, string literals, and compiler directives with placeholders."""
    store: List[str] = []
    out: List[str] = []
    i = 0
    n = len(src)

    def _put(tok: str) -> str:
        idx = len(store)
        store.append(tok)
        return f"\x00P{idx}\x00"

    while i < n:
        ch = src[i]
        # Line comment
        if ch == "/" and i + 1 < n and src[i + 1] == "/":
            j = src.find("\n", i)
            if j == -1:
                j = n
            out.append("\n" + _put(src[i:j].rstrip()) + "\n")
            i = j + 1
            continue
        # Block comment
        if ch == "/" and i + 1 < n and src[i + 1] == "*":
            j = src.find("*/", i + 2)
            j = n if j == -1 else (j + 2)
            out.append(" " + _put(src[i:j]) + " ")
            i = j
            continue
        # String literal
        if ch == '"':
            j = i + 1
            while j < n:
                if src[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if src[j] == '"':
                    j += 1
                    break
                j += 1
            out.append(_put(src[i:j]))
            i = j
            continue
        # Compiler directive (`timescale, `define, `ifdef, `include, etc.) at line start
        if ch == "`":
            # Check if only whitespace precedes ` on this line
            k = len(out) - 1
            at_line_start = True
            while k >= 0:
                last_part = out[k]
                nl_pos = last_part.rfind("\n")
                if nl_pos != -1:
                    if last_part[nl_pos + 1:].strip():
                        at_line_start = False
                    break
                if last_part.strip():
                    at_line_start = False
                    break
                k -= 1
            if at_line_start:
                j = i
                while j < n:
                    nl = src.find("\n", j)
                    if nl == -1:
                        j = n
                        break
                    if nl > 0 and src[nl - 1] == "\\":
                        j = nl + 1
                        continue
                    j = nl
                    break
                out.append("\n" + _put(src[i:j].rstrip()) + "\n")
                i = j + 1
                continue
        out.append(ch)
        i += 1
    return "".join(out), store


def _restore_placeholders(text: str, store: List[str]) -> str:
    return re.sub(r"\x00P(\d+)\x00", lambda m: store[int(m.group(1))], text)


def _split_statements(protected: str) -> List[str]:
    """Split protected Verilog into logical lines/tokens, keeping for(...) headers intact."""
    lines: List[str] = []
    buf: List[str] = []
    paren_depth = 0
    i = 0
    n = len(protected)

    def _flush():
        s = " ".join("".join(buf).split()).strip()
        buf.clear()
        if s:
            lines.append(s)

    while i < n:
        ch = protected[i]
        if ch == "\x00":
            j = protected.find("\x00", i + 1)
            if j != -1:
                tok = protected[i:j + 1]
                buf.append(tok)
                i = j + 1
                continue
        if ch == "(":
            paren_depth += 1
            buf.append(ch)
            i += 1
            continue
        if ch == ")":
            paren_depth = max(0, paren_depth - 1)
            buf.append(ch)
            i += 1
            continue
        if ch == "\n":
            # Only flush on newline if at paren_depth == 0
            if paren_depth == 0:
                _flush()
            else:
                buf.append(" ")
            i += 1
            continue
        if ch == ";" and paren_depth == 0:
            buf.append(";")
            _flush()
            i += 1
            continue
        # Check word boundaries for begin / end / endmodule / endcase / ...
        if paren_depth == 0 and (ch.isalpha() or ch == "_"):
            j = i
            while j < n and (protected[j].isalnum() or protected[j] in ("_", "$")):
                j += 1
            word = protected[i:j]
            prev_ok = (i == 0 or not (protected[i - 1].isalnum() or protected[i - 1] in ("_", "$")))
            if prev_ok and word in _BLOCK_OPEN_KEYWORDS:
                if word == "begin":
                    buf.append(" begin")
                    # Optional : label after begin
                    k = j
                    while k < n and protected[k] in (" ", "\t"):
                        k += 1
                    if k < n and protected[k] == ":":
                        k += 1
                        while k < n and protected[k] in (" ", "\t"):
                            k += 1
                        lstart = k
                        while k < n and (protected[k].isalnum() or protected[k] in ("_", "$")):
                            k += 1
                        if k > lstart:
                            buf.append(" : " + protected[lstart:k])
                            j = k
                    _flush()
                    i = j
                    continue
                buf.append(word)
                i = j
                continue
            if prev_ok and word in _BLOCK_CLOSE_KEYWORDS:
                _flush()
                lines.append(word)
                i = j
                continue
        buf.append(ch)
        i += 1

    _flush()
    return lines


def _format_module_header(line: str, indent: int) -> List[str]:
    """Break long single-line module (...) headers into clean multi-line port declarations."""
    if len(line) <= 120 or not line.startswith("module "):
        return [(_INDENT * indent) + line]
    # Find outer (...) before trailing ;
    semi = line.rfind(";")
    if semi == -1:
        return [(_INDENT * indent) + line]
    open_p = line.find("(")
    # Skip parameter list #(...) if present
    hash_pos = line.find("#")
    if hash_pos != -1 and (open_p == -1 or hash_pos < open_p):
        depth = 0
        idx = line.find("(", hash_pos)
        while idx != -1 and idx < semi:
            if line[idx] == "(":
                depth += 1
            elif line[idx] == ")":
                depth -= 1
                if depth == 0:
                    open_p = line.find("(", idx + 1)
                    break
            idx += 1
    close_p = line.rfind(")", 0, semi)
    if open_p == -1 or close_p == -1 or close_p <= open_p:
        return [(_INDENT * indent) + line]

    prefix = line[: open_p + 1].rstrip()
    ports_raw = line[open_p + 1 : close_p].strip()
    if "," not in ports_raw:
        return [(_INDENT * indent) + line]

    # Split ports by top-level commas
    ports: List[str] = []
    cur: List[str] = []
    d = 0
    for ch in ports_raw:
        if ch in "([":
            d += 1
        elif ch in ")]":
            d = max(0, d - 1)
        if ch == "," and d == 0:
            p = " ".join("".join(cur).split()).strip()
            if p:
                ports.append(p)
            cur.clear()
        else:
            cur.append(ch)
    last_p = " ".join("".join(cur).split()).strip()
    if last_p:
        ports.append(last_p)

    if len(ports) <= 1:
        return [(_INDENT * indent) + line]

    res = [(_INDENT * indent) + prefix]
    for idx, p in enumerate(ports):
        comma = "," if idx < len(ports) - 1 else ""
        res.append((_INDENT * (indent + 1)) + p + comma)
    res.append((_INDENT * indent) + ");")
    return res


def format_verilog(src: str) -> str:
    """Format Verilog/SystemVerilog source into clean, idempotent 2-space indented code."""
    if not src or not isinstance(src, str):
        return src
    protected, store = _protect_literals_and_comments(src)
    raw_lines = _split_statements(protected)

    out_lines: List[str] = []
    indent = 0
    for ln in raw_lines:
        # Standalone placeholder (directive or line comment)
        if re.fullmatch(r"\x00P\d+\x00", ln):
            restored = _restore_placeholders(ln, store)
            if restored.startswith("`"):
                out_lines.append(restored)
            else:
                out_lines.append((_INDENT * indent) + restored)
            continue

        # Closing keywords dedent before printing
        first_tok = ln.split()[0] if ln.split() else ""
        if first_tok in _BLOCK_CLOSE_KEYWORDS or first_tok == "end":
            indent = max(0, indent - 1)

        # `else` attached to previous `end`? Keep clean dedent/reindent
        if ln.startswith("module ") and ln.endswith(";"):
            out_lines.extend(_format_module_header(ln, indent))
            indent += 1
            continue

        out_lines.append((_INDENT * indent) + ln)

        if ln.startswith("module "):
            indent += 1
        elif ln.endswith("begin") or re.search(r"\bbegin\s*:\s*[A-Za-z_][A-Za-z0-9_$]*$", ln):
            indent += 1
        elif first_tok in ("case", "casex", "casez", "function", "task", "generate"):
            indent += 1

    joined = "\n".join(out_lines)
    restored_full = _restore_placeholders(joined, store)
    cleaned = "\n".join(line.rstrip() for line in restored_full.splitlines())
    return (cleaned + "\n") if cleaned else ""
