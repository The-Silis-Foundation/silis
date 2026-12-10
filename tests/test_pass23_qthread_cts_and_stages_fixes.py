import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


class TestPass23QThreadCtsAndStagesFixes(unittest.TestCase):
    def test_worker_thread_routes_qprocess_operations_through_qt_dispatch(self):
        from core.cli.flow import HeadlessASICRunner
        from PyQt6.QtCore import QProcess

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "results").mkdir()
            (root / "source").mkdir()
            (root / "reports").mkdir()
            def_p = root / "results" / "temp.def"
            def_p.write_text("VERSION 5.8 ;\nEND DESIGN\n")
            sdc_p = root / "source" / "top.sdc"
            sdc_p.write_text("create_clock -name clk -period 10.0 [get_ports {clk}]\n")

            runner = HeadlessASICRunner.__new__(HeadlessASICRunner)
            runner.proj_dir = str(root)
            runner.config = {"top_module": "top", "pdk": "sky130A"}
            runner._design_loaded = False
            runner._marker_seen = True
            runner._had_error = False
            runner._step_errors = []
            runner._step_raw_log = []
            runner.app = SimpleNamespace(processEvents=lambda: None)

            direct_calls_from_worker = []
            dispatched_ops = []
            main_tid = threading.get_ident()

            class _FakeProc:
                def state(self):
                    if threading.get_ident() != main_tid:
                        direct_calls_from_worker.append("proc.state")
                    return QProcess.ProcessState.Running

                def readAllStandardOutput(self):
                    if threading.get_ident() != main_tid:
                        direct_calls_from_worker.append("proc.readAllStandardOutput")
                    return b""

                def write(self, data):
                    if threading.get_ident() != main_tid:
                        direct_calls_from_worker.append("proc.write")
                    # Immediately complete
                    runner._marker_seen = True
                    ev = getattr(runner, "_cmd_done_event", None)
                    if ev is not None:
                        ev.set()

                def terminate(self):
                    if threading.get_ident() != main_tid:
                        direct_calls_from_worker.append("proc.terminate")

            class _FakeBackend:
                proc = _FakeProc()
                term_log = ""
                cmd_active = False

                def reset_backend(self):
                    if threading.get_ident() != main_tid:
                        direct_calls_from_worker.append("backend.reset_backend")

            runner.backend = _FakeBackend()
            runner.ide = SimpleNamespace(
                active_pdk={"tlef": "/tmp/a.tlef", "lef": "/tmp/a.lef", "lib": "/tmp/a.lib"},
                get_context=lambda: (str(root), "top"),
            )
            runner._get_macro_lefs_and_libs = lambda: ([], [])
            runner._get_io_lefs = lambda: []

            def _fake_qt_dispatch(fn):
                dispatched_ops.append(threading.get_ident())
                # Simulate running on Qt main thread
                orig = main_tid
                box = {}
                def _run():
                    # temporarily pretend main thread by running in main thread? No, we check dispatch was called!
                    box["res"] = fn()
                _run()
                return box.get("res")

            # Use a real check: record that _qt_dispatch_fn was invoked for reset_backend & execute_tcl
            dispatch_count = {"n": 0}
            def _counting_dispatch(fn):
                dispatch_count["n"] += 1
                # Run with main_tid check bypassed only inside _qt_dispatch_fn
                nonlocal main_tid
                saved = main_tid
                main_tid = threading.get_ident()
                try:
                    return fn()
                finally:
                    main_tid = saved

            runner._qt_dispatch_fn = _counting_dispatch

            err = []
            def _worker():
                try:
                    runner.ensure_design_loaded()
                except Exception as exc:
                    err.append(exc)

            t = threading.Thread(target=_worker)
            t.start()
            t.join(timeout=5.0)
            self.assertEqual(err, [])
            self.assertEqual(direct_calls_from_worker, [])
            self.assertGreaterEqual(dispatch_count["n"], 2)  # reset_backend + execute_tcl _dispatch

    def test_pipeline_cts_accepts_rc_layer_and_filters_unknown_stage_kwargs(self):
        from core.sdk.pipeline import Pipeline

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "results").mkdir()
            (root / "netlist").mkdir()
            (root / "reports").mkdir()
            def_p = root / "results" / "temp.def"
            def_p.write_text("VERSION 5.8 ;\nEND DESIGN\n")

            captured = {}

            class _FakeRunner:
                def run_step(self, step_name, tcl_arg=None):
                    captured["step"] = step_name
                    captured["tcl"] = tcl_arg
                    return True

            pipe = Pipeline.__new__(Pipeline)
            pipe.project = SimpleNamespace(
                root_dir=str(root),
                results_dir=str(root / "results"),
                netlist_dir=str(root / "netlist"),
                reports_dir=str(root / "reports"),
                top_module="top",
                pdk="sky130A",
            )
            pipe.runner = _FakeRunner()
            pipe.app = None
            pipe._spec_flow = {"cts": {"rc_layer": "met3", "unknown_future_opt": 123}}
            pipe._load_fps_power_spec = lambda: {}
            pipe._build_global_connect_tcl = lambda x: []
            pipe._build_io_pad_clock_guard_tcl = lambda: ""
            pipe._tcl_safe_detailed_placement = lambda x: []
            pipe._tcl_safe_check_placement = lambda: ""
            pipe._cross_verify_step = lambda *a, **kw: None
            pipe.process_events = lambda *a, **kw: None

            ok = pipe.run_step("cts")
            self.assertTrue(ok)
            self.assertEqual(captured["step"], "cts")
            self.assertIn("set_wire_rc -clock -layer met3", captured["tcl"])

    def test_fps_declare_section_stages_preserves_def_stage_placed(self):
        from core.mcp.flow_state import compute_flow_state
        from core.mcp.fps_tool import handle_fps
        from core.sdk.floorplan import Floorplan, Margins

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "results").mkdir()
            (root / "floorplan").mkdir()
            (root / "power").mkdir()
            placed_def = root / "results" / "top_placed.def"
            placed_def.write_text("VERSION 5.8 ;\nEND DESIGN\n")
            temp_def = root / "results" / "temp.def"
            temp_def.write_text("VERSION 5.8 ;\nEND DESIGN\n")

            fp = Floorplan(str(root))
            fp.set_die_dimensions(200.0, 200.0, margins=Margins(10.0, 10.0, 10.0, 10.0))

            proj = SimpleNamespace(
                root_dir=str(root),
                results_dir=str(root / "results"),
                power_dir=str(root / "power"),
                proj_file=str(root / "silis.silisproj"),
                top_module="top",
                pdk="sky130A",
                rtl_files=[],
                tb_files=[],
                sdc_files=[],
                macros=[],
                get_floorplan=lambda: fp,
                get_power_intent=lambda: None,
                get_def=lambda: str(placed_def),
                get_gds=lambda: None,
                get_rtl_files=lambda: [],
                get_tb_files=lambda: [],
                get_sdc_files=lambda: [],
                get_upf_file=lambda: None,
                get_vcd_files=lambda: [],
                get_netlist=lambda: None,
                get_pin_order_file=lambda: None,
                get_macros=lambda: [],
                get_odbs=lambda: [],
                get_defs=lambda: [str(placed_def)],
            )
            pipe = SimpleNamespace(
                _spec_fps={"floorplan": {}, "io": {}, "pdn": {}, "power": {}},
                _spec_flow={"cts": {"rc_layer": "met2"}},
                _custom_fps_tcl=None,
                render_fps_tcl=lambda: "# fp\n",
            )
            ctx = SimpleNamespace(
                ide=None,
                _route_gui=lambda *a, **kw: None,
                _run_gui=lambda *a, **kw: None,
            )

            st_before = compute_flow_state(proj, pipe)
            self.assertEqual(st_before["artifacts"]["def_stage"], "placed")

            res = handle_fps(
                ctx,
                proj,
                pipe,
                {
                    "action": "declare",
                    "section": "stages",
                    "spec": {"cts": {"rc_layer": None, "sink_clustering": False}},
                },
            )
            self.assertFalse(res.get("dry_run"))
            self.assertNotIn("preview_def_path", res)
            self.assertFalse((root / "results" / ".fps_preview.def").exists())
            self.assertIsNone(pipe._spec_flow["cts"].get("rc_layer"))

            st_after = compute_flow_state(proj, pipe)
            self.assertEqual(st_after["artifacts"]["def_stage"], "placed")


if __name__ == "__main__":
    unittest.main()
