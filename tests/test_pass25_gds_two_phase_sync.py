import queue
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


class TestPass25GdsTwoPhaseSync(unittest.TestCase):
    def test_run_step_gds_waits_for_delayed_magic_worker_and_succeeds(self):
        from core.cli.flow import HeadlessASICRunner

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "results").mkdir()
            (root / "reports").mkdir()
            top_gds = root / "results" / "counter8.gds"

            class _DelayedWorker:
                def __init__(self):
                    self._running = True

                def isRunning(self):
                    return self._running

            class _FakeBackend:
                proc = None
                magic_worker = None
                _gds_done_event = threading.Event()

                def run_flow_step(self, step_name, bypass_prompt=False):
                    # Simulate OpenROAD write_def latency (0.2s) before magic_worker spawns & finishes
                    def _async_spawn():
                        time.sleep(0.15)
                        w = _DelayedWorker()
                        self.magic_worker = w
                        time.sleep(0.15)
                        top_gds.write_bytes(b"GDS_DATA" * 64)
                        w._running = False
                        self._gds_done_event.set()

                    threading.Thread(target=_async_spawn, daemon=True).start()

            runner = HeadlessASICRunner.__new__(HeadlessASICRunner)
            runner.proj_dir = str(root)
            runner.config = {"top_module": "counter8", "pdk": "sky130A"}
            runner._design_loaded = True
            runner.app = SimpleNamespace(processEvents=lambda: None)
            runner.backend = _FakeBackend()
            runner.ide = SimpleNamespace(queue=queue.Queue(), get_context=lambda: (str(root), "counter8"))
            runner._qt_dispatch_fn = lambda fn: fn()

            out = {}
            def _worker():
                out["ok"] = runner.run_step("gds")

            th = threading.Thread(target=_worker)
            th.start()
            th.join(timeout=5.0)
            self.assertTrue(out.get("ok"))
            self.assertTrue(top_gds.is_file())

    def test_run_step_gds_cancel_event_aborts_wait_cleanly(self):
        from core.cli.flow import HeadlessASICRunner

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "results").mkdir()
            (root / "reports").mkdir()

            class _FakeBackend:
                proc = None
                magic_worker = None
                _gds_done_event = threading.Event()

                def run_flow_step(self, step_name, bypass_prompt=False):
                    pass  # Never completes

            cancel_ev = threading.Event()
            runner = HeadlessASICRunner.__new__(HeadlessASICRunner)
            runner.proj_dir = str(root)
            runner.config = {"top_module": "counter8", "pdk": "sky130A"}
            runner._design_loaded = True
            runner._cancel_ev = cancel_ev
            runner.app = SimpleNamespace(processEvents=lambda: None)
            runner.backend = _FakeBackend()
            runner.ide = SimpleNamespace(queue=queue.Queue(), get_context=lambda: (str(root), "counter8"))
            runner._qt_dispatch_fn = lambda fn: fn()

            out = {}
            def _worker():
                out["ok"] = runner.run_step("gds")

            t0 = time.monotonic()
            th = threading.Thread(target=_worker)
            th.start()
            time.sleep(0.1)
            cancel_ev.set()
            th.join(timeout=3.0)
            self.assertFalse(th.is_alive())
            self.assertIs(out.get("ok"), False)
            self.assertLess(time.monotonic() - t0, 2.0)


if __name__ == "__main__":
    unittest.main()
