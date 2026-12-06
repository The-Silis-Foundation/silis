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
from mcp.tunnel import TailscaleFunnel, parse_funnel_consent_url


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
        import re as _re
        ctx = SilisMCPContext(ide=None)
        self._ctxs.append(ctx)
        oauth = LocalOAuth2Provider(issuer="http://127.0.0.1", pin="AB12-CD34")
        srv = SilisMCPServer(context=ctx, port=0, oauth_provider=oauth, tunnel_host="mybox.tailnet.ts.net")
        port = srv.start()
        oauth.issuer = f"http://127.0.0.1:{port}"
        oauth.expected_resource = f"http://127.0.0.1:{port}/mcp"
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

            def _get_csrf(redir_uri: str, ch: str) -> str:
                q = urllib.parse.urlencode({"client_id": cid, "redirect_uri": redir_uri, "code_challenge": ch, "code_challenge_method": "S256"})
                with urllib.request.urlopen(f"{base}/oauth/authorize?{q}", timeout=5) as rg:
                    page = rg.read().decode()
                m = _re.search(r'name="csrf_token"\s+value="([^"]+)"', page)
                self.assertIsNotNone(m)
                return m.group(1)  # type: ignore[union-attr]

            # 4. PKCE S256 challenge + wrong PIN -> 403, right PIN + accept_risk=on -> 302 code
            verifier = secrets.token_urlsafe(32)
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
            redir = "https://claude.ai/api/mcp/auth_callback"

            csrf1 = _get_csrf(redir, challenge)
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            bad_form = urllib.parse.urlencode({
                "client_id": cid, "redirect_uri": redir, "code_challenge": challenge,
                "code_challenge_method": "S256", "state": "s1", "pin": "0000-0000",
                "accept_risk": "on", "csrf_token": csrf1,
            })
            conn.request("POST", "/oauth/authorize", body=bad_form, headers={"Content-Type": "application/x-www-form-urlencoded"})
            self.assertEqual(conn.getresponse().status, 403)
            conn.close()

            csrf2 = _get_csrf(redir, challenge)
            good_form = urllib.parse.urlencode({
                "client_id": cid, "redirect_uri": redir, "code_challenge": challenge,
                "code_challenge_method": "S256", "state": "s1", "pin": "AB12-CD34",
                "accept_risk": "on", "csrf_token": csrf2,
            })
            conn2 = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn2.request("POST", "/oauth/authorize", body=good_form, headers={"Content-Type": "application/x-www-form-urlencoded"})
            r_auth = conn2.getresponse()
            self.assertEqual(r_auth.status, 302)
            loc = r_auth.getheader("Location")
            conn2.close()
            code = urllib.parse.parse_qs(urllib.parse.urlparse(loc).query)["code"][0]

            # 5. Token exchange: bad verifier -> 400, fresh code + valid verifier -> 200 Bearer token
            bad_tok = urllib.parse.urlencode({
                "grant_type": "authorization_code", "code": code,
                "client_id": cid, "redirect_uri": redir, "code_verifier": "wrong_verifier",
            })
            try:
                urllib.request.urlopen(urllib.request.Request(f"{base}/oauth/token", data=bad_tok.encode(), method="POST"), timeout=5)
                self.fail("Expected 400 for wrong PKCE verifier")
            except urllib.error.HTTPError as he:
                self.assertEqual(he.code, 400)

            with oauth._lock:
                oauth._rotate_pin_locked()
                fresh_pin = oauth.pin_display
            csrf3 = _get_csrf(redir, challenge)
            good_form2 = urllib.parse.urlencode({
                "client_id": cid, "redirect_uri": redir, "code_challenge": challenge,
                "code_challenge_method": "S256", "state": "s2", "pin": fresh_pin,
                "accept_risk": "on", "csrf_token": csrf3,
            })
            conn3 = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn3.request("POST", "/oauth/authorize", body=good_form2, headers={"Content-Type": "application/x-www-form-urlencoded"})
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
                    "Host": "mybox.tailnet.ts.net",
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
            parse_funnel_consent_url("To enable Funnel visit https://login.tailscale.com/f/funnel?node=n12345"),
            "https://login.tailscale.com/f/funnel?node=n12345",
        )
        silis_py = os.path.join(_SILIS_DIR, "silis.py")
        res = subprocess.run(["/usr/bin/python3", silis_py, "-h"], capture_output=True, text=True, timeout=15)
        self.assertEqual(res.returncode, 0)
        self.assertIn("--tunnel", res.stdout)
        self.assertIn("--headless", res.stdout)
        self.assertIn("--public-url", res.stdout)
        self.assertNotIn("AI Agents", res.stdout)

    def _call(self, ctx: SilisMCPContext, name: str, args: dict) -> dict:
        res = ctx.call_tool(name, args)
        return res["structuredContent"]

    def test_05_pass2c_fill_and_live_regressions(self) -> None:
        import shutil
        ctx = SilisMCPContext()
        alu_proj_dir = os.path.join(os.path.expanduser("~"), "silis_projects", "gpt_alu8_2c_test")
        if os.path.isdir(alu_proj_dir):
            shutil.rmtree(alu_proj_dir, ignore_errors=True)
        try:
            with tempfile.TemporaryDirectory(prefix="silis_mcp_2c_") as td:
                r_c1 = self._call(ctx, "project", {"action": "create", "name": "cnt4_2c", "top": "cnt4", "pdk": "sky130A", "loc": td})
                self.assertTrue(r_c1["ok"])
                self.assertEqual(r_c1["data"]["project"]["rtl_files"], [])
                self.assertNotIn("gds", r_c1["flow_state"]["unsupported_for_pdk"])
                self.assertNotIn("drc", r_c1["flow_state"]["unsupported_for_pdk"])

                self._call(ctx, "rtl", {
                    "action": "define_rtl",
                    "filename": "cnt4.v",
                    "lint": True,
                    "content": "module cnt4(input clk, input rst_n, output reg [3:0] q); always @(posedge clk or negedge rst_n) begin if (!rst_n) q <= 4'd0; else q <= q + 4'd1; end endmodule\n",
                })
                self._call(ctx, "constraints", {
                    "action": "define_sdc",
                    "clocks": [{"name": "clk", "port": "clk", "period_ns": 10.0}],
                })
                s_res = self._call(ctx, "flow", {"action": "run", "steps": ["synth"], "wait_seconds": 120})
                self.assertEqual(s_res["data"]["job"]["status"], "DONE")
                self._call(ctx, "fps", {
                    "action": "declare",
                    "spec": {"floorplan": {"die_area": [0.0, 0.0, 150.0, 150.0], "core_margin": 25.0}, "io": {"mode": "block"}, "pdn": {"ring": {"enabled": True}}},
                })
                f_res = self._call(ctx, "flow", {"action": "run", "steps": ["fps", "place", "cts", "route", "fill"], "wait_seconds": 180})
                self.assertTrue(f_res["ok"], f_res)
                self.assertEqual(f_res["data"]["job"]["status"], "DONE")

                # Switch directly to gf180mcuD project without explicit location
                r_c2 = self._call(ctx, "project", {"action": "create", "name": "gpt_alu8_2c_test", "pdk": "gf180mcuD", "top_module": "alu8"})
                self.assertTrue(r_c2["ok"])
                self.assertEqual(r_c2["data"]["project"]["rtl_files"], [])
                self.assertEqual(r_c2["data"]["project"]["tb_files"], [])
                self.assertEqual(r_c2["data"]["project"]["sdc_files"], [])
                self.assertNotIn("gds", r_c2["flow_state"]["unsupported_for_pdk"])
                self.assertNotIn("drc", r_c2["flow_state"]["unsupported_for_pdk"])

                r_list = self._call(ctx, "project", {"action": "list"})
                self.assertTrue(r_list["ok"])
                r_pdk = self._call(ctx, "pdk", {"action": "verify", "pdk": "gf180mcuD"})
                self.assertTrue(r_pdk["ok"])

                # Prefix normalization: rtl/alu8.v -> rtl/alu8.v (not rtl/rtl/alu8.v)
                r_rtl = self._call(ctx, "rtl", {
                    "action": "define_rtl",
                    "filename": "rtl/alu8.v",
                    "lint": True,
                    "content": "module alu8(input [7:0] a, input [7:0] b, input op, output [7:0] y); assign y = op ? (a - b) : (a + b); endmodule\n",
                })
                self.assertEqual(r_rtl["data"]["file"]["rel_path"], "rtl/alu8.v")

                # Multi-port [get_ports {a b op}] & bus slice y[7:0] validation
                r_sdc = self._call(ctx, "constraints", {
                    "action": "define_sdc",
                    "filename": "constr/alu8.sdc",
                    "content": "set_input_delay 1.0 [get_ports {a b op}]\nset_output_delay 1.0 [get_ports y[7:0]]\n",
                })
                self.assertEqual(r_sdc["data"]["sdc_path"], "constr/alu8.sdc")
                self.assertEqual(r_sdc["data"]["port_warnings"], [])

                self._call(ctx, "rtl", {
                    "action": "define_tb",
                    "filename": "tb/tb_alu8.v",
                    "lint": False,
                    "content": "`timescale 1ns/1ps\nmodule tb_alu8; reg [7:0] a=8'd5, b=8'd2; reg op=1'b0; wire [7:0] y; alu8 dut(.a(a),.b(b),.op(op),.y(y)); initial begin $dumpfile(\"wave.vcd\"); $dumpvars(0,tb_alu8); #10 op=1'b1; #20 $finish; end endmodule\n",
                })
                sim = self._call(ctx, "rtl_verify", {"action": "simulate", "wait_seconds": 60})
                self.assertTrue(sim["ok"])
                sim_job = sim["data"].get("job") or {}
                if sim_job.get("status") in ("PENDING", "RUNNING"):
                    sim_job = self._call(ctx, "flow", {"action": "wait", "job_id": sim_job["job_id"], "timeout_s": 60})["data"]["job"]
                wave_list = (sim_job.get("result") or sim["data"]).get("waveforms") or []
                self.assertTrue(wave_list, sim)
                rel_vcd = wave_list[0]
                self.assertFalse(os.path.isabs(rel_vcd))
                abs_vcd = os.path.join(alu_proj_dir, rel_vcd)

                # wave_assert with relative & inside-root absolute VCD paths + expect/value aliases
                wa_rel = self._call(ctx, "rtl_verify", {"action": "wave_assert", "wave_path": rel_vcd, "checks": [{"signal": "op", "value": 1, "at_time": "15ns"}]})
                self.assertTrue(wa_rel["data"]["passed"])
                wa_abs = self._call(ctx, "rtl_verify", {"action": "wave_assert", "wave_path": abs_vcd, "checks": [{"signal": "op", "expect": 0, "at_time": "5ns"}]})
                self.assertTrue(wa_abs["data"]["passed"])
                out_jail = ctx.call_tool("rtl_verify", {"action": "wave_assert", "wave_path": "/etc/passwd", "checks": [{"signal": "op", "expect": 0, "at_time": "5ns"}]})
                self.assertTrue(out_jail.get("isError"))

                # debug(action='qor') with omitted kind
                qor = self._call(ctx, "debug", {"action": "qor"})
                self.assertTrue(qor["ok"])
        finally:
            if getattr(ctx, "_pipeline", None) is not None:
                try:
                    ctx._pipeline.close()
                except Exception:
                    pass
            shutil.rmtree(alu_proj_dir, ignore_errors=True)

    def test_06_pass2c_ergonomics_and_pdn_budget(self) -> None:
        from mcp.registry import decode_eda_error
        dec = decode_eda_error("ERROR PDN-0185: Insufficient core width")
        self.assertTrue(dec["matched"])
        self.assertEqual(dec["matches"][0]["code"], "PDN-0185")

        ctx = SilisMCPContext()
        try:
            with tempfile.TemporaryDirectory(prefix="silis_mcp_2c_b_") as td:
                self._call(ctx, "project", {"action": "create", "name": "b_proj", "top": "cnt", "pdk": "sky130A", "loc": td})
                self._call(ctx, "rtl", {
                    "action": "define_rtl",
                    "filename": "cnt.v",
                    "lint": False,
                    "content": "module cnt(input clk, output reg q); always @(posedge clk) q <= ~q; endmodule\n",
                })
                b_res = self._call(ctx, "fps", {"action": "budget", "kind": "core_budget"})
                self.assertIn("min_pdn_safe_core_um", b_res["data"]["budget"])
                self.assertIn("recommended_die_area", b_res["data"]["budget"])

                # Active job lock hint on fps(declare)
                ctx.jobs.acquire_project_lock(ctx._project.root_dir, "job_dummy_99", "route")
                try:
                    locked = ctx.call_tool("fps", {"action": "declare", "spec": {"floorplan": {"die_area": [0, 0, 120, 120], "core_margin": 20}}})
                    self.assertTrue(locked.get("isError"))
                    sc = locked["structuredContent"]
                    self.assertEqual(sc["error"]["code"], "PROJECT_LOCKED")
                    self.assertEqual(sc["error"]["active_job_id"], "job_dummy_99")
                    self.assertIn("flow(action='wait', job_id='job_dummy_99')", sc["error"]["hint"])
                finally:
                    ctx.jobs.release_project_lock(ctx._project.root_dir, "job_dummy_99")

                # Stateless tools survive a corrupted _project
                ctx._project = object()
                pdk_l = self._call(ctx, "pdk", {"action": "list"})
                self.assertTrue(pdk_l["ok"])
                proj_l = self._call(ctx, "project", {"action": "list"})
                self.assertTrue(proj_l["ok"])
        finally:
            if getattr(ctx, "_pipeline", None) is not None:
                try:
                    ctx._pipeline.close()
                except Exception:
                    pass


if __name__ == "__main__":
    unittest.main()
