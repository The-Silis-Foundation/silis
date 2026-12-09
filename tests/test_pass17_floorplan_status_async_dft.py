import os
import sys
import tempfile
import threading
import time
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


class TestPass17FloorplanStatusAsyncDft(unittest.TestCase):
    def test_automated_floorplan_executes_run_floorplan_tcl_without_overwriting(self):
        from silis.core.backendflow.flow.backendflow import BackendWidget

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            (root / "floorplan").mkdir()
            fps_spec = root / "floorplan" / "fps_spec.json"
            fps_spec.write_text('{"floorplan": {"die_area": [0, 0, 720, 720]}}', encoding="utf-8")
            time.sleep(0.01)
            run_tcl = root / "run_floorplan.tcl"
            original_tcl = 'initialize_floorplan -die_area "0 0 720.0 720.0" -core_area "65.0 65.0 655.0 655.0" -site unithd\n'
            run_tcl.write_text(original_tcl, encoding="utf-8")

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
            self.assertIn("source", sent_cmds[0])
            self.assertIn("run_floorplan.tcl", sent_cmds[0])
            self.assertIn("SILIS_FLOORPLAN_DONE", sent_cmds[0])
            self.assertEqual(run_tcl.read_text(encoding="utf-8"), original_tcl)

    def test_false_step_result_marks_flow_and_job_failed_not_done(self):
        from silis.core.mcp.jobs import MCPJobManager

        with tempfile.TemporaryDirectory() as tmpdir:
            jm = MCPJobManager()
            res = jm.submit("flow_floorplan", lambda _p, _c: {"ok": False, "status": "FAILED", "error": "Step failed"}, project_dir=tmpdir, wait_seconds=5.0)
            self.assertEqual(res["status"], "FAILED")

        reg_src = (SILIS_DIR / "core" / "mcp" / "registry.py").read_text(encoding="utf-8")
        self.assertIn("if _failed_res:", reg_src)
        self.assertIn('record_flow_stage(proj, step, status="FAILED")', reg_src)
        self.assertIn("raise RuntimeError(f\"Step '{step}' failed", reg_src)

    def test_dispatch_step_and_wait_step_do_not_block_qt_main_thread(self):
        from silis.core.cli.flow import HeadlessASICRunner

        ev = threading.Event()
        backend = SimpleNamespace(
            proc=MagicMock(),
            cmd_active=False,
            _step_done_event=ev,
            run_flow_step=MagicMock(),
        )
        runner = SimpleNamespace(
            app=MagicMock(),
            backend=backend,
        )
        t0 = time.monotonic()
        dinfo = HeadlessASICRunner.dispatch_step(runner, "floorplan")
        dispatch_elapsed = time.monotonic() - t0
        self.assertLess(dispatch_elapsed, 0.5)
        backend.run_flow_step.assert_called_once_with("Floorplan", bypass_prompt=True)

        # Simulate background OpenROAD finishing on another thread
        def _finish_soon():
            time.sleep(0.05)
            runner._marker_seen = True
            runner._had_error = False
            backend.cmd_active = False
            ev.set()

        threading.Thread(target=_finish_soon, daemon=True).start()
        ok = HeadlessASICRunner.wait_step(runner, dinfo, timeout_sec=5.0)
        self.assertTrue(ok)

    def test_atpg_testbench_shifts_all_2089_bits_and_checks_scan_out(self):
        from silis.core.dft.dft_engine import DFTEngine

        eng = DFTEngine.__new__(DFTEngine)
        eng.top_module = "oki_casio_mips3_proc"
        eng.scan_clk_port = "clk"
        eng.scan_in_port = "scan_in"
        eng.scan_out_port = "scan_out"
        eng.scan_en_port = "scan_en"
        eng.scan_cells = [f"ff_{i}" for i in range(2089)]
        vec = ("10110" * 418)[:2089]
        exp = ("0101x" * 418)[:2089]
        eng.test_patterns = [{"pattern_id": 1, "scan_vector": vec, "expected_response": exp}]

        with tempfile.TemporaryDirectory() as tmpdir:
            tb_path = Path(tmpdir) / "atpg_tb.v"
            eng.export_atpg_testbench(str(tb_path))
            tb_txt = tb_path.read_text(encoding="utf-8")

        self.assertIn("bit_idx < 2089", tb_txt)
        self.assertNotIn("bit_idx < 8", tb_txt)
        self.assertIn("reg [2088:0] stim_vec;", tb_txt)
        self.assertIn("scan_in = stim_vec[bit_idx];", tb_txt)
        self.assertIn("scan_out !== exp_vec[bit_idx]", tb_txt)
        self.assertIn("total_errors = total_errors + 1;", tb_txt)


if __name__ == "__main__":
    unittest.main()
