import os
import queue
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


class TestPass24GdsThreadLogAndAntennaFixes(unittest.TestCase):
    def test_run_step_gds_from_worker_thread_dispatches_on_qt_and_never_calls_process_events(self):
        from core.cli.flow import HeadlessASICRunner

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "results").mkdir()
            (root / "reports").mkdir()
            gds_p = root / "results" / "design.gds"

            process_events_on_worker = []
            dispatched_on_qt = []
            worker_tid = [None]

            class _FakeWorker:
                def __init__(self):
                    self._calls = 0

                def isRunning(self):
                    self._calls += 1
                    if self._calls >= 2:
                        gds_p.write_bytes(b"GDS_DATA" * 64)
                        return False
                    return True

            class _FakeBackend:
                magic_worker = None

                def run_flow_step(self, step_name, bypass_prompt=False):
                    dispatched_on_qt.append((step_name, threading.get_ident() != worker_tid[0]))
                    self.magic_worker = _FakeWorker()

            class _FakeApp:
                def processEvents(self):
                    if threading.get_ident() == worker_tid[0]:
                        process_events_on_worker.append(True)

            runner = HeadlessASICRunner.__new__(HeadlessASICRunner)
            runner.proj_dir = str(root)
            runner.config = {"top_module": "top", "pdk": "sky130A"}
            runner._design_loaded = True
            runner.app = _FakeApp()
            runner.backend = _FakeBackend()
            runner.ide = SimpleNamespace(queue=queue.Queue(), get_context=lambda: (str(root), "top"))

            def _fake_qt_disp(fn):
                return fn()

            runner._qt_dispatch_fn = _fake_qt_disp

            out = {}
            def _worker():
                worker_tid[0] = threading.get_ident()
                out["ok"] = runner.run_step("gds")

            th = threading.Thread(target=_worker)
            th.start()
            th.join(timeout=5.0)
            self.assertTrue(out.get("ok"))
            self.assertEqual(process_events_on_worker, [])
            self.assertEqual(dispatched_on_qt[0][0], "GDS")

    def test_trigger_magic_merge_writes_gds_log_skips_missing_and_unneeded_power_switch(self):
        from core.backendflow.flow.backendflow import BackendWidget

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "results").mkdir()
            (root / "reports").mkdir()
            pdk_dir = root / "pdk"
            pdk_dir.mkdir()
            tlef = pdk_dir / "tech.tlef"
            tlef.write_text("VERSION 5.8 ;\n")
            lef = pdk_dir / "std.lef"
            lef.write_text("VERSION 5.8 ;\n")
            gds = pdk_dir / "std.gds"
            gds.write_bytes(b"GDS" * 200)
            hvl_gds = pdk_dir / "hvl.gds"
            hvl_gds.write_bytes(b"HVL" * 200)
            psw_lef = pdk_dir / "power_switch.lef"
            psw_lef.write_text("VERSION 5.8 ;\n")
            missing_lef = pdk_dir / "does_not_exist.lef"

            def_p = root / "results" / "temp.def"
            def_p.write_text("VERSION 5.8 ;\nDESIGN counter8 ;\nEND DESIGN\n")

            class _FakeSignal:
                def connect(self, fn):
                    pass

            class _FakeWorker:
                def __init__(self, fn):
                    self.fn = fn
                    self.finished_signal = _FakeSignal()

                def start(self):
                    self.fn()

            bw = BackendWidget.__new__(BackendWidget)
            bw.ide = SimpleNamespace(queue=queue.Queue())
            bw.term_log = SimpleNamespace(append=lambda m: None)
            bw.start_spinner = lambda: None
            bw.stop_spinner = lambda: None
            bw.active_pdk = {
                "gds": str(gds),
                "tech": str(pdk_dir / "sky130A.tech"),
                "tlef": str(tlef),
                "lef": str(lef),
            }
            (pdk_dir / "sky130A.tech").write_text("tech sky130A\n")
            bw._resolve_magic_bin = lambda: ("/usr/bin/magic", {})
            bw._get_active_pdk_ssa_paths = lambda: (
                "sky130A",
                {
                    "extra_lefs": [str(psw_lef), str(missing_lef)],
                    "gds_files": [str(gds), str(hvl_gds)],
                },
            )
            bw._get_io_lefs = lambda: []
            bw._get_io_gds = lambda: []
            bw._get_macro_files = lambda kind: []

            fake_proc = SimpleNamespace(returncode=1, stdout="magic stdout line\n", stderr="magic stderr err\n")
            with patch("core.backendflow.flow.backendflow.FlowWorker", _FakeWorker), \
                 patch("core.backendflow.flow.backendflow.SSAForge.get_site_config", return_value={"name": "unithd"}), \
                 patch("core.backendflow.flow.backendflow.subprocess.run", return_value=fake_proc):
                bw.trigger_magic_merge(str(root), str(def_p))

            gds_log = root / "reports" / "gds.log"
            self.assertTrue(gds_log.is_file())
            log_txt = gds_log.read_text()
            self.assertIn("magic stdout line", log_txt)
            self.assertIn("magic stderr err", log_txt)
            self.assertIn("EXIT_CODE: 1", log_txt)

            merge_tcl = (root / "merge_magic.tcl").read_text()
            self.assertNotIn("power_switch.lef", merge_tcl)
            self.assertNotIn("does_not_exist.lef", merge_tcl)
            self.assertIn(str(hvl_gds), merge_tcl)

    def test_antenna_signoff_accepts_zero_byte_report_and_fails_when_missing(self):
        from core.sdk.exceptions import PipelineExecutionError
        from core.sdk.pipeline import Pipeline
        from core.sdk.project import Project

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj = Project.create(str(root / "ant_proj"), "top")
            pipe = Pipeline.__new__(Pipeline)
            pipe.project = proj
            pipe.runner = SimpleNamespace(run_step=lambda *a, **kw: True)
            pipe.process_events = lambda *a, **kw: None

            # 1. Missing antenna.rpt -> raises PipelineExecutionError
            with self.assertRaises(PipelineExecutionError):
                pipe.signoff("antenna")

            # 2. 0-byte antenna.rpt -> valid 0-violation clean report
            ant_rpt = Path(proj.reports_dir) / "antenna.rpt"
            ant_rpt.write_text("")
            rep = pipe.signoff("antenna")
            self.assertTrue(rep.is_clean)
            self.assertEqual(rep.violations_count, 0)
            self.assertEqual(os.path.realpath(rep.file_path), os.path.realpath(str(ant_rpt)))


if __name__ == "__main__":
    unittest.main()
