"""
silis/core/mcp/security.py
Remote-only MCP security guardrails: strict AI-provider allowlist, static Tcl/Verilog
sandboxes, workspace jail helpers, CLI argument sanitization, and rate limiting.
All destructive/sandbox restrictions here apply ONLY when remote_mode=True.
"""

import os
import re
import threading
import time
import urllib.parse
from typing import Any, Dict, Iterable, List, Optional, Set


LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})

ALLOWED_AI_HOSTS = frozenset({
    # OpenAI / ChatGPT
    "chatgpt.com",
    "chat.openai.com",
    "platform.openai.com",
    # Anthropic / Claude
    "claude.ai",
    "claude.com",
    # Google / Gemini
    "gemini.google.com",
    "aistudio.google.com",
    "oauth-redirect.googleusercontent.com",
    "oauth-redirect-sandbox.googleusercontent.com",
    "oauth-redirect-test.googleusercontent.com",
    # Perplexity
    "www.perplexity.ai",
    "perplexity.ai",
    "enterprise.perplexity.ai",
    # Mistral
    "chat.mistral.ai",
    "console.mistral.ai",
    "mistral.ai",
    # Cursor
    "www.cursor.com",
    "cursor.com",
    # VS Code / Copilot
    "vscode.dev",
    "insiders.vscode.dev",
    "github.com",
    # Other major AI clients
    "grok.com",
    "x.ai",
    "chat.deepseek.com",
    "windsurf.com",
    "codeium.com",
    "poe.com",
    "www.typingmind.com",
    "replit.com",
    # Local loopback desktop/CLI AI clients
    "localhost",
    "127.0.0.1",
})

_DANGEROUS_TCL_CMDS = (
    "exec", "open", "socket", "load", "unload", "file", "cd", "pwd",
    "glob", "pid", "exit", "eval", "uplevel", "interp", "auto_execok",
)
_TCL_CMD_RX = re.compile(
    r"(?:^|[;\[\{])\s*(?:::\s*)?(" + "|".join(_DANGEROUS_TCL_CMDS) + r")(?:\s|$|\]|\}|;)"
)
_TCL_ENV_RX = re.compile(r"(?:::env\b|\$env\s*\()")

_VERILOG_SYSTEM_RX = re.compile(r"\$system\b")
_VERILOG_DPI_RX = re.compile(r"\b(?:import|export)\s+\"DPI(?:-C)?\"|\bDPI-C\b")
_VERILOG_INCLUDE_RX = re.compile(r"`include\s+[\"<]([^\">]+)[\">]")
_SAFE_CLI_ARG_RX = re.compile(r"^[A-Za-z0-9_./:=+-]+$")


def _normalize_host_set(extra_hosts: Optional[Iterable[str]]) -> Set[str]:
    out: Set[str] = set()
    for h in extra_hosts or []:
        s = (h or "").strip().lower()
        if not s:
            continue
        if "://" in s:
            s = (urllib.parse.urlparse(s).hostname or "").lower()
        else:
            s = s.split(":")[0].strip()
        if s:
            out.add(s)
    return out


def validate_ai_redirect_uri(uri: str, extra_hosts: Optional[Iterable[str]] = None) -> str:
    raw = (uri or "").strip()
    if not raw:
        raise ValueError("Empty redirect_uri is not allowed.")
    parsed = urllib.parse.urlparse(raw)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if not host:
        raise ValueError(f"Invalid redirect_uri '{uri}': missing hostname.")
    allowed = ALLOWED_AI_HOSTS | _normalize_host_set(extra_hosts)
    if host not in allowed:
        raise PermissionError(f"redirect_uri host '{host}' is not in the allowed AI provider list.")
    if host in LOOPBACK_HOSTS:
        if scheme not in ("http", "https"):
            raise ValueError(f"Invalid scheme '{scheme}' for loopback redirect_uri.")
    else:
        if scheme != "https":
            raise PermissionError(f"Non-loopback redirect_uri '{uri}' must use https://.")
        if host == "chatgpt.com" and parsed.path.startswith("/connector/oauth/"):
            if len(parsed.path) <= len("/connector/oauth/") or parsed.query or parsed.fragment:
                raise ValueError(f"Invalid ChatGPT callback-ID redirect_uri '{uri}'.")
    return raw


def validate_ai_origin(
    origin: str,
    tunnel_hosts: Optional[Iterable[str]] = None,
    extra_hosts: Optional[Iterable[str]] = None,
) -> bool:
    raw = (origin or "").strip()
    if not raw:
        return True
    try:
        parsed = urllib.parse.urlparse(raw)
    except Exception:
        return False
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if not host or scheme not in ("http", "https"):
        return False
    if host in LOOPBACK_HOSTS:
        return True
    if scheme != "https":
        return False
    allowed = ALLOWED_AI_HOSTS | _normalize_host_set(tunnel_hosts) | _normalize_host_set(extra_hosts)
    return host in allowed


def validate_remote_tcl(text: str, source: str = "tcl") -> None:
    if not text:
        return
    for lineno, raw_line in enumerate(str(text).splitlines(), start=1):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if "`" in stripped:
            raise PermissionError(f"Remote Tcl sandbox blocked backtick in {source} (line {lineno}).")
        if "|" in stripped:
            raise PermissionError(f"Remote Tcl sandbox blocked shell pipe '|' in {source} (line {lineno}).")
        if _TCL_ENV_RX.search(stripped):
            raise PermissionError(f"Remote Tcl sandbox blocked environment access in {source} (line {lineno}).")
        m = _TCL_CMD_RX.search(stripped)
        if m:
            raise PermissionError(
                f"Remote Tcl sandbox blocked unsafe command '{m.group(1)}' in {source} (line {lineno})."
            )


def validate_remote_hdl(text: str, filename: str = "hdl") -> None:
    if not text:
        return
    if _VERILOG_SYSTEM_RX.search(text):
        raise PermissionError(f"Remote HDL sandbox blocked '$system' call in '{filename}'.")
    if _VERILOG_DPI_RX.search(text):
        raise PermissionError(f"Remote HDL sandbox blocked DPI-C directive in '{filename}'.")
    for m in _VERILOG_INCLUDE_RX.finditer(text):
        inc = m.group(1).strip()
        if os.path.isabs(inc) or ".." in inc.replace("\\", "/").split("/"):
            raise PermissionError(
                f"Remote HDL sandbox blocked unsafe `include '{inc}' in '{filename}'."
            )


def sanitize_cli_args(items: Optional[Iterable[str]], label: str = "arg") -> List[str]:
    out: List[str] = []
    for item in items or []:
        s = str(item)
        if not _SAFE_CLI_ARG_RX.match(s):
            raise PermissionError(f"Remote sandbox rejected unsafe {label} token '{s}'.")
        out.append(s)
    return out


def sanitize_defines(defines: Optional[Dict[str, Any]]) -> Optional[Dict[str, str]]:
    if not defines:
        return defines  # type: ignore[return-value]
    out: Dict[str, str] = {}
    for k, v in defines.items():
        ks = str(k)
        vs = "" if v is None else str(v)
        if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", ks):
            raise PermissionError(f"Remote sandbox rejected unsafe define key '{ks}'.")
        if vs and not _SAFE_CLI_ARG_RX.match(vs):
            raise PermissionError(f"Remote sandbox rejected unsafe define value '{vs}'.")
        out[ks] = vs
    return out


def resolve_remote_workspace_root(custom_root: Optional[str] = None) -> str:
    base = custom_root or os.path.expanduser("~/silis_projects")
    real = os.path.realpath(os.path.expanduser(base))
    os.makedirs(real, exist_ok=True)
    return real


def ensure_inside_remote_workspace(path: str, workspace_root: str) -> str:
    root_real = os.path.realpath(workspace_root)
    target_real = os.path.realpath(os.path.expanduser(path))
    if os.path.commonpath([root_real, target_real]) != root_real:
        raise PermissionError(
            f"Remote workspace jail violation: '{path}' is outside remote workspace root '{root_real}'."
        )
    return target_real


class TokenBucketRateLimiter:
    """Thread-safe token bucket rate limiter (default: 60 req/min, burst 20)."""

    def __init__(self, rate_per_sec: float = 1.0, burst: int = 20):
        self.rate = float(rate_per_sec)
        self.burst = float(burst)
        self._tokens = float(burst)
        self._last = time.monotonic()
        self._lock = threading.Lock()

    def allow(self) -> bool:
        with self._lock:
            now = time.monotonic()
            elapsed = max(0.0, now - self._last)
            self._last = now
            self._tokens = min(self.burst, self._tokens + elapsed * self.rate)
            if self._tokens >= 1.0:
                self._tokens -= 1.0
                return True
            return False
