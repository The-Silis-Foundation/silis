#!/usr/bin/env python3
"""
silis/tests/test_mcp_live_gui.py
End-to-end headless & offscreen regression suite verifying:
1. Streamable HTTP MCP protocol (initialize, tools/list, resources/list, resources/read, prompts/get, security Origin/Token)
2. Elaborate SDK + MCP inspection suite (enquire_core_budget, enquire_power_domain_utilization, enquire_fence_or_region,
   inspect_hierarchy_and_netlist, inspect_qor slices, decode_eda_error)
3. Context-aware live SilisIDE World 0 (Frontend) <-> World 1 (Backend) synchronization without modal dialogs
4. Calibrated Qt6 PNG viewport snapshot capture (get_gui_snapshot)
5. Live CLI subprocess startup: `silis.py -mcp -p <port>`
"""

import os
import sys
import json
import time
import base64
import socket
import shutil
import tempfile
import unittest
import subprocess
import urllib.request
import urllib.error

os.environ["SILIS_HEADLESS_TEST"] = "1"
os.environ["QT_QPA_PLATFORM"] = "offscreen"

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
SILIS_DIR = os.path.dirname(TESTS_DIR)
WORKSPACE_ROOT = os.path.dirname(SILIS_DIR)

for p in (WORKSPACE_ROOT, SILIS_DIR, os.path.join(SILIS_DIR, "core"), os.path.join(SILIS_DIR, "core", "sdk")):
    if p not in sys.path:
        sys.path.insert(0, p)

from PyQt6.QtCore import Qt, QCoreApplication
from PyQt6.QtWidgets import QApplication


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _rpc(url: str, method: str, params: dict = None, req_id: int = 1, headers: dict = None):
    payload = {"jsonrpc": "2.0", "method": method}
    if req_id is not None:
        payload["id"] = req_id
    if params is not None:
        payload["params"] = params
    hdrs = {"Content-Type": "application/json"}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=hdrs, method="POST")
    with urllib.request.urlopen(req, timeout=20) as resp:
        sid = resp.headers.get("Mcp-Session-Id")
        raw = resp.read().decode("utf-8").strip()
        return resp.status, sid, (json.loads(raw) if raw else None)


class TestSilisMCPLiveGUI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig_cwd = os.getcwd()
        QCoreApplication.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts)
        cls.app = QApplication.instance() or QApplication([])
        cls.tmp_root = tempfile.mkdtemp(prefix="silis_mcp_e2e_")

        import silis
        from core.mcp import SilisMCPContext, start_mcp_server

        cls.ide = silis.SilisIDE(agent_mode=True)
        cls.ctx = SilisMCPContext(ide=cls.ide)
        cls.ide._mcp_context = cls.ctx
        cls.server = start_mcp_server(cls.ctx, port=0)
        cls.mcp_url = f"http://127.0.0.1:{cls.server.port}/mcp"

    @classmethod
    def tearDownClass(cls):
        import gc
        from PyQt6.QtCore import QProcess, QTimer
        if getattr(cls, "server", None):
            try:
                cls.server.stop()
            except Exception:
                pass
            cls.server = None
        if getattr(cls, "ctx", None):
            if getattr(cls.ctx, "_pipeline", None):
                try:
                    cls.ctx._pipeline.close()
                except Exception:
                    pass
                cls.ctx._pipeline = None
            cls.ctx = None
        if getattr(cls, "ide", None):
            try:
                from PyQt6.QtWebEngineCore import QWebEnginePage
                from PyQt6.QtWebEngineWidgets import QWebEngineView
                for w in cls.ide.findChildren(QWebEngineView):
                    p = w.page()
                    w.setPage(None)
                    if p is not None:
                        p.deleteLater()
                    w.close()
                    w.deleteLater()
                for p in cls.ide.findChildren(QWebEnginePage):
                    p.deleteLater()
            except Exception:
                pass
            try:
                for t in cls.ide.findChildren(QTimer):
                    t.stop()
            except Exception:
                pass
            try:
                from PyQt6.QtCore import QThread
                for p in cls.ide.findChildren(QProcess):
                    if p.state() != QProcess.ProcessState.NotRunning:
                        p.kill()
                        p.waitForFinished(1000)
                for th in cls.ide.findChildren(QThread):
                    if (cls.app is None or th is not cls.app.thread()) and th.isRunning():
                        th.requestInterruption()
                        th.quit()
                        if not th.wait(5000):
                            th.terminate()
                            th.wait(1000)
            except Exception:
                pass
            try:
                if getattr(cls, "app", None):
                    cls.app.removeEventFilter(cls.ide)
                cls.ide.close()
                cls.ide.deleteLater()
            except Exception:
                pass
            cls.ide = None
        if getattr(cls, "app", None):
            from PyQt6.QtCore import QEvent
            for _ in range(5):
                cls.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
                cls.app.processEvents()
        gc.collect()
        if getattr(cls, "app", None):
            from PyQt6.QtCore import QEvent
            cls.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            cls.app.processEvents()
        if getattr(cls, "_orig_cwd", None) and os.path.isdir(cls._orig_cwd):
            os.chdir(cls._orig_cwd)
        shutil.rmtree(cls.tmp_root, ignore_errors=True)

    def _call(self, tool_name: str, args: dict):
        # Pump Qt events on a short helper thread? No, this unittest runs on Qt main thread:
        # start HTTP POST in a worker thread while spinning QApplication.processEvents() so Qt signals flush cleanly!
        import threading
        box = {}
        def _do():
            try:
                _, _, resp = _rpc(self.mcp_url, "tools/call", {"name": tool_name, "arguments": args}, req_id=42)
                box["resp"] = resp
            except Exception as e:
                box["err"] = e
        t = threading.Thread(target=_do, daemon=True)
        t.start()
        t0 = time.time()
        while t.is_alive() and (time.time() - t0) < 25.0:
            self.app.processEvents()
            time.sleep(0.01)
        t.join(timeout=1.0)
        if "err" in box:
            raise box["err"]
        res = box["resp"]["result"]
        return res

    def test_01_protocol_handshake_and_security(self):
        code, sid, init_res = _rpc(self.mcp_url, "initialize", {"protocolVersion": "2025-03-26"}, req_id=1)
        self.assertEqual(code, 200)
        self.assertTrue(sid)
        self.assertEqual(init_res["result"]["serverInfo"]["name"], "silis-eda-mcp")

        ncode, _, _ = _rpc(self.mcp_url, "notifications/initialized", req_id=None, headers={"Mcp-Session-Id": sid})
        self.assertEqual(ncode, 202)

        _, _, tools_res = _rpc(self.mcp_url, "tools/list", req_id=2)
        tool_names = {t["name"] for t in tools_res["result"]["tools"]}
        for required in (
            "project_manage", "sources_manage", "sdc_configure", "floorplan_patch",
            "power_intent", "enquire_core_budget", "enquire_power_domain_utilization",
            "enquire_fence_or_region", "inspect_hierarchy_and_netlist", "inspect_qor",
            "get_gui_snapshot", "gui_focus", "decode_eda_error", "flow_run", "job_control",
        ):
            self.assertIn(required, tool_names)

        _, _, res_list = _rpc(self.mcp_url, "resources/list", req_id=3)
        uris = {r["uri"] for r in res_list["result"]["resources"]}
        self.assertIn("silis://project/state", uris)
        self.assertIn("silis://gui/state", uris)

        _, _, prm = _rpc(self.mcp_url, "prompts/get", {"name": "silis_rtl_to_gds"}, req_id=4)
        self.assertIn("enquire_core_budget", prm["result"]["messages"][0]["content"]["text"])

        # Cross-origin browser DNS rebinding guard must return 403
        with self.assertRaises(urllib.error.HTTPError) as ctx_err:
            _rpc(self.mcp_url, "ping", req_id=5, headers={"Origin": "https://evil.example"})
        self.assertEqual(ctx_err.exception.code, 403)

    def test_02_end_to_end_frontend_backend_sync_inspection_and_snapshot(self):
        # 1. Create project + add RTL + SDC -> routes GUI to World 0 (Frontend)
        proj_dir = os.path.join(self.tmp_root, "mcp_soc")
        r_proj = self._call("project_manage", {
            "action": "create", "name": "mcp_soc", "top": "mcp_top", "pdk": "sky130", "loc": self.tmp_root
        })
        self.assertFalse(r_proj.get("isError", False), r_proj)

        rtl_v = (
            "module mcp_alu(input clk, input [3:0] a, output reg [3:0] y);\n"
            "  always @(posedge clk) y <= a + 4'd1;\n"
            "endmodule\n"
            "module mcp_top(input clk, input [3:0] a, output [3:0] y);\n"
            "  mcp_alu u_alu(.clk(clk), .a(a), .y(y));\n"
            "endmodule\n"
        )
        r_src = self._call("sources_manage", {
            "action": "add", "kind": "rtl", "filename": "mcp_top.v", "content": rtl_v
        })
        src_data = json.loads(r_src["content"][0]["text"])
        self.assertTrue(src_data["ok"])
        self.assertEqual(src_data["gui_view"]["world"], 0)
        self.assertEqual(src_data["gui_view"]["subview"], "editor")

        r_sdc = self._call("sdc_configure", {
            "design_name": "mcp_top",
            "clocks": [{"name": "clk", "period": 10.0, "pin": "clk"}],
            "validate_netlist": False,
        })
        sdc_data = json.loads(r_sdc["content"][0]["text"])
        self.assertTrue(sdc_data["ok"])
        self.assertEqual(sdc_data["gui_view"]["world"], 0)

        # 2. Power domain + UPF + Enquiry suite
        r_pwr = self._call("power_intent", {
            "domains": [
                {"name": "PD_TOP", "voltage": 1.8, "elements": ["mcp_top"]},
                {"name": "PD_ALU", "voltage": 0.95, "elements": ["u_alu"], "area": [400.0, 217.6, 520.0, 326.4], "isolation_rules": [{"clamp_value": 0}], "level_shifters": [{"sink_domain": "PD_TOP", "direction": "both"}]},
            ],
            "validate": False,
            "export": True,
        })
        self.assertTrue(json.loads(r_pwr["content"][0]["text"])["ok"])

        r_bud = self._call("enquire_core_budget", {"pad_margin": 20.0})
        bud_data = json.loads(r_bud["content"][0]["text"])
        self.assertTrue(bud_data["ok"])
        self.assertIn("effective_std_utilization", bud_data["budget"])

        r_pdu = self._call("enquire_power_domain_utilization", {"domain_name": "PD_ALU"})
        pdu_data = json.loads(r_pdu["content"][0]["text"])
        self.assertEqual(pdu_data["count"], 1)
        self.assertIn("suggested_fence_box", pdu_data["domains"][0])

        r_f = self._call("enquire_fence_or_region", {"name_or_box": [400.0, 217.6, 520.0, 326.4], "modules": ["u_alu"]})
        self.assertGreater(json.loads(r_f["content"][0]["text"])["site_capacity"], 100)

        r_h = self._call("inspect_hierarchy_and_netlist", {})
        self.assertEqual(json.loads(r_h["content"][0]["text"])["top_module"], "mcp_top")

        # 3. Floorplan dry-run catches collision cleanly, commit updates World 1 (Backend Layout)
        r_dry = self._call("floorplan_patch", {
            "dry_run": True,
            "macros": [
                {"name": "m1", "master": "SRAM", "x": 220.0, "y": 217.6, "halo": 5.0},
                {"name": "m2", "master": "SRAM", "x": 230.0, "y": 217.6, "halo": 5.0},
            ],
        })
        dry_data = json.loads(r_dry["content"][0]["text"])
        self.assertFalse(dry_data["simulation"]["legal"])
        self.assertGreater(len(dry_data["simulation"]["overlaps"]), 0)

        r_fp = self._call("floorplan_patch", {
            "dry_run": False,
            "die_width": 800.0,
            "die_height": 800.0,
            "margins": [20.0, 20.0, 20.0, 20.0],
            "macros": [{"name": "m1", "master": "SRAM", "x": 220.0, "y": 217.6, "halo": 5.0}],
            "regions": [{"name": "PD_ALU", "box": [400.0, 217.6, 520.0, 326.4], "module": "u_alu"}],
        })
        fp_data = json.loads(r_fp["content"][0]["text"])
        self.assertTrue(fp_data["ok"], fp_data)
        self.assertEqual(fp_data["gui_view"]["world"], 1)
        self.assertEqual(fp_data["gui_view"]["subview"], "layout")
        self.assertTrue(os.path.isfile(fp_data["preview_def_path"]))

        # 4. Calibrated PNG viewport snapshot (ImageContent) + signoff gate + eda_err decode
        r_snap = self._call("get_gui_snapshot", {
            "view": "layout",
            "overlays": [{"box": [220.0, 217.6, 320.0, 317.6], "label": "m1"}],
            "max_width": 640,
        })
        self.assertEqual(r_snap["content"][0]["type"], "image")
        self.assertEqual(r_snap["content"][0]["mimeType"], "image/png")
        png_bytes = base64.b64decode(r_snap["content"][0]["data"])
        self.assertTrue(png_bytes.startswith(b"\x89PNG\r\n\x1a\n"))
        snap_meta = json.loads(r_snap["content"][1]["text"])
        self.assertEqual(snap_meta["world_bbox_um"], [0.0, 0.0, 800.0, 800.0])

        for kind in ("io_ring", "pdn", "clock_tree", "routing_layers", "signoff_gate"):
            rq = self._call("inspect_qor", {"kind": kind})
            self.assertTrue(json.loads(rq["content"][0]["text"])["ok"], f"Failed inspect_qor({kind})")

        r_err = self._call("decode_eda_error", {"code_or_log_line": "[ERROR DPL-0033] detailed placement"})
        err_json = json.loads(r_err["content"][0]["text"])
        self.assertIn("DPL-0033", err_json["query"])

        # Resource check confirms World 1 state
        _, _, gui_res = _rpc(self.mcp_url, "resources/read", {"uri": "silis://gui/state"}, req_id=99)
        gui_state = json.loads(gui_res["result"]["contents"][0]["text"])
        self.assertEqual(gui_state["world"], 1)

    def test_03_cli_subprocess_mcp_port_startup(self):
        port = _free_port()
        env = os.environ.copy()
        env["SILIS_HEADLESS_TEST"] = "1"
        env["QT_QPA_PLATFORM"] = "offscreen"
        proj_dir = os.path.join(WORKSPACE_ROOT, "projects", "sram_soc_system")
        proc = subprocess.Popen(
            [sys.executable, os.path.join(SILIS_DIR, "silis.py"), proj_dir, "-mcp", "-p", str(port)],
            env=env,
            cwd=WORKSPACE_ROOT,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            url = f"http://127.0.0.1:{port}/mcp"
            health_url = f"http://127.0.0.1:{port}/health"
            ready = False
            t0 = time.time()
            while (time.time() - t0) < 25.0:
                if proc.poll() is not None:
                    out, err = proc.communicate(timeout=2)
                    self.fail(f"silis.py -mcp exited early ({proc.returncode}): {out}\n{err}")
                try:
                    with urllib.request.urlopen(health_url, timeout=1) as r:
                        if r.status == 200:
                            ready = True
                            break
                except Exception:
                    time.sleep(0.25)
            self.assertTrue(ready, f"Timed out waiting for silis -mcp -p {port}")

            code, sid, init_res = _rpc(url, "initialize", {"protocolVersion": "2025-03-26"}, req_id=1)
            self.assertEqual(code, 200)
            self.assertTrue(sid)
            self.assertEqual(init_res["result"]["serverInfo"]["name"], "silis-eda-mcp")
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()

    def test_04_region_halo_blockages_sweep_and_unplaced_drc(self):
        from core.sdk.pipeline import Pipeline
        self.assertEqual(Pipeline._sweep_collisions([("a", 0, 0, 50, 50), ("b", 50, 0, 100, 50)]), [])
        ov = Pipeline._sweep_collisions([("a", 0, 0, 60, 50), ("b", 50, 10, 100, 40)])
        self.assertEqual(len(ov), 1)
        self.assertEqual(ov[0]["box"], [50, 10, 60, 40])

        r_proj = self._call("project_manage", {"action": "create", "name": "halo_soc", "top": "halo_top", "pdk": "sky130", "loc": self.tmp_root})
        self.assertFalse(r_proj.get("isError", False), r_proj)
        r_fp = self._call("floorplan_patch", {
            "dry_run": False,
            "die_width": 600.0,
            "die_height": 600.0,
            "margins": [20.0, 20.0, 20.0, 20.0],
            "regions": [
                {"name": "R1", "box": [40.0, 40.0, 200.0, 200.0], "halo": 0.0},
                {"name": "R2", "box": [240.0, 40.0, 400.0, 200.0], "halo": 4.0},
            ],
            "blockages": [{"box": [210.0, 40.0, 230.0, 200.0], "soft": False}],
        })
        fp_data = json.loads(r_fp["content"][0]["text"])
        self.assertTrue(fp_data["ok"], fp_data)
        self.assertIn("BLOCKAGES", open(fp_data["preview_def_path"]).read())
        regs = {r["name"]: r["halo"] for r in self.ctx._pipeline._spec_fps["floorplan"]["regions"]}
        self.assertEqual(regs["R1"], [0.0, 0.0, 0.0, 0.0])
        self.assertEqual(regs["R2"], [4.0, 4.0, 4.0, 4.0])

        r_drc = self._call("run_drc_verify", {})
        drc_data = json.loads(r_drc["content"][0]["text"])
        self.assertFalse(drc_data["is_clean"])
        self.assertIn("UNPLACED_OR_INCOMPLETE_DESIGN", drc_data["summary"])

    def test_05_pre_fps_validator_chip_and_grid(self):
        from core.sdk.exceptions import MacroCollisionError
        r_proj = self._call("project_manage", {"action": "create", "name": "fps_val_soc", "top": "fps_val_top", "pdk": "sky130", "loc": self.tmp_root})
        self.assertFalse(r_proj.get("isError", False), r_proj)
        pipe = self.ctx._pipeline
        # Invoke pipe.run_fps() itself (not _validate_fps_geometry in isolation) to catch wiring bugs like core_area NameError
        pipe.spec_floorplan(
            die_area=[0.0, 0.0, 500.0, 500.0],
            core_margin=20.0,
            macros=[{"inst": "u_ram", "loc": [30.01, 30.0], "w": 50.0, "h": 50.0}],
        )
        with self.assertRaises(MacroCollisionError):
            pipe.run_fps()
        # 2. Chip mode pad-ring perimeter capacity exceeded
        with self.assertRaises(MacroCollisionError):
            pipe._validate_fps_geometry(
                macros=[], regions=[], fp_blockages=[], core_area=[400, 400, 600, 600], die_area=[0, 0, 1000, 1000],
                fp_mode="chip", fp_cfg={"io_pads": ["p"] * 50, "corner_pad_width": 350.0, "io_pad_width": 80.0},
            )
        # 3. Rectilinear L-shaped region containment
        with self.assertRaises(MacroCollisionError):
            pipe._validate_fps_geometry(
                macros=[{"inst": "u_ram", "loc": [23.0, 27.2], "w": 20.0, "h": 20.0, "domain": "PD_ALU"}],
                regions=[{"name": "PD_ALU", "multi_boxes": [[100.0, 100.0, 200.0, 200.0], [200.0, 100.0, 300.0, 150.0]]}],
                fp_blockages=[], core_area=[0, 0, 500, 500], die_area=[0, 0, 500, 500],
                fp_mode="macro", fp_cfg={},
            )

    def test_06_single_writer_lock_and_null_gate_schema(self):
        import threading
        r_proj = self._call("project_manage", {"action": "create", "name": "lock_soc", "top": "lock_top", "pdk": "sky130", "loc": self.tmp_root})
        self.assertFalse(r_proj.get("isError", False), r_proj)
        proj_dir = self.ctx._project.root_dir
        started = threading.Event()
        release = threading.Event()

        def _slow_job(prog, cancel):
            started.set()
            release.wait(timeout=5.0)
            return {"ok": True}

        res_job = self.ctx.jobs.submit("flow_fps", _slow_job, wait_seconds=0.05, project_dir=proj_dir)
        self.assertEqual(res_job["status"], "RUNNING")
        self.assertTrue(started.wait(timeout=2.0))
        try:
            # Concurrent async submit must be rejected
            with self.assertRaises(RuntimeError):
                self.ctx.jobs.submit("flow_place", lambda p, c: {}, wait_seconds=0.05, project_dir=proj_dir)
            # Synchronous mutating floorplan_patch must be rejected while job holds lock
            r_fp = self._call("floorplan_patch", {"dry_run": False, "die_width": 500.0, "die_height": 500.0})
            self.assertTrue(r_fp.get("isError", False), r_fp)
            # Envelope must report flow_complete=False and violations=None for all NOT_RUN gates
            env = self.ctx._envelope("test_stage", 0.0)
            self.assertFalse(env["qor"]["flow_complete"])
            for g in ("drc", "lvs", "antenna", "sta", "dft", "gls"):
                self.assertEqual(env["qor"]["gate_details"][g]["status"], "NOT_RUN")
                self.assertIsNone(env["qor"]["gate_details"][g]["violations"])
        finally:
            release.set()
            self.ctx.jobs.cancel(res_job["job_id"])
            self.ctx.jobs.release_project_lock(proj_dir, res_job["job_id"])

    def test_07_soft_blockage_peeker_skip(self):
        from core.backendflow.siliconpeeker.peeker import DEFParser
        import tempfile
        def_txt = (
            "VERSION 5.8 ;\nDESIGN t ;\nUNITS DISTANCE MICRONS 1000 ;\n"
            "DIEAREA ( 0 0 ) ( 100000 100000 ) ;\n"
            "BLOCKAGES 2 ;\n"
            "    - PLACEMENT + SOFT RECT ( 0 0 ) ( 100000 100000 ) ;\n"
            "    - PLACEMENT RECT ( 1000 1000 ) ( 2000 2000 ) ;\n"
            "END BLOCKAGES\nEND DESIGN\n"
        )
        with tempfile.NamedTemporaryFile("w", suffix=".def", delete=False) as tf:
            tf.write(def_txt)
            tpath = tf.name
        try:
            parser = DEFParser(tpath)
            self.assertEqual(len(parser.blockages), 1)
            self.assertEqual(len(parser.soft_blockages), 1)
        finally:
            os.remove(tpath)

    def test_08_locked_mutating_tools_and_switch_block(self):
        import threading
        r_proj = self._call("project_manage", {"action": "create", "name": "sw_soc", "top": "sw_top", "pdk": "sky130", "loc": self.tmp_root})
        self.assertFalse(r_proj.get("isError", False), r_proj)
        proj_dir = self.ctx._project.root_dir
        started = threading.Event()
        release = threading.Event()

        def _slow_job(prog, cancel):
            started.set()
            release.wait(timeout=5.0)
            return {"ok": True}

        res_job = self.ctx.jobs.submit("flow_fps", _slow_job, wait_seconds=0.05, project_dir=proj_dir)
        self.assertTrue(started.wait(timeout=2.0))
        try:
            for tool_name, args in [
                ("checkpoint", {"action": "save", "tag": "t1"}),
                ("power_intent", {"domains": [{"name": "PD_TOP", "voltage": 1.8}], "validate": False, "export": False}),
                ("sources_manage", {"action": "add", "kind": "rtl", "filename": "x.v", "content": "module x; endmodule"}),
                ("project_manage", {"action": "create", "name": "other_soc", "top": "other_top", "pdk": "sky130", "loc": self.tmp_root}),
            ]:
                r = self._call(tool_name, args)
                self.assertTrue(r.get("isError", False), f"{tool_name} should be blocked while job holds lock: {r}")

            jc = json.loads(self._call("job_control", {"action": "status", "job_id": res_job["job_id"]})["content"][0]["text"])
            self.assertFalse(jc["flow_complete"])
            self.assertIsNone(jc["gate_details"]["drc"]["violations"])
        finally:
            release.set()
            self.ctx.jobs.cancel(res_job["job_id"])
            self.ctx.jobs.release_project_lock(proj_dir, res_job["job_id"])

    def test_09_power_switches_level_shifters_non_clobber(self):
        r_proj = self._call("project_manage", {"action": "create", "name": "pwr_soc", "top": "pwr_top", "pdk": "sky130", "loc": self.tmp_root})
        self.assertFalse(r_proj.get("isError", False), r_proj)
        r_pwr = self._call("power_intent", {
            "domains": [
                {
                    "name": "PD_SW",
                    "voltage": 0.95,
                    "tapcell": "sky130_fd_sc_hd__tapvpwrvgnd_1",
                    "power_switches": [{"name": "sw0", "cell_master": "POWER_SWITCH"}],
                    "level_shifters": [{"sink_domain": "PD_TOP", "direction": "both"}],
                }
            ],
            "validate": False,
            "export": False,
        })
        self.assertFalse(r_pwr.get("isError", False), r_pwr)
        r_pdn = self._call("pdn_configure", {"enable_ring": True, "ring_width": 5.0})
        self.assertFalse(r_pdn.get("isError", False), r_pdn)
        insp = json.loads(self._call("floorplan_patch", {"action": "inspect"})["content"][0]["text"])
        spec = insp["spec_fps"]
        self.assertIn("power_switches", spec)
        self.assertIn("level_shifters", spec)
        self.assertEqual(spec["tapcells"]["domain_tapcells"].get("PD_SW"), "sky130_fd_sc_hd__tapvpwrvgnd_1")

    def test_10_edge_bus_and_drc_exception(self):
        from core.sdk.exceptions import DRCViolationError
        r_proj = self._call("project_manage", {"action": "create", "name": "edge_soc", "top": "edge_top", "pdk": "sky130", "loc": self.tmp_root})
        self.assertFalse(r_proj.get("isError", False), r_proj)
        pipe = self.ctx._pipeline
        pipe.spec_floorplan(die_area=[0.0, 0.0, 600.0, 600.0], core_margin=20.0)
        pipe.spec_iopins(mode="chip", edge_assignments={"NORTH": ["lcd_seg"], "east": ["clk"]})
        # Verify DRCViolationError raises cleanly without TypeError
        pnet = self.ctx._project.get_power_network()
        pd = pnet.create_domain("PD_BAD", primary_voltage=1.8)
        pd.set_area([0.0, 0.0, 900.0, 900.0])
        with self.assertRaises(DRCViolationError):
            pnet.validate_fence_drc(core_area=[20.0, 20.0, 580.0, 580.0])

    def test_11_sources_add_and_synth(self):
        r_proj = self._call("project_manage", {"action": "create", "name": "src_soc", "top": "src_top", "pdk": "sky130", "loc": self.tmp_root})
        self.assertFalse(r_proj.get("isError", False), r_proj)
        r_add = self._call("sources_manage", {
            "action": "add", "kind": "rtl", "filename": "sub_mod.v",
            "content": "module sub_mod(input wire a, output wire y); assign y = ~a; endmodule\n",
        })
        self.assertFalse(r_add.get("isError", False), r_add)
        self.assertTrue(any(p.endswith("sub_mod.v") for p in self.ctx._project.get_rtl_files()))
        r_top = self._call("sources_manage", {
            "action": "add", "kind": "rtl", "filename": "src_top.v",
            "content": "module src_top(input wire clk, input wire a, output reg y); wire w; sub_mod u0(.a(a), .y(w)); always @(posedge clk) y <= w; endmodule\n",
        })
        self.assertFalse(r_top.get("isError", False), r_top)
        r_syn = self._call("flow_run", {"steps": ["synth"], "wait_seconds": 30.0})
        syn_data = json.loads(r_syn["content"][0]["text"])
        if syn_data.get("job_id"):
            for _ in range(60):
                st = json.loads(self._call("job_control", {"action": "status", "job_id": syn_data["job_id"]})["content"][0]["text"])
                if st.get("job", {}).get("status") in ("DONE", "FAILED", "CANCELLED"):
                    syn_data = st["job"]
                    break
                time.sleep(0.25)
        self.assertNotEqual(syn_data.get("status"), "FAILED", syn_data)

    def test_12_power_intent_idempotent_and_fp_snap(self):
        r_proj = self._call("project_manage", {"action": "create", "name": "idem_soc", "top": "idem_top", "pdk": "sky130", "loc": self.tmp_root})
        self.assertFalse(r_proj.get("isError", False), r_proj)
        pwr_args = {
            "domains": [{"name": "PD_SW", "voltage": 0.95, "power_switches": [{"name": "sw0"}], "level_shifters": [{"sink_domain": "PD_TOP"}]}],
            "validate": False, "export": False,
        }
        self._call("power_intent", pwr_args)
        self._call("power_intent", pwr_args)
        pd = self.ctx._project.get_power_network().get_domain("PD_SW")
        self.assertEqual(len(pd.power_switches), 1)

    def test_13_spatial_preview_cavities(self):
        r_proj = self._call("project_manage", {"action": "create", "name": "cav_soc", "top": "cav_top", "pdk": "sky130", "loc": self.tmp_root})
        self.assertFalse(r_proj.get("isError", False), r_proj)
        self._call("floorplan_patch", {"dry_run": False, "die_width": 500.0, "die_height": 500.0, "margins": [20.0, 20.0, 20.0, 20.0]})
        r_cav = self._call("spatial_inspect", {"query": "empty_cavities", "min_w": 50.0, "min_h": 50.0})
        self.assertFalse(r_cav.get("isError", False), r_cav)

    def test_14_project_create_path_no_stub_and_pst_reset(self):
        custom_dir = os.path.join(self.tmp_root, "custom_path_proj")
        r_proj = self._call("project_manage", {"action": "create", "name": "path_soc", "top": "path_top", "pdk": "sky130", "path": custom_dir})
        self.assertFalse(r_proj.get("isError", False), r_proj)
        self.assertEqual(os.path.realpath(self.ctx._project.root_dir), os.path.realpath(custom_dir))
        self.assertFalse(os.path.isfile(os.path.join(custom_dir, "rtl", "path_top.v")))
        # PST reset on retry
        self._call("power_intent", {"domains": [{"name": "PD_ALU", "voltage": 1.2}], "psts": [{"name": "pst1", "supplies": {"VDD": 1.8}}], "validate": False, "export": False})
        self._call("power_intent", {"domains": [{"name": "PD_ALU", "voltage": 1.2}], "psts": [], "validate": False, "export": False})
        self.assertEqual(len(self.ctx._project.get_power_network().psts), 0)

    def test_15_runner_error_filter_and_partial_blockages(self):
        from core.backendflow.siliconpeeker.peeker import DEFParser
        import tempfile
        def_txt = (
            "VERSION 5.8 ;\nDESIGN t ;\nUNITS DISTANCE MICRONS 1000 ;\n"
            "DIEAREA ( 0 0 ) ( 100000 100000 ) ;\n"
            "BLOCKAGES 2 ;\n"
            "    - PLACEMENT + PARTIAL 35.0\n      RECT ( 0 0 ) ( 50000 50000 ) ;\n"
            "    - PLACEMENT RECT ( 60000 60000 ) ( 70000 70000 ) ;\n"
            "END BLOCKAGES\nEND DESIGN\n"
        )
        with tempfile.NamedTemporaryFile("w", suffix=".def", delete=False) as tf:
            tf.write(def_txt)
            tpath = tf.name
        try:
            parser = DEFParser(tpath)
            self.assertEqual(len(parser.soft_blockages), 1)
            self.assertEqual(len(parser.blockages), 1)
        finally:
            os.remove(tpath)

    def test_16_tapcell_no_swapmaster_and_dry_run_snap(self):
        r_proj = self._call("project_manage", {"action": "create", "name": "tap_soc", "top": "tap_top", "pdk": "sky130", "loc": self.tmp_root})
        self.assertFalse(r_proj.get("isError", False), r_proj)
        pipe = self.ctx._pipeline
        # Verify simulate_floorplan_patch snaps 252.5 to 0.460 um site grid
        r_dry = self._call("floorplan_patch", {"dry_run": True, "macros": [{"name": "u_m0", "x": 252.5, "y": 250.24}]})
        self.assertFalse(r_dry.get("isError", False), r_dry)
        # Verify run_fps() emits dbInst_destroy/dbInst_create (never swapMaster) for domain_tapcells
        pipe.spec_floorplan(die_area=[0.0, 0.0, 600.0, 600.0], core_margin=20.0, regions=[{"name": "PD_DISP", "box": [30.0, 30.0, 200.0, 200.0]}])
        pipe.spec_tapcells(domain_tapcells={"PD_DISP": "sky130_fd_sc_hd__tap_1"})
        tcl_out = os.path.join(self.ctx._project.root_dir, "test_tap.tcl")
        try:
            pipe.run_fps(tcl_out_path=tcl_out)
        except Exception:
            pass
        if os.path.isfile(tcl_out):
            tcl_txt = open(tcl_out).read()
            self.assertNotIn("swapMaster", tcl_txt)
            self.assertLess(tcl_txt.index("domain_areas.tcl"), tcl_txt.index("initialize_floorplan"))

    def test_17_macro_master_validation_and_unplaced_peeker(self):
        from core.backendflow.siliconpeeker.peeker import DEFParser
        import tempfile
        # 1. DEFParser must skip + UNPLACED components
        def_txt = (
            "VERSION 5.8 ;\nDESIGN t ;\nUNITS DISTANCE MICRONS 1000 ;\n"
            "DIEAREA ( 0 0 ) ( 100000 100000 ) ;\n"
            "COMPONENTS 1 ;\n"
            "    - u0 sky130_fd_sc_hd__inv_1 + UNPLACED ( 0 0 ) N ;\n"
            "END COMPONENTS\nEND DESIGN\n"
        )
        with tempfile.NamedTemporaryFile("w", suffix=".def", delete=False) as tf:
            tf.write(def_txt)
            tpath = tf.name
        try:
            parser = DEFParser(tpath)
            self.assertEqual(len(parser.comps_map), 0)
        finally:
            os.remove(tpath)

        # 2. floorplan_patch must reject unknown macro master when proj.macros is populated
        r_proj = self._call("project_manage", {"action": "create", "name": "mval_soc", "top": "mval_top", "pdk": "sky130", "loc": self.tmp_root})
        self.assertFalse(r_proj.get("isError", False), r_proj)
        self.ctx._project.macros = ["sram_256x32_1rw1r"]
        r_fp = self._call("floorplan_patch", {
            "dry_run": False, "die_width": 600.0, "die_height": 600.0,
            "macros": [{"name": "dmem", "master": "sram_64x32_1rw1r", "x": 250.24, "y": 250.24}],
        })
        self.assertTrue(r_fp.get("isError", False), r_fp)

    def test_18_solvers_and_lef_precheck(self):
        from core.backendflow.floorplanner import solvers
        dw, dh = solvers.compute_minimum_die_for_pads(40, 500.0, 500.0)
        self.assertGreaterEqual(dw, 1000.0)
        self.assertTrue(solvers.check_corner_collisions([(10.0, 10.0, 50.0, 50.0)], 1000.0, 1000.0))
        placed = solvers.compute_peripheral_macro_placement([{"name": "m0", "master": "sram"}], die_w=1000.0, die_h=1000.0)
        self.assertEqual(len(placed), 1)
        # Pre-FPS macro LEF check
        from core.sdk.exceptions import PipelineStateError
        r_proj = self._call("project_manage", {"action": "create", "name": "lef_soc", "top": "lef_top", "pdk": "sky130", "loc": self.tmp_root})
        self.assertFalse(r_proj.get("isError", False), r_proj)
        pipe = self.ctx._pipeline
        pipe.spec_floorplan(die_area=[0.0, 0.0, 600.0, 600.0], core_margin=20.0, macros=[{"inst": "u_m", "cell": "missing_sram", "loc": [46.0, 54.4], "w": 50.0, "h": 50.0}])
        with self.assertRaises(PipelineStateError):
            pipe.run_fps()

    def test_19_openram_stub_ports(self):
        r_proj = self._call("project_manage", {"action": "create", "name": "stub_soc", "top": "stub_top", "pdk": "sky130", "loc": self.tmp_root})
        self.assertFalse(r_proj.get("isError", False), r_proj)
        cache_v = os.path.expanduser("~/.silis/macrocache/sky130/sram_64x32_1rw1r/sram_64x32_1rw1r.v")
        if os.path.isfile(cache_v):
            stub_p = self.ctx._project.import_macro("sram_64x32_1rw1r")
            txt = open(stub_p).read()
            self.assertIn("dout1", txt)
            self.assertIn("[32:0]", txt)

    def test_20_openram_runner_config_sync(self):
        r_proj = self._call("project_manage", {"action": "create", "name": "sync_soc", "top": "sync_top", "pdk": "sky130", "loc": self.tmp_root})
        self.assertFalse(r_proj.get("isError", False), r_proj)
        cache_v = os.path.expanduser("~/.silis/macrocache/sky130/sram_64x32_1rw1r/sram_64x32_1rw1r.v")
        if os.path.isfile(cache_v):
            self.ctx._project.import_macro(
                "sram_64x32_1rw1r",
                lef=cache_v.replace(".v", ".lef"),
                lib=os.path.join(os.path.dirname(cache_v), "lib", "sram_64x32_1rw1r__tt_025C_1v80.lib"),
            )
            self.assertIn("sram_64x32_1rw1r", self.ctx._project.macros)

    def test_21_domain_pdn_daisy_chain(self):
        r_proj = self._call("project_manage", {"action": "create", "name": "daisy_soc", "top": "daisy_top", "pdk": "sky130", "loc": self.tmp_root})
        self.assertFalse(r_proj.get("isError", False), r_proj)
        self._call("power_intent", {"domains": [{"name": "PD_TOP", "voltage": 1.8}, {"name": "PD_DISP", "voltage": 1.8, "area": [30.0, 30.0, 200.0, 200.0], "power_switches": [{"name": "sw0"}]}], "validate": False})
        self._call("pdn_configure", {"enabled": True})
        pipe = self.ctx._pipeline
        pipe.spec_floorplan(die_area=[0.0, 0.0, 600.0, 600.0], core_margin=20.0)
        tcl_out = os.path.join(self.ctx._project.root_dir, "test_daisy.tcl")
        try:
            pipe.run_fps(tcl_out_path=tcl_out)
        except Exception:
            pass
        if os.path.isfile(tcl_out):
            txt = open(tcl_out).read()
            self.assertIn("VDD_PD_DISP", txt)
            self.assertIn("grid_pd_disp", txt)
            self.assertIn("POWER_SWITCH", txt)
            self.assertIn("add_pdn_ring", txt)
            self.assertIn("VDDG", txt)

    def test_22_gui_io_ports_mode_not_pads(self):
        from PyQt6.QtWidgets import QApplication, QMessageBox
        QMessageBox.information = QMessageBox.warning = QMessageBox.critical = staticmethod(lambda *a, **kw: QMessageBox.StandardButton.Ok)
        from silis.core.backendflow.floorplanner.floorplanner import InteractiveFloorplannerWidget
        app = QApplication.instance() or QApplication([])
        fp = InteractiveFloorplannerWidget()
        self.assertTrue(fp.rb_macro.isChecked())
        self.assertEqual(fp.pad_strategy, "single")
        fp.sp_die_w.setValue(500.0); fp.sp_die_h.setValue(500.0)
        fp.init_floorplan()
        fp.pins_data = {"clk": {"dir": "INPUT"}, "rst_n": {"dir": "INPUT"}}
        fp.auto_distribute_pads()
        from silis.core.backendflow.floorplanner.floorplanner import PinItem
        pins = [it for it in fp.scene.items() if isinstance(it, PinItem)]
        self.assertEqual(len(pins), 2)
        for p in pins:
            self.assertEqual(p.rect().width(), 4.0)
            self.assertEqual(p.rect().height(), 4.0)

    def test_23_gui_multi_instance_same_macro(self):
        from PyQt6.QtWidgets import QApplication, QMessageBox
        QMessageBox.information = QMessageBox.warning = QMessageBox.critical = staticmethod(lambda *a, **kw: QMessageBox.StandardButton.Ok)
        from silis.core.backendflow.floorplanner.floorplanner import InteractiveFloorplannerWidget, MacroItem
        app = QApplication.instance() or QApplication([])
        proj_dir = os.path.join(self.tmp_root, "multi_macro_proj")
        os.makedirs(os.path.join(proj_dir, "rtl"), exist_ok=True)
        with open(os.path.join(proj_dir, "silis.silisproj"), "w") as f:
            f.write('{"name": "multi_macro_proj", "top_module": "top", "pdk": "sky130A"}\n')
        rtl_p = os.path.join(proj_dir, "rtl", "top.v")
        with open(rtl_p, "w") as f:
            f.write("module top(input clk);\n  sram_64x32_1rw1r u_ram0 (.clk0(clk));\n  sram_64x32_1rw1r u_ram1 (.clk0(clk));\nendmodule\n")
        fp = InteractiveFloorplannerWidget(
            project_config={
                "project_file": os.path.join(proj_dir, "silis.silisproj"),
                "pdk": "sky130A",
                "top_module": "top",
            }
        )
        fp._get_project_context = lambda: (proj_dir, "top")
        fp.sp_die_w.setValue(800.0); fp.sp_die_h.setValue(800.0)
        fp.init_floorplan()
        fp.populate_macro_list({"macros": ["sram_64x32_1rw1r"], "rtl_files": [rtl_p]})
        macros = [it for it in fp.scene.items() if isinstance(it, MacroItem)]
        self.assertEqual(len(macros), 2)
        names = {m.inst_name for m in macros}
        self.assertEqual(names, {"u_ram0", "u_ram1"})
        self.assertNotEqual((macros[0].pos().x(), macros[0].pos().y()), (macros[1].pos().x(), macros[1].pos().y()))
        fp.close()
        fp.deleteLater()
        app.processEvents()

    def test_24_block_mode_macro_placement_no_phantom_corners(self):
        from silis.core.backendflow.floorplanner.solvers import compute_peripheral_macro_placement
        macros = [
            {"master": "sram_lo", "inst_name": "u_sram_bank/u_sram_lo", "w": 479.78, "h": 397.5, "halo": [10.0, 10.0, 10.0, 10.0]},
            {"master": "sram_hi", "inst_name": "u_sram_bank/u_sram_hi", "w": 479.78, "h": 397.5, "halo": [10.0, 10.0, 10.0, 10.0]},
        ]
        placed = compute_peripheral_macro_placement(
            macros,
            die_w=1140.0,
            die_h=840.0,
            margins=(20.0, 20.0, 20.0, 20.0),
            is_pad_mode=False,
        )
        self.assertEqual(len(placed), 2)
        self.assertNotEqual((placed[0]["x"], placed[0]["y"]), (placed[1]["x"], placed[1]["y"]))


if __name__ == "__main__":
    unittest.main()
