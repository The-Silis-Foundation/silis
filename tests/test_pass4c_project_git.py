"""
Pass 4C Pure-Python Unit Tests (tempfile.TemporaryDirectory, zero OpenROAD/Verilator/QtWebEngine):
- ensure_project_repo creates .git + .gitignore + initial snapshot and ignores heavy binaries
- One-by-one MCP commits across workspace(write/patch/move) and fps(declare)
- project(git_status, git_log, git_diff, git_checkpoint), tag_milestone, non-destructive git_restore
- Security: option-injection rev rejection, path escape rejection, GIT_CEILING_DIRECTORIES isolation
"""

import json
import os
import shutil
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock

_SILIS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _SILIS_DIR not in sys.path:
    sys.path.insert(0, _SILIS_DIR)


class TestPass4CProjectGit(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="silis_pass4c_")
        self.proj_dir = os.path.join(self.tmp, "git_chip")
        for d in ("rtl", "tb", "constr", "floorplan", "results", "reports"):
            os.makedirs(os.path.join(self.proj_dir, d), exist_ok=True)
        with open(os.path.join(self.proj_dir, "git_chip.silisproj"), "w") as f:
            json.dump(
                {
                    "name": "git_chip",
                    "top_module": "top",
                    "pdk": "sky130A",
                    "rtl_files": [],
                    "tb_files": [],
                    "sdc_files": [],
                    "macros": [],
                },
                f,
            )

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_ensure_repo_and_strict_gitignore(self):
        from core.sdk.project_git import ensure_project_repo, git_status

        res = ensure_project_repo(self.proj_dir)
        self.assertTrue(res["ok"])
        self.assertTrue(res["created"])
        self.assertTrue(os.path.isdir(os.path.join(self.proj_dir, ".git")))
        self.assertTrue(os.path.isfile(os.path.join(self.proj_dir, ".gitignore")))

        # Create heavy binaries that MUST be ignored
        for rel in ("results/big.def", "waves.vcd", "chip.gds", ".silis_flow_state.json"):
            ap = os.path.join(self.proj_dir, rel)
            os.makedirs(os.path.dirname(ap), exist_ok=True)
            with open(ap, "w") as f:
                f.write("dummy binary\n")

        st = git_status(self.proj_dir)
        self.assertEqual(st["untracked_files"], [])
        self.assertEqual(st["dirty_files"], [])

    def test_sequential_mcp_commits_tags_diff_and_restore(self):
        from core.mcp.workspace import handle_workspace_file
        from core.mcp.fps_tool import handle_fps
        from core.sdk.project import Project
        from core.sdk.project_git import (
            ensure_project_repo,
            git_checkpoint,
            git_diff,
            git_log,
            git_restore,
            git_status,
            tag_milestone,
        )

        ensure_project_repo(self.proj_dir)
        proj = Project.load(self.proj_dir)
        ctx = SimpleNamespace(ide=None, _run_gui=lambda fn, wait=False: None, _route_gui=lambda *a, **k: {})

        # 1. workspace(write)
        handle_workspace_file(ctx, proj, {"action": "write", "path": "rtl/alu.v", "content": "module alu(input a, output y);\nassign y = a;\nendmodule\n"})
        # 2. workspace(patch)
        handle_workspace_file(ctx, proj, {"action": "patch", "path": "rtl/alu.v", "old_text": "assign y = a;", "new_text": "assign y = ~a;"})
        # 3. workspace(move)
        handle_workspace_file(ctx, proj, {"action": "move", "src": "rtl/alu.v", "dst": "rtl/alu_core.v"})
        # 4. fps(declare)
        fp_mock = MagicMock()
        fp_mock.save_session = lambda: open(os.path.join(self.proj_dir, ".silis_fp_session.json"), "w").write("{}")
        fp_mock.export_def = lambda p: open(p, "w").write("DESIGN top ;\nEND DESIGN\n")
        proj.get_floorplan = lambda: fp_mock
        pipe_mock = MagicMock()
        pipe_mock._spec_fps = {"floorplan": {"die_w": 300.0, "die_h": 300.0}}
        pipe_mock.fp = fp_mock
        pipe_mock.render_fps_tcl.return_value = "# fps\n"
        handle_fps(ctx, proj, pipe_mock, {"action": "declare", "spec": {"floorplan": {"die_w": 300.0, "die_h": 300.0}}})

        log_res = git_log(self.proj_dir, limit=15)
        msgs = [c["message"] for c in log_res["commits"]]
        self.assertTrue(any(m.startswith("mcp(workspace:write): rtl/alu.v") for m in msgs))
        self.assertTrue(any(m.startswith("mcp(workspace:patch): rtl/alu.v") for m in msgs))
        self.assertTrue(any(m.startswith("mcp(workspace:move): rtl/alu.v -> rtl/alu_core.v") for m in msgs))
        self.assertTrue(any(m.startswith("mcp(fps:declare):") for m in msgs))

        # Auto-incrementing milestone tags
        t1 = tag_milestone(self.proj_dir, "sim")
        t2 = tag_milestone(self.proj_dir, "sim")
        self.assertEqual(t1["tag"], "pass/sim-1")
        self.assertEqual(t2["tag"], "pass/sim-2")

        # git_checkpoint
        with open(os.path.join(self.proj_dir, "rtl", "alu_core.v"), "a") as f:
            f.write("// manual edit\n")
        st_dirty = git_status(self.proj_dir)
        self.assertIn("rtl/alu_core.v", st_dirty["dirty_files"])

        cp = git_checkpoint(self.proj_dir, "pre_route_v1")
        self.assertEqual(cp["tag"], "checkpoint/pre_route_v1")

        # git_diff across revisions
        diff_r = git_diff(self.proj_dir, rev="HEAD~1", rev2="HEAD", path="rtl/alu_core.v")
        self.assertIn("// manual edit", diff_r["diff"])

        # Non-destructive git_restore from HEAD~1 removes "// manual edit" and appends a forward commit
        before_cnt = git_log(self.proj_dir, limit=20)["count"]
        rest = git_restore(self.proj_dir, rev="HEAD~1", path="rtl/alu_core.v")
        self.assertTrue(rest["ok"])
        with open(os.path.join(self.proj_dir, "rtl", "alu_core.v"), "r") as f:
            restored_txt = f.read()
        self.assertNotIn("// manual edit", restored_txt)
        after_log = git_log(self.proj_dir, limit=20)
        self.assertEqual(after_log["count"], before_cnt + 1)
        self.assertTrue(after_log["commits"][0]["message"].startswith("mcp(project:git_restore):"))

    def test_security_guards_and_ceiling_isolation(self):
        from core.sdk.project_git import ensure_project_repo, git_checkpoint, git_diff, git_restore

        ensure_project_repo(self.proj_dir)
        with self.assertRaises(ValueError):
            git_diff(self.proj_dir, rev="--exec=id")
        with self.assertRaises(ValueError):
            git_restore(self.proj_dir, rev="-n")
        with self.assertRaises(ValueError):
            git_checkpoint(self.proj_dir, "../bad_label")
        with self.assertRaises(ValueError):
            git_diff(self.proj_dir, path="../../etc/passwd")

        # Parent-repo isolation: calling git_status on a dir WITHOUT .git raises RuntimeError in _run_git
        uninit_dir = os.path.join(self.tmp, "no_git_here")
        os.makedirs(uninit_dir, exist_ok=True)
        from core.sdk.project_git import _run_git
        with self.assertRaises(RuntimeError):
            _run_git(uninit_dir, ["status"])


if __name__ == "__main__":
    unittest.main()
