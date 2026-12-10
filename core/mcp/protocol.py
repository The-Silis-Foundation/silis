"""
silis/core/mcp/protocol.py
Pure Python stdlib MCP Streamable HTTP Server (JSON-RPC 2.0 + SSE notifications)
and optional stdio-to-HTTP bridge for legacy stdio MCP clients.
"""

import os
import sys
import hmac
import json
import time
import uuid
import queue
import urllib.parse
import urllib.request
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple
import threading

try:
    from core.debug_trace import emit_terminal_line as _emit_term_line
except ImportError:
    try:
        from silis.core.debug_trace import emit_terminal_line as _emit_term_line
    except ImportError:
        def _emit_term_line(msg):
            sys.stderr.write(str(msg).rstrip("\n") + "\n")
            sys.stderr.flush()

from .security import (
    ALLOWED_AI_HOSTS,
    TokenBucketRateLimiter,
    validate_ai_origin,
    validate_ai_redirect_uri,
)


MCP_PROTOCOL_VERSION = "2025-03-26"
SUPPORTED_PROTOCOL_VERSIONS = ("2026-07-28", "2025-03-26", "2024-11-05")
MAX_PAYLOAD_BYTES = 16 * 1024 * 1024
SESSION_IDLE_TTL_S = 7200.0
MAX_SESSIONS = 256
_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


class _MCPSession:
    def __init__(self, session_id: str):
        self.session_id = session_id
        self.events: "queue.Queue[Optional[Dict[str, Any]]]" = queue.Queue(maxsize=256)
        self.initialized = False
        self.created_at = time.time()
        self.last_seen = self.created_at

    def push_notification(self, method: str, params: Dict[str, Any]) -> None:
        payload = {"jsonrpc": "2.0", "method": method, "params": params}
        try:
            self.events.put_nowait(payload)
        except queue.Full:
            try:
                self.events.get_nowait()
                self.events.put_nowait(payload)
            except Exception:
                pass

    def close(self) -> None:
        try:
            self.events.put_nowait(None)
        except Exception:
            pass


def _is_local_origin(value: Optional[str], extra_origins: Optional[Set[str]] = None) -> bool:
    if not value:
        return True
    try:
        parsed = urllib.parse.urlparse(value.strip())
    except Exception:
        return False
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower()
    if host in _LOCAL_HOSTS:
        return True
    if extra_origins and f"{scheme}://{host}" in extra_origins:
        return True
    return False


def _is_allowed_host(host_header: Optional[str], extra_hosts: Optional[Set[str]] = None) -> bool:
    if not host_header:
        return True
    try:
        parsed = urllib.parse.urlparse(f"http://{host_header.strip()}")
        host = (parsed.hostname or "").lower()
    except Exception:
        return False
    allowed = _LOCAL_HOSTS if not extra_hosts else (_LOCAL_HOSTS | extra_hosts)
    return host in allowed


class SilisMCPServer:
    """
    Threaded Streamable HTTP MCP server bound strictly to 127.0.0.1:<port>.
    """

    def __init__(
        self,
        context: Any,
        port: int = 8765,
        token: Optional[str] = None,
        server_name: str = "silis-eda-mcp",
        server_version: str = "2.1.0",
        oauth_provider: Optional[Any] = None,
        tunnel_host: Optional[str] = None,
        remote_mode: bool = False,
        mcp_path: str = "/mcp",
    ):
        self.context = context
        self.host = "127.0.0.1"
        self.port = int(port)
        self.token = token
        self.oauth_provider = oauth_provider
        self.mcp_path = (getattr(oauth_provider, "mcp_path", None) if oauth_provider else None) or mcp_path or "/mcp"
        self.server_name = server_name
        self.server_version = server_version
        self.remote_mode = bool(remote_mode or tunnel_host or getattr(context, "remote_mode", False))
        self._sessions: Dict[str, _MCPSession] = {}
        self._deleted_sessions: Set[str] = set()
        self._sess_lock = threading.RLock()
        self._allowed_hosts: Set[str] = set()
        self._allowed_origins: Set[str] = set()
        self._extra_ai_hosts: Set[str] = set()
        self._rate_limiter = TokenBucketRateLimiter(rate_per_sec=1.0, burst=20)
        self._httpd: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        if tunnel_host:
            self.enable_tunnel_host(tunnel_host)

        if hasattr(self.context, "set_notifier"):
            self.context.set_notifier(self.broadcast_notification)

    def reroll_mcp_endpoint(self) -> Dict[str, Any]:
        if self.oauth_provider is not None and hasattr(self.oauth_provider, "reroll_mcp_endpoint"):
            res = self.oauth_provider.reroll_mcp_endpoint()
            self.mcp_path = res["mcp_path"]
            return res
        import secrets as _sec
        self.mcp_path = f"/mcp-{_sec.token_hex(2)}"
        return {"mcp_path": self.mcp_path}

    def enable_tunnel_host(
        self,
        tunnel_host: str,
        extra_allowed_hosts: Optional[Iterable[str]] = None,
    ) -> None:
        self.remote_mode = True
        for eh in extra_allowed_hosts or []:
            s = (eh or "").strip().lower()
            if s:
                self._extra_ai_hosts.add(s)
                self._allowed_origins.add(f"https://{s}")
        h = (tunnel_host or "").lower().strip()
        if h:
            self._allowed_hosts.add(h)
            self._allowed_origins.add(f"https://{h}")
        for ah in ALLOWED_AI_HOSTS:
            if ah not in _LOCAL_HOSTS:
                self._allowed_origins.add(f"https://{ah}")

    def broadcast_notification(self, method: str, params: Dict[str, Any]) -> None:
        with self._sess_lock:
            sessions = list(self._sessions.values())
        for s in sessions:
            s.push_notification(method, params)

    def _evict_sessions_locked(self, now: Optional[float] = None) -> None:
        now_t = now if now is not None else time.time()
        expired = [k for k, s in self._sessions.items() if (now_t - s.last_seen) > SESSION_IDLE_TTL_S]
        for k in expired:
            sess = self._sessions.pop(k, None)
            if sess:
                sess.close()
        if len(self._sessions) > MAX_SESSIONS:
            by_age = sorted(self._sessions.items(), key=lambda kv: kv[1].last_seen)
            for k, sess in by_age[: len(self._sessions) - MAX_SESSIONS]:
                self._sessions.pop(k, None)
                sess.close()

    def _remote_log(self, msg: str) -> None:
        if self.remote_mode or getattr(self.context, "remote_mode", False):
            _emit_term_line(f"[REMOTE-MCP] {msg}")

    def _get_session(
        self,
        sid: Optional[str],
        allow_create: bool = True,
        force_new: bool = False,
        allow_rehydrate: bool = False,
    ) -> Optional[_MCPSession]:
        now_t = time.time()
        with self._sess_lock:
            self._evict_sessions_locked(now_t)
            if sid and not force_new:
                sess = self._sessions.get(sid)
                if sess is not None:
                    sess.last_seen = now_t
                    return sess
                if not allow_rehydrate or sid in self._deleted_sessions:
                    return None
            if not allow_create and not force_new and not allow_rehydrate:
                return None
            new_id = uuid.uuid4().hex
            s = _MCPSession(new_id)
            self._sessions[new_id] = s
            return s

    def _dispatch_rpc(self, msg: Dict[str, Any], session: _MCPSession) -> Optional[Dict[str, Any]]:
        has_id = "id" in msg
        rpc_id = msg.get("id")
        method = msg.get("method", "")
        params = msg.get("params") or {}

        # JSON-RPC Notification (omitted id); explicit "id": null is a Request (Invalid Request)
        if not has_id:
            if method == "notifications/initialized":
                session.initialized = True
            return None
        if rpc_id is None:
            return {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32600, "message": "Invalid Request: 'id' must not be null"},
            }

        try:
            if method == "initialize":
                req_ver = params.get("protocolVersion")
                neg_ver = req_ver if req_ver in SUPPORTED_PROTOCOL_VERSIONS else MCP_PROTOCOL_VERSION
                result = {
                    "protocolVersion": neg_ver,
                    "capabilities": {
                        "tools": {"listChanged": False},
                        "resources": {"subscribe": False, "listChanged": False},
                        "prompts": {"listChanged": False},
                    },
                    "serverInfo": {
                        "name": self.server_name,
                        "version": self.server_version,
                    },
                    "instructions": (
                        "Silis Live EDA MCP Server (10 Canonical Tools). Canonical flow: "
                        "(1) project(action='create'|'open') -> rtl(action='define_rtl'|'define_tb') + constraints(action='define_sdc'|'write_upf') "
                        "-> rtl(action='lint'|'simulate'|'probe_waves') -> flow(action='run', steps=['synth']) & wait via flow(action='status'|'wait'). "
                        "(2) debug(action='scan_log', stage='synth') + debug(action='arch_audit') + eda(action='enquire_core_budget'). "
                        "Note: generated OpenRAM macro stubs are ALREADY created & registered in rtl/ — instantiate directly without duplicating. "
                        "(3) fps(action='auto_plan'|'declare', ...) -> flow(action='run', steps=['fps','place','cts','route','fill','gds']), checking debug(action='scan_log') between stages. "
                        "(4) Verify via flow(action='drc_verify') + debug(action='def_verify_all') + debug(action='qor', kind='signoff_summary') + gui(action='snapshot'). "
                        "(5) Every project has an auto-maintained Git history (one commit per MCP source change, auto pass/<stage>-<N> tags); inspect or roll back safely via project(action='git_status'|'git_log'|'git_diff'|'git_restore'|'git_checkpoint'). "
                        + ("Use execute_sdk_python (returns `stdout` and `result`) for any extra SDK call." if os.environ.get("SILIS_MCP_ALLOW_EXEC", "0") == "1" else "")
                    ),
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": self.context.list_tools()}
            elif method == "tools/call":
                tname = params.get("name", "")
                targs = params.get("arguments") or {}
                result = self.context.call_tool(tname, targs)
                if self.remote_mode or getattr(self.context, "remote_mode", False):
                    act = targs.get("action") if isinstance(targs, dict) else None
                    ok_flag = not bool(isinstance(result, dict) and result.get("isError"))
                    ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                    _emit_term_line(f"[REMOTE-MCP] {ts} tool={tname} action={act} ok={ok_flag}")
                    sys.stderr.flush()
            elif method == "resources/list":
                result = {"resources": self.context.list_resources()}
            elif method == "resources/read":
                uri = params.get("uri", "")
                result = {"contents": [self.context.read_resource(uri)]}
            elif method == "prompts/list":
                result = {"prompts": self.context.list_prompts()}
            elif method == "prompts/get":
                pname = params.get("name", "")
                pargs = params.get("arguments") or {}
                result = self.context.get_prompt(pname, pargs)
            else:
                return {
                    "jsonrpc": "2.0",
                    "id": rpc_id,
                    "error": {"code": -32601, "message": f"Method not found: {method}"},
                }
            return {"jsonrpc": "2.0", "id": rpc_id, "result": result}
        except KeyError as exc:
            return {
                "jsonrpc": "2.0",
                "id": rpc_id,
                "error": {"code": -32602, "message": str(exc)},
            }
        except Exception as exc:
            from .jobs import decode_eda_error
            self._remote_log(f"POST rpc_error method={method} -> -32603 ({type(exc).__name__})")
            return {
                "jsonrpc": "2.0",
                "id": rpc_id,
                "error": {"code": -32603, "message": f"{type(exc).__name__}: {exc}", "data": decode_eda_error(str(exc))},
            }

    def start(self) -> int:
        mcp_srv = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:
                return

            def _cors_headers(self) -> None:
                origin = self.headers.get("Origin")
                ok_orig = (
                    validate_ai_origin(origin, tunnel_hosts=mcp_srv._allowed_hosts, extra_hosts=mcp_srv._extra_ai_hosts)
                    if (mcp_srv.remote_mode or mcp_srv._allowed_hosts)
                    else _is_local_origin(origin, mcp_srv._allowed_origins)
                )
                if origin and ok_orig:
                    self.send_header("Access-Control-Allow-Origin", origin)
                    self.send_header("Vary", "Origin")
                    self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
                    self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, Mcp-Session-Id, Accept")
                    self.send_header("Access-Control-Expose-Headers", "Mcp-Session-Id")

            def _check_security(self, require_auth: bool = True) -> bool:
                req_path = urllib.parse.urlparse(self.path).path
                origin = self.headers.get("Origin")
                if origin:
                    ok_orig = (
                        validate_ai_origin(origin, tunnel_hosts=mcp_srv._allowed_hosts, extra_hosts=mcp_srv._extra_ai_hosts)
                        if (mcp_srv.remote_mode or mcp_srv._allowed_hosts)
                        else _is_local_origin(origin, mcp_srv._allowed_origins)
                    )
                    if not ok_orig:
                        _emit_term_line(f"[REMOTE-MCP] {self.command} {req_path} -> 403 (forbidden_origin)")
                        self._send_json(403, {"jsonrpc": "2.0", "id": None, "error": {"code": -32003, "message": "Forbidden cross-origin request"}})
                        return False
                host_hdr = self.headers.get("Host")
                if host_hdr and not _is_allowed_host(host_hdr, mcp_srv._allowed_hosts):
                    _emit_term_line(f"[REMOTE-MCP] {self.command} {req_path} -> 403 (forbidden_host)")
                    self._send_json(403, {"jsonrpc": "2.0", "id": None, "error": {"code": -32003, "message": "Forbidden Host header"}})
                    return False
                if require_auth and (mcp_srv.token or mcp_srv.oauth_provider):
                    auth = self.headers.get("Authorization", "")
                    ok_static = bool(mcp_srv.token and hmac.compare_digest(auth.encode("utf-8"), f"Bearer {mcp_srv.token}".encode("utf-8")))
                    if mcp_srv.oauth_provider:
                        if hasattr(mcp_srv.oauth_provider, "verify_bearer_token_reason"):
                            ok_oauth, auth_reason = mcp_srv.oauth_provider.verify_bearer_token_reason(auth)
                        else:
                            ok_oauth = bool(mcp_srv.oauth_provider.verify_bearer_token(auth))
                            auth_reason = "invalid_token" if not ok_oauth else "ok"
                    else:
                        ok_oauth = False
                        auth_reason = "missing_oauth_provider"
                    if not (ok_static or ok_oauth):
                        _emit_term_line(f"[REMOTE-MCP] {self.command} {req_path} -> 401 (unauthorized: {auth_reason})")
                        hdrs: Dict[str, str] = {}
                        if mcp_srv.oauth_provider:
                            hdrs["WWW-Authenticate"] = f'Bearer resource_metadata="{mcp_srv.oauth_provider.issuer}/.well-known/oauth-protected-resource{mcp_srv.mcp_path}"'
                        self._send_json(401, {"jsonrpc": "2.0", "id": None, "error": {"code": -32001, "message": "Unauthorized"}}, headers=hdrs)
                        return False
                if require_auth and mcp_srv.remote_mode:
                    if not mcp_srv._rate_limiter.allow():
                        _emit_term_line(f"[REMOTE-MCP] {self.command} {req_path} -> 429 (rate_limited)")
                        self._send_json(429, {"jsonrpc": "2.0", "id": None, "error": {"code": -32029, "message": "Rate limit exceeded (60 req/min, burst 20)."}})
                        return False
                return True

            def _read_request_body(self) -> Tuple[Optional[bytes], Optional[Tuple[int, str]]]:
                te = (self.headers.get("Transfer-Encoding") or "").lower()
                if "chunked" in te:
                    chunks: List[bytes] = []
                    total = 0
                    while True:
                        size_line = self.rfile.readline(4096)
                        if not size_line:
                            return None, (400, "Incomplete chunked body")
                        size_str = size_line.split(b";", 1)[0].strip()
                        try:
                            chunk_len = int(size_str, 16)
                        except ValueError:
                            return None, (400, "Invalid chunk size")
                        if chunk_len < 0:
                            return None, (400, "Negative chunk size")
                        if chunk_len == 0:
                            # Consume trailing headers until blank line
                            while True:
                                tr = self.rfile.readline(4096)
                                if not tr or tr in (b"\r\n", b"\n"):
                                    break
                            break
                        total += chunk_len
                        if total > MAX_PAYLOAD_BYTES:
                            return None, (413, "Payload Too Large")
                        data = self.rfile.read(chunk_len)
                        if len(data) != chunk_len:
                            return None, (400, "Truncated chunk data")
                        chunks.append(data)
                        crlf = self.rfile.read(2)
                        if crlf not in (b"\r\n", b"\n\r", b"\n"):
                            if crlf and not crlf.endswith(b"\n"):
                                return None, (400, "Missing chunk CRLF")
                    return b"".join(chunks), None

                raw_len = self.headers.get("Content-Length", "0") or "0"
                try:
                    length = int(raw_len)
                except ValueError:
                    return None, (400, "Invalid Content-Length")
                if length < 0:
                    return None, (400, "Negative Content-Length")
                if length > MAX_PAYLOAD_BYTES:
                    return None, (413, "Payload Too Large")
                return (self.rfile.read(length) if length > 0 else b""), None

            def _send_json(self, code: int, body: Any, headers: Optional[Dict[str, str]] = None, send_body: bool = True) -> None:
                raw = json.dumps(body, default=str).encode("utf-8") if body is not None else b""
                try:
                    self.send_response(code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("X-Accel-Buffering", "no")
                    self._cors_headers()
                    if headers:
                        for k, v in headers.items():
                            self.send_header(k, v)
                    self.end_headers()
                    if raw and send_body:
                        self.wfile.write(raw)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError) as exc:
                    req_path = urllib.parse.urlparse(self.path).path
                    mcp_srv._remote_log(f"{self.command} {req_path} -> client_disconnected ({type(exc).__name__})")
                    return

            def _send_html(self, code: int, html_body: str, send_body: bool = True) -> None:
                raw = html_body.encode("utf-8")
                try:
                    self.send_response(code)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(raw)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    if raw and send_body:
                        self.wfile.write(raw)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError) as exc:
                    req_path = urllib.parse.urlparse(self.path).path
                    mcp_srv._remote_log(f"{self.command} {req_path} -> client_disconnected ({type(exc).__name__})")
                    return

            def do_OPTIONS(self) -> None:
                if not self._check_security(require_auth=False):
                    return
                self.send_response(204)
                self.send_header("Allow", "GET, HEAD, POST, DELETE, OPTIONS")
                self._cors_headers()
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_HEAD(self) -> None:
                self._handle_get_or_head(send_body=False)

            def do_GET(self) -> None:
                self._handle_get_or_head(send_body=True)

            def _handle_get_or_head(self, send_body: bool = True) -> None:
                method_lbl = "GET" if send_body else "HEAD"
                parsed = urllib.parse.urlparse(self.path)
                path = parsed.path
                if (path == "/.well-known/oauth-protected-resource" or path.startswith("/.well-known/oauth-protected-resource/")) and mcp_srv.oauth_provider:
                    if not self._check_security(require_auth=False):
                        return
                    _emit_term_line(f"[REMOTE-MCP] {method_lbl} {path} -> 200")
                    self._send_json(200, mcp_srv.oauth_provider.protected_resource_metadata(), send_body=send_body)
                    return
                if (
                    path in ("/.well-known/oauth-authorization-server", "/.well-known/openid-configuration")
                    or path.startswith("/.well-known/oauth-authorization-server/")
                    or path.startswith("/.well-known/openid-configuration/")
                ) and mcp_srv.oauth_provider:
                    if not self._check_security(require_auth=False):
                        return
                    _emit_term_line(f"[REMOTE-MCP] {method_lbl} {path} -> 200")
                    self._send_json(200, mcp_srv.oauth_provider.authorization_server_metadata(), send_body=send_body)
                    return
                if path == "/oauth/authorize" and mcp_srv.oauth_provider:
                    if not self._check_security(require_auth=False):
                        return
                    q = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}
                    redir = q.get("redirect_uri", "")
                    if redir:
                        try:
                            validate_ai_redirect_uri(redir, extra_hosts=mcp_srv.oauth_provider.allowed_ai_hosts)
                        except Exception as exc:
                            _emit_term_line(f"[REMOTE-MCP] {method_lbl} /oauth/authorize -> 400: {exc}")
                            self._send_html(400, mcp_srv.oauth_provider.render_authorize_page(q, str(exc)), send_body=send_body)
                            return
                    _emit_term_line(f"[REMOTE-MCP] {method_lbl} /oauth/authorize -> 200")
                    self._send_html(200, mcp_srv.oauth_provider.render_authorize_page(q), send_body=send_body)
                    return

                if not self._check_security():
                    return
                if path == "/health":
                    _emit_term_line(f"[REMOTE-MCP] {method_lbl} /health -> 200")
                    self._send_json(200, {"status": "ok", "server": mcp_srv.server_name, "port": mcp_srv.port}, send_body=send_body)
                    return
                if not (path == mcp_srv.mcp_path or path.startswith(mcp_srv.mcp_path + "/")):
                    _emit_term_line(f"[REMOTE-MCP] {method_lbl} {path} -> 404")
                    self._send_json(404, {"jsonrpc": "2.0", "id": None, "error": {"code": -32004, "message": "Not Found"}}, send_body=send_body)
                    return
                if not send_body:
                    _emit_term_line(f"[REMOTE-MCP] HEAD {path} -> 200")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return

                sid = self.headers.get("Mcp-Session-Id")
                sid8 = (sid or "-")[:8]
                session = mcp_srv._get_session(
                    sid,
                    allow_create=(sid is None),
                    allow_rehydrate=bool(sid and mcp_srv.remote_mode),
                )
                if session is None:
                    mcp_srv._remote_log(f"GET {path} sid={sid8} -> 404 (session_not_found)")
                    self._send_json(404, {"jsonrpc": "2.0", "id": None, "error": {"code": -32004, "message": "Session not found or terminated"}})
                    return
                new_sid8 = session.session_id[:8]
                mcp_srv._remote_log(f"GET {path} sid={new_sid8} -> 200 (sse_open)")
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.send_header("Mcp-Session-Id", session.session_id)
                self.end_headers()
                close_reason = "session_closed"
                try:
                    self.wfile.write(b": connected\n\n")
                    self.wfile.flush()
                    while True:
                        try:
                            evt = session.events.get(timeout=8.0)
                        except queue.Empty:
                            self.wfile.write(b": keepalive\n\n")
                            self.wfile.flush()
                            continue
                        if evt is None:
                            close_reason = "session_closed"
                            break
                        data = f"event: message\ndata: {json.dumps(evt, default=str)}\n\n".encode("utf-8")
                        self.wfile.write(data)
                        self.wfile.flush()
                except Exception:
                    close_reason = "client_disconnect"
                mcp_srv._remote_log(f"GET {path} sid={new_sid8} -> sse_closed ({close_reason})")

            def do_DELETE(self) -> None:
                if not self._check_security():
                    return
                del_path = urllib.parse.urlparse(self.path).path
                sid = self.headers.get("Mcp-Session-Id")
                sid8 = (sid or "-")[:8]
                if not (del_path == mcp_srv.mcp_path or del_path.startswith(mcp_srv.mcp_path + "/")):
                    mcp_srv._remote_log(f"DELETE {del_path} sid={sid8} -> 404 (unknown_path)")
                    self._send_json(404, {"jsonrpc": "2.0", "id": None, "error": {"code": -32004, "message": "Not Found"}})
                    return
                if not sid:
                    mcp_srv._remote_log(f"DELETE {del_path} sid={sid8} -> 404 (missing_sid)")
                    self._send_json(404, {"jsonrpc": "2.0", "id": None, "error": {"code": -32004, "message": "Missing Mcp-Session-Id"}})
                    return
                with mcp_srv._sess_lock:
                    sess = mcp_srv._sessions.pop(sid, None)
                    mcp_srv._deleted_sessions.add(sid)
                if sess is None:
                    mcp_srv._remote_log(f"DELETE {del_path} sid={sid8} -> 404 (session_not_found)")
                    self._send_json(404, {"jsonrpc": "2.0", "id": None, "error": {"code": -32004, "message": "Session not found"}})
                    return
                sess.close()
                mcp_srv._remote_log(f"DELETE {del_path} sid={sid8} -> 204 (deleted)")
                self.send_response(204)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_POST(self) -> None:
                parsed = urllib.parse.urlparse(self.path)
                path = parsed.path

                if path in ("/oauth/register", "/oauth/authorize", "/oauth/token", "/oauth/revoke") and mcp_srv.oauth_provider:
                    if not self._check_security(require_auth=False):
                        return
                    body_bytes, body_err = self._read_request_body()
                    if body_err is not None or body_bytes is None:
                        err_code, err_desc = body_err or (400, "invalid_request")
                        _emit_term_line(f"[REMOTE-MCP] POST {path} -> {err_code} ({err_desc})")
                        self._send_json(err_code, {"error": "invalid_request", "error_description": err_desc})
                        return
                    if path == "/oauth/register":
                        try:
                            reg_in = json.loads(body_bytes.decode("utf-8") or "{}")
                            reg_out = mcp_srv.oauth_provider.register_client(reg_in)
                            _emit_term_line(f"[REMOTE-MCP] POST /oauth/register -> 201 (client_id={reg_out.get('client_id')})")
                            self._send_json(201, reg_out)
                        except Exception as exc:
                            _emit_term_line(f"[REMOTE-MCP] /oauth/register rejected (400): {exc}")
                            self._send_json(400, {"error": "invalid_client_metadata", "error_description": str(exc)})
                        return
                    ctype = (self.headers.get("Content-Type") or "").lower()
                    if "application/json" in ctype:
                        try:
                            form = {str(k): str(v) for k, v in json.loads(body_bytes.decode("utf-8") or "{}").items()}
                        except Exception:
                            form = {}
                    else:
                        form = {k: v[0] for k, v in urllib.parse.parse_qs(body_bytes.decode("utf-8", errors="replace")).items()}
                    if path == "/oauth/authorize":
                        code_st, html_out, redir_loc = mcp_srv.oauth_provider.handle_authorize_post(form)
                        _emit_term_line(f"[REMOTE-MCP] POST /oauth/authorize -> {code_st}")
                        if code_st == 302 and redir_loc:
                            self.send_response(302)
                            self.send_header("Location", redir_loc)
                            self.send_header("Content-Length", "0")
                            self.end_headers()
                        else:
                            self._send_html(code_st, html_out)
                        return
                    auth_hdr = self.headers.get("Authorization", "")
                    if path == "/oauth/token":
                        st_code, tok_body = mcp_srv.oauth_provider.exchange_token(form, auth_header=auth_hdr)
                        if st_code >= 400:
                            _emit_term_line(f"[REMOTE-MCP] /oauth/token rejected ({st_code}): {tok_body.get('error')}: {tok_body.get('error_description', '')}")
                        else:
                            _emit_term_line(f"[REMOTE-MCP] POST /oauth/token -> {st_code}")
                        self._send_json(st_code, tok_body)
                        return
                    if path == "/oauth/revoke":
                        st_code, rev_body = mcp_srv.oauth_provider.revoke_token(form, auth_header=auth_hdr)
                        _emit_term_line(f"[REMOTE-MCP] POST /oauth/revoke -> {st_code}")
                        self._send_json(st_code, rev_body)
                        return

                if not self._check_security():
                    return
                if not (path == mcp_srv.mcp_path or path.startswith(mcp_srv.mcp_path + "/")):
                    sid8 = (self.headers.get("Mcp-Session-Id") or "-")[:8]
                    mcp_srv._remote_log(f"POST {path} sid={sid8} -> 404 (unknown_path)")
                    self._send_json(404, {"jsonrpc": "2.0", "id": None, "error": {"code": -32004, "message": "Not Found"}})
                    return

                raw, body_err = self._read_request_body()
                if body_err is not None or raw is None:
                    err_code, err_msg = body_err or (400, "Invalid request body")
                    mcp_srv._remote_log(f"POST {path} -> {err_code} ({err_msg})")
                    self._send_json(err_code, {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": err_msg}})
                    return
                if not raw:
                    raw = b"{}"
                try:
                    payload = json.loads(raw.decode("utf-8"))
                except Exception as exc:
                    sid8 = (self.headers.get("Mcp-Session-Id") or "-")[:8]
                    mcp_srv._remote_log(f"POST {path} sid={sid8} -> 400 (invalid_json: {exc})")
                    self._send_json(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}})
                    return

                rpc_method = payload.get("method", "") if isinstance(payload, dict) else ("batch" if isinstance(payload, list) else "")
                is_init = isinstance(payload, dict) and rpc_method == "initialize"
                sid = self.headers.get("Mcp-Session-Id")
                sid8 = (sid or "-")[:8]
                session = mcp_srv._get_session(
                    sid,
                    allow_create=(sid is None or is_init),
                    force_new=is_init,
                    allow_rehydrate=bool(sid and mcp_srv.remote_mode and not is_init),
                )
                if session is None:
                    mcp_srv._remote_log(f"POST {path} method={rpc_method or '-'} sid={sid8} -> 404 (session_not_found)")
                    self._send_json(404, {"jsonrpc": "2.0", "id": None, "error": {"code": -32004, "message": "Session not found or terminated"}})
                    return
                if is_init:
                    mcp_srv._remote_log(f"POST {path} initialize sid={session.session_id[:8]} -> 200")
                elif sid and session.session_id != sid:
                    mcp_srv._remote_log(f"POST {path} method={rpc_method or '-'} sid={sid8} -> rehydrated sid={session.session_id[:8]}")
                resp_headers = {"Mcp-Session-Id": session.session_id}

                if isinstance(payload, list):
                    if not payload:
                        mcp_srv._remote_log(f"POST {path} sid={session.session_id[:8]} -> 400 (empty_batch)")
                        self._send_json(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request: empty batch"}})
                        return
                    responses = []
                    for item in payload:
                        if isinstance(item, dict):
                            r = mcp_srv._dispatch_rpc(item, session)
                            if r is not None:
                                responses.append(r)
                        else:
                            responses.append({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}})
                    if not responses:
                        self.send_response(202)
                        for k, v in resp_headers.items():
                            self.send_header(k, v)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    self._send_json(200, responses, headers=resp_headers)
                elif isinstance(payload, dict):
                    r = mcp_srv._dispatch_rpc(payload, session)
                    if r is None:
                        self.send_response(202)
                        for k, v in resp_headers.items():
                            self.send_header(k, v)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    self._send_json(200, r, headers=resp_headers)
                else:
                    mcp_srv._remote_log(f"POST {path} sid={session.session_id[:8]} -> 400 (invalid_request)")
                    self._send_json(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}})

        class _ReusableHTTPServer(ThreadingHTTPServer):
            allow_reuse_address = True
            daemon_threads = True

        self._httpd = _ReusableHTTPServer((self.host, self.port), Handler)
        self.port = int(self._httpd.server_address[1])
        self._thread = threading.Thread(target=self._httpd.serve_forever, name=f"silis_mcp_{self.port}", daemon=True)
        self._thread.start()
        return self.port

    def stop(self) -> None:
        with self._sess_lock:
            for s in self._sessions.values():
                s.close()
            self._sessions.clear()
        if self._httpd is not None:
            try:
                self._httpd.shutdown()
                self._httpd.server_close()
            except Exception:
                pass
            self._httpd = None


def start_mcp_server(context: Any, port: int = 8765, token: Optional[str] = None) -> SilisMCPServer:
    """Starts SilisMCPServer on 127.0.0.1:<port> and returns the running instance."""
    srv = SilisMCPServer(context=context, port=port, token=token)
    srv.start()
    return srv


def run_stdio_bridge(target_url: str, token: Optional[str] = None) -> int:
    """
    Lightweight stdio-to-HTTP MCP relay reading line-delimited JSON-RPC from stdin
    and forwarding to a live `silis -mcp -p <port>` endpoint.
    """
    url = target_url.rstrip("/")
    if not url.endswith("/mcp"):
        url = url + "/mcp"
    session_id: Optional[str] = None

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if session_id:
            headers["Mcp-Session-Id"] = session_id
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(url, data=line.encode("utf-8"), headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=300) as resp:
                if resp.headers.get("Mcp-Session-Id"):
                    session_id = resp.headers.get("Mcp-Session-Id")
                body = resp.read().decode("utf-8").strip()
                if body:
                    sys.stdout.write(body + "\n")
                    sys.stdout.flush()
        except urllib.error.HTTPError as he:
            err_body = he.read().decode("utf-8", errors="replace")
            if err_body:
                sys.stdout.write(err_body + "\n")
                sys.stdout.flush()
        except Exception as exc:
            try:
                req_obj = json.loads(line)
                rid = req_obj.get("id")
            except Exception:
                rid = None
            if rid is not None:
                err_resp = {"jsonrpc": "2.0", "id": rid, "error": {"code": -32603, "message": str(exc)}}
                sys.stdout.write(json.dumps(err_resp) + "\n")
                sys.stdout.flush()
    return 0
