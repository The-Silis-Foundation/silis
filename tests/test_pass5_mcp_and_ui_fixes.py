"""
Pass 5A + 5B verification suite (pure-Python, laptop-safe, <15s).
Covers:
1. Thread-safe UI marshaling in BackendWidget.append_output.
2. fps(declare, target_util=...) + dry_run emit_tcl + flow(run, async_mode=True) poll_hint.
3. Real ODB checkpoints (save/list/restore + SHA256 verification + refusal when no .odb exists).
4. Path-scoped project(git_restore, paths=[...]).
5. Default rtl(lint) filtering (excludes TB/macro stubs, keeps top_module) & wave_signals case-insensitive leaf matching.
"""

import hashlib
import json
import os
import sys
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

_SILIS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _SILIS_DIR not in sys.path:
    sys.path.insert(0, _SILIS_DIR)


def _make_real_project(root: str, top_module: str = "alu_top"):
    from core.sdk.project import Project

    for d in ("rtl", "tb", "constr", "floorplan", "results", "reports", "scripts"):
        os.makedirs(os.path.join(root, d), exist_ok=True)
    with open(os.path.join(root, "pass5_test.silisproj"), "w", encoding="utf-8") as f:
        json.dump(
            {
                "name": "pass5_test",
                "top_module": top_module,
                "pdk": "sky130A",
                "rtl_files": [],
                "tb_files": [],
                "sdc_files": [],
                "macros": [],
            },
            f,
        )
    return Project.load(root)


class TestPass5FpsAndFlowAsync(unittest.TestCase):
    def test_fps_declare_target_util_and_dry_run_emit_tcl(self):
        from core.mcp.fps_tool import handle_fps
        from core.sdk.pipeline import Pipeline

        orig_cwd = os.getcwd()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                proj = _make_real_project(tmp)
                pipe = Pipeline(proj)
                pipe.spec_floorplan(die_area=(0.0, 0.0, 200.0, 200.0), target_util=0.55)
                self.assertAlmostEqual(pipe._spec_fps["floorplan"]["target_util"], 0.55)

                res = handle_fps(
                    MagicMock(),
                    proj,
                    pipe,
                    {
                        "action": "declare",
                        "section": "floorplan",
                        "spec": {
                            "die_area": [0.0, 0.0, 300.0, 300.0],
                            "core_margin": 10.0,
                            "target_util": 0.45,
                        },
                    },
                )
                self.assertIn("config", res)
                fps_spec_path = os.path.join(tmp, "floorplan", "fps_spec.json")
                sess_path = os.path.join(tmp, ".silis_fp_session.json")
                tcl_path = os.path.join(tmp, "run_floorplan.tcl")
                self.assertTrue(os.path.isfile(fps_spec_path))
                self.assertTrue(os.path.isfile(sess_path))
                self.assertTrue(os.path.isfile(tcl_path))
                with open(fps_spec_path, "r", encoding="utf-8") as f:
                    spec_data = json.load(f)
                self.assertAlmostEqual(spec_data["floorplan"]["target_util"], 0.45)

                # Remove run_floorplan.tcl and verify dry_run=True does not write it
                os.remove(tcl_path)
                dry_res = handle_fps(MagicMock(), proj, pipe, {"action": "emit_tcl", "dry_run": True})
                self.assertTrue(dry_res.get("dry_run"))
                self.assertIn("initialize_floorplan", dry_res.get("tcl", ""))
                self.assertFalse(os.path.exists(tcl_path))
        finally:
            os.chdir(orig_cwd)

    def test_flow_run_async_mode_returns_running_and_poll_hint(self):
        from core.mcp.registry import SilisMCPContext

        with tempfile.TemporaryDirectory() as tmp:
            proj = _make_real_project(tmp)
            rtl_f = os.path.join(proj.rtl_dir, "alu_top.v")
            with open(rtl_f, "w", encoding="utf-8") as f:
                f.write("module alu_top(input clk); endmodule\n")
            proj.rtl_files = [rtl_f]
            ctx = SilisMCPContext(ide=None)
            ctx._project = proj
            ctx._pipeline = MagicMock()
            with patch.object(
                ctx,
                "_submit_qt_job",
                return_value={"ok": True, "job_id": "job_async_123", "status": "queued"},
            ):
                out = ctx._c_flow({"action": "run", "steps": ["synth"], "async_mode": True})
            self.assertTrue(out.get("ok"))
            job = out.get("data", {}).get("job", {})
            self.assertEqual(job.get("status"), "running")
            self.assertEqual(job.get("job_id"), "job_async_123")
            self.assertIn("poll_hint", job)


class TestPass5RealODBCheckpoints(unittest.TestCase):
    def test_checkpoint_refuses_without_odb_and_verifies_sha256(self):
        from core.mcp.registry import SilisMCPContext

        with tempfile.TemporaryDirectory() as tmp:
            proj = _make_real_project(tmp)
            ctx = SilisMCPContext(ide=None)
            ctx._project = proj
            ctx._pipeline = MagicMock()

            # 1. Refuses when no .odb exists
            with self.assertRaises(FileNotFoundError):
                ctx._c_project({"action": "checkpoint_save", "tag": "no_odb"})

            # 2. Create a real non-empty results/placed.odb and save checkpoint
            placed_odb = os.path.join(proj.results_dir, "placed.odb")
            payload = b"OPENDB_BINARY_MOCK_HEADER_V1" * 32
            with open(placed_odb, "wb") as f:
                f.write(payload)
            expected_sha = hashlib.sha256(payload).hexdigest()

            save_out = ctx._c_project({"action": "checkpoint_save", "tag": "post_place"})
            self.assertTrue(save_out.get("ok"))
            res = save_out["data"]["result"]
            self.assertEqual(res["stage"], "placed")
            self.assertEqual(res["sha256"], expected_sha)
            self.assertEqual(res["byte_size"], len(payload))

            ckpt_odb = os.path.join(tmp, "checkpoints", "post_place.odb")
            ckpt_json = os.path.join(tmp, "checkpoints", "post_place.json")
            self.assertTrue(os.path.isfile(ckpt_odb))
            self.assertTrue(os.path.isfile(ckpt_json))

            # 3. List checkpoints returns rich metadata
            lst_out = ctx._c_project({"action": "checkpoint_list"})
            ckpts = lst_out["data"]["checkpoints"]
            self.assertEqual(len(ckpts), 1)
            self.assertEqual(ckpts[0]["tag"], "post_place")
            self.assertEqual(ckpts[0]["sha256"], expected_sha)

            # 4. Overwrite placed.odb and restore from checkpoint
            with open(placed_odb, "wb") as f:
                f.write(b"MODIFIED")
            rest_out = ctx._c_project({"action": "checkpoint_restore", "tag": "post_place"})
            self.assertTrue(rest_out.get("ok"))
            with open(placed_odb, "rb") as f:
                self.assertEqual(f.read(), payload)

            # 5. Corrupt checkpoint .odb and verify SHA256 mismatch raises ValueError
            with open(ckpt_odb, "wb") as f:
                f.write(b"CORRUPTED_BYTES")
            with self.assertRaises(ValueError):
                ctx._c_project({"action": "checkpoint_restore", "tag": "post_place"})


class TestPass5GitRestorePaths(unittest.TestCase):
    def test_git_restore_scoped_paths_preserves_other_files(self):
        from core.sdk.project_git import ensure_project_repo, git_checkpoint, git_restore

        with tempfile.TemporaryDirectory() as tmp:
            rtl_dir = os.path.join(tmp, "rtl")
            os.makedirs(rtl_dir, exist_ok=True)
            f_a = os.path.join(rtl_dir, "a.v")
            f_b = os.path.join(rtl_dir, "b.v")
            with open(f_a, "w", encoding="utf-8") as f:
                f.write("module a_v1; endmodule\n")
            with open(f_b, "w", encoding="utf-8") as f:
                f.write("module b_v1; endmodule\n")

            ensure_project_repo(tmp)
            cp1 = git_checkpoint(tmp, label="v1")
            rev1 = cp1["head"]

            with open(f_a, "w", encoding="utf-8") as f:
                f.write("module a_v2; endmodule\n")
            with open(f_b, "w", encoding="utf-8") as f:
                f.write("module b_v2; endmodule\n")
            git_checkpoint(tmp, label="v2")

            # Restore ONLY rtl/a.v from rev1
            res = git_restore(tmp, rev=rev1, paths=["rtl/a.v"])
            self.assertTrue(res.get("ok"))
            self.assertEqual(res.get("restored_files"), ["rtl/a.v"])
            with open(f_a, "r", encoding="utf-8") as f:
                self.assertIn("a_v1", f.read())
            with open(f_b, "r", encoding="utf-8") as f:
                self.assertIn("b_v2", f.read())


class TestPass5LintFilterAndWaveSignals(unittest.TestCase):
    def test_default_lint_excludes_tb_and_macro_stubs(self):
        from core.mcp.wave_verify import _filter_default_lint_files, _match_wave_signal

        with tempfile.TemporaryDirectory() as tmp:
            proj = _make_real_project(tmp, top_module="cpu_top")
            top_f = os.path.join(proj.rtl_dir, "cpu_top.v")
            sub_f = os.path.join(proj.rtl_dir, "alu.v")
            tb_f = os.path.join(proj.rtl_dir, "cpu_top_tb.v")
            sram_f = os.path.join(proj.rtl_dir, "sky130_sram_1k.v")
            sim_f = os.path.join(tmp, "sim", "harness.v")
            os.makedirs(os.path.dirname(sim_f), exist_ok=True)
            for p in (top_f, sub_f, tb_f, sram_f, sim_f):
                with open(p, "w", encoding="utf-8") as f:
                    f.write(f"module {os.path.splitext(os.path.basename(p))[0]}; endmodule\n")
            proj.rtl_files = [top_f, sub_f, tb_f, sram_f, sim_f]
            proj.tb_files = [tb_f]

            filtered = _filter_default_lint_files(proj)
            self.assertIn(top_f, filtered)
            self.assertIn(sub_f, filtered)
            self.assertNotIn(tb_f, filtered)
            self.assertNotIn(sram_f, filtered)
            self.assertNotIn(sim_f, filtered)

        # wave_signals leaf + case-insensitive matching
        self.assertTrue(_match_wave_signal("tb_top.dut.u_alu.PC_Next", "PC_Next[31:0]", "pc_next"))
        self.assertTrue(_match_wave_signal("tb_top.dut.u_alu.PC_Next", "PC_Next[31:0]", "*pc*"))
        self.assertTrue(_match_wave_signal("tb_top.dut.clk_i", "clk_i", "^CLK_I$"))
        self.assertFalse(_match_wave_signal("tb_top.dut.clk_i", "clk_i", "reset"))


class TestPass5ThreadSafeQtMarshaling(unittest.TestCase):
    def test_backendflow_append_output_marshals_off_gui_thread(self):
        os.environ["SILIS_HEADLESS_TEST"] = "1"
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PyQt6.QtWidgets import QApplication
        from PyQt6.QtCore import QMetaObject, QObject
        from core.backendflow.flow.backendflow import BackendWidget

        _app = QApplication.instance() or QApplication([])
        fake_w = QObject()
        fake_w.term_log = MagicMock()

        # Calling from a worker thread should marshal via QMetaObject.invokeMethod
        with patch.object(QMetaObject, "invokeMethod") as mock_inv:
            t = threading.Thread(target=lambda: BackendWidget.append_output(fake_w, "OpenROAD worker line\n"))
            t.start()
            t.join(timeout=3.0)
            self.assertTrue(mock_inv.called)


if __name__ == "__main__":
    unittest.main()
