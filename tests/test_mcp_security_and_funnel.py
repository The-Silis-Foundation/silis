"""
silis/tests/test_mcp_security_and_funnel.py
Regression & security test suite for:
  - Remote-only isolation (local mode unrestricted)
  - Strict AI-provider allowlist (register, authorize GET/POST, Origin)
  - CLI + OAuth browser AGPLv3 clickwrap acknowledgement
  - OAuth 2.1 hardening (8-char PIN, 5-attempt lockout, single-use, CSRF, iss, aud/resource, 429)
  - Tcl / Verilog RCE sandboxes, execute_sdk_python hard-disable, remote workspace jail
  - Automated first-run Tailscale Funnel, SilisAsciiLoader, and BrokenPipeError handling
"""

import base64
import hashlib
import http.client
import io
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse
import urllib.request
from unittest import mock

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_SILIS_DIR = os.path.abspath(os.path.join(_TESTS_DIR, ".."))
_CORE_DIR = os.path.join(_SILIS_DIR, "core")
for _p in (_SILIS_DIR, _CORE_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from mcp.jobs import MCPJobManager
from mcp.loader import SILIS_SPINNER_FRAMES, SILIS_SPINNER_INTERVAL_S, SilisAsciiLoader
from mcp.oauth import LocalOAuth2Provider
from mcp.protocol import SilisMCPServer
from mcp.registry import SilisMCPContext
from mcp.security import validate_ai_origin, validate_ai_redirect_uri
from mcp.tunnel import TailscaleFunnel, ensure_remote_risk_consent


class _FakeTTY(io.StringIO):
    def isatty(self) -> bool:
        return True


class TestMCPSecurityAndFunnel(unittest.TestCase):
    def setUp(self) -> None:
        self._ctxs = []
        self._orig_cwd = os.getcwd()
        self._orig_silis_home = os.environ.get("SILIS_HOME")
        self._silis_home_tmp = tempfile.mkdtemp(prefix="silis_test_home_")
        os.environ["SILIS_HOME"] = self._silis_home_tmp

    def tearDown(self) -> None:
        for ctx in self._ctxs:
            pipe = getattr(ctx, "_pipeline", None)
            if pipe is not None:
                try:
                    pipe.close()
                except Exception:
                    pass
                ctx._pipeline = None
        if self._orig_silis_home is None:
            os.environ.pop("SILIS_HOME", None)
        else:
            os.environ["SILIS_HOME"] = self._orig_silis_home
        shutil.rmtree(self._silis_home_tmp, ignore_errors=True)
        try:
            os.chdir(self._orig_cwd)
        except OSError:
            pass

    def test_01_remote_only_isolation_local_unrestricted(self) -> None:
        with tempfile.TemporaryDirectory(prefix="silis_local_iso_") as td:
            ctx = SilisMCPContext(ide=None, remote_mode=False)
            self._ctxs.append(ctx)
            r = ctx.call_tool("project", {"action": "create", "name": "loc_p", "top": "top", "pdk": "sky130A", "loc": td})
            self.assertTrue(r["structuredContent"]["ok"])

            # Local mode still permits fps(write_tcl)
            wt = ctx.call_tool("fps", {"action": "write_tcl", "target": "fp", "content": "puts ok\n"})
            self.assertTrue(wt["structuredContent"]["ok"])

            # Local mode still permits rtl(import_local)
            ext_v = os.path.join(td, "ext.v")
            with open(ext_v, "w", encoding="utf-8") as f:
                f.write("module top(input clk); endmodule\n")
            imp = ctx.call_tool("rtl", {"action": "import_local", "kind": "rtl", "paths": [ext_v]})
            self.assertTrue(imp["structuredContent"]["ok"])

    def test_02_ai_provider_allowlist(self) -> None:
        good_hosts = [
            "https://chatgpt.com/aip/cb",
            "https://claude.ai/api/mcp/auth_callback",
            "https://claude.com/cb",
            "https://gemini.google.com/cb",
            "https://www.perplexity.ai/cb",
            "https://chat.mistral.ai/cb",
            "https://www.cursor.com/cb",
            "https://vscode.dev/redirect",
            "https://grok.com/cb",
            "http://127.0.0.1:9999/cb",
        ]
        for u in good_hosts:
            self.assertEqual(validate_ai_redirect_uri(u), u)

        bad_hosts = [
            "https://evil.com/cb",
            "https://chatgpt.com.evil.com/cb",
            "http://claude.ai/cb",
        ]
        for u in bad_hosts:
            with self.assertRaises(PermissionError):
                validate_ai_redirect_uri(u)

        self.assertTrue(validate_ai_origin("https://chatgpt.com"))
        self.assertTrue(validate_ai_origin("https://custom-ai.example.org", extra_hosts=["custom-ai.example.org"]))
        self.assertFalse(validate_ai_origin("https://evil.com"))
        self.assertFalse(validate_ai_origin("http://claude.ai"))

    def test_03_cli_clickwrap_and_no_auth_forbidden(self) -> None:
        with tempfile.TemporaryDirectory(prefix="silis_consent_") as td:
            cfile = os.path.join(td, "remote_consent.json")
            # Non-TTY without --accept-remote-risk -> exit 2
            with self.assertRaises(SystemExit) as cm:
                ensure_remote_risk_consent(
                    accept_flag=False,
                    consent_path=cfile,
                    stdin=io.StringIO("I ACCEPT\n"),
                    stdout=io.StringIO(),
                )
            self.assertEqual(cm.exception.code, 2)

            # TTY with I ACCEPT -> persists AGPL-3.0 consent
            out = io.StringIO()
            ok = ensure_remote_risk_consent(
                accept_flag=False,
                consent_path=cfile,
                stdin=_FakeTTY("I ACCEPT\n"),
                stdout=out,
            )
            self.assertTrue(ok)
            self.assertIn("GNU AGPLv3 Sections 15", out.getvalue())
            with open(cfile, "r", encoding="utf-8") as f:
                rec = json.load(f)
            self.assertTrue(rec["accepted"])
            self.assertEqual(rec["license"], "AGPL-3.0")

        # --tunnel --no-auth -> exit 2
        silis_py = os.path.join(_SILIS_DIR, "silis.py")
        sub_env = {k: v for k, v in os.environ.items() if k != "SILIS_HOME"}
        proc = subprocess.run(
            ["/usr/bin/python3", silis_py, "-mcp", "--tunnel", "--no-auth"],
            capture_output=True,
            text=True,
            env=sub_env,
            timeout=25,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("forbidden", proc.stderr.lower())

    def test_04_oauth_hardening_lockout_csrf_aud_ratelimit(self) -> None:
        ctx = SilisMCPContext(ide=None, remote_mode=True)
        self._ctxs.append(ctx)
        oauth = LocalOAuth2Provider(issuer="http://127.0.0.1", pin="ABCD-2345")
        srv = SilisMCPServer(context=ctx, port=0, oauth_provider=oauth, tunnel_host="mybox.tailnet.ts.net", remote_mode=True)
        port = srv.start()
        base = f"http://127.0.0.1:{port}"
        oauth.issuer = base
        oauth.expected_resource = f"{base}/mcp"
        try:
            # Unlisted redirect_uri rejected on /oauth/register
            bad_reg = urllib.request.Request(
                f"{base}/oauth/register",
                data=json.dumps({"redirect_uris": ["https://evil.com/cb"]}).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(bad_reg, timeout=5)
            self.assertEqual(cm.exception.code, 400)

            # Valid AI client registration
            good_reg = urllib.request.Request(
                f"{base}/oauth/register",
                data=json.dumps({"redirect_uris": ["https://chatgpt.com/aip/cb"]}).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(good_reg, timeout=5) as r:
                cid = json.loads(r.read().decode())["client_id"]

            # GET /oauth/authorize rejects unlisted redirect_uri
            with self.assertRaises(urllib.error.HTTPError) as cm_get:
                urllib.request.urlopen(f"{base}/oauth/authorize?client_id={cid}&redirect_uri=https://evil.com/cb", timeout=5)
            self.assertEqual(cm_get.exception.code, 400)

            verifier = secrets.token_urlsafe(32)
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
            redir = "https://chatgpt.com/aip/cb"

            def _get_csrf() -> str:
                q = urllib.parse.urlencode({"client_id": cid, "redirect_uri": redir, "code_challenge": challenge, "code_challenge_method": "S256"})
                with urllib.request.urlopen(f"{base}/oauth/authorize?{q}", timeout=5) as rg:
                    page = rg.read().decode()
                self.assertIn("GNU AGPLv3", page)
                self.assertIn("The-Silis-Foundation/silis", page)
                m = re.search(r'name="csrf_token"\s+value="([^"]+)"', page)
                self.assertIsNotNone(m)
                return m.group(1)  # type: ignore[union-attr]

            # Missing accept_risk=on -> 400
            csrf0 = _get_csrf()
            c0 = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            c0.request("POST", "/oauth/authorize", body=urllib.parse.urlencode({
                "client_id": cid, "redirect_uri": redir, "code_challenge": challenge,
                "code_challenge_method": "S256", "pin": "ABCD-2345", "csrf_token": csrf0,
            }), headers={"Content-Type": "application/x-www-form-urlencoded"})
            self.assertEqual(c0.getresponse().status, 400)
            c0.close()

            # Bad CSRF -> 403
            c1 = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            c1.request("POST", "/oauth/authorize", body=urllib.parse.urlencode({
                "client_id": cid, "redirect_uri": redir, "code_challenge": challenge,
                "code_challenge_method": "S256", "pin": "ABCD-2345", "accept_risk": "on", "csrf_token": "bad",
            }), headers={"Content-Type": "application/x-www-form-urlencoded"})
            self.assertEqual(c1.getresponse().status, 403)
            c1.close()

            # 5 bad PIN attempts -> 429 lockout & rotate
            for i in range(5):
                cs = _get_csrf()
                cx = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                cx.request("POST", "/oauth/authorize", body=urllib.parse.urlencode({
                    "client_id": cid, "redirect_uri": redir, "code_challenge": challenge,
                    "code_challenge_method": "S256", "pin": "ZZZZ-9999", "accept_risk": "on", "csrf_token": cs,
                }), headers={"Content-Type": "application/x-www-form-urlencoded"})
                st = cx.getresponse().status
                cx.close()
                self.assertEqual(st, 429 if i == 4 else 403)

            # Clear lockout for single-use + iss + resource + 429 /mcp test
            with oauth._lock:
                oauth._lockout_until = 0.0
                fresh_pin = oauth.pin_display

            csrf_ok = _get_csrf()
            c2 = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            c2.request("POST", "/oauth/authorize", body=urllib.parse.urlencode({
                "client_id": cid, "redirect_uri": redir, "code_challenge": challenge,
                "code_challenge_method": "S256", "pin": fresh_pin, "accept_risk": "on",
                "csrf_token": csrf_ok, "resource": f"{base}/mcp",
            }), headers={"Content-Type": "application/x-www-form-urlencoded"})
            r2 = c2.getresponse()
            self.assertEqual(r2.status, 302)
            loc = r2.getheader("Location")
            c2.close()
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(loc).query)
            self.assertEqual(qs["iss"][0], base)
            code = qs["code"][0]

            # Single-use PIN reuse rejected (429)
            csrf_reuse = _get_csrf()
            c3 = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            c3.request("POST", "/oauth/authorize", body=urllib.parse.urlencode({
                "client_id": cid, "redirect_uri": redir, "code_challenge": challenge,
                "code_challenge_method": "S256", "pin": fresh_pin, "accept_risk": "on", "csrf_token": csrf_reuse,
            }), headers={"Content-Type": "application/x-www-form-urlencoded"})
            self.assertEqual(c3.getresponse().status, 429)
            c3.close()

            # Mismatched resource on /oauth/token -> 400
            bad_res_tok = urllib.parse.urlencode({
                "grant_type": "authorization_code", "code": code,
                "client_id": cid, "redirect_uri": redir, "code_verifier": verifier,
                "resource": "https://other.example/mcp",
            })
            with self.assertRaises(urllib.error.HTTPError) as cm_aud:
                urllib.request.urlopen(urllib.request.Request(f"{base}/oauth/token", data=bad_res_tok.encode(), method="POST"), timeout=5)
            self.assertEqual(cm_aud.exception.code, 400)

            # Re-authorize & exchange valid token
            with oauth._lock:
                oauth._rotate_pin_locked()
                fresh_pin2 = oauth.pin_display
            csrf_ok2 = _get_csrf()
            c4 = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            c4.request("POST", "/oauth/authorize", body=urllib.parse.urlencode({
                "client_id": cid, "redirect_uri": redir, "code_challenge": challenge,
                "code_challenge_method": "S256", "pin": fresh_pin2, "accept_risk": "on", "csrf_token": csrf_ok2,
            }), headers={"Content-Type": "application/x-www-form-urlencoded"})
            code2 = urllib.parse.parse_qs(urllib.parse.urlparse(c4.getresponse().getheader("Location")).query)["code"][0]
            c4.close()

            good_tok = urllib.parse.urlencode({
                "grant_type": "authorization_code", "code": code2,
                "client_id": cid, "redirect_uri": redir, "code_verifier": verifier,
            })
            with urllib.request.urlopen(urllib.request.Request(f"{base}/oauth/token", data=good_tok.encode(), method="POST"), timeout=5) as rt:
                access_token = json.loads(rt.read().decode())["access_token"]

            # Bad Origin rejected (403)
            bad_orig_req = urllib.request.Request(
                f"{base}/mcp",
                data=b'{"jsonrpc":"2.0","id":1,"method":"tools/list"}',
                headers={"Content-Type": "application/json", "Authorization": f"Bearer {access_token}", "Origin": "https://evil.com"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as cm_orig:
                urllib.request.urlopen(bad_orig_req, timeout=5)
            self.assertEqual(cm_orig.exception.code, 403)

            # Burst >20 requests on /mcp triggers 429 rate limit
            got_429 = False
            for _ in range(25):
                req_ok = urllib.request.Request(
                    f"{base}/mcp",
                    data=b'{"jsonrpc":"2.0","id":2,"method":"ping"}',
                    headers={"Content-Type": "application/json", "Authorization": f"Bearer {access_token}"},
                    method="POST",
                )
                try:
                    urllib.request.urlopen(req_ok, timeout=5).read()
                except urllib.error.HTTPError as he:
                    if he.code == 429:
                        got_429 = True
                        break
            self.assertTrue(got_429)
        finally:
            srv.stop()

    def test_05_remote_rce_and_workspace_jail_guardrails(self) -> None:
        with tempfile.TemporaryDirectory(prefix="silis_remote_jail_") as ws_root:
            with mock.patch.dict(os.environ, {"SILIS_MCP_ALLOW_EXEC": "1"}):
                ctx = SilisMCPContext(ide=None, remote_mode=True, remote_workspace_root=ws_root)
                self._ctxs.append(ctx)

                # execute_sdk_python hidden and blocked even when SILIS_MCP_ALLOW_EXEC=1
                self.assertNotIn("execute_sdk_python", [t["name"] for t in ctx.list_tools()])
                ex = ctx.call_tool("execute_sdk_python", {"code": "print(1)"})
                self.assertTrue(ex.get("isError"))

                # project(open, "/tmp") blocked outside remote_workspace_root
                bad_open = ctx.call_tool("project", {"action": "open", "path": "/tmp"})
                self.assertTrue(bad_open.get("isError"))

                # Create project inside remote_workspace_root
                c_res = ctx.call_tool("project", {"action": "create", "name": "sec_p", "top": "top", "pdk": "sky130A"})
                self.assertTrue(c_res["structuredContent"]["ok"])

                # import_local disabled
                imp = ctx.call_tool("rtl", {"action": "import_local", "paths": ["/etc/passwd"]})
                self.assertTrue(imp.get("isError"))

                # fps(write_tcl) disabled by default in remote mode
                wt = ctx.call_tool("fps", {"action": "write_tcl", "target": "fp", "content": "puts hi\n"})
                self.assertTrue(wt.get("isError"))

                # Verilog $system, DPI-C, and unsafe `include blocked
                for bad_v in (
                    'module top; initial $system("id"); endmodule\n',
                    'module top; import "DPI-C" function void f(); endmodule\n',
                    '`include "/etc/passwd"\nmodule top; endmodule\n',
                ):
                    rv = ctx.call_tool("rtl", {"action": "define_rtl", "filename": "top.v", "content": bad_v, "lint": False})
                    self.assertTrue(rv.get("isError"), bad_v)

                # Tcl [exec id], open "|...", $env(HOME) blocked in define_sdc & workspace(patch)
                for bad_tcl in (
                    "set x [exec id]\n",
                    'set f [open "|id" r]\n',
                    "puts $env(HOME)\n",
                ):
                    rs = ctx.call_tool("constraints", {"action": "define_sdc", "filename": "top.sdc", "content": bad_tcl})
                    self.assertTrue(rs.get("isError"), bad_tcl)

                # Safe Verilog + workspace patch Tcl check
                ctx.call_tool("rtl", {"action": "define_rtl", "filename": "top.v", "content": "module top(input a, output y); assign y = a; endmodule\n", "lint": False})
                bad_patch_v = ctx.call_tool("workspace", {"action": "patch", "path": "rtl/top.v", "old_text": "assign y = a;", "new_text": 'initial $system("id");'})
                self.assertTrue(bad_patch_v.get("isError"))

                # allow_remote_tcl=True still enforces Tcl sandbox
                ctx_tcl = SilisMCPContext(ide=None, remote_mode=True, remote_workspace_root=ws_root, allow_remote_tcl=True)
                self._ctxs.append(ctx_tcl)
                ctx_tcl.call_tool("project", {"action": "open", "name": "sec_p"})
                wt_bad = ctx_tcl.call_tool("fps", {"action": "write_tcl", "target": "fp", "content": "exec id\n"})
                self.assertTrue(wt_bad.get("isError"))

    def test_06_tailscale_funnel_loader_and_broken_pipe(self) -> None:
        # 1. SilisAsciiLoader reuses exact frames & interval and integrates with MCPJobManager
        self.assertEqual(SilisAsciiLoader.FRAMES, ("-", "\\", "|", "/"))
        self.assertEqual(SilisAsciiLoader.INTERVAL_S, 0.1)
        self.assertEqual(SILIS_SPINNER_FRAMES, ("-", "\\", "|", "/"))
        self.assertEqual(SILIS_SPINNER_INTERVAL_S, 0.1)

        buf = io.StringIO()
        with SilisAsciiLoader("Step 1", stream=buf) as ldr:
            ldr.set_message("Step 2")
        self.assertIn("[-] Step 1", buf.getvalue())
        self.assertIn("[OK] Step 2", buf.getvalue())

        jm = MCPJobManager()
        job = jm.submit("test_job", lambda prog, cancel: (prog(50.0, "halfway"), {"done": True})[1], wait_seconds=5.0)
        self.assertEqual(job["status"], "DONE")

        # 2. Mocked first-run Tailscale Funnel (install -> operator -> consent -> probe -> off)
        fake_proc = mock.MagicMock()
        fake_proc.stdout = iter(["To enable Funnel, visit https://login.tailscale.com/f/funnel?node=n1\n"])
        fake_proc.poll.return_value = None
        fake_resp = mock.MagicMock()
        fake_resp.status = 200
        fake_resp.__enter__.return_value = fake_resp

        calls = []

        def _fake_run(cmd, **kwargs):
            calls.append(cmd)
            m = mock.MagicMock()
            m.returncode = 0
            if cmd[:3] == ["/usr/bin/tailscale", "status", "--json"]:
                m.stdout = json.dumps({"BackendState": "NeedsLogin", "Self": {"DNSName": "mybox.tailnet.ts.net."}})
            elif cmd[:3] == ["/usr/bin/tailscale", "debug", "prefs"]:
                m.stdout = json.dumps({"OperatorUser": ""})
            else:
                m.stdout = ""
            return m

        with mock.patch("mcp.tunnel.shutil.which", side_effect=[None, "/usr/bin/tailscale", "/usr/bin/tailscale"]), \
             mock.patch("mcp.tunnel.sys.stdin", _FakeTTY("y\n")), \
             mock.patch("mcp.tunnel.sys.stdout", io.StringIO()), \
             mock.patch("mcp.tunnel.subprocess.run", side_effect=_fake_run), \
             mock.patch("mcp.tunnel.subprocess.Popen", return_value=fake_proc), \
             mock.patch("mcp.tunnel.webbrowser.open") as m_wb, \
             mock.patch("mcp.tunnel.urllib.request.urlopen", return_value=fake_resp):
            tun = TailscaleFunnel(8765, timeout_s=5.0, headless=False)
            url = tun.start()
            self.assertEqual(url, "https://mybox.tailnet.ts.net")
            m_wb.assert_called_once_with("https://login.tailscale.com/f/funnel?node=n1")
            tun.stop()

        self.assertTrue(any("install.sh" in " ".join(c) for c in calls))
        self.assertTrue(any(c[-2:] == ["--https=443", "off"] for c in calls))

        # 3. _send_json() swallows BrokenPipeError cleanly
        ctx = SilisMCPContext(ide=None)
        self._ctxs.append(ctx)
        srv = SilisMCPServer(context=ctx, port=0)
        port = srv.start()
        try:
            import socket
            s = socket.create_connection(("127.0.0.1", port), timeout=5)
            s.sendall(b"GET /health HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
            s.close()  # abrupt client close -> server hits BrokenPipeError/ConnectionResetError
        finally:
            srv.stop()

    def test_07_persistent_oauth_reconnect_refresh_and_revoke(self):
        import base64
        import hashlib
        import http.client
        import json
        import re
        import stat
        import urllib.parse
        from mcp.oauth import LocalOAuth2Provider, list_oauth_clients, revoke_oauth_clients
        from mcp.protocol import SilisMCPServer
        from mcp.registry import SilisMCPContext

        with tempfile.TemporaryDirectory(prefix="silis_3d_oauth_") as td:
            state_file = os.path.join(td, "mcp_oauth_state.json")
            issuer = "https://reconnect-test.tailnet.ts.net"
            redir = "https://chatgpt.com/connector_platform_oauth_redirect"
            verifier = "reconnect_pkce_verifier_string_0123456789"
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")

            ctx1 = SilisMCPContext(ide=None, remote_mode=True, remote_workspace_root=td)
            self._ctxs.append(ctx1)
            oauth1 = LocalOAuth2Provider(issuer=issuer, pin="ABCD-2345", state_path=state_file)
            srv1 = SilisMCPServer(context=ctx1, port=0, oauth_provider=oauth1)
            port1 = srv1.start()
            try:
                c_reg = http.client.HTTPConnection("127.0.0.1", port1, timeout=5)
                c_reg.request(
                    "POST",
                    "/oauth/register",
                    body=json.dumps({"client_name": "ChatGPT-Persist", "redirect_uris": [redir]}),
                    headers={"Content-Type": "application/json"},
                )
                reg = json.loads(c_reg.getresponse().read().decode())
                c_reg.close()
                cid = reg["client_id"]

                q = urllib.parse.urlencode({
                    "client_id": cid, "redirect_uri": redir, "response_type": "code",
                    "code_challenge": challenge, "code_challenge_method": "S256",
                    "resource": f"{issuer}/mcp",
                })
                cg = http.client.HTTPConnection("127.0.0.1", port1, timeout=5)
                cg.request("GET", f"/oauth/authorize?{q}")
                page = cg.getresponse().read().decode()
                cg.close()
                csrf = re.search(r'name="csrf_token"\s+value="([^"]+)"', page).group(1)

                cp = http.client.HTTPConnection("127.0.0.1", port1, timeout=5)
                cp.request(
                    "POST",
                    "/oauth/authorize",
                    body=urllib.parse.urlencode({
                        "client_id": cid, "redirect_uri": redir, "code_challenge": challenge,
                        "code_challenge_method": "S256", "pin": "ABCD-2345", "accept_risk": "on",
                        "csrf_token": csrf, "resource": f"{issuer}/mcp",
                    }),
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                )
                rp = cp.getresponse()
                self.assertEqual(rp.status, 302)
                code = urllib.parse.parse_qs(urllib.parse.urlparse(rp.getheader("Location")).query)["code"][0]
                cp.close()

                ct = http.client.HTTPConnection("127.0.0.1", port1, timeout=5)
                ct.request(
                    "POST",
                    "/oauth/token",
                    body=urllib.parse.urlencode({
                        "grant_type": "authorization_code", "code": code, "client_id": cid,
                        "redirect_uri": redir, "code_verifier": verifier, "resource": f"{issuer}/mcp",
                    }),
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                )
                tok_resp = json.loads(ct.getresponse().read().decode())
                ct.close()
                access_tok = tok_resp["access_token"]
                refresh_tok = tok_resp["refresh_token"]
                self.assertEqual(tok_resp["expires_in"], 86400)
            finally:
                srv1.stop()

            # Verify 0o600 permissions and zero plaintext tokens on disk
            self.assertTrue(os.path.isfile(state_file))
            self.assertEqual(stat.S_IMODE(os.stat(state_file).st_mode), 0o600)
            raw_disk = open(state_file, "r", encoding="utf-8").read()
            self.assertNotIn(access_tok, raw_disk)
            self.assertNotIn(refresh_tok, raw_disk)
            self.assertIn(hashlib.sha256(access_tok.encode()).hexdigest(), raw_disk)
            self.assertIn(hashlib.sha256(refresh_tok.encode()).hexdigest(), raw_disk)
            self.assertEqual(len(list_oauth_clients(state_file)), 1)

            # Simulated server restart: brand new LocalOAuth2Provider + SilisMCPServer
            ctx2 = SilisMCPContext(ide=None, remote_mode=True, remote_workspace_root=td)
            self._ctxs.append(ctx2)
            oauth2 = LocalOAuth2Provider(issuer=issuer, state_path=state_file)
            self.assertIn("refresh_token", oauth2.authorization_server_metadata()["grant_types_supported"])
            srv2 = SilisMCPServer(context=ctx2, port=0, oauth_provider=oauth2)
            port2 = srv2.start()
            try:
                # Old access_token succeeds immediately on restarted server
                cm = http.client.HTTPConnection("127.0.0.1", port2, timeout=5)
                cm.request(
                    "POST",
                    "/mcp",
                    body=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}}),
                    headers={"Content-Type": "application/json", "Authorization": f"Bearer {access_tok}"},
                )
                rm = cm.getresponse()
                self.assertEqual(rm.status, 200)
                cm.close()

                # Refresh token exchanges for new access_token & rotates refresh_token
                cr = http.client.HTTPConnection("127.0.0.1", port2, timeout=5)
                cr.request(
                    "POST",
                    "/oauth/token",
                    body=urllib.parse.urlencode({
                        "grant_type": "refresh_token", "refresh_token": refresh_tok,
                        "client_id": cid, "resource": f"{issuer}/mcp",
                    }),
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                )
                rr = cr.getresponse()
                self.assertEqual(rr.status, 200)
                refreshed = json.loads(rr.read().decode())
                cr.close()
                self.assertNotEqual(refreshed["access_token"], access_tok)
                self.assertNotEqual(refreshed["refresh_token"], refresh_tok)

                # Replay of old refresh_token is rejected (400)
                cr2 = http.client.HTTPConnection("127.0.0.1", port2, timeout=5)
                cr2.request(
                    "POST",
                    "/oauth/token",
                    body=urllib.parse.urlencode({
                        "grant_type": "refresh_token", "refresh_token": refresh_tok,
                        "client_id": cid, "resource": f"{issuer}/mcp",
                    }),
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                )
                self.assertEqual(cr2.getresponse().status, 400)
                cr2.close()
            finally:
                srv2.stop()

            # Revoke wipes state and fresh server rejects old token (401)
            self.assertEqual(revoke_oauth_clients(state_file), 1)
            self.assertFalse(os.path.exists(state_file))
            ctx3 = SilisMCPContext(ide=None, remote_mode=True, remote_workspace_root=td)
            self._ctxs.append(ctx3)
            oauth3 = LocalOAuth2Provider(issuer=issuer, state_path=state_file)
            srv3 = SilisMCPServer(context=ctx3, port=0, oauth_provider=oauth3)
            port3 = srv3.start()
            try:
                cm3 = http.client.HTTPConnection("127.0.0.1", port3, timeout=5)
                cm3.request(
                    "POST",
                    "/mcp",
                    body=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}),
                    headers={"Content-Type": "application/json", "Authorization": f"Bearer {refreshed['access_token']}"},
                )
                self.assertEqual(cm3.getresponse().status, 401)
                cm3.close()
            finally:
                srv3.stop()

    def test_08_idempotent_tailscale_restart_no_sudo(self):
        import json
        from unittest import mock
        from mcp.tunnel import TailscaleFunnel

        calls = []

        def _fake_run(cmd, **_kw):
            calls.append(list(cmd))
            m = mock.MagicMock()
            if cmd[1:3] == ["status", "--json"]:
                m.returncode = 0
                m.stdout = json.dumps({"BackendState": "Running", "Self": {"DNSName": "readybox.tailnet.ts.net."}})
                m.stderr = ""
            elif cmd[1:3] == ["funnel", "status"]:
                m.returncode = 0
                m.stdout = "https://readybox.tailnet.ts.net\n"
                m.stderr = ""
            elif cmd[1:3] == ["debug", "prefs"]:
                m.returncode = 1
                m.stdout = ""
                m.stderr = "permission denied"
            else:
                m.returncode = 0
                m.stdout = ""
                m.stderr = ""
            return m

        with tempfile.TemporaryDirectory(prefix="silis_3d_ts_") as td:
            ts_state = os.path.join(td, "tailscale_state.json")
            with mock.patch("mcp.tunnel.shutil.which", return_value="/usr/bin/tailscale"), \
                 mock.patch("mcp.tunnel.subprocess.run", side_effect=_fake_run):
                tun = TailscaleFunnel(8765, timeout_s=5.0, headless=True, state_path=ts_state)
                url = tun.prepare()
                self.assertEqual(url, "https://readybox.tailnet.ts.net")
                self.assertTrue(os.path.isfile(ts_state))

        self.assertFalse(any("sudo" in c for c in calls), f"Unexpected sudo call: {calls}")
        self.assertFalse(any("up" in c or "set" in c for c in calls), f"Unexpected up/set call: {calls}")

    def test_09_google_gemini_oauth_dcr_refresh_and_revoke(self):
        import base64
        import hashlib
        import http.client
        import json
        import re
        import urllib.parse

        from mcp.oauth import LocalOAuth2Provider
        from mcp.protocol import SilisMCPServer
        from mcp.registry import SilisMCPContext

        with tempfile.TemporaryDirectory(prefix="silis_gemini_oauth_") as td:
            state_file = os.path.join(td, "mcp_oauth_state.json")
            issuer = "https://geminibox.tailnet.ts.net"
            ctx = SilisMCPContext(ide=None, remote_mode=True, remote_workspace_root=td)
            self._ctxs.append(ctx)
            oauth = LocalOAuth2Provider(issuer=issuer, state_path=state_file)
            srv = SilisMCPServer(context=ctx, port=0, oauth_provider=oauth)
            port = srv.start()
            try:
                # 1. Discovery metadata
                c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                c.request("GET", "/.well-known/oauth-protected-resource/mcp")
                r_prm = c.getresponse()
                self.assertEqual(r_prm.status, 200)
                r_prm.read()

                c.request("GET", "/.well-known/oauth-authorization-server")
                r_as = c.getresponse()
                self.assertEqual(r_as.status, 200)
                meta = json.loads(r_as.read().decode("utf-8"))
                self.assertIn("mcp:tools", meta.get("scopes_supported", []))
                self.assertEqual(meta.get("revocation_endpoint"), f"{issuer}/oauth/revoke")
                self.assertIn("client_secret_post", meta.get("token_endpoint_auth_methods_supported", []))
                self.assertIn("client_secret_basic", meta.get("token_endpoint_auth_methods_supported", []))

                # 2. DCR with all 6 official Google Gemini redirect URIs + client_secret_post
                gemini_redirects = [
                    "https://oauth-redirect.googleusercontent.com/r/1",
                    "https://oauth-redirect.googleusercontent.com/r/2",
                    "https://oauth-redirect-sandbox.googleusercontent.com/r/1",
                    "https://oauth-redirect-sandbox.googleusercontent.com/r/2",
                    "https://oauth-redirect-test.googleusercontent.com/r/1",
                    "https://oauth-redirect-test.googleusercontent.com/r/2",
                ]
                c.request(
                    "POST",
                    "/oauth/register",
                    body=json.dumps({
                        "client_name": "Gemini Connected App",
                        "redirect_uris": gemini_redirects,
                        "token_endpoint_auth_method": "client_secret_post",
                    }),
                    headers={"Content-Type": "application/json"},
                )
                r_reg = c.getresponse()
                self.assertEqual(r_reg.status, 201)
                reg = json.loads(r_reg.read().decode("utf-8"))
                cid = reg["client_id"]
                csecret = reg["client_secret"]
                self.assertTrue(csecret)

                # Confirm zero plaintext client_secret on disk
                with open(state_file, "r", encoding="utf-8") as sf:
                    self.assertNotIn(csecret, sf.read())

                # 3. Evil googleusercontent subdomain must still be rejected with 400
                c.request(
                    "POST",
                    "/oauth/register",
                    body=json.dumps({
                        "client_name": "Evil",
                        "redirect_uris": ["https://evil.googleusercontent.com/cb"],
                    }),
                    headers={"Content-Type": "application/json"},
                )
                r_evil = c.getresponse()
                self.assertEqual(r_evil.status, 400)
                r_evil.read()

                # 4. Authorize -> Token (with client_secret + PKCE) -> /mcp (200)
                verifier = "gemini_pkce_verifier_123456789012345678901234567890"
                challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
                redir_target = gemini_redirects[0]
                c.request(
                    "GET",
                    f"/oauth/authorize?client_id={urllib.parse.quote(cid)}"
                    f"&redirect_uri={urllib.parse.quote(redir_target)}"
                    f"&code_challenge={urllib.parse.quote(challenge)}&code_challenge_method=S256"
                    f"&resource={urllib.parse.quote(issuer + '/mcp')}&state=st1",
                )
                r_get_auth = c.getresponse()
                html = r_get_auth.read().decode("utf-8")
                m_csrf = re.search(r'name="csrf_token"\s+value="([^"]+)"', html)
                self.assertIsNotNone(m_csrf)

                c.request(
                    "POST",
                    "/oauth/authorize",
                    body=urllib.parse.urlencode({
                        "client_id": cid,
                        "redirect_uri": redir_target,
                        "code_challenge": challenge,
                        "code_challenge_method": "S256",
                        "resource": f"{issuer}/mcp",
                        "state": "st1",
                        "pin": oauth.pin_digits,
                        "csrf_token": m_csrf.group(1),
                        "accept_risk": "on",
                    }),
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                )
                r_post_auth = c.getresponse()
                self.assertEqual(r_post_auth.status, 302)
                loc = r_post_auth.getheader("Location")
                r_post_auth.read()
                code = urllib.parse.parse_qs(urllib.parse.urlparse(loc).query)["code"][0]

                c.request(
                    "POST",
                    "/oauth/token",
                    body=urllib.parse.urlencode({
                        "grant_type": "authorization_code",
                        "code": code,
                        "client_id": cid,
                        "client_secret": csecret,
                        "redirect_uri": redir_target,
                        "code_verifier": verifier,
                        "resource": f"{issuer}/mcp",
                    }),
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                )
                r_tok = c.getresponse()
                self.assertEqual(r_tok.status, 200)
                tok = json.loads(r_tok.read().decode("utf-8"))
                acc = tok["access_token"]
                ref = tok["refresh_token"]

                c.request(
                    "POST",
                    "/mcp",
                    body=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}),
                    headers={"Content-Type": "application/json", "Authorization": f"Bearer {acc}"},
                )
                r_mcp = c.getresponse()
                self.assertEqual(r_mcp.status, 200)
                r_mcp.read()

                # 5. Refresh preserves Google refresh_token
                c.request(
                    "POST",
                    "/oauth/token",
                    body=urllib.parse.urlencode({
                        "grant_type": "refresh_token",
                        "refresh_token": ref,
                        "client_id": cid,
                        "client_secret": csecret,
                        "resource": f"{issuer}/mcp",
                    }),
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                )
                r_ref = c.getresponse()
                self.assertEqual(r_ref.status, 200)
                ref_body = json.loads(r_ref.read().decode("utf-8"))
                self.assertEqual(ref_body["refresh_token"], ref)
                acc2 = ref_body["access_token"]

                # 6. RFC 7009 /oauth/revoke invalidates access_token -> subsequent /mcp returns 401
                c.request(
                    "POST",
                    "/oauth/revoke",
                    body=urllib.parse.urlencode({
                        "token": acc2,
                        "client_id": cid,
                        "client_secret": csecret,
                    }),
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                )
                r_rev = c.getresponse()
                self.assertEqual(r_rev.status, 200)
                r_rev.read()

                c.request(
                    "POST",
                    "/mcp",
                    body=json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
                    headers={"Content-Type": "application/json", "Authorization": f"Bearer {acc2}"},
                )
                r_mcp2 = c.getresponse()
                self.assertEqual(r_mcp2.status, 401)
                r_mcp2.read()
                c.close()
            finally:
                srv.stop()

    def test_10_static_manual_client_id_secret_fallback(self):
        import base64
        import hashlib
        import http.client
        import json
        import re
        import urllib.parse

        from mcp.oauth import LocalOAuth2Provider, create_static_oauth_client, list_oauth_clients
        from mcp.protocol import SilisMCPServer
        from mcp.registry import SilisMCPContext

        with tempfile.TemporaryDirectory(prefix="silis_static_oauth_") as td:
            state_file = os.path.join(td, "mcp_oauth_state.json")
            created = create_static_oauth_client(
                client_name="Manual Gemini Client",
                state_path=state_file,
            )
            cid = created["client_id"]
            csecret = created["client_secret"]
            self.assertTrue(cid.startswith("silis_client_"))
            self.assertTrue(csecret.startswith("silis_sec_"))
            self.assertEqual(os.stat(state_file).st_mode & 0o777, 0o600)
            with open(state_file, "r", encoding="utf-8") as sf:
                raw_disk = sf.read()
            self.assertNotIn(csecret, raw_disk)
            self.assertIn(hashlib.sha256(csecret.encode("utf-8")).hexdigest(), raw_disk)
            listed = list_oauth_clients(state_file)
            self.assertEqual(len(listed), 1)
            self.assertTrue(listed[0].get("static"))

            # Start server with a different/Tailscale issuer — static client (issuer="*") must load
            issuer = "https://staticbox.tailnet.ts.net"
            ctx = SilisMCPContext(ide=None, remote_mode=True, remote_workspace_root=td)
            self._ctxs.append(ctx)
            oauth = LocalOAuth2Provider(issuer=issuer, state_path=state_file)
            srv = SilisMCPServer(context=ctx, port=0, oauth_provider=oauth)
            port = srv.start()
            try:
                c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                gemini_redir = "https://oauth-redirect.googleusercontent.com/r/manual"

                # Disallowed redirect host must be rejected (400)
                c.request(
                    "GET",
                    f"/oauth/authorize?client_id={urllib.parse.quote(cid)}"
                    f"&redirect_uri={urllib.parse.quote('https://evil.example/cb')}&state=s0",
                )
                r_bad_redir = c.getresponse()
                self.assertEqual(r_bad_redir.status, 400)
                r_bad_redir.read()

                # 1. Confidential static flow WITHOUT PKCE -> Authorization: Basic on /oauth/token
                c.request(
                    "GET",
                    f"/oauth/authorize?client_id={urllib.parse.quote(cid)}"
                    f"&redirect_uri={urllib.parse.quote(gemini_redir)}"
                    f"&resource={urllib.parse.quote(issuer + '/mcp')}&state=s1",
                )
                html_1 = c.getresponse().read().decode("utf-8")
                csrf_1 = re.search(r'name="csrf_token"\s+value="([^"]+)"', html_1).group(1)

                c.request(
                    "POST",
                    "/oauth/authorize",
                    body=urllib.parse.urlencode({
                        "client_id": cid,
                        "redirect_uri": gemini_redir,
                        "resource": f"{issuer}/mcp",
                        "state": "s1",
                        "pin": oauth.pin_digits,
                        "csrf_token": csrf_1,
                        "accept_risk": "on",
                    }),
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                )
                r_auth1 = c.getresponse()
                self.assertEqual(r_auth1.status, 302)
                code1 = urllib.parse.parse_qs(urllib.parse.urlparse(r_auth1.getheader("Location")).query)["code"][0]
                r_auth1.read()

                # Wrong client_secret -> 401
                bad_basic = base64.b64encode(f"{cid}:wrong_secret".encode("utf-8")).decode("ascii")
                c.request(
                    "POST",
                    "/oauth/token",
                    body=urllib.parse.urlencode({
                        "grant_type": "authorization_code",
                        "code": code1,
                        "redirect_uri": gemini_redir,
                        "resource": f"{issuer}/mcp",
                    }),
                    headers={"Content-Type": "application/x-www-form-urlencoded", "Authorization": f"Basic {bad_basic}"},
                )
                r_bad_sec = c.getresponse()
                self.assertEqual(r_bad_sec.status, 401)
                r_bad_sec.read()

                # Re-authorize and exchange with valid Authorization: Basic
                oauth._pin_used = False
                c.request(
                    "GET",
                    f"/oauth/authorize?client_id={urllib.parse.quote(cid)}"
                    f"&redirect_uri={urllib.parse.quote(gemini_redir)}"
                    f"&resource={urllib.parse.quote(issuer + '/mcp')}&state=s2",
                )
                html_2 = c.getresponse().read().decode("utf-8")
                csrf_2 = re.search(r'name="csrf_token"\s+value="([^"]+)"', html_2).group(1)
                c.request(
                    "POST",
                    "/oauth/authorize",
                    body=urllib.parse.urlencode({
                        "client_id": cid,
                        "redirect_uri": gemini_redir,
                        "resource": f"{issuer}/mcp",
                        "state": "s2",
                        "pin": oauth.pin_digits,
                        "csrf_token": csrf_2,
                        "accept_risk": "on",
                    }),
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                )
                r_auth2 = c.getresponse()
                self.assertEqual(r_auth2.status, 302)
                code2 = urllib.parse.parse_qs(urllib.parse.urlparse(r_auth2.getheader("Location")).query)["code"][0]
                r_auth2.read()

                good_basic = base64.b64encode(
                    f"{urllib.parse.quote_plus(cid)}:{urllib.parse.quote_plus(csecret)}".encode("utf-8")
                ).decode("ascii")
                c.request(
                    "POST",
                    "/oauth/token",
                    body=urllib.parse.urlencode({
                        "grant_type": "authorization_code",
                        "code": code2,
                        "redirect_uri": gemini_redir,
                        "resource": f"{issuer}/mcp",
                    }),
                    headers={"Content-Type": "application/x-www-form-urlencoded", "Authorization": f"Basic {good_basic}"},
                )
                r_tok2 = c.getresponse()
                self.assertEqual(r_tok2.status, 200)
                tok2 = json.loads(r_tok2.read().decode("utf-8"))

                c.request(
                    "POST",
                    "/mcp",
                    body=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}),
                    headers={"Content-Type": "application/json", "Authorization": f"Bearer {tok2['access_token']}"},
                )
                r_mcp2 = c.getresponse()
                self.assertEqual(r_mcp2.status, 200)
                r_mcp2.read()

                # 2. Static flow WITH PKCE + client_secret_post
                verifier = "static_pkce_verifier_123456789012345678901234567890"
                challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
                oauth._pin_used = False
                c.request(
                    "GET",
                    f"/oauth/authorize?client_id={urllib.parse.quote(cid)}"
                    f"&redirect_uri={urllib.parse.quote(gemini_redir)}"
                    f"&code_challenge={urllib.parse.quote(challenge)}&code_challenge_method=S256"
                    f"&resource={urllib.parse.quote(issuer + '/mcp')}&state=s3",
                )
                html_3 = c.getresponse().read().decode("utf-8")
                csrf_3 = re.search(r'name="csrf_token"\s+value="([^"]+)"', html_3).group(1)
                c.request(
                    "POST",
                    "/oauth/authorize",
                    body=urllib.parse.urlencode({
                        "client_id": cid,
                        "redirect_uri": gemini_redir,
                        "code_challenge": challenge,
                        "code_challenge_method": "S256",
                        "resource": f"{issuer}/mcp",
                        "state": "s3",
                        "pin": oauth.pin_digits,
                        "csrf_token": csrf_3,
                        "accept_risk": "on",
                    }),
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                )
                r_auth3 = c.getresponse()
                self.assertEqual(r_auth3.status, 302)
                code3 = urllib.parse.parse_qs(urllib.parse.urlparse(r_auth3.getheader("Location")).query)["code"][0]
                r_auth3.read()

                c.request(
                    "POST",
                    "/oauth/token",
                    body=urllib.parse.urlencode({
                        "grant_type": "authorization_code",
                        "code": code3,
                        "client_id": cid,
                        "client_secret": csecret,
                        "redirect_uri": gemini_redir,
                        "code_verifier": verifier,
                        "resource": f"{issuer}/mcp",
                    }),
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                )
                r_tok3 = c.getresponse()
                self.assertEqual(r_tok3.status, 200)
                tok3 = json.loads(r_tok3.read().decode("utf-8"))

                c.request(
                    "POST",
                    "/mcp",
                    body=json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
                    headers={"Content-Type": "application/json", "Authorization": f"Bearer {tok3['access_token']}"},
                )
                r_mcp3 = c.getresponse()
                self.assertEqual(r_mcp3.status, 200)
                r_mcp3.read()
                c.close()
            finally:
                srv.stop()

    def test_11_chunked_token_exchange_and_chatgpt_pkce_roundtrip(self) -> None:
        import socket
        with tempfile.TemporaryDirectory(prefix="silis_chunk_oauth_") as td:
            ctx = SilisMCPContext(ide=None, remote_mode=True, remote_workspace_root=td)
            self._ctxs.append(ctx)
            oauth = LocalOAuth2Provider(
                issuer="http://127.0.0.1:0",
                state_path=os.path.join(td, "oauth_state.json"),
            )
            srv = SilisMCPServer(ctx, port=0, remote_mode=True, oauth_provider=oauth)
            port = srv.start()
            issuer = f"http://127.0.0.1:{port}"
            oauth.issuer = issuer
            oauth.expected_resource = f"{issuer}/mcp"
            try:
                c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                redir = "https://chatgpt.com/connector_platform_oauth_redirect"
                c.request(
                    "POST",
                    "/oauth/register",
                    body=json.dumps({
                        "client_name": "ChatGPT",
                        "redirect_uris": [redir],
                        "token_endpoint_auth_method": "none",
                    }),
                    headers={"Content-Type": "application/json"},
                )
                r_reg = c.getresponse()
                self.assertEqual(r_reg.status, 201)
                cid = json.loads(r_reg.read().decode("utf-8"))["client_id"]

                verifier = secrets.token_urlsafe(32)
                challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
                q = urllib.parse.urlencode({
                    "client_id": cid,
                    "redirect_uri": redir,
                    "response_type": "code",
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "scope": "mcp:tools",
                    "state": "gpt_state_1",
                    "resource": f"{issuer}/mcp",
                })
                c.request("GET", f"/oauth/authorize?{q}")
                r_get = c.getresponse()
                self.assertEqual(r_get.status, 200)
                html_txt = r_get.read().decode("utf-8")
                csrf = re.search(r'name="csrf_token"\s+value="([^"]+)"', html_txt).group(1)

                c.request(
                    "POST",
                    "/oauth/authorize",
                    body=urllib.parse.urlencode({
                        "client_id": cid,
                        "redirect_uri": redir,
                        "response_type": "code",
                        "code_challenge": challenge,
                        "code_challenge_method": "S256",
                        "scope": "mcp:tools",
                        "state": "gpt_state_1",
                        "resource": f"{issuer}/mcp",
                        "pin": oauth.pin_digits,
                        "csrf_token": csrf,
                        "accept_risk": "on",
                    }),
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                )
                r_post = c.getresponse()
                self.assertEqual(r_post.status, 302)
                loc = urllib.parse.urlparse(r_post.getheader("Location"))
                qs = urllib.parse.parse_qs(loc.query)
                self.assertEqual(qs["state"][0], "gpt_state_1")
                self.assertEqual(qs["iss"][0], issuer)
                code = qs["code"][0]
                r_post.read()
                c.close()

                # Raw HTTP/1.1 chunked POST /oauth/token (no Content-Length, simulates Tailscale HTTP/2->1.1 proxy)
                tok_form = urllib.parse.urlencode({
                    "grant_type": "authorization_code",
                    "code": code,
                    "client_id": cid,
                    "redirect_uri": redir,
                    "code_verifier": verifier,
                    "resource": f"{issuer}/mcp",
                }).encode("utf-8")
                mid = len(tok_form) // 2
                c1, c2 = tok_form[:mid], tok_form[mid:]
                chunked_body = (
                    f"{len(c1):x}\r\n".encode("ascii") + c1 + b"\r\n"
                    + f"{len(c2):x}\r\n".encode("ascii") + c2 + b"\r\n"
                    + b"0\r\n\r\n"
                )
                raw_req = (
                    f"POST /oauth/token HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{port}\r\n"
                    f"Content-Type: application/x-www-form-urlencoded\r\n"
                    f"Transfer-Encoding: chunked\r\n"
                    f"Connection: close\r\n\r\n"
                ).encode("ascii") + chunked_body
                with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
                    sock.sendall(raw_req)
                    resp_raw = b""
                    while True:
                        buf = sock.recv(4096)
                        if not buf:
                            break
                        resp_raw += buf
                head_txt, body_txt = resp_raw.decode("utf-8").split("\r\n\r\n", 1)
                self.assertIn("200 OK", head_txt)
                tok_json = json.loads(body_txt)
                self.assertEqual(tok_json["scope"], "mcp:tools")

                # Chunked POST /mcp with Bearer token
                mcp_body = json.dumps({"jsonrpc": "2.0", "id": 99, "method": "tools/list"}).encode("utf-8")
                mcp_chunked = f"{len(mcp_body):x}\r\n".encode("ascii") + mcp_body + b"\r\n0\r\n\r\n"
                mcp_req = (
                    f"POST /mcp HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{port}\r\n"
                    f"Authorization: Bearer {tok_json['access_token']}\r\n"
                    f"Content-Type: application/json\r\n"
                    f"Transfer-Encoding: chunked\r\n"
                    f"Connection: close\r\n\r\n"
                ).encode("ascii") + mcp_chunked
                with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
                    sock.sendall(mcp_req)
                    mcp_raw = b""
                    while True:
                        buf = sock.recv(4096)
                        if not buf:
                            break
                        mcp_raw += buf
                mcp_head, mcp_resp_body = mcp_raw.decode("utf-8").split("\r\n\r\n", 1)
                self.assertIn("200 OK", mcp_head)
                self.assertIn("tools", mcp_resp_body)
            finally:
                srv.stop()

    def test_12_discovery_callback_id_and_reroll(self) -> None:
        # 1. ChatGPT callback-ID redirect URI validation
        self.assertEqual(
            validate_ai_redirect_uri("https://chatgpt.com/connector/oauth/abc123"),
            "https://chatgpt.com/connector/oauth/abc123",
        )
        with self.assertRaises(ValueError):
            validate_ai_redirect_uri("https://chatgpt.com/connector/oauth/")
        with self.assertRaises(ValueError):
            validate_ai_redirect_uri("https://chatgpt.com/connector/oauth/abc123?foo=1")

        # 2. RFC 9728 & OpenID discovery + reroll_mcp_endpoint()
        with tempfile.TemporaryDirectory(prefix="silis_reroll_") as td:
            ctx = SilisMCPContext(ide=None, remote_mode=True, remote_workspace_root=td)
            self._ctxs.append(ctx)
            oauth = LocalOAuth2Provider(
                issuer="http://127.0.0.1:0",
                state_path=os.path.join(td, "oauth_state.json"),
            )
            srv = SilisMCPServer(ctx, port=0, remote_mode=True, oauth_provider=oauth)
            port = srv.start()
            issuer = f"http://127.0.0.1:{port}"
            oauth.issuer = issuer
            oauth.expected_resource = f"{issuer}{oauth.mcp_path}"
            try:
                c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                for disc_p in (
                    "/.well-known/oauth-protected-resource",
                    "/.well-known/oauth-protected-resource/mcp",
                    "/.well-known/oauth-authorization-server",
                    "/.well-known/oauth-authorization-server/mcp",
                    "/.well-known/openid-configuration",
                    "/.well-known/openid-configuration/mcp",
                ):
                    c.request("GET", disc_p)
                    r = c.getresponse()
                    self.assertEqual(r.status, 200, disc_p)
                    r.read()

                # Reroll /mcp -> /mcp-<4hex>
                old_pin = oauth.pin_digits
                rr = srv.reroll_mcp_endpoint()
                new_path = rr["mcp_path"]
                self.assertRegex(new_path, r"^/mcp-[0-9a-f]{4}$")
                self.assertEqual(oauth.expected_resource, f"{issuer}{new_path}")
                self.assertNotEqual(oauth.pin_digits, old_pin)

                # Unauthenticated POST to new path returns 401 with WWW-Authenticate pointing to new resource_metadata
                c.request("POST", new_path, body=b"{}", headers={"Content-Type": "application/json"})
                r401 = c.getresponse()
                self.assertEqual(r401.status, 401)
                www_auth = r401.getheader("WWW-Authenticate") or ""
                self.assertIn(f"/.well-known/oauth-protected-resource{new_path}", www_auth)
                r401.read()

                # Old /mcp path returns 404 after reroll
                tok_val = "tok_test_123"
                oauth._tokens[hashlib.sha256(tok_val.encode("utf-8")).hexdigest()] = {
                    "client_id": "test",
                    "issuer": issuer,
                    "resource": oauth.expected_resource,
                    "expires_at": 9999999999.0,
                }
                c2 = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                c2.request("POST", "/mcp", body=b"{}", headers={"Content-Type": "application/json", "Authorization": f"Bearer {tok_val}"})
                r_old = c2.getresponse()
                self.assertEqual(r_old.status, 404)
                r_old.read()
                c2.close()
                c.close()
            finally:
                srv.stop()

    def test_13_head_discovery_and_health_preflight(self) -> None:
        from mcp.tunnel import TailscaleFunnel

        with tempfile.TemporaryDirectory(prefix="silis_head_") as td:
            ctx = SilisMCPContext(ide=None, remote_mode=True, remote_workspace_root=td)
            self._ctxs.append(ctx)
            oauth = LocalOAuth2Provider(
                issuer="http://127.0.0.1:0",
                state_path=os.path.join(td, "oauth_state.json"),
            )
            srv = SilisMCPServer(ctx, port=0, remote_mode=True, oauth_provider=oauth)
            port = srv.start()
            issuer = f"http://127.0.0.1:{port}"
            oauth.issuer = issuer
            oauth.expected_resource = f"{issuer}{oauth.mcp_path}"
            try:
                c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                for p in (
                    "/.well-known/oauth-protected-resource",
                    "/.well-known/oauth-authorization-server",
                    "/.well-known/openid-configuration",
                ):
                    c.request("HEAD", p)
                    r = c.getresponse()
                    self.assertEqual(r.status, 200, p)
                    self.assertEqual(r.read(), b"")
                c.close()
            finally:
                srv.stop()

        # Tailscale Health Fortinet/x509 pre-flight check
        def _fake_bad_health(cmd, **_kw):
            m = mock.MagicMock()
            m.returncode = 0
            m.stdout = json.dumps({
                "BackendState": "Stopped",
                "Health": ["controlplane: x509: certificate signed by Fortinet_CA"],
            })
            m.stderr = ""
            return m

        with mock.patch("mcp.tunnel.shutil.which", return_value="/usr/bin/tailscale"), \
             mock.patch("mcp.tunnel.subprocess.run", side_effect=_fake_bad_health):
            tun = TailscaleFunnel(8765, headless=True)
            with self.assertRaises(RuntimeError) as cm:
                tun.prepare()
            self.assertIn("Fortinet", str(cm.exception))

    def test_14_reroll_end_to_end_oauth_and_tools_list(self) -> None:
        with tempfile.TemporaryDirectory(prefix="silis_reroll_e2e_") as td:
            ctx = SilisMCPContext(ide=None, remote_mode=True, remote_workspace_root=td)
            self._ctxs.append(ctx)
            state_p = os.path.join(td, "oauth_state.json")
            oauth = LocalOAuth2Provider(issuer="http://127.0.0.1:0", state_path=state_p)
            rr = oauth.reroll_mcp_endpoint()
            mcp_path = rr["mcp_path"]
            self.assertRegex(mcp_path, r"^/mcp-[0-9a-f]{4}$")

            srv = SilisMCPServer(ctx, port=0, remote_mode=True, oauth_provider=oauth)
            port = srv.start()
            issuer = f"http://127.0.0.1:{port}"
            oauth.issuer = issuer
            oauth.expected_resource = f"{issuer}{mcp_path}"
            try:
                c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                redir = "https://chatgpt.com/connector/oauth/cb999"
                c.request(
                    "POST",
                    "/oauth/register",
                    body=json.dumps({"client_name": "ChatGPT", "redirect_uris": [redir], "token_endpoint_auth_method": "none"}),
                    headers={"Content-Type": "application/json"},
                )
                cid = json.loads(c.getresponse().read().decode("utf-8"))["client_id"]

                verifier = secrets.token_urlsafe(32)
                challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
                q = urllib.parse.urlencode({
                    "client_id": cid, "redirect_uri": redir, "response_type": "code",
                    "code_challenge": challenge, "code_challenge_method": "S256",
                    "resource": f"{issuer}/mcp", "state": "st_rr",
                })
                c.request("GET", f"/oauth/authorize?{q}")
                html_txt = c.getresponse().read().decode("utf-8")
                csrf = re.search(r'name="csrf_token"\s+value="([^"]+)"', html_txt).group(1)

                c.request(
                    "POST",
                    "/oauth/authorize",
                    body=urllib.parse.urlencode({
                        "client_id": cid, "redirect_uri": redir, "response_type": "code",
                        "code_challenge": challenge, "code_challenge_method": "S256",
                        "resource": f"{issuer}/mcp", "state": "st_rr",
                        "pin": oauth.pin_digits, "csrf_token": csrf, "accept_risk": "on",
                    }),
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                )
                r_auth = c.getresponse()
                self.assertEqual(r_auth.status, 302)
                code = urllib.parse.parse_qs(urllib.parse.urlparse(r_auth.getheader("Location")).query)["code"][0]
                r_auth.read()

                c.request(
                    "POST",
                    "/oauth/token",
                    body=urllib.parse.urlencode({
                        "grant_type": "authorization_code", "code": code,
                        "client_id": cid, "redirect_uri": redir,
                        "code_verifier": verifier, "resource": f"{issuer}/mcp",
                    }),
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                )
                r_tok = c.getresponse()
                self.assertEqual(r_tok.status, 200)
                tok = json.loads(r_tok.read().decode("utf-8"))["access_token"]

                # initialize + tools/list on re-rolled /mcp-<4hex> path -> HTTP 200 + 10 tools
                c.request(
                    "POST",
                    mcp_path,
                    body=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
                    headers={"Content-Type": "application/json", "Authorization": f"Bearer {tok}"},
                )
                r_init = c.getresponse()
                self.assertEqual(r_init.status, 200)
                sid = r_init.getheader("Mcp-Session-Id")
                r_init.read()

                c.request(
                    "POST",
                    mcp_path,
                    body=json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
                    headers={"Content-Type": "application/json", "Authorization": f"Bearer {tok}", "Mcp-Session-Id": sid},
                )
                r_tools = c.getresponse()
                self.assertEqual(r_tools.status, 200)
                tools_list = json.loads(r_tools.read().decode("utf-8"))["result"]["tools"]
                self.assertGreaterEqual(len(tools_list), 10)
                c.close()
            finally:
                srv.stop()


if __name__ == "__main__":
    unittest.main()
