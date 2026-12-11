import os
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


class TestPass21McpCancelApprovalSdcFixes(unittest.TestCase):
    def test_cancel_unblocks_hung_job_and_next_job_completes(self):
        from core.mcp.jobs import MCPJobManager

        jm = MCPJobManager()
        with tempfile.TemporaryDirectory() as td:
            started_ev = threading.Event()
            unblocked_ev = threading.Event()

            def _hung_fn(prog, cancel_ev):
                started_ev.set()
                # Simulate a cooperative wait (like execute_tcl / approval wait)
                while not cancel_ev.is_set():
                    cancel_ev.wait(timeout=0.05)
                unblocked_ev.set()
                return {"ok": False}

            job1 = jm.submit("flow_floorplan", _hung_fn, wait_seconds=0.05, project_dir=td)
            self.assertTrue(started_ev.wait(timeout=2.0))
            self.assertEqual(job1["status"], "RUNNING")

            c_res = jm.cancel(job1["job_id"])
            self.assertEqual(c_res["status"], "CANCELLED")
            self.assertTrue(unblocked_ev.wait(timeout=1.5))

            # Immediately submit a second job on the same project; it must run and finish <2s
            t0 = time.monotonic()
            job2 = jm.submit(
                "flow_place",
                lambda prog, cancel_ev: {"ok": True, "done": True},
                wait_seconds=2.0,
                project_dir=td,
            )
            self.assertEqual(job2["status"], "DONE")
            self.assertLess(time.monotonic() - t0, 2.0)
            self.assertEqual(job2["worker_state"], "idle")
            self.assertEqual(job2["queue_depth"], 0)
            self.assertIsNone(job2["active_job_id"])

    def test_awaiting_approval_status_and_timeout_or_cancel(self):
        from core.mcp.jobs import MCPJobManager

        jm = MCPJobManager()
        with tempfile.TemporaryDirectory() as td:
            waiting_ev = threading.Event()

            def _approval_job(prog, cancel_ev):
                def _on_approve(ce):
                    waiting_ev.set()
                    while not ce.is_set():
                        ce.wait(timeout=0.05)
                    return False

                with jm._lock:
                    jid = jm._get_active_job_id_locked()
                jm.await_approval(jid, "Confirm floorplan overwrite", approval_timeout_s=5.0, approve_fn=_on_approve)
                return {"ok": True}

            job = jm.submit("flow_floorplan", _approval_job, wait_seconds=0.05, project_dir=td)
            self.assertTrue(waiting_ev.wait(timeout=2.0))
            st = jm.get_status(job["job_id"])
            self.assertEqual(st["status"], "AWAITING_APPROVAL")
            self.assertEqual(st["worker_state"], "awaiting_approval")
            self.assertIn("approval_timeout_s", st)

            c_res = jm.cancel(job["job_id"])
            self.assertEqual(c_res["status"], "CANCELLED")

            # Also verify bounded approval_timeout_s fails cleanly and releases lock
            def _timeout_job(prog, cancel_ev):
                with jm._lock:
                    jid = jm._get_active_job_id_locked()
                jm.await_approval(jid, "Click OK in local dialog", approval_timeout_s=0.1)
                return {"ok": True}

            job_to = jm.submit("flow_place", _timeout_job, wait_seconds=2.0, project_dir=td)
            self.assertEqual(job_to["status"], "FAILED")
            self.assertIn("Timed out", job_to["error"])
            self.assertEqual(job_to["worker_state"], "idle")

    def test_sdc_builder_emits_valid_opensta_io_delay_targets(self):
        from core.sdk.sdc import SDCBuilder

        sdc = SDCBuilder("oki_casio_mips3_proc")
        sdc.create_clock("clk", period=20.0, pin="clk")
        sdc.inputs(2.0, "[all_inputs]")
        sdc.outputs(2.0, "[all_outputs]")
        sdc.inputs(1.5, "data_in[*]")
        text = sdc.to_string()

        self.assertNotIn("[get_ports {[all_inputs]}]", text)
        self.assertNotIn("[get_ports {[all_outputs]}]", text)
        self.assertNotIn("remove_from_collection", text)
        self.assertIn("set_input_delay -max 2.000 -clock [get_clocks clk] [all_inputs -no_clocks]", text)
        self.assertIn("set_output_delay -max 2.000 -clock [get_clocks clk] [all_outputs]", text)
        self.assertIn("set_input_delay -max 1.500 -clock [get_clocks clk] [get_ports {data_in[*]}]", text)

    def test_parallel_fast_metadata_locks_serialize_and_flow_lock_fails_fast(self):
        from core.mcp.jobs import MCPJobManager

        jm = MCPJobManager()
        with tempfile.TemporaryDirectory() as td:
            # 1. Two concurrent fast metadata acquisitions serialize cleanly with wait_timeout=5.0
            results = []
            first_acquired = threading.Event()

            def _meta_writer(idx, hold_s):
                owner = f"sync_meta_{idx}"
                jm.acquire_project_lock(td, owner, f"define_{idx}", wait_timeout=5.0)
                try:
                    if idx == 1:
                        first_acquired.set()
                    time.sleep(hold_s)
                    results.append(idx)
                finally:
                    jm.release_project_lock(td, owner)

            t1 = threading.Thread(target=_meta_writer, args=(1, 0.12))
            t2 = threading.Thread(target=_meta_writer, args=(2, 0.01))
            t1.start()
            self.assertTrue(first_acquired.wait(timeout=1.0))
            t2.start()
            t1.join(timeout=3.0)
            t2.join(timeout=3.0)
            self.assertEqual(results, [1, 2])

            # 2. When a long-running flow job holds the lock, metadata acquire fails fast
            jm.acquire_project_lock(td, "job_abc123", "flow_route", wait_timeout=0.0, is_flow=True)
            try:
                t0 = time.monotonic()
                with self.assertRaises(RuntimeError) as ctx:
                    jm.acquire_project_lock(td, "sync_rtl_1", "define_rtl", wait_timeout=5.0)
                self.assertLess(time.monotonic() - t0, 0.5)
                self.assertIn("job_abc123", str(ctx.exception))
                self.assertIn("flow_route", str(ctx.exception))
            finally:
                jm.release_project_lock(td, "job_abc123")


if __name__ == "__main__":
    unittest.main()
