import http.client
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_SILIS_DIR = os.path.dirname(_TESTS_DIR)
_CORE_DIR = os.path.join(_SILIS_DIR, "core")
for _p in (_SILIS_DIR, _CORE_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from mcp.jobs import MCPJobManager, decode_eda_error
from mcp.protocol import SilisMCPServer, _is_local_origin, _is_allowed_host, MAX_PAYLOAD_BYTES
from mcp.registry import SilisMCPContext


class TestMCPHardening(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_cwd = os.getcwd()
        self._tmpdir = tempfile.mkdtemp(prefix="silis_mcp_hard_")

    def tearDown(self) -> None:
        try:
            os.chdir(self._orig_cwd)
        except OSError:
            pass
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def test_01_pending_cancel_releases_project_lock(self) -> None:
        jm = MCPJobManager()
        proj_dir = os.path.join(self._tmpdir, "proj_a")
        os.makedirs(proj_dir, exist_ok=True)
        gate = threading.Event()
        started = threading.Event()

        def _slow_job(_prog, _cancel):
            started.set()
            gate.wait(timeout=5.0)
            return {"ok": True}

        j1 = jm.submit("slow_step", _slow_job, wait_seconds=0.0, project_dir=proj_dir)
        self.assertTrue(started.wait(timeout=3.0))

        # Second job on same project hits acquire_project_lock unless first finishes;
        # test PENDING cancel directly by holding _flow_lock from another project
        proj_b = os.path.join(self._tmpdir, "proj_b")
        os.makedirs(proj_b, exist_ok=True)
        j2 = jm.submit("pending_step", lambda _p, _c: {"ok": True}, wait_seconds=0.0, project_dir=proj_b)
        jm.cancel(j2["job_id"])
        gate.set()

        # Wait for j2 to finish cancelling
        jm._jobs[j2["job_id"]]["_done_ev"].wait(timeout=5.0)
        jm._jobs[j1["job_id"]]["_done_ev"].wait(timeout=5.0)
        self.assertEqual(jm.get_status(j2["job_id"])["status"], "CANCELLED")

        # Subsequent mutating job on proj_b must succeed immediately (lock not leaked)
        j3 = jm.submit("next_step", lambda _p, _c: {"ok": True}, wait_seconds=2.0, project_dir=proj_b)
        self.assertEqual(j3["status"], "DONE")

    def test_02_origin_host_and_options_security(self) -> None:
        self.assertTrue(_is_local_origin(None))
        self.assertTrue(_is_local_origin("http://127.0.0.1:8765"))
        self.assertTrue(_is_local_origin("http://localhost:3000"))
        self.assertFalse(_is_local_origin("http://localhost.evil.com"))
        self.assertFalse(_is_local_origin("http://127.0.0.1.attacker.com"))
        self.assertFalse(_is_local_origin("file:///etc/passwd"))
        self.assertTrue(_is_allowed_host("127.0.0.1:8765"))
        self.assertFalse(_is_allowed_host("evil.com:8765"))

        ctx = SilisMCPContext(ide=None)
        srv = SilisMCPServer(context=ctx, port=0)
        port = srv.start()
        try:
            for bad_origin in ("http://localhost.evil.com", "http://127.0.0.1.attacker.com", "file:///etc/passwd"):
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/mcp",
                    data=b'{"jsonrpc":"2.0","id":1,"method":"ping"}',
                    headers={"Content-Type": "application/json", "Origin": bad_origin},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as cm:
                    urllib.request.urlopen(req, timeout=5)
                self.assertEqual(cm.exception.code, 403)
                body = json.loads(cm.exception.read().decode("utf-8"))
                self.assertIn("error", body)

            # Host header spoofing & OPTIONS check
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("OPTIONS", "/mcp", headers={"Host": "evil.com"})
            resp = conn.getresponse()
            self.assertEqual(resp.status, 403)
            conn.close()
        finally:
            srv.stop()

    def test_03_session_404_json_and_stateless_post(self) -> None:
        ctx = SilisMCPContext(ide=None)
        srv = SilisMCPServer(context=ctx, port=0)
        port = srv.start()
        try:
            # Stateless headerless POST /mcp succeeds
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/mcp",
                data=b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26"}}',
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                sid = resp.headers.get("Mcp-Session-Id")
                self.assertTrue(sid)

            # DELETE /mcp terminates session
            del_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/mcp",
                headers={"Mcp-Session-Id": sid},
                method="DELETE",
            )
            with urllib.request.urlopen(del_req, timeout=5) as del_resp:
                self.assertEqual(del_resp.status, 204)

            # Using terminated or unknown Mcp-Session-Id returns 404 JSON (never HTML)
            for bad_sid in (sid, "unknown_session_123"):
                bad_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/mcp",
                    data=b'{"jsonrpc":"2.0","id":2,"method":"ping"}',
                    headers={"Content-Type": "application/json", "Mcp-Session-Id": bad_sid},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as cm:
                    urllib.request.urlopen(bad_req, timeout=5)
                self.assertEqual(cm.exception.code, 404)
                raw = cm.exception.read().decode("utf-8")
                self.assertFalse(raw.lstrip().startswith("<"))
                self.assertIn("error", json.loads(raw))
        finally:
            srv.stop()

    def test_04_payload_bounds_413_and_400(self) -> None:
        ctx = SilisMCPContext(ide=None)
        srv = SilisMCPServer(context=ctx, port=0)
        port = srv.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.putrequest("POST", "/mcp")
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Content-Length", str(MAX_PAYLOAD_BYTES + 1))
            conn.endheaders()
            resp = conn.getresponse()
            self.assertEqual(resp.status, 413)
            self.assertIn("error", json.loads(resp.read().decode("utf-8")))
            conn.close()

            conn2 = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn2.putrequest("POST", "/mcp")
            conn2.putheader("Content-Type", "application/json")
            conn2.putheader("Content-Length", "not-a-number")
            conn2.endheaders()
            resp2 = conn2.getresponse()
            self.assertEqual(resp2.status, 400)
            self.assertIn("error", json.loads(resp2.read().decode("utf-8")))
            conn2.close()
        finally:
            srv.stop()

    def test_05_path_jails_sdc_and_sources(self) -> None:
        ctx = SilisMCPContext(ide=None)
        proj_dir = os.path.join(self._tmpdir, "jail_proj")
        ctx.call_tool("project_manage", {"action": "create", "name": "jail_proj", "top": "top", "loc": proj_dir})

        # sdc_configure traversal rejected
        r_sdc = ctx.call_tool("sdc_configure", {
            "filename": "../../evil.sdc",
            "clocks": [{"name": "clk", "period": 10.0, "pin": "clk"}],
        })
        self.assertTrue(r_sdc.get("isError"))
        self.assertIn("Path jail violation", r_sdc["content"][0]["text"])

        # sources_manage reading /etc/passwd blocked
        r_src = ctx.call_tool("sources_manage", {
            "action": "add",
            "kind": "rtl",
            "paths": ["/etc/passwd"],
        })
        self.assertTrue(r_src.get("isError"))
        self.assertIn("Path jail violation", r_src["content"][0]["text"])

    def test_06_macro_exporter_purges_stale_gds_and_uses_ssa(self) -> None:
        from backendflow.macro_exporter import run_macro_package_export
        src_path = os.path.join(_CORE_DIR, "backendflow", "macro_exporter.py")
        with open(src_path, "r", encoding="utf-8") as f:
            src_txt = f.read()
        self.assertNotIn("0fe599b2afb6708d281543108caf8310912f54af", src_txt)

        fake_proj = os.path.join(self._tmpdir, "fake_asap7")
        os.makedirs(os.path.join(fake_proj, "results"), exist_ok=True)
        os.makedirs(os.path.join(fake_proj, "netlist"), exist_ok=True)
        macro_name = "test_stale_purge_macro"
        cache_dir = os.path.expanduser(f"~/.silis/macrocache/asap7/{macro_name}")
        os.makedirs(cache_dir, exist_ok=True)
        stale_gds = os.path.join(cache_dir, f"{macro_name}.gds")
        try:
            with open(stale_gds, "wb") as f:
                f.write(b"STALE_GDS")
            self.assertTrue(os.path.isfile(stale_gds))
            run_macro_package_export(fake_proj, macro_name, pdk_name="asap7")
            self.assertFalse(os.path.isfile(stale_gds))
        finally:
            shutil.rmtree(cache_dir, ignore_errors=True)

    def test_07_decode_eda_error_and_log_tail_scan(self) -> None:
        d1 = decode_eda_error("[ERROR DPL-0033] Detailed placement failed")
        self.assertTrue(d1["matched"])
        self.assertEqual(d1["matches"][0]["code"], "DPL-0033")

        d2 = decode_eda_error("ERROR: Module `missing_sub' not found in design!")
        self.assertTrue(d2["matched"])
        self.assertEqual(d2["matches"][0]["code"], "YOSYS-MODULE-NOT-FOUND")

        jm = MCPJobManager()
        def _fail_with_log(prog, _cancel):
            prog(50.0, "Running", raw_lines=["[INFO] Starting...", "[ERROR DPL-0033] No legal site found"])
            raise RuntimeError("Step place failed")

        res = jm.submit("place_fail", _fail_with_log, wait_seconds=5.0)
        self.assertEqual(res["status"], "FAILED")
        self.assertTrue(res["error_decoded"]["matched"])
        self.assertEqual(res["error_decoded"]["matches"][0]["code"], "DPL-0033")


if __name__ == "__main__":
    unittest.main()
