import json
import os
import sys
import tempfile
import unittest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
SILIS_DIR = os.path.join(REPO_ROOT, "silis")
if SILIS_DIR not in sys.path:
    sys.path.insert(0, SILIS_DIR)
if os.path.join(SILIS_DIR, "core") not in sys.path:
    sys.path.insert(0, os.path.join(SILIS_DIR, "core"))


class TestPass3CSSAPurge(unittest.TestCase):
    """Verify Pass 3C SSA-only first-boot, PDKSelector, LVSEngine macro resolution, and 5-PDK manifest parity."""

    def test_01_setup_wizard_ssa_only_first_boot(self):
        from core import setup_wizard

        orig_home = os.environ.get("SILIS_HOME")
        try:
            for pdk_id in ("gf180mcuD", "asap7"):
                with tempfile.TemporaryDirectory(prefix=f"silis_3c_{pdk_id}_") as td:
                    os.environ["SILIS_HOME"] = td
                    self.assertTrue(setup_wizard.is_first_boot_needed())

                    os.makedirs(os.path.join(td, "pdks", pdk_id), exist_ok=True)
                    with open(os.path.join(td, "pdks", pdk_id, "dummy.lef"), "w") as f:
                        f.write("VERSION 5.8 ;\n")
                    with open(os.path.join(td, ".initialized"), "w") as f:
                        f.write("SILIS_INITIALIZED=1\n")

                    self.assertFalse(
                        setup_wizard.is_first_boot_needed(),
                        f"Expected first_boot_needed=False when {pdk_id} is installed without sky130A/volare",
                    )
        finally:
            if orig_home is None:
                os.environ.pop("SILIS_HOME", None)
            else:
                os.environ["SILIS_HOME"] = orig_home

    def test_02_pdk_selector_non_blocking_ssa_controls(self):
        from PyQt6.QtWidgets import QApplication
        from core.pdkmanagers.pdk.manager import PDKManager, PDKSelector

        app = QApplication.instance() or QApplication([])
        self.assertIsNotNone(app)
        mgr = PDKManager()
        dlg = PDKSelector(mgr)
        self.assertTrue(hasattr(dlg, "btn_sync_catalog"))
        self.assertTrue(hasattr(dlg, "btn_install_pdk"))
        self.assertTrue(hasattr(dlg, "btn_verify_pdk"))
        self.assertTrue(hasattr(dlg, "trigger_sync_catalog"))
        self.assertTrue(hasattr(dlg, "trigger_install_pdk"))
        self.assertTrue(hasattr(dlg, "trigger_verify_pdk"))
        dlg.close()

    def test_03_lvs_engine_resolves_project_hard_macros(self):
        from core.lvs.lvs_engine import LVSEngine

        with tempfile.TemporaryDirectory(prefix="silis_3c_lvs_") as td:
            os.makedirs(os.path.join(td, "source"), exist_ok=True)
            os.makedirs(os.path.join(td, "netlist"), exist_ok=True)
            os.makedirs(os.path.join(td, "results"), exist_ok=True)
            with open(os.path.join(td, "silis.silisproj"), "w") as f:
                json.dump({"name": "lvs_m", "top_module": "top", "pdk": "sky130A", "macros": ["my_sram_macro"]}, f)
            open(os.path.join(td, "source", "my_sram_macro.lef"), "w").write("MACRO my_sram_macro\nEND my_sram_macro\n")
            open(os.path.join(td, "source", "my_sram_macro.gds"), "wb").write(b"GDSDUMMY")
            open(os.path.join(td, "netlist", "top_netlist.v"), "w").write(
                "module top(input clk, output q);\n"
                "  my_sram_macro u_mem(.CLK(clk), .Q(q));\n"
                "endmodule\n"
            )
            eng = LVSEngine(td, top_module="top", pdk="sky130A")
            self.assertTrue(any("my_sram_macro.lef" in p for p in eng.pdk_paths.get("macro_lefs", [])))
            self.assertTrue(any("my_sram_macro.gds" in p for p in eng.pdk_paths.get("macro_gds", [])))
            sp_path = eng.convert_verilog_to_spice()
            sp_txt = open(sp_path).read()
            self.assertIn("X u_mem", sp_txt.replace("Xu_mem", "X u_mem"))
            self.assertIn(".subckt my_sram_macro", sp_txt)

    def test_04_ssa_pdks_parity_with_silis_pdk_configs(self):
        pdks = ("sky130A", "sky130B", "gf180mcuD", "asap7", "freepdk45")
        for pdk in pdks:
            bundled = os.path.join(SILIS_DIR, "assets", "ssa", "pdks", pdk, "config.json")
            upstream = os.path.join(REPO_ROOT, "silis-pdk-configs", "pdks", pdk, "config.json")
            self.assertTrue(os.path.isfile(bundled), f"Missing bundled manifest: {bundled}")
            self.assertTrue(os.path.isfile(upstream), f"Missing upstream manifest: {upstream}")
            with open(bundled, "r") as fb, open(upstream, "r") as fu:
                self.assertEqual(json.load(fb), json.load(fu), f"Manifest mismatch for {pdk}")

    def test_05_fill_widest_first_and_nonverbose_check(self):
        from types import SimpleNamespace
        from unittest import mock
        from core.sdk.pipeline import Pipeline

        with tempfile.TemporaryDirectory(prefix="silis_fill_unit_") as td:
            os.makedirs(os.path.join(td, "results"), exist_ok=True)
            open(os.path.join(td, "results", "temp.def"), "w").write("DESIGN top ;\nEND DESIGN\n")
            captured = {}

            class _FakeRunner:
                _design_loaded = True

                def run_step(self, step_name, tcl_arg=None):
                    captured["step"] = step_name
                    captured["tcl"] = tcl_arg
                    return True

            class _FakePipe(Pipeline):
                def __init__(self):
                    self.project = SimpleNamespace(
                        pdk="sky130A",
                        results_dir=os.path.join(td, "results"),
                        get_floorplan=lambda: SimpleNamespace(core_width=100.0, core_height=100.0, die_width=140.0, die_height=140.0),
                    )
                    self.runner = _FakeRunner()

                def process_events(self):
                    pass

            p = _FakePipe()
            self.assertTrue(p.fill())

            tcl = captured["tcl"]
            self.assertIn("catch { check_placement }", tcl)
            self.assertNotIn("check_placement -verbose", tcl)
            m_line = next(l for l in tcl.splitlines() if l.startswith("set fill_masters "))
            masters = m_line.split('"')[1].split()
            self.assertEqual(masters, [
                "sky130_fd_sc_hd__decap_12",
                "sky130_fd_sc_hd__decap_8",
                "sky130_fd_sc_hd__decap_6",
                "sky130_fd_sc_hd__decap_4",
                "sky130_fd_sc_hd__decap_3",
                "sky130_fd_sc_hd__fill_8",
                "sky130_fd_sc_hd__fill_4",
                "sky130_fd_sc_hd__fill_2",
                "sky130_fd_sc_hd__fill_1",
            ])
            self.assertIn("set_thread_count 2", captured["tcl"])

            # Large sparse die still keeps ALL fill masters (including fill_1/fill_2) to prevent DPL-0002
            p.project.get_floorplan = lambda: SimpleNamespace(core_width=2600.0, core_height=2600.0, die_width=3100.0, die_height=3100.0)
            self.assertTrue(p.fill())
            m_line2 = next(l for l in captured["tcl"].splitlines() if l.startswith("set fill_masters "))
            self.assertIn("sky130_fd_sc_hd__fill_1", m_line2)
            self.assertIn("sky130_fd_sc_hd__fill_2", m_line2)

            # Explicit fill_masters + insert_decap=False pass-through
            self.assertTrue(p.fill(insert_decap=False, fill_masters=["sky130_fd_sc_hd__fill_1", "sky130_fd_sc_hd__fill_4"]))
            m_line3 = next(l for l in captured["tcl"].splitlines() if l.startswith("set fill_masters "))
            self.assertEqual(m_line3.split('"')[1].split(), [
                "sky130_fd_sc_hd__fill_4",
                "sky130_fd_sc_hd__fill_1",
            ])

    def test_06_mcp_job_cancel_kills_proc_and_live_log_tail(self):
        import threading
        import time
        from silis.core.mcp.jobs import MCPJobManager

        jm = MCPJobManager()
        terminated = {"flag": False}

        class _FakeProc:
            def __init__(self):
                self._rc = None

            def poll(self):
                return self._rc

            def terminate(self):
                terminated["flag"] = True
                self._rc = -15

            def wait(self, timeout=None):
                return self._rc

            def kill(self):
                self._rc = -9

        fake_proc = _FakeProc()
        started = threading.Event()
        release = threading.Event()

        def _work(prog, cancel):
            with jm._lock:
                jid_cur = jm._get_active_job_id_locked()
            jm.register_process(jid_cur, fake_proc)
            jm.set_live_tail_fn(jid_cur, lambda: ("/tmp/route.log", [f"DRT iter {i}" for i in range(1, 15)]))
            prog(25.0, "Running step 'route'")
            started.set()
            release.wait(timeout=2.0)
            return {"ok": True}

        handle = jm.submit("flow_route", _work, wait_seconds=0.05)
        self.assertTrue(started.wait(timeout=2.0))

        st = jm.get_status(handle["job_id"], tail_lines=10)
        self.assertEqual(st["status"], "RUNNING")
        self.assertEqual(len(st["log_tail"]), 10)
        self.assertEqual(st["log_tail"][-1], "DRT iter 14")

        cancelled = jm.cancel(handle["job_id"])
        release.set()
        self.assertTrue(terminated["flag"])
        self.assertEqual(cancelled["status"], "CANCELLED")

    def test_07_dedup_libs_in_resume_init_and_clean_permission_error(self):
        import io
        from contextlib import redirect_stderr
        from types import SimpleNamespace
        from silis.core.cli.flow import HeadlessASICRunner
        from silis.core.mcp.registry import SilisMCPContext

        with tempfile.TemporaryDirectory() as td:
            os.makedirs(os.path.join(td, "results"), exist_ok=True)
            os.makedirs(os.path.join(td, "source"), exist_ok=True)
            open(os.path.join(td, "results", "temp.def"), "w").write("DESIGN top ;\nEND DESIGN\n")
            open(os.path.join(td, "source", "top.sdc"), "w").write("create_clock -name clk -period 10 [get_ports clk]\n")
            lib_a = os.path.join(td, "std.lib")
            lib_m = os.path.join(td, "sram.lib")
            open(lib_a, "w").write("library(std){}\n")
            open(lib_m, "w").write("library(sram){}\n")

            runner = object.__new__(HeadlessASICRunner)
            runner.proj_dir = td
            runner.config = {"top_module": "top", "pdk": "sky130A"}
            runner.ide = SimpleNamespace(
                active_pdk={"tlef": "t.tlef", "lef": "s.lef", "lib": lib_a, "corner": "tt"},
                selected_mcmm_corners={"tt": lib_a},
            )
            runner._design_loaded = False
            runner._get_macro_lefs_and_libs = lambda: ([], [lib_m, lib_m, lib_a])
            runner._get_io_lefs = lambda: []
            captured = {}
            runner.execute_tcl = lambda tcl, name: captured.update({"tcl": tcl, "name": name}) or True

            self.assertTrue(runner.ensure_design_loaded())
            self.assertEqual(captured["name"], "resume_init")
            read_lib_lines = [l for l in captured["tcl"].splitlines() if l.startswith("read_liberty ")]
            self.assertEqual(len(read_lib_lines), 2)

        # PermissionError in call_tool must return clean JSON without stderr traceback
        ctx = object.__new__(SilisMCPContext)
        ctx._tools = {
            "workspace": (
                "desc",
                {"type": "object", "properties": {"action": {"type": "string", "enum": ["write_tcl"]}}},
                lambda _args: (_ for _ in ()).throw(PermissionError("Remote Tcl sandbox blocked")),
            )
        }
        ctx._canonical_envelope = lambda **kw: {"ok": kw["ok"], "tool": kw["tool"], "error": kw["error"]}
        stderr_buf = io.StringIO()
        with redirect_stderr(stderr_buf):
            res = ctx.call_tool("workspace", {"action": "write_tcl"})
        self.assertTrue(res.get("isError"))
        self.assertEqual(stderr_buf.getvalue(), "")
        self.assertIn("PERMISSIONERROR", res["content"][0]["text"])

    def test_08_no_cts_viewer_auto_switch(self):
        with open(os.path.join(REPO_ROOT, "silis", "silis.py"), "r", encoding="utf-8") as f:
            ide_src = f.read()
        with open(os.path.join(REPO_ROOT, "silis", "core", "mcp", "registry.py"), "r", encoding="utf-8") as f:
            reg_src = f.read()
        self.assertNotIn('self._route_gui(1, "clock_tree")', reg_src)
        self.assertNotIn('self.route_agent_context(1, "clock_tree")', ide_src)

    def test_09_opendb_bridge_lef_dedup_cache_and_error_extract(self):
        import io
        import json
        from contextlib import redirect_stderr
        from types import SimpleNamespace
        from unittest import mock
        from silis.core.sdk.opendb_bridge import OpenDBBridge

        with tempfile.TemporaryDirectory() as td:
            rtl_dir = os.path.join(td, "rtl")
            res_dir = os.path.join(td, "results")
            os.makedirs(rtl_dir, exist_ok=True)
            os.makedirs(res_dir, exist_ok=True)
            def_p = os.path.join(res_dir, "top_routed.def")
            rtl_lef = os.path.join(rtl_dir, "sram_1k.lef")
            tlef = os.path.join(td, "tech.tlef")
            sc_lef = os.path.join(td, "std.lef")
            open(def_p, "w").write("DESIGN top ;\nEND DESIGN\n")
            open(rtl_lef, "w").write("MACRO sram_1k\nEND sram_1k\n")
            open(tlef, "w").write("LAYER met1\nEND met1\n")
            open(sc_lef, "w").write("MACRO buf_1\nEND buf_1\n")

            proj = SimpleNamespace(
                root_dir=td,
                results_dir=res_dir,
                pdk="sky130A",
                pdk_paths={"tlef": tlef, "lef": sc_lef},
                macros=[],
                get_def=lambda: def_p,
                get_macro_lefs_and_libs=lambda: ([rtl_lef, sc_lef], []),
            )
            tlef_out, sc_out, others = OpenDBBridge._collect_lefs(proj)
            self.assertEqual(os.path.realpath(tlef_out), os.path.realpath(tlef))
            self.assertEqual(os.path.realpath(sc_out), os.path.realpath(sc_lef))
            self.assertIn(os.path.realpath(rtl_lef), [os.path.realpath(x) for x in others])
            self.assertNotIn(os.path.realpath(sc_lef), [os.path.realpath(x) for x in others])

            OpenDBBridge._INSPECT_CACHE.clear()
            OpenDBBridge._FAIL_CACHE.clear()
            spawn_count = {"n": 0}
            payload = {"die_area": [0, 0, 100, 100], "core_area": [10, 10, 90, 90], "utilization": 0.5, "instances": [{"name": "u1"}], "pins": [], "nets_count": 4}

            def _fake_run(cmd, **_kw):
                spawn_count["n"] += 1
                m = mock.MagicMock()
                m.returncode = 0
                m.stderr = ""
                m.stdout = f"___SILIS_OPENDB_JSON_START___\n{json.dumps(payload)}\n___SILIS_OPENDB_JSON_END___\n"
                return m

            with mock.patch("silis.core.sdk.opendb_bridge.subprocess.run", side_effect=_fake_run):
                r1 = OpenDBBridge(proj).inspect()
                r2 = OpenDBBridge(proj).inspect()
            self.assertEqual(spawn_count["n"], 1)
            self.assertEqual(r1, payload)
            self.assertEqual(r2, payload)

            # Error extraction surfaces [ERROR ODB-...] instead of 23# main stacktrace frames
            err_msg = OpenDBBridge._format_openroad_error(
                "[INFO ODB-0227] LEF file\n[ERROR ODB-0292] LEF data from  is discarded due to errors",
                "Signal 6 received\n23# main in /usr/bin/openroad\n24# __libc_start_main in /lib/libc.so.6",
            )
            self.assertIn("[ERROR ODB-0292]", err_msg)
            self.assertNotIn("23# main", err_msg)

            # Failed inspect() is also short-lived cached to prevent 3x back-to-back crashes
            def_p2 = os.path.join(res_dir, "broken.def")
            open(def_p2, "w").write("DESIGN broken ;\nEND DESIGN\n")
            proj2 = SimpleNamespace(
                root_dir=td, results_dir=res_dir, pdk="sky130A",
                pdk_paths={"tlef": tlef, "lef": sc_lef}, macros=[],
                get_def=lambda: def_p2, get_macro_lefs_and_libs=lambda: ([], []),
            )
            fail_spawns = {"n": 0}

            def _fake_fail(cmd, **_kw):
                fail_spawns["n"] += 1
                m = mock.MagicMock()
                m.returncode = -6
                m.stdout = "[ERROR ODB-0292] bad def"
                m.stderr = "23# main in openroad"
                return m

            stderr_buf = io.StringIO()
            with redirect_stderr(stderr_buf), mock.patch("silis.core.sdk.opendb_bridge.subprocess.run", side_effect=_fake_fail):
                OpenDBBridge(proj2).inspect()
                OpenDBBridge(proj2).inspect()
                OpenDBBridge(proj2).inspect()
            self.assertEqual(fail_spawns["n"], 1)
            self.assertIn("[ERROR ODB-0292]", stderr_buf.getvalue())

    def test_10_project_open_idempotent_large_def_guard_and_clean_hint(self):
        import io
        import json
        from contextlib import redirect_stderr
        from types import SimpleNamespace
        from unittest import mock
        from silis.core.layer_viewer.layer_viewer_panel import LayerViewerPanel
        from silis.core.mcp.registry import SilisMCPContext

        # 1. fps(inspect) with no active project -> clean JSON mentioning project(action='open' or 'create') without stderr traceback
        ctx = SilisMCPContext(ide=None)
        stderr_buf = io.StringIO()
        with redirect_stderr(stderr_buf):
            res = ctx.call_tool("fps", {"action": "inspect"})
        self.assertTrue(res.get("isError"))
        self.assertEqual(stderr_buf.getvalue(), "")
        txt = res["content"][0]["text"]
        self.assertIn("project(action='open' or 'create')", txt)
        self.assertNotIn("project_manage", txt)

        # 2. Repeated project(action='open') on already-open project does not re-bind or re-sync IDE
        with tempfile.TemporaryDirectory() as td:
            ctx._project = SimpleNamespace(root_dir=td, name="demo_proj", pdk="sky130A", to_dict=lambda: {"name": "demo_proj", "root_dir": td})
            ctx._pipeline = object()
            bind_calls = {"n": 0}
            sync_calls = {"n": 0}
            ctx._bind_project = lambda *_a, **_kw: bind_calls.__setitem__("n", bind_calls["n"] + 1)
            ctx._sync_ide_project = lambda *_a, **_kw: sync_calls.__setitem__("n", sync_calls["n"] + 1)
            res_open = ctx.call_tool("project", {"action": "open", "path": td})
            self.assertFalse(res_open.get("isError", False))
            self.assertEqual(bind_calls["n"], 0)
            self.assertEqual(sync_calls["n"], 0)

            # 3. LayerViewerPanel skips > 15 MB DEF auto-load
            big_def = os.path.join(td, "big_routed.def")
            with open(big_def, "wb") as bf:
                bf.truncate(16 * 1024 * 1024)
            logs = []
            lp = SimpleNamespace(
                ide=SimpleNamespace(log_system=lambda m, _t="SYS": logs.append(m), statusBar=lambda: None),
                _load_worker=None,
                isVisible=lambda: True,
            )
            with mock.patch("silis.core.layer_viewer.layer_viewer_panel.LayerLoadWorker") as mock_worker:
                LayerViewerPanel.load_layout_from_opendb(lp, big_def)
                mock_worker.assert_not_called()
            self.assertTrue(any("Large layout ready" in m for m in logs))


if __name__ == "__main__":
    unittest.main()
