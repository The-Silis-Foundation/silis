import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

os.environ.setdefault("SILIS_HEADLESS_TEST", "1")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[2]
SILIS_DIR = ROOT / "silis"
for p in (str(ROOT), str(SILIS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from PyQt6.QtWidgets import QApplication  # noqa: E402

_APP = QApplication.instance() or QApplication([])


class TestPass19ColdFloorplanInitAndErrCapture(unittest.TestCase):
    def test_automated_floorplan_guards_cold_chip_with_run_init_and_catch_log_end(self):
        from silis.core.backendflow.flow.backendflow import BackendWidget

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            (root / "run_init.tcl").write_text("# init\n", encoding="utf-8")
            (root / "run_floorplan.tcl").write_text("initialize_floorplan\n", encoding="utf-8")

            sent_cmds = []
            bw = SimpleNamespace(
                ide=SimpleNamespace(
                    get_context=lambda: (str(root), "oki_casio_mips3_proc"),
                    get_proj_root=lambda _ctx: str(root),
                    headless=False,
                    project_config={"top_module": "oki_casio_mips3_proc"},
                ),
                pdk_mgr=MagicMock(),
                active_pdk=None,
                term_log=MagicMock(),
                send_command_internal=lambda cmd: sent_cmds.append(cmd),
            )
            BackendWidget.run_flow_step(bw, "Floorplan", bypass_prompt=True)

            self.assertEqual(len(sent_cmds), 1)
            cmd = sent_cmds[0]
            self.assertIn("ord::get_db_chip", cmd)
            self.assertIn("run_init.tcl", cmd)
            self.assertLess(cmd.find("run_init.tcl"), cmd.find("run_floorplan.tcl"))
            self.assertIn("if {[catch {", cmd)
            self.assertIn("catch {log_end}", cmd)

    def test_live_openroad_error_surfaces_in_mcp_job_payload_when_log_empty(self):
        from silis.core.mcp.jobs import MCPJobManager
        from silis.core.mcp.registry import SilisMCPContext

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            (root / "reports").mkdir()
            (root / "results").mkdir()
            (root / "reports" / "floorplan.log").write_text("", encoding="utf-8")

            runner = SimpleNamespace(
                _step_errors=["[ERROR UPF-0033] No Chip exists"],
                _step_raw_log=["source run_floorplan.tcl\n", "[ERROR UPF-0033] No Chip exists\n"],
                dispatch_step=lambda _s: {"step_name": _s, "event": threading.Event()},
                wait_step=lambda _d: False,
            )
            proj = SimpleNamespace(
                root_dir=str(root),
                reports_dir=str(root / "reports"),
                results_dir=str(root / "results"),
                top_module="oki_casio_mips3_proc",
                pdk="sky130A",
                rtl_files=[],
                get_def=lambda: None,
                get_gds=lambda: None,
            )
            pipe = SimpleNamespace(
                project=proj,
                runner=runner,
                _spec_fps={},
                run_fps=lambda: False,
                _normalize_step=lambda s: s.lower(),
            )

            ctx = SilisMCPContext.__new__(SilisMCPContext)
            ctx._lock = threading.RLock()
            ctx._project = proj
            ctx._pipeline = pipe
            ctx.ide = None
            ctx.remote_mode = False
            ctx.jobs = MCPJobManager()
            ctx._run_qt_backend = lambda fn, timeout=1800.0: fn()
            ctx._run_gui = lambda fn, wait=False: None
            ctx._route_gui = lambda *a, **kw: None
            ctx._envelope = lambda *a, **kw: {}

            holder = {}
            def _bg():
                with patch("silis.core.mcp.registry.record_flow_stage"):
                    holder["res"] = SilisMCPContext._t_flow_run(ctx, {"steps": ["floorplan"], "wait_seconds": 5.0})
            th = threading.Thread(target=_bg)
            th.start()
            th.join(timeout=5.0)
            res = holder["res"]

            self.assertEqual(res["status"], "FAILED")
            self.assertIn("UPF-0033", res.get("error", ""))
            self.assertTrue(any("UPF-0033" in ln for ln in res.get("log_tail", [])))


if __name__ == "__main__":
    unittest.main()
