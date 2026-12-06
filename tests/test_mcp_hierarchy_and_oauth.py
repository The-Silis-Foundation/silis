import base64
import hashlib
import http.client
import json
import os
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
_SILIS_DIR = os.path.dirname(_TESTS_DIR)
_CORE_DIR = os.path.join(_SILIS_DIR, "core")
for _p in (_SILIS_DIR, _CORE_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from mcp.oauth import LocalOAuth2Provider
from mcp.protocol import SilisMCPServer
from mcp.registry import SilisMCPContext
from mcp.tunnel import CloudflareQuickTunnel, parse_trycloudflare_url


def _check_no_empty_props(schema: dict) -> list:
    bad = []
    if not isinstance(schema, dict):
        return bad
    props = schema.get("properties")
    if isinstance(props, dict):
        for k, v in props.items():
            if v == {}:
                bad.append(k)
            elif isinstance(v, dict):
                bad.extend(f"{k}.{sub}" for sub in _check_no_empty_props(v))
    return bad


class TestMCPHierarchyAndOAuth(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_cwd = os.getcwd()
        self._tmpdir = tempfile.mkdtemp(prefix="silis_mcp_2b_")
        self._ctxs = []

    def tearDown(self) -> None:
        for c in getattr(self, "_ctxs", []):
            pipe = getattr(c, "_pipeline", None)
            if pipe is not None:
                try:
                    pipe.close()
                except Exception:
                    pass
                c._pipeline = None
        try:
            from PyQt6.QtWidgets import QApplication
            app = QApplication.instance()
            if app:
                app.processEvents()
        except Exception:
            pass
        try:
            os.chdir(self._orig_cwd)
        except OSError:
            pass
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    @classmethod
    def tearDownClass(cls) -> None:
        import gc
        try:
            from PyQt6.QtWidgets import QApplication
            app = QApplication.instance()
            if app:
                for w in app.topLevelWidgets():
                    try:
                        w.close()
                        w.deleteLater()
                    except Exception:
                        pass
                app.processEvents()
                gc.collect()
                app.processEvents()
        except Exception:
            pass

    def test_01_canonical_10_tools_and_universal_envelope(self) -> None:
        old_exec = os.environ.get("SILIS_MCP_ALLOW_EXEC")
        try:
            os.environ["SILIS_MCP_ALLOW_EXEC"] = "0"
            ctx = SilisMCPContext(ide=None)
            self._ctxs.append(ctx)
            tools = ctx.list_tools()
            names = [t["name"] for t in tools]
            self.assertEqual(
                names,
                ["pdk", "project", "workspace", "rtl", "constraints", "rtl_verify", "fps", "flow", "debug", "gui"],
            )
            for t in tools:
                self.assertEqual(_check_no_empty_props(t["inputSchema"]), [], msg=f"Empty schema prop in {t['name']}")

            os.environ["SILIS_MCP_ALLOW_EXEC"] = "1"
            ctx2 = SilisMCPContext(ide=None)
            self._ctxs.append(ctx2)
            names_11 = [t["name"] for t in ctx2.list_tools()]
            self.assertEqual(len(names_11), 11)
            self.assertEqual(names_11[-1], "execute_sdk_python")
        finally:
            if old_exec is None:
                os.environ.pop("SILIS_MCP_ALLOW_EXEC", None)
            else:
                os.environ["SILIS_MCP_ALLOW_EXEC"] = old_exec

        # Universal envelope + structuredContent on success & error
        r_ok = ctx.call_tool("pdk", {"action": "list"})
        self.assertIn("structuredContent", r_ok)
        sc = r_ok["structuredContent"]
        for key in ("ok", "tool", "action", "design_rev", "duration_s", "data", "warnings", "error", "flow_state", "gui_view"):
            self.assertIn(key, sc)
        self.assertTrue(sc["ok"])
        self.assertEqual(sc["tool"], "pdk")
        self.assertEqual(sc["action"], "list")

        r_err = ctx.call_tool("fps", {"action": "bad_action"})
        self.assertTrue(r_err.get("isError"))
        sc_err = r_err["structuredContent"]
        self.assertFalse(sc_err["ok"])
        self.assertIsInstance(sc_err["error"], dict)
        self.assertIn("hint", sc_err["error"])

    def test_02_fps_declare_inspect_emit_write_tcl_and_flow_run(self) -> None:
        ctx = SilisMCPContext(ide=None)
        self._ctxs.append(ctx)
        pdir = os.path.join(self._tmpdir, "fps_proj")
        ctx.call_tool("project", {"action": "create", "name": "fps_proj", "top": "cnt", "pdk": "sky130A", "loc": pdir})
        ctx.call_tool("rtl", {
            "action": "define_rtl", "filename": "cnt.v", "lint": True,
            "content": "module cnt(input clk, output reg [3:0] q); always @(posedge clk) q <= q + 4'd1; endmodule\n",
        })
        r_syn = ctx.call_tool("flow", {"action": "run", "steps": ["synth"], "wait_seconds": 60})
        self.assertTrue(r_syn["structuredContent"]["ok"])
        self.assertEqual(r_syn["structuredContent"]["data"]["job"]["status"], "DONE")

        # budget -> declare -> inspect -> emit_tcl -> write_tcl -> flow(fps, place)
        bud = ctx.call_tool("fps", {"action": "budget", "kind": "core_budget", "target_std_util": 0.5})
        self.assertTrue(bud["structuredContent"]["ok"])

        decl = ctx.call_tool("fps", {
            "action": "declare",
            "spec": {
                "floorplan": {"die_area": [0.0, 0.0, 150.0, 150.0], "core_margin": 25.0},
                "io": {"mode": "block"},
                "pdn": {"ring": {"enabled": True}},
            },
        })
        self.assertTrue(decl["structuredContent"]["ok"])
        self.assertTrue(os.path.isfile(os.path.join(pdir, "floorplan", "fps_spec.json")))

        insp = ctx.call_tool("fps", {"action": "inspect", "section": "all"})
        self.assertEqual(insp["structuredContent"]["data"]["config"]["io"]["mode"], "block")

        emit = ctx.call_tool("fps", {"action": "emit_tcl"})
        self.assertIn("initialize_floorplan", emit["structuredContent"]["data"]["tcl"])

        # write_tcl syntax rejection
        bad_tcl = ctx.call_tool("fps", {"action": "write_tcl", "target": "fp", "content": "initialize_floorplan { unclosed"})
        self.assertTrue(bad_tcl.get("isError"))

        # valid flow run(["fps", "place"])
        r_fp = ctx.call_tool("flow", {"action": "run", "steps": ["fps", "place"], "wait_seconds": 60})
        self.assertTrue(r_fp["structuredContent"]["ok"])
        self.assertEqual(r_fp["structuredContent"]["data"]["job"]["status"], "DONE")

    def test_03_oauth_2_1_pkce_dcr_end_to_end(self) -> None:
        ctx = SilisMCPContext(ide=None)
        self._ctxs.append(ctx)
        oauth = LocalOAuth2Provider(issuer="http://127.0.0.1", pin="482917")
        srv = SilisMCPServer(context=ctx, port=0, oauth_provider=oauth, tunnel_host="demo-test.trycloudflare.com")
        port = srv.start()
        oauth.issuer = f"http://127.0.0.1:{port}"
        base = f"http://127.0.0.1:{port}"
        try:
            # 1. Unauthenticated /mcp -> 401 + RFC 9728 WWW-Authenticate
            req0 = urllib.request.Request(
                f"{base}/mcp",
                data=b'{"jsonrpc":"2.0","id":1,"method":"tools/list"}',
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(req0, timeout=5)
            self.assertEqual(cm.exception.code, 401)
            self.assertIn("resource_metadata=", cm.exception.headers.get("WWW-Authenticate", ""))

            # 2. Protected resource & authorization server metadata
            with urllib.request.urlopen(f"{base}/.well-known/oauth-protected-resource", timeout=5) as r:
                prm = json.loads(r.read().decode())
                self.assertEqual(prm["resource"], f"{base}/mcp")
            with urllib.request.urlopen(f"{base}/.well-known/oauth-authorization-server", timeout=5) as r:
                asm = json.loads(r.read().decode())
                self.assertEqual(asm["registration_endpoint"], f"{base}/oauth/register")

            # 3. Dynamic Client Registration
            reg_req = urllib.request.Request(
                f"{base}/oauth/register",
                data=json.dumps({"client_name": "Web Test", "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"]}).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(reg_req, timeout=5) as r:
                self.assertEqual(r.status, 201)
                cid = json.loads(r.read().decode())["client_id"]

            # 4. PKCE S256 challenge + wrong PIN -> 403, right PIN -> 302 code
            verifier = secrets.token_urlsafe(32)
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
            redir = "https://claude.ai/api/mcp/auth_callback"

            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            bad_form = urllib.parse.urlencode({
                "client_id": cid, "redirect_uri": redir, "code_challenge": challenge,
                "code_challenge_method": "S256", "state": "s1", "pin": "000-000",
            })
            conn.request("POST", "/oauth/authorize", body=bad_form, headers={"Content-Type": "application/x-www-form-urlencoded"})
            self.assertEqual(conn.getresponse().status, 403)
            conn.close()

            good_form = urllib.parse.urlencode({
                "client_id": cid, "redirect_uri": redir, "code_challenge": challenge,
                "code_challenge_method": "S256", "state": "s1", "pin": "482-917",
            })
            conn2 = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn2.request("POST", "/oauth/authorize", body=good_form, headers={"Content-Type": "application/x-www-form-urlencoded"})
            r_auth = conn2.getresponse()
            self.assertEqual(r_auth.status, 302)
            loc = r_auth.getheader("Location")
            conn2.close()
            code = urllib.parse.parse_qs(urllib.parse.urlparse(loc).query)["code"][0]

            # 5. Token exchange: bad verifier -> 400, valid verifier -> 200 Bearer token
            bad_tok = urllib.parse.urlencode({
                "grant_type": "authorization_code", "code": code,
                "client_id": cid, "redirect_uri": redir, "code_verifier": "wrong_verifier",
            })
            try:
                urllib.request.urlopen(urllib.request.Request(f"{base}/oauth/token", data=bad_tok.encode(), method="POST"), timeout=5)
                self.fail("Expected 400 for wrong PKCE verifier")
            except urllib.error.HTTPError as he:
                self.assertEqual(he.code, 400)

            # Re-issue a fresh code for valid token exchange
            conn3 = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn3.request("POST", "/oauth/authorize", body=good_form, headers={"Content-Type": "application/x-www-form-urlencoded"})
            loc2 = conn3.getresponse().getheader("Location")
            conn3.close()
            code2 = urllib.parse.parse_qs(urllib.parse.urlparse(loc2).query)["code"][0]

            good_tok = urllib.parse.urlencode({
                "grant_type": "authorization_code", "code": code2,
                "client_id": cid, "redirect_uri": redir, "code_verifier": verifier,
            })
            with urllib.request.urlopen(urllib.request.Request(f"{base}/oauth/token", data=good_tok.encode(), method="POST"), timeout=5) as rt:
                access_token = json.loads(rt.read().decode())["access_token"]

            # 6. Authenticated POST /mcp succeeds and returns structuredContent
            ok_req = urllib.request.Request(
                f"{base}/mcp",
                data=json.dumps({"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "pdk", "arguments": {"action": "list"}}}).encode(),
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {access_token}",
                    "Origin": "https://claude.ai",
                    "Host": "demo-test.trycloudflare.com",
                },
                method="POST",
            )
            with urllib.request.urlopen(ok_req, timeout=5) as rm:
                self.assertEqual(rm.status, 200)
                rpc_res = json.loads(rm.read().decode())["result"]
                self.assertIn("structuredContent", rpc_res)
                self.assertTrue(rpc_res["structuredContent"]["ok"])
        finally:
            srv.stop()

    def test_04_tunnel_url_parser_and_help_flags(self) -> None:
        self.assertEqual(
            parse_trycloudflare_url("INF | +--- https://alpha-beta-123.trycloudflare.com ---+"),
            "https://alpha-beta-123.trycloudflare.com",
        )
        fake_proc = mock.MagicMock()
        fake_proc.stdout = iter(["INF starting\n", "INF https://mock-silis-99.trycloudflare.com\n"])
        fake_proc.poll.return_value = 0
        with mock.patch("mcp.tunnel.ensure_cloudflared_bin", return_value="/usr/bin/true"), \
             mock.patch("mcp.tunnel.subprocess.Popen", return_value=fake_proc):
            tun = CloudflareQuickTunnel(8765, timeout_s=5.0)
            self.assertEqual(tun.start(), "https://mock-silis-99.trycloudflare.com")
            tun.stop()

        silis_py = os.path.join(_SILIS_DIR, "silis.py")
        res = subprocess.run(["/usr/bin/python3", silis_py, "-h"], capture_output=True, text=True, timeout=15)
        self.assertEqual(res.returncode, 0)
        self.assertIn("--tunnel", res.stdout)
        self.assertIn("--headless", res.stdout)
        self.assertNotIn("AI Agents", res.stdout)


if __name__ == "__main__":
    unittest.main()
