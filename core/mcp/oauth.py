"""
silis/core/mcp/oauth.py
Built-in local OAuth 2.1 + PKCE (S256) + Dynamic Client Registration (RFC 7591 / 8414 / 9728)
with 6-digit pairing PIN for zero-setup remote web MCP access.
"""

import base64
import hashlib
import hmac
import html
import secrets
import threading
import time
import urllib.parse
from typing import Any, Dict, List, Optional, Tuple


class LocalOAuth2Provider:
    def __init__(self, issuer: str, pin: Optional[str] = None):
        self.issuer = issuer.rstrip("/")
        raw_digits = "".join(ch for ch in (pin or "") if ch.isdigit())
        if len(raw_digits) != 6:
            raw_digits = f"{secrets.randbelow(1000000):06d}"
        self.pin_digits = raw_digits
        self.pin_display = f"{raw_digits[:3]}-{raw_digits[3:]}"

        self._lock = threading.RLock()
        self._clients: Dict[str, Dict[str, Any]] = {}
        self._codes: Dict[str, Dict[str, Any]] = {}
        self._tokens: Dict[str, float] = {}  # access_token -> expires_at
        self._failed_attempts: List[float] = []

    def protected_resource_metadata(self) -> Dict[str, Any]:
        return {
            "resource": f"{self.issuer}/mcp",
            "authorization_servers": [self.issuer],
            "bearer_methods_supported": ["header"],
        }

    def authorization_server_metadata(self) -> Dict[str, Any]:
        return {
            "issuer": self.issuer,
            "authorization_endpoint": f"{self.issuer}/oauth/authorize",
            "token_endpoint": f"{self.issuer}/oauth/token",
            "registration_endpoint": f"{self.issuer}/oauth/register",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["none"],
        }

    def register_client(self, body: Dict[str, Any]) -> Dict[str, Any]:
        redirects = body.get("redirect_uris") or []
        if not isinstance(redirects, list) or not redirects:
            raise ValueError("Dynamic client registration requires non-empty 'redirect_uris'.")
        cid = f"silis_web_{secrets.token_hex(8)}"
        cname = str(body.get("client_name") or "MCP Web Client")[:120]
        rec = {
            "client_id": cid,
            "client_name": cname,
            "redirect_uris": [str(u) for u in redirects],
            "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code"],
            "response_types": ["code"],
        }
        with self._lock:
            self._clients[cid] = rec
        return rec

    def _check_pin_rate_limit_locked(self) -> None:
        now = time.time()
        self._failed_attempts = [t for t in self._failed_attempts if (now - t) < 60.0]
        if len(self._failed_attempts) >= 5:
            raise PermissionError("Too many failed PIN attempts. Wait 60 seconds and try again.")

    def _verify_pin(self, user_pin: str) -> bool:
        digits = "".join(ch for ch in (user_pin or "") if ch.isdigit())
        with self._lock:
            self._check_pin_rate_limit_locked()
            ok = hmac.compare_digest(digits.encode("utf-8"), self.pin_digits.encode("utf-8"))
            if not ok:
                self._failed_attempts.append(time.time())
            return ok

    def render_authorize_page(self, params: Dict[str, str], error_msg: str = "") -> str:
        cid = params.get("client_id", "")
        with self._lock:
            cinfo = self._clients.get(cid, {})
        cname = html.escape(str(cinfo.get("client_name") or cid or "MCP Client"))
        redir = params.get("redirect_uri", "")
        redir_host = html.escape(urllib.parse.urlparse(redir).netloc or redir)
        err_html = f'<p class="err">{html.escape(error_msg)}</p>' if error_msg else ""
        hidden_inputs = "\n".join(
            f'<input type="hidden" name="{html.escape(k)}" value="{html.escape(v)}" />'
            for k, v in params.items()
            if k in ("client_id", "redirect_uri", "response_type", "state", "code_challenge", "code_challenge_method", "scope")
        )
        return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Silis MCP Pairing</title>
<style>
body{{background:#111418;color:#e6edf3;font-family:system-ui,sans-serif;display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0}}
.card{{background:#181c22;border:1px solid #30363d;border-radius:8px;padding:24px;width:360px}}
h2{{margin:0 0 12px;font-size:18px}} p{{font-size:13px;color:#8b949e;margin:6px 0}}
.err{{color:#f85149;font-weight:600}} code{{color:#79c0ff}}
input[type=text]{{width:100%;box-sizing:border-box;padding:10px;margin:12px 0;background:#0d1117;color:#e6edf3;border:1px solid #30363d;border-radius:6px;font-size:16px;letter-spacing:2px;text-align:center}}
button{{width:100%;padding:10px;background:#238636;color:#fff;border:0;border-radius:6px;font-size:14px;font-weight:600;cursor:pointer}}
</style></head><body><div class="card">
<h2>Authorize Silis MCP Access</h2>
<p>Client: <code>{cname}</code></p>
<p>Redirect Host: <code>{redir_host}</code></p>
{err_html}
<form method="POST" action="/oauth/authorize">
{hidden_inputs}
<input type="text" name="pin" placeholder="XXX-XXX" autocomplete="off" autofocus required />
<button type="submit">Pair &amp; Authorize</button>
</form></div></body></html>"""

    def handle_authorize_post(self, form: Dict[str, str]) -> Tuple[int, str, Optional[str]]:
        cid = form.get("client_id", "")
        redir = form.get("redirect_uri", "")
        challenge = form.get("code_challenge", "")
        method = (form.get("code_challenge_method") or "S256").upper()
        state = form.get("state", "")
        pin = form.get("pin", "")

        with self._lock:
            client = self._clients.get(cid)
            if not client:
                return 400, self.render_authorize_page(form, "Unknown client_id."), None
            if redir not in client.get("redirect_uris", []):
                return 400, self.render_authorize_page(form, "redirect_uri mismatch."), None
        if not challenge or method != "S256":
            return 400, self.render_authorize_page(form, "PKCE S256 code_challenge required."), None

        try:
            pin_ok = self._verify_pin(pin)
        except PermissionError as exc:
            return 429, self.render_authorize_page(form, str(exc)), None

        if not pin_ok:
            return 403, self.render_authorize_page(form, "Invalid 6-digit pairing PIN."), None

        code = secrets.token_urlsafe(32)
        with self._lock:
            self._codes[code] = {
                "client_id": cid,
                "redirect_uri": redir,
                "code_challenge": challenge,
                "expires_at": time.time() + 120.0,
            }
        q: Dict[str, str] = {"code": code}
        if state:
            q["state"] = state
        sep = "&" if "?" in redir else "?"
        loc = f"{redir}{sep}{urllib.parse.urlencode(q)}"
        return 302, "", loc

    def exchange_token(self, form: Dict[str, str]) -> Tuple[int, Dict[str, Any]]:
        if form.get("grant_type") != "authorization_code":
            return 400, {"error": "unsupported_grant_type"}
        code = form.get("code", "")
        cid = form.get("client_id", "")
        redir = form.get("redirect_uri", "")
        verifier = form.get("code_verifier", "")

        with self._lock:
            rec = self._codes.pop(code, None)
        if not rec or rec["expires_at"] < time.time():
            return 400, {"error": "invalid_grant", "error_description": "Invalid or expired authorization code."}
        if rec["client_id"] != cid or rec["redirect_uri"] != redir:
            return 400, {"error": "invalid_grant", "error_description": "client_id or redirect_uri mismatch."}
        if not verifier:
            return 400, {"error": "invalid_request", "error_description": "Missing PKCE code_verifier."}

        digest = hashlib.sha256(verifier.encode("ascii")).digest()
        computed = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
        if not hmac.compare_digest(computed, rec["code_challenge"]):
            return 400, {"error": "invalid_grant", "error_description": "PKCE code_verifier verification failed."}

        token = secrets.token_urlsafe(32)
        with self._lock:
            self._tokens[token] = time.time() + 86400.0
        return 200, {
            "access_token": token,
            "token_type": "Bearer",
            "expires_in": 86400,
        }

    def verify_bearer_token(self, auth_header: str) -> bool:
        if not auth_header or not auth_header.startswith("Bearer "):
            return False
        tok = auth_header[7:].strip()
        now = time.time()
        with self._lock:
            exp = self._tokens.get(tok)
            if exp is None:
                return False
            if exp < now:
                self._tokens.pop(tok, None)
                return False
            return True
