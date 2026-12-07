"""
silis/core/mcp/oauth.py
Hardened local OAuth 2.1 + PKCE (S256) + Dynamic Client Registration (RFC 7591 / 8414 / 9728 / 8707 / 9207)
with 8-char pairing code, CSRF protection, AI-provider allowlist, and GNU AGPLv3 risk confirmation.
"""

import base64
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import sys
import threading
import time
import urllib.parse
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .security import validate_ai_redirect_uri


_PAIRING_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # Unambiguous uppercase alphanumeric
_PIN_TTL_S = 600.0          # 10 minutes
_LOCKOUT_TTL_S = 300.0      # 5 minutes
_TOKEN_TTL_S = 86400.0      # 24 hours
_REFRESH_TTL_S = 2592000.0  # 30 days
_SILIS_REPO_URL = "https://github.com/The-Silis-Foundation/silis"


def default_oauth_state_path(state_path: Optional[str] = None) -> str:
    if state_path:
        return os.path.abspath(os.path.expanduser(state_path))
    silis_home = os.environ.get("SILIS_HOME", "").strip()
    base = os.path.abspath(os.path.expanduser(silis_home)) if silis_home else os.path.expanduser("~/.silis")
    return os.path.join(base, "mcp_oauth_state.json")


def _sha256_hex(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _atomic_write_oauth_state(path: str, payload: Dict[str, Any]) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def create_static_oauth_client(
    client_name: str = "manual-ai-client",
    redirect_uris: Optional[List[str]] = None,
    state_path: Optional[str] = None,
    allowed_ai_hosts: Optional[Iterable[str]] = None,
) -> Dict[str, Any]:
    """Provisions a persistent static confidential OAuth 2.1 client (stores ONLY sha256(client_secret))."""
    validated_redirects: List[str] = []
    for u in (redirect_uris or []):
        validated_redirects.append(validate_ai_redirect_uri(str(u), extra_hosts=allowed_ai_hosts))

    cid = f"silis_client_{secrets.token_hex(8)}"
    csecret = f"silis_sec_{secrets.token_urlsafe(24)}"
    rec: Dict[str, Any] = {
        "client_id": cid,
        "client_name": str(client_name or "manual-ai-client")[:120],
        "client_secret_hash": _sha256_hex(csecret),
        "token_endpoint_auth_method": "client_secret_any",
        "static": True,
        "issuer": "*",
        "redirect_uris": validated_redirects,
        "allow_ai_hosts": len(validated_redirects) == 0,
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "created_at": time.time(),
    }
    path = default_oauth_state_path(state_path)
    data: Dict[str, Any] = {"schema_version": 1, "clients": {}, "access_tokens": {}, "refresh_tokens": {}}
    if os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                data.update(loaded)
        except Exception:
            pass
    if not isinstance(data.get("clients"), dict):
        data["clients"] = {}
    data["clients"][cid] = rec
    _atomic_write_oauth_state(path, data)
    return {
        "client_id": cid,
        "client_secret": csecret,
        "client_name": rec["client_name"],
        "redirect_uris": validated_redirects,
        "allow_ai_hosts": rec["allow_ai_hosts"],
        "static": True,
        "state_path": path,
    }


def list_oauth_clients(state_path: Optional[str] = None) -> List[Dict[str, Any]]:
    path = default_oauth_state_path(state_path)
    if not os.path.isfile(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        clients = data.get("clients") or {}
        if isinstance(clients, dict):
            return list(clients.values())
    except Exception:
        pass
    return []


def revoke_oauth_clients(state_path: Optional[str] = None) -> int:
    path = default_oauth_state_path(state_path)
    count = len(list_oauth_clients(path))
    if os.path.isfile(path):
        os.remove(path)
    return count


def _generate_pairing_code() -> Tuple[str, str]:
    raw = "".join(secrets.choice(_PAIRING_ALPHABET) for _ in range(8))
    return raw, f"{raw[:4]}-{raw[4:]}"


def _normalize_code(raw: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "", raw or "").upper()


_GOOGLE_OAUTH_REDIRECT_HOSTS = frozenset({
    "oauth-redirect.googleusercontent.com",
    "oauth-redirect-sandbox.googleusercontent.com",
    "oauth-redirect-test.googleusercontent.com",
})


class LocalOAuth2Provider:
    def __init__(
        self,
        issuer: str,
        pin: Optional[str] = None,
        allowed_ai_hosts: Optional[Iterable[str]] = None,
        state_path: Optional[str] = None,
    ):
        self.issuer = issuer.rstrip("/")
        self.mcp_path = "/mcp"
        self.expected_resource = f"{self.issuer}{self.mcp_path}"
        self.allowed_ai_hosts = list(allowed_ai_hosts or [])
        self.state_path = default_oauth_state_path(state_path)

        norm_pin = _normalize_code(pin or "")
        if len(norm_pin) >= 6:
            self.pin_digits = norm_pin
            self.pin_display = (
                f"{norm_pin[:4]}-{norm_pin[4:]}" if len(norm_pin) == 8 else f"{norm_pin[:3]}-{norm_pin[3:]}"
            )
        else:
            self.pin_digits, self.pin_display = _generate_pairing_code()

        self._lock = threading.RLock()
        self._pin_issued_at = time.time()
        self._pin_used = False
        self._lockout_until = 0.0
        self._failed_count = 0

        self._clients: Dict[str, Dict[str, Any]] = {}
        self._csrf_tokens: Dict[str, float] = {}
        self._codes: Dict[str, Dict[str, Any]] = {}
        self._tokens: Dict[str, Dict[str, Any]] = {}          # sha256(access_token) -> metadata
        self._refresh_tokens: Dict[str, Dict[str, Any]] = {}  # sha256(refresh_token) -> metadata
        self._other_state: Dict[str, Dict[str, Dict[str, Any]]] = {
            "clients": {},
            "access_tokens": {},
            "refresh_tokens": {},
        }
        self._load_state()

    def _load_state(self) -> None:
        if not os.path.isfile(self.state_path):
            return
        try:
            with open(self.state_path, "r", encoding="utf-8") as f:
                raw = json.load(f)
        except Exception:
            return
        if not isinstance(raw, dict):
            return
        saved_mcp_path = raw.get("mcp_path")
        if isinstance(saved_mcp_path, str) and re.match(r"^/mcp(?:-[0-9a-f]{4})?$", saved_mcp_path):
            self.mcp_path = saved_mcp_path
            self.expected_resource = f"{self.issuer}{self.mcp_path}"
        now = time.time()
        pruned = False
        restored_clients = 0
        for cid, rec in (raw.get("clients") or {}).items():
            if not isinstance(rec, dict):
                continue
            if rec.get("issuer") in (self.issuer, "*"):
                self._clients[cid] = rec
                restored_clients += 1
            else:
                self._other_state["clients"][cid] = rec

        for htok, rec in (raw.get("access_tokens") or {}).items():
            if not isinstance(rec, dict) or float(rec.get("expires_at", 0.0)) < now:
                pruned = True
                continue
            if rec.get("issuer") == self.issuer:
                self._tokens[htok] = rec
            else:
                self._other_state["access_tokens"][htok] = rec

        for hrt, rec in (raw.get("refresh_tokens") or {}).items():
            if not isinstance(rec, dict) or float(rec.get("expires_at", 0.0)) < now:
                pruned = True
                continue
            if rec.get("issuer") == self.issuer:
                self._refresh_tokens[hrt] = rec
            else:
                self._other_state["refresh_tokens"][hrt] = rec

        if pruned:
            with self._lock:
                self._save_state_locked()

        if restored_clients > 0:
            sys.stderr.write(
                f"[SILIS-MCP] Restored {restored_clients} paired remote client(s) from "
                f"{self.state_path} (reconnecting clients do not need pairing code)\n"
            )
            sys.stderr.flush()

    def _save_state_locked(self) -> None:
        now = time.time()
        clients_out = dict(self._other_state["clients"])
        clients_out.update(self._clients)
        at_out = {
            k: v for k, v in {**self._other_state["access_tokens"], **self._tokens}.items()
            if float(v.get("expires_at", 0.0)) >= now
        }
        rt_out = {
            k: v for k, v in {**self._other_state["refresh_tokens"], **self._refresh_tokens}.items()
            if float(v.get("expires_at", 0.0)) >= now
        }
        payload = {
            "schema_version": 1,
            "mcp_path": self.mcp_path,
            "clients": clients_out,
            "access_tokens": at_out,
            "refresh_tokens": rt_out,
        }
        _atomic_write_oauth_state(self.state_path, payload)

    def _rotate_pin_locked(self) -> None:
        self.pin_digits, self.pin_display = _generate_pairing_code()
        self._pin_issued_at = time.time()
        self._pin_used = False

    def reroll_mcp_endpoint(self) -> Dict[str, Any]:
        """Rotates mcp_path to /mcp-<4hex>, purges dynamic clients, and mints a fresh pairing PIN."""
        with self._lock:
            new_path = f"/mcp-{secrets.token_hex(2)}"
            self.mcp_path = new_path
            self.expected_resource = f"{self.issuer}{new_path}"
            keep_clients: Dict[str, Dict[str, Any]] = {}
            purged_cids: set = set()
            for cid, rec in self._clients.items():
                if rec.get("static"):
                    keep_clients[cid] = rec
                else:
                    purged_cids.add(cid)
            self._clients = keep_clients
            if purged_cids:
                self._tokens = {k: v for k, v in self._tokens.items() if v.get("client_id") not in purged_cids}
                self._refresh_tokens = {k: v for k, v in self._refresh_tokens.items() if v.get("client_id") not in purged_cids}
                self._codes = {k: v for k, v in self._codes.items() if v.get("client_id") not in purged_cids}
            self._pin_used = False
            self._failed_count = 0
            self._lockout_until = 0.0
            self._rotate_pin_locked()
            self._save_state_locked()
            return {
                "mcp_path": self.mcp_path,
                "remote_mcp_url": self.expected_resource,
                "pin_display": self.pin_display,
            }
        self._pin_used = False

    def protected_resource_metadata(self) -> Dict[str, Any]:
        return {
            "resource": self.expected_resource,
            "authorization_servers": [self.issuer],
            "bearer_methods_supported": ["header"],
        }

    def create_static_client(
        self,
        client_name: str = "manual-ai-client",
        redirect_uris: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        with self._lock:
            res = create_static_oauth_client(
                client_name=client_name,
                redirect_uris=redirect_uris,
                state_path=self.state_path,
                allowed_ai_hosts=self.allowed_ai_hosts,
            )
            self._load_state()
            return res

    def authorization_server_metadata(self) -> Dict[str, Any]:
        return {
            "issuer": self.issuer,
            "authorization_endpoint": f"{self.issuer}/oauth/authorize",
            "token_endpoint": f"{self.issuer}/oauth/token",
            "registration_endpoint": f"{self.issuer}/oauth/register",
            "revocation_endpoint": f"{self.issuer}/oauth/revoke",
            "scopes_supported": ["mcp:tools"],
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["none", "client_secret_post", "client_secret_basic"],
            "authorization_response_iss_parameter_supported": True,
        }

    def register_client(self, body: Dict[str, Any]) -> Dict[str, Any]:
        redirects = body.get("redirect_uris") or []
        if not isinstance(redirects, list) or not redirects:
            raise ValueError("Dynamic client registration requires non-empty 'redirect_uris'.")
        if len(redirects) > 16:
            raise ValueError("Dynamic client registration supports at most 16 'redirect_uris'.")
        validated_redirects: List[str] = []
        for u in redirects:
            validated_redirects.append(validate_ai_redirect_uri(str(u), extra_hosts=self.allowed_ai_hosts))

        auth_method = str(body.get("token_endpoint_auth_method") or "none").strip()
        if auth_method not in ("none", "client_secret_post", "client_secret_basic"):
            raise ValueError(f"Unsupported token_endpoint_auth_method '{auth_method}'.")

        cid = f"silis_web_{secrets.token_hex(8)}"
        cname = str(body.get("client_name") or "MCP Web Client")[:120]
        rec: Dict[str, Any] = {
            "client_id": cid,
            "client_name": cname,
            "redirect_uris": validated_redirects,
            "token_endpoint_auth_method": auth_method,
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "issuer": self.issuer,
            "created_at": time.time(),
        }
        issued_secret: Optional[str] = None
        if auth_method in ("client_secret_post", "client_secret_basic"):
            issued_secret = secrets.token_urlsafe(32)
            rec["client_secret_hash"] = _sha256_hex(issued_secret)

        with self._lock:
            self._clients[cid] = rec
            self._save_state_locked()

        resp = {k: v for k, v in rec.items() if k != "client_secret_hash"}
        if issued_secret is not None:
            resp["client_secret"] = issued_secret
            resp["client_secret_expires_at"] = 0
        return resp

    def _verify_pin(self, user_pin: str) -> str:
        norm = _normalize_code(user_pin)
        now = time.time()
        with self._lock:
            if self._lockout_until > now:
                rem = int(self._lockout_until - now) + 1
                raise PermissionError(f"Pairing locked out after repeated failures. Try again in {rem}s.")
            if self._pin_used:
                raise PermissionError("Pairing code already used. Restart server or request a new code.")
            if (now - self._pin_issued_at) > _PIN_TTL_S:
                raise PermissionError("Pairing code expired (10-minute TTL). Restart server to issue a fresh code.")
            ok = bool(norm) and hmac.compare_digest(norm.encode("utf-8"), self.pin_digits.encode("utf-8"))
            if not ok:
                self._failed_count += 1
                if self._failed_count >= 5:
                    self._lockout_until = now + _LOCKOUT_TTL_S
                    self._failed_count = 0
                    self._rotate_pin_locked()
                    sys.stderr.write(
                        "[SECURITY ALERT] 5 failed OAuth pairing attempts detected; "
                        "locked out for 300s and rotated pairing code.\n"
                    )
                    sys.stderr.flush()
                    raise PermissionError("Too many failed pairing attempts (5-minute lockout). Pairing code rotated.")
                return "bad_pin"
            self._failed_count = 0
            self._pin_used = True
            return "ok"

    def _issue_csrf_locked(self) -> str:
        now = time.time()
        expired = [k for k, exp in self._csrf_tokens.items() if exp < now]
        for k in expired:
            self._csrf_tokens.pop(k, None)
        tok = secrets.token_urlsafe(24)
        self._csrf_tokens[tok] = now + _PIN_TTL_S
        return tok

    def _consume_csrf_locked(self, tok: str) -> bool:
        exp = self._csrf_tokens.pop(tok, None)
        return bool(exp is not None and exp >= time.time())

    def _validate_resource_param(self, resource: str) -> None:
        if not resource:
            return
        r = resource.strip().rstrip("/")
        if r not in (self.expected_resource, self.issuer, f"{self.issuer}/mcp"):
            raise ValueError(f"Invalid resource '{resource}'; expected '{self.expected_resource}'.")

    def render_authorize_page(self, params: Dict[str, str], error_msg: str = "") -> str:
        cid = params.get("client_id", "")
        redir = params.get("redirect_uri", "")
        if redir:
            try:
                validate_ai_redirect_uri(redir, extra_hosts=self.allowed_ai_hosts)
            except Exception as exc:
                error_msg = error_msg or str(exc)

        with self._lock:
            cinfo = self._clients.get(cid, {})
            csrf_tok = self._issue_csrf_locked()

        cname = html.escape(str(cinfo.get("client_name") or cid or "MCP Client"))
        redir_host = html.escape(urllib.parse.urlparse(redir).netloc or redir or "unknown")
        err_html = f'<p class="err">{html.escape(error_msg)}</p>' if error_msg else ""
        hidden_inputs = "\n".join(
            f'<input type="hidden" name="{html.escape(k)}" value="{html.escape(v)}" />'
            for k, v in params.items()
            if k in ("client_id", "redirect_uri", "response_type", "state", "code_challenge", "code_challenge_method", "scope", "resource")
        )
        return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Silis MCP Pairing</title>
<style>
body{{background:#111418;color:#e6edf3;font-family:system-ui,sans-serif;display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0;padding:16px}}
.card{{background:#181c22;border:1px solid #30363d;border-radius:8px;padding:24px;width:420px;max-width:100%}}
h2{{margin:0 0 12px;font-size:18px}} p{{font-size:13px;color:#8b949e;margin:6px 0}}
.warn{{background:#2a1c12;border:1px solid #d29922;border-radius:6px;padding:10px 12px;margin:12px 0;font-size:12px;color:#f0c674;line-height:1.45}}
.err{{color:#f85149;font-weight:600}} code{{color:#79c0ff}}
input[type=text]{{width:100%;box-sizing:border-box;padding:10px;margin:12px 0;background:#0d1117;color:#e6edf3;border:1px solid #30363d;border-radius:6px;font-size:16px;letter-spacing:2px;text-align:center;text-transform:uppercase}}
.chk{{display:flex;gap:8px;align-items:flex-start;font-size:12px;color:#c9d1d9;margin:10px 0 14px;cursor:pointer;line-height:1.4}}
.chk input{{margin-top:2px}}
button{{width:100%;padding:10px;background:#238636;color:#fff;border:0;border-radius:6px;font-size:14px;font-weight:600;cursor:pointer}}
.footer{{margin-top:14px;padding-top:10px;border-top:1px solid #30363d;font-size:11px;color:#8b949e;text-align:center}}
.footer a{{color:#79c0ff;text-decoration:none}}
</style></head><body><div class="card">
<h2>Authorize Silis MCP Access</h2>
<p>Client: <code>{cname}</code></p>
<p>Redirect Host: <code>{redir_host}</code></p>
<div class="warn">
<strong>Security &amp; AGPLv3 Risk Notice:</strong> Granting access allows remote AI client
<code>{redir_host}</code> to read/write files and execute EDA tools inside your jailed Silis workspace.
Under <strong>GNU AGPLv3 Sections 15 (Disclaimer of Warranty) and 16 (Limitation of Liability)</strong>,
Silis is provided <strong>&ldquo;AS IS&rdquo; without warranty of any kind</strong>; you assume sole
responsibility for all security and operational risk.
</div>
{err_html}
<form method="POST" action="/oauth/authorize">
{hidden_inputs}
<input type="hidden" name="csrf_token" value="{html.escape(csrf_tok)}" />
<input type="text" name="pin" placeholder="XXXX-XXXX" autocomplete="off" autofocus required />
<label class="chk">
<input type="checkbox" name="accept_risk" value="on" required />
<span>I confirm the operational security risks under GNU AGPLv3 Sections 15 &amp; 16: Silis is provided &ldquo;AS IS&rdquo; without warranty, and I accept sole responsibility for remote AI access.</span>
</label>
<button type="submit">Pair &amp; Authorize</button>
</form>
<div class="footer">Licensed under GNU AGPLv3 &mdash; <a href="{_SILIS_REPO_URL}" target="_blank" rel="noopener">Source Repository</a></div>
</div></body></html>"""

    def handle_authorize_post(self, form: Dict[str, str]) -> Tuple[int, str, Optional[str]]:
        cid = form.get("client_id", "")
        redir = form.get("redirect_uri", "")
        challenge = form.get("code_challenge", "")
        method = (form.get("code_challenge_method") or "").upper()
        state = form.get("state", "")
        pin = form.get("pin", "")
        csrf = form.get("csrf_token", "")
        resource = form.get("resource", "")

        try:
            validate_ai_redirect_uri(redir, extra_hosts=self.allowed_ai_hosts)
        except Exception as exc:
            return 400, self.render_authorize_page(form, str(exc)), None

        with self._lock:
            if not self._consume_csrf_locked(csrf):
                return 403, self.render_authorize_page(form, "Invalid or expired CSRF token."), None
            client = self._clients.get(cid)
            if not client:
                return 400, self.render_authorize_page(form, "Unknown client_id."), None
            pinned_redirects = client.get("redirect_uris") or []
            if pinned_redirects:
                if redir not in pinned_redirects:
                    return 400, self.render_authorize_page(form, "redirect_uri mismatch."), None
            elif not client.get("allow_ai_hosts"):
                return 400, self.render_authorize_page(form, "redirect_uri mismatch."), None
            is_confidential = bool(client.get("client_secret_hash"))

        if form.get("accept_risk") != "on":
            return 400, self.render_authorize_page(form, "You must check the AGPLv3 risk acknowledgement box to authorize."), None

        if challenge:
            if method != "S256":
                return 400, self.render_authorize_page(form, "PKCE code_challenge_method must be S256."), None
        elif not is_confidential:
            return 400, self.render_authorize_page(form, "PKCE S256 code_challenge required."), None

        try:
            self._validate_resource_param(resource)
        except ValueError as exc:
            return 400, self.render_authorize_page(form, str(exc)), None

        try:
            pin_st = self._verify_pin(pin)
        except PermissionError as exc:
            return 429, self.render_authorize_page(form, str(exc)), None

        if pin_st != "ok":
            return 403, self.render_authorize_page(form, "Invalid pairing code."), None

        code = secrets.token_urlsafe(32)
        with self._lock:
            self._codes[code] = {
                "client_id": cid,
                "redirect_uri": redir,
                "code_challenge": challenge,
                "scope": (form.get("scope") or "").strip(),
                "resource": resource.strip().rstrip("/") if resource else self.expected_resource,
                "expires_at": time.time() + 120.0,
            }
        q: Dict[str, str] = {"code": code, "iss": self.issuer}
        if state:
            q["state"] = state
        sep = "&" if "?" in redir else "?"
        loc = f"{redir}{sep}{urllib.parse.urlencode(q)}"
        return 302, "", loc

    def _mint_tokens_locked(
        self,
        client_id: str,
        resource: str,
        scope: str = "",
        preserve_refresh_token: Optional[str] = None,
        redirect_uri: str = "",
    ) -> Dict[str, Any]:
        now = time.time()
        access_tok = secrets.token_urlsafe(32)
        self._tokens[_sha256_hex(access_tok)] = {
            "client_id": client_id,
            "issuer": self.issuer,
            "resource": resource,
            "aud": resource,
            "scope": scope,
            "issued_at": now,
            "expires_at": now + _TOKEN_TTL_S,
        }
        if preserve_refresh_token is not None:
            refresh_tok = preserve_refresh_token
        else:
            refresh_tok = secrets.token_urlsafe(32)
            self._refresh_tokens[_sha256_hex(refresh_tok)] = {
                "client_id": client_id,
                "issuer": self.issuer,
                "resource": resource,
                "scope": scope,
                "redirect_uri": redirect_uri,
                "issued_at": now,
                "expires_at": now + _REFRESH_TTL_S,
            }
        self._save_state_locked()
        tok_out: Dict[str, Any] = {
            "access_token": access_tok,
            "refresh_token": refresh_tok,
            "token_type": "Bearer",
            "expires_in": int(_TOKEN_TTL_S),
        }
        if scope:
            tok_out["scope"] = scope
        return tok_out

    @staticmethod
    def _extract_client_auth(form: Dict[str, str], auth_header: str = "") -> Tuple[str, str]:
        cid = form.get("client_id", "")
        csecret = form.get("client_secret", "")
        if auth_header and auth_header.startswith("Basic "):
            try:
                raw = base64.b64decode(auth_header[6:].strip()).decode("utf-8", errors="replace")
                if ":" in raw:
                    b_id, b_sec = raw.split(":", 1)
                    cid = cid or urllib.parse.unquote_plus(b_id)
                    csecret = csecret or urllib.parse.unquote_plus(b_sec)
            except Exception:
                pass
        return cid, csecret

    def _verify_client_secret_locked(self, client_id: str, presented_secret: str) -> bool:
        client = self._clients.get(client_id)
        if not client:
            return True
        expected_hash = client.get("client_secret_hash")
        if not expected_hash:
            return True
        if not presented_secret:
            return False
        return hmac.compare_digest(_sha256_hex(presented_secret), str(expected_hash))

    def _is_google_redirect_client_locked(self, client_id: str, redirect_uri: str = "") -> bool:
        client = self._clients.get(client_id) or {}
        cands = list(client.get("redirect_uris", []))
        if redirect_uri:
            cands.append(redirect_uri)
        for u in cands:
            host = (urllib.parse.urlparse(str(u)).hostname or "").lower()
            if host in _GOOGLE_OAUTH_REDIRECT_HOSTS:
                return True
        return False

    def exchange_token(self, form: Dict[str, str], auth_header: str = "") -> Tuple[int, Dict[str, Any]]:
        gtype = form.get("grant_type", "")
        cid_auth, csecret = self._extract_client_auth(form, auth_header)
        if gtype == "refresh_token":
            rt = form.get("refresh_token", "")
            cid = cid_auth
            resource = form.get("resource", "")
            if not rt:
                return 400, {"error": "invalid_request", "error_description": "Missing refresh_token."}
            h_rt = _sha256_hex(rt)
            now = time.time()
            with self._lock:
                rrec = self._refresh_tokens.get(h_rt)
                if not rrec or float(rrec.get("expires_at", 0.0)) < now:
                    if rrec is not None:
                        self._refresh_tokens.pop(h_rt, None)
                        self._save_state_locked()
                    return 400, {"error": "invalid_grant", "error_description": "Invalid or expired refresh_token."}
                if rrec.get("issuer") != self.issuer:
                    return 400, {"error": "invalid_grant", "error_description": "Issuer mismatch."}
                rec_cid = str(rrec.get("client_id") or "")
                if cid and rec_cid != cid:
                    return 400, {"error": "invalid_grant", "error_description": "client_id mismatch."}
                if not self._verify_client_secret_locked(rec_cid, csecret):
                    return 401, {"error": "invalid_client", "error_description": "Invalid client_secret."}
                if resource:
                    try:
                        self._validate_resource_param(resource)
                    except ValueError as exc:
                        return 400, {"error": "invalid_target", "error_description": str(exc)}
                    if resource.strip().rstrip("/") != rrec.get("resource"):
                        return 400, {"error": "invalid_target", "error_description": "resource mismatch."}
                keep_rt = self._is_google_redirect_client_locked(rec_cid, str(rrec.get("redirect_uri") or ""))
                if keep_rt:
                    rrec["expires_at"] = now + _REFRESH_TTL_S
                else:
                    self._refresh_tokens.pop(h_rt, None)
                tok_resp = self._mint_tokens_locked(
                    client_id=rec_cid or cid,
                    resource=str(rrec.get("resource") or self.expected_resource),
                    scope=str(rrec.get("scope") or ""),
                    preserve_refresh_token=rt if keep_rt else None,
                    redirect_uri=str(rrec.get("redirect_uri") or ""),
                )
            return 200, tok_resp

        if gtype != "authorization_code":
            return 400, {"error": "unsupported_grant_type"}
        code = form.get("code", "")
        cid = cid_auth
        redir = form.get("redirect_uri", "")
        verifier = form.get("code_verifier", "")
        resource = form.get("resource", "")

        with self._lock:
            rec = self._codes.pop(code, None)
            if not rec or rec["expires_at"] < time.time():
                return 400, {"error": "invalid_grant", "error_description": "Invalid or expired authorization code."}
            if rec["client_id"] != cid or rec["redirect_uri"] != redir:
                return 400, {"error": "invalid_grant", "error_description": "client_id or redirect_uri mismatch."}
            if not self._verify_client_secret_locked(cid, csecret):
                return 401, {"error": "invalid_client", "error_description": "Invalid client_secret."}
            client_obj = self._clients.get(cid) or {}
            auth_method = client_obj.get("token_endpoint_auth_method", "none")

        if resource:
            try:
                self._validate_resource_param(resource)
            except ValueError as exc:
                return 400, {"error": "invalid_target", "error_description": str(exc)}
            if resource.strip().rstrip("/") not in (rec.get("resource"), self.expected_resource, self.issuer, f"{self.issuer}/mcp"):
                return 400, {"error": "invalid_target", "error_description": "resource mismatch with authorization request."}

        if auth_method == "none" or rec.get("code_challenge"):
            if not verifier:
                return 400, {"error": "invalid_request", "error_description": "Missing PKCE code_verifier."}
            digest = hashlib.sha256(verifier.encode("ascii")).digest()
            computed = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
            if not hmac.compare_digest(computed, rec["code_challenge"]):
                return 400, {"error": "invalid_grant", "error_description": "PKCE code_verifier verification failed."}

        with self._lock:
            tok_resp = self._mint_tokens_locked(
                client_id=cid,
                resource=rec.get("resource") or self.expected_resource,
                scope=str(rec.get("scope") or ""),
                redirect_uri=redir,
            )
        return 200, tok_resp

    def revoke_token(self, form: Dict[str, str], auth_header: str = "") -> Tuple[int, Dict[str, Any]]:
        tok = form.get("token", "")
        if not tok:
            return 400, {"error": "invalid_request", "error_description": "Missing token."}
        cid, csecret = self._extract_client_auth(form, auth_header)
        h_tok = _sha256_hex(tok)
        with self._lock:
            if cid and not self._verify_client_secret_locked(cid, csecret):
                return 401, {"error": "invalid_client", "error_description": "Invalid client_secret."}
            removed = False
            if h_tok in self._tokens:
                self._tokens.pop(h_tok, None)
                removed = True
            if h_tok in self._refresh_tokens:
                self._refresh_tokens.pop(h_tok, None)
                removed = True
            if removed:
                self._save_state_locked()
        return 200, {"revoked": True}

    def verify_bearer_token_reason(self, auth_header: str) -> Tuple[bool, str]:
        if not auth_header or len(auth_header) < 7 or auth_header[:7].lower() != "bearer ":
            return False, "missing_bearer"
        tok = auth_header[7:].strip()
        if not tok:
            return False, "empty_bearer"
        h_tok = _sha256_hex(tok)
        now = time.time()
        with self._lock:
            rec = self._tokens.get(h_tok)
            if rec is None:
                return False, "unknown_token"
            if float(rec.get("expires_at", 0.0)) < now:
                self._tokens.pop(h_tok, None)
                self._save_state_locked()
                return False, "expired_token"
            aud = str(rec.get("aud", rec.get("resource")) or "").rstrip("/")
            if aud not in (self.expected_resource, self.issuer, f"{self.issuer}/mcp"):
                return False, "resource_mismatch"
            return True, "ok"

    def verify_bearer_token(self, auth_header: str) -> bool:
        ok, _ = self.verify_bearer_token_reason(auth_header)
        return ok
