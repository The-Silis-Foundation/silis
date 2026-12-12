import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("SILIS_HEADLESS_TEST", "1")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _bind_lightweight(ctx, proj, pipe=None):
    ctx._project = proj
    ctx._pipeline = pipe or SimpleNamespace()
    ctx._bind_project = lambda p: (proj, ctx._pipeline)
    ctx._sync_ide_project = lambda *a, **kw: None


class TestMCPTokenOptimizations(unittest.TestCase):
    def test_workspace_write_batch_and_path_traversal_rejection(self):
        from core.mcp.registry import SilisMCPContext
        from core.sdk.project import Project

        with tempfile.TemporaryDirectory() as td:
            proj_dir = Path(td) / "ws_proj"
            proj = Project.create("ws_proj", top="top", pdk="sky130A", loc=str(proj_dir))
            ctx = SilisMCPContext(ide=None)
            _bind_lightweight(ctx, proj)

            res = ctx.call_tool("workspace", {
                "action": "write_batch",
                "files": [
                    {"path": "rtl/a.v", "content": "module a; endmodule\n"},
                    {"path": "rtl/b.v", "content": "module b; endmodule\n"},
                    {"path": "tb/tb_ab.v", "content": "module tb_ab; endmodule\n"},
                ],
            })
            payload = json.loads(res["content"][0]["text"])
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["data"]["status"], "ok")
            self.assertEqual(payload["data"]["count"], 3)
            self.assertEqual(sorted(payload["data"]["written"]), ["rtl/a.v", "rtl/b.v", "tb/tb_ab.v"])
            self.assertTrue((proj_dir / "rtl" / "a.v").is_file())
            self.assertTrue((proj_dir / "rtl" / "b.v").is_file())
            self.assertTrue((proj_dir / "tb" / "tb_ab.v").is_file())

            # Path traversal must be rejected before writing any file in the batch
            res_bad = ctx.call_tool("workspace", {
                "action": "write_batch",
                "files": [
                    {"path": "rtl/should_not_exist.v", "content": "module x; endmodule\n"},
                    {"path": "../escape.v", "content": "module bad; endmodule\n"},
                ],
            })
            payload_bad = json.loads(res_bad["content"][0]["text"])
            self.assertFalse(payload_bad["ok"])
            self.assertFalse((proj_dir / "rtl" / "should_not_exist.v").exists())

    def test_rtl_define_batch_registers_multiple_sources_in_one_call(self):
        from core.mcp.registry import SilisMCPContext
        from core.sdk.project import Project

        with tempfile.TemporaryDirectory() as td:
            proj_dir = Path(td) / "rtl_batch_proj"
            proj = Project.create("rtl_batch_proj", top="soc_top", pdk="sky130A", loc=str(proj_dir))
            ctx = SilisMCPContext(ide=None)
            _bind_lightweight(ctx, proj)

            res = ctx.call_tool("rtl", {
                "action": "define_batch",
                "top_module": "soc_top",
                "top_tb": "tb_soc",
                "lint": False,
                "simulate": False,
                "files": [
                    {"filename": "alu.v", "kind": "rtl", "content": "module alu(input a, output y); assign y = a; endmodule\n"},
                    {"filename": "soc_top.v", "kind": "rtl", "content": "module soc_top(input a, output y); alu u0(.a(a), .y(y)); endmodule\n"},
                    {"filename": "tb_soc.v", "kind": "tb", "content": "module tb_soc; initial $finish; endmodule\n"},
                    {"filename": "soc_top.sdc", "kind": "sdc", "content": "set_max_delay 10 -from [all_inputs] -to [all_outputs]\n"},
                ],
            })
            payload = json.loads(res["content"][0]["text"])
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["data"]["count"], 4)
            self.assertEqual(payload["data"]["top_module"], "soc_top")
            reloaded = Project(str(proj_dir))
            rtl_basenames = {os.path.basename(p) for p in reloaded.rtl_files}
            tb_basenames = {os.path.basename(p) for p in reloaded.tb_files}
            sdc_basenames = {os.path.basename(p) for p in reloaded.sdc_files}
            self.assertTrue({"alu.v", "soc_top.v"}.issubset(rtl_basenames))
            self.assertIn("tb_soc.v", tb_basenames)
            self.assertIn("soc_top.sdc", sdc_basenames)

    def test_project_clone_excludes_artifacts_and_attaches_pdk_context(self):
        from core.mcp.registry import SilisMCPContext
        from core.pdkmanagers.pdk.manager import SSAForge
        from core.sdk.project import Project

        with tempfile.TemporaryDirectory() as td:
            src_dir = Path(td) / "src_proj"
            dst_dir = Path(td) / "dst_proj"
            Project.create("src_proj", top="top", pdk="sky130A", loc=str(src_dir))
            (src_dir / "rtl" / "core.v").write_text("module core; endmodule\n")
            (src_dir / "tb" / "tb_core.v").write_text("module tb_core; endmodule\n")
            (src_dir / "results").mkdir(exist_ok=True)
            (src_dir / "results" / "stale.def").write_text("DESIGN top ;\n")
            (src_dir / "reports").mkdir(exist_ok=True)
            (src_dir / "reports" / "stale.log").write_text("old log\n")
            (src_dir / "obj_dir").mkdir(exist_ok=True)
            (src_dir / "obj_dir" / "Vtop.mk").write_text("all:\n")

            ctx = SilisMCPContext(ide=None)
            ctx._bind_project = lambda p: (Project(p), SimpleNamespace())
            ctx._sync_ide_project = lambda *a, **kw: None
            with patch.object(SSAForge, "get_pdk_context", return_value="# Target PDK Context"):
                res = ctx.call_tool("project", {
                    "action": "clone",
                    "src_path": str(src_dir),
                    "name": "dst_proj",
                    "location": str(dst_dir),
                    "pdk": "gf180mcuD",
                })
            payload = json.loads(res["content"][0]["text"])
            self.assertTrue(payload["ok"])
            data = payload["data"]
            self.assertEqual(data.get("pdk_context"), "# Target PDK Context")
            self.assertTrue((dst_dir / "rtl" / "core.v").is_file())
            self.assertTrue((dst_dir / "tb" / "tb_core.v").is_file())
            self.assertFalse((dst_dir / "results" / "stale.def").exists())
            self.assertFalse((dst_dir / "reports" / "stale.log").exists())
            self.assertFalse((dst_dir / "obj_dir" / "Vtop.mk").exists())

    def test_patch_and_sim_and_log_truncation(self):
        from core.mcp.registry import SilisMCPContext
        from core.sdk.project import Project

        with tempfile.TemporaryDirectory() as td:
            proj_dir = Path(td) / "ps_proj"
            proj = Project.create("ps_proj", top="top", pdk="sky130A", loc=str(proj_dir))
            rtl_file = proj_dir / "rtl" / "top.v"
            rtl_file.write_text("module top(input a, output y); assign y = ~a; endmodule\n")
            proj.add_rtl(str(rtl_file))

            big_stdout = "\n".join(f"SIM LINE {i}" for i in range(120))
            fake_pipe = SimpleNamespace(
                simulate=lambda **kw: {"ok": True, "status": "DONE", "stdout": big_stdout, "stderr": ""}
            )
            ctx = SilisMCPContext(ide=None)
            _bind_lightweight(ctx, proj, fake_pipe)

            with patch("core.mcp.wave_verify.run_verilator_lint", return_value={"ok": True, "errors": [], "warnings": [], "raw": ""}):
                res = ctx.call_tool("rtl_verify", {
                    "action": "patch_and_sim",
                    "path": "rtl/top.v",
                    "edits": [{"old_text": "assign y = ~a;", "new_text": "assign y = a;"}],
                })

            payload = json.loads(res["content"][0]["text"])
            self.assertTrue(payload["ok"])
            data = payload["data"]
            self.assertIn("assign y = a;", rtl_file.read_text())
            self.assertEqual(data["log_path"], "reports/sim.log")
            self.assertLessEqual(len(data["log_tail"]), 60)
            sim_stdout = data["simulation"]["stdout"]
            self.assertIn("truncated", sim_stdout)
            self.assertIn("reports/sim.log", sim_stdout)
            self.assertLessEqual(len(sim_stdout.splitlines()), 42)


if __name__ == "__main__":
    unittest.main()
