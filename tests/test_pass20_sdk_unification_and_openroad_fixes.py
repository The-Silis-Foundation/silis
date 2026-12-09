import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

os.environ.setdefault("SILIS_HEADLESS_TEST", "1")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[2]
SILIS_DIR = ROOT / "silis"
for p in (str(ROOT), str(SILIS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from PyQt6.QtCore import QProcess  # noqa: E402
from PyQt6.QtWidgets import QApplication  # noqa: E402

_APP = QApplication.instance() or QApplication([])


class TestPass20SdkUnificationAndOpenroadFixes(unittest.TestCase):
    def test_silis_fp_tcl_uses_m_get_type_never_mi_get_type(self):
        fp_tcl = (SILIS_DIR / "core" / "backendflow" / "floorplanner" / "silis_fp.tcl").read_text(encoding="utf-8")
        self.assertNotIn("$mi getType", fp_tcl)
        self.assertIn('if {[$m getType] eq "BLOCK" || [$m getType] eq "MACRO"}', fp_tcl)

    def test_marker_emitted_rejects_echoed_stdin_and_accepts_standalone_line(self):
        from silis.core.cli.flow import _marker_emitted

        echoed = 'openroad> log_begin "reports/floorplan.log"; source "run_floorplan.tcl"; puts "SILIS_FLOORPLAN_DONE"\n'
        self.assertFalse(_marker_emitted(echoed, "SILIS_FLOORPLAN_DONE"))

        standalone = echoed + "[INFO IFP-0001] Added rows.\nSILIS_FLOORPLAN_DONE\n"
        self.assertTrue(_marker_emitted(standalone, "SILIS_FLOORPLAN_DONE"))

    def test_floorplan_routes_through_run_fps_and_ensure_design_loaded_resets_dirty_backend(self):
        from silis.core.cli.flow import HeadlessASICRunner
        from silis.core.mcp.jobs import MCPJobManager
        from silis.core.mcp.registry import SilisMCPContext

        reg_src = (SILIS_DIR / "core" / "mcp" / "registry.py").read_text(encoding="utf-8")
        self.assertIn('elif step.lower() in ("fps", "floorplan", "fp"):', reg_src)
        self.assertIn("step_res = pipe.run_fps()", reg_src)

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            (root / "results").mkdir()
            (root / "reports").mkdir()
            (root / "source").mkdir()
            (root / "results" / "temp.def").write_text("DIEAREA ( 0 0 ) ( 100 100 ) ;\n", encoding="utf-8")
            (root / "source" / "top.sdc").write_text("create_clock -period 10 [get_ports clk]\n", encoding="utf-8")

            reset_calls = []
            proc = MagicMock()
            proc.state.return_value = QProcess.ProcessState.Running
            runner = SimpleNamespace(
                _design_loaded=False,
                proj_dir=str(root),
                config={"top_module": "top"},
                ide=SimpleNamespace(active_pdk={"tlef": "/tmp/t.tlef", "lef": "/tmp/l.lef", "lib": "/tmp/lib.lib"}),
                backend=SimpleNamespace(proc=proc, reset_backend=lambda: reset_calls.append("reset")),
                _get_macro_lefs_and_libs=lambda: ([], []),
                _get_io_lefs=lambda: [],
                execute_tcl=MagicMock(return_value=True),
            )
            ok = HeadlessASICRunner.ensure_design_loaded(runner)
            self.assertTrue(ok)
            self.assertEqual(reset_calls, ["reset"])

        # Verify flow(steps=['floorplan']) hits pipe.run_fps()
        with tempfile.TemporaryDirectory() as tmpdir2:
            root2 = Path(tmpdir2)
            (root2 / "reports").mkdir()
            (root2 / "results").mkdir()
            proj = SimpleNamespace(
                root_dir=str(root2),
                reports_dir=str(root2 / "reports"),
                results_dir=str(root2 / "results"),
                top_module="top",
                pdk="sky130A",
                rtl_files=[],
                get_def=lambda: None,
                get_gds=lambda: None,
            )
            pipe = SimpleNamespace(
                project=proj,
                runner=None,
                _spec_fps={},
                run_fps=MagicMock(return_value=True),
            )
            ctx = SilisMCPContext.__new__(SilisMCPContext)
            ctx._lock = threading.RLock()
            ctx._project = proj
            ctx._pipeline = pipe
            ctx.ide = None
            ctx.remote_mode = False
            ctx.jobs = MCPJobManager()
            ctx._run_gui = lambda fn, wait=False: None
            ctx._route_gui = lambda *a, **kw: None
            ctx._envelope = lambda *a, **kw: {}

            holder = {}
            th = threading.Thread(target=lambda: holder.setdefault("res", SilisMCPContext._t_flow_run(ctx, {"steps": ["floorplan"], "wait_seconds": 5.0})))
            th.start()
            th.join(timeout=5.0)
            self.assertEqual(holder["res"]["status"], "DONE")
            pipe.run_fps.assert_called_once()

    def test_block_mode_render_fps_tcl_emits_pin_order_constraints_and_upf_guard(self):
        from silis.core.sdk.pipeline import Pipeline

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            (root / "io").mkdir()
            (root / "power").mkdir()
            (root / "results").mkdir()
            (root / "io" / "pins.cfg").write_text(
                "# @bus_sort\n#NORTH\ndisp_seg.*\ndisp_com.*\n#SOUTH\nclk\nrst_n\n",
                encoding="utf-8",
            )
            (root / "power" / "top.upf").write_text("# upf\n", encoding="utf-8")

            proj = SimpleNamespace(
                root_dir=str(root),
                power_dir=str(root / "power"),
                results_dir=str(root / "results"),
                top_module="top",
                pdk="sky130A",
                upf_file=str(root / "power" / "top.upf"),
                get_upf=lambda: str(root / "power" / "top.upf"),
                get_upf_file=lambda: str(root / "power" / "top.upf"),
                macros=[],
            )
            pipe = Pipeline.__new__(Pipeline)
            pipe.project = proj
            pipe._spec_fps = {
                "floorplan": {"die_area": [0.0, 0.0, 720.0, 720.0], "core_margin": 65.0, "macros": [], "regions": [], "blockages": []},
                "iopins": {"mode": "block", "pin_order_file": "io/pins.cfg", "hor_layers": "met3", "ver_layers": "met2", "corner_avoidance": 20, "min_distance": 10},
                "pdn": {},
                "tapcells": {},
            }
            pipe._resolve_power_and_shifter_config = lambda: {"regions": [], "active_pds": [], "psw_spec": {}}
            pipe._persist_fps_power_spec = lambda _r: None
            pipe._normalize_iopins_mode = lambda m: m
            pipe._make_tracks_cmd = lambda: "make_tracks"
            pipe._build_global_connect_tcl = lambda _r: []
            pipe._build_pdn_tcl = lambda *_a, **_kw: []
            pipe._build_power_switch_tcl = lambda *_a, **_kw: []
            pipe._build_power_switch_pdn_feeders_tcl = lambda *_a, **_kw: []
            pipe._build_level_shifter_tcl = lambda *_a, **_kw: []

            tcl = Pipeline.render_fps_tcl(pipe)
            self.assertIn("::SILIS_UPF_LOADED", tcl)
            self.assertIn("set_io_pin_constraint -pin_names {disp_seg.* disp_com.*} -region top:*", tcl)
            self.assertIn("set_io_pin_constraint -pin_names {clk rst_n} -region bottom:*", tcl)
            self.assertLess(tcl.find("set_io_pin_constraint"), tcl.find("place_pins "))

    def test_execute_tcl_from_worker_thread_does_not_block_qt_main_thread(self):
        from silis.core.cli.flow import HeadlessASICRunner

        with tempfile.TemporaryDirectory() as tmpdir:
            dispatched = []
            proc = MagicMock()
            proc.state.return_value = QProcess.ProcessState.Running
            runner = SimpleNamespace(
                app=MagicMock(),
                proj_dir=tmpdir,
                backend=SimpleNamespace(proc=proc, term_log="", cmd_active=False),
                _ensure_backend_running=lambda: None,
                _qt_dispatch_fn=lambda fn: (dispatched.append("dispatched"), fn()),
            )

            def _complete_soon():
                time.sleep(0.05)
                runner._marker_seen = True
                runner._had_error = False
                runner.backend.cmd_active = False
                if getattr(runner, "_cmd_done_event", None):
                    runner._cmd_done_event.set()

            threading.Thread(target=_complete_soon, daemon=True).start()
            holder = {}
            th = threading.Thread(target=lambda: holder.setdefault("ok", HeadlessASICRunner.execute_tcl(runner, "puts hi", "place")))
            th.start()
            th.join(timeout=5.0)
            self.assertTrue(holder.get("ok"))
            self.assertEqual(dispatched, ["dispatched"])


if __name__ == "__main__":
    unittest.main()
