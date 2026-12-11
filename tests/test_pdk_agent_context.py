import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


class TestPdkAgentContext(unittest.TestCase):
    def test_ssaforge_get_pdk_context_dynamic_and_missing_fallback(self):
        from core.pdkmanagers.pdk.manager import SSAForge

        with tempfile.TemporaryDirectory() as td:
            ssa_pdk_dir = Path(td) / "ssa" / "pdks" / "custom_pdk_x"
            ssa_pdk_dir.mkdir(parents=True)
            ctx_md = "# Custom PDK X\n- Use M2-M6.\n"
            (ssa_pdk_dir / "agent_context.md").write_text(ctx_md)

            orig_init = SSAForge._INITIALIZED
            orig_cfgs = dict(SSAForge._CONFIGS)
            try:
                SSAForge._INITIALIZED = True
                SSAForge._CONFIGS["custom_pdk_x"] = {
                    "id": "custom_pdk_x",
                    "_cfg_dir": str(ssa_pdk_dir),
                }
                self.assertEqual(SSAForge.get_pdk_context("custom_pdk_x"), ctx_md.strip())
                self.assertEqual(SSAForge.get_pdk_context("nonexistent_pdk_y"), "")
            finally:
                SSAForge._INITIALIZED = orig_init
                SSAForge._CONFIGS = orig_cfgs

    def test_setup_agent_sync_fetches_and_verifies_agent_context(self):
        from core.pdkmanagers.pdk.setup_agent import PDKSetupAgent

        with tempfile.TemporaryDirectory() as td:
            ag = PDKSetupAgent(silis_home=Path(td))
            cfg_bytes = json.dumps({"id": "demo_pdk", "schema_version": 1}).encode("utf-8")
            ctx_bytes = b"# Demo PDK\n- 1.2V nominal.\n"
            idx = {
                "schema_version": 1,
                "pdks": {
                    "demo_pdk": {
                        "id": "demo_pdk",
                        "config": "pdks/demo_pdk/config.json",
                        "config_sha256": hashlib.sha256(cfg_bytes).hexdigest(),
                        "agent_context": "pdks/demo_pdk/agent_context.md",
                        "agent_context_sha256": hashlib.sha256(ctx_bytes).hexdigest(),
                    },
                    "no_ctx_pdk": {
                        "id": "no_ctx_pdk",
                        "config": "pdks/no_ctx_pdk/config.json",
                        "config_sha256": hashlib.sha256(cfg_bytes).hexdigest(),
                    },
                },
            }

            def _fake_fetch(rel_path):
                if rel_path.endswith("agent_context.md"):
                    return ctx_bytes
                return cfg_bytes

            with patch.object(ag, "list_remote", return_value=idx), \
                 patch.object(ag, "_fetch_remote_bytes", side_effect=_fake_fetch):
                synced = ag.sync()

            self.assertEqual(synced, ["demo_pdk", "no_ctx_pdk"])
            self.assertEqual((Path(td) / "ssa" / "pdks" / "demo_pdk" / "agent_context.md").read_bytes(), ctx_bytes)
            self.assertFalse((Path(td) / "ssa" / "pdks" / "no_ctx_pdk" / "agent_context.md").exists())

    def test_mcp_project_open_create_and_pdk_verify_list_attach_context(self):
        from core.mcp.registry import SilisMCPContext
        from core.pdkmanagers.pdk.manager import SSAForge
        from core.pdkmanagers.pdk.setup_agent import PDKSetupAgent
        from core.sdk.project import Project

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj_dir = root / "my_proj"
            proj = Project.create(str(proj_dir), "top", pdk="demo_pdk")
            ctx = SilisMCPContext(ide=None)
            ctx._bind_project = lambda p: (proj, SimpleNamespace())
            ctx._sync_ide_project = lambda *a, **kw: None

            with patch.object(SSAForge, "get_pdk_context", side_effect=lambda p: "# Demo Context" if p in (proj.pdk, "demo_pdk") else ""):
                open_res = ctx.call_tool("project", {"action": "open", "path": str(proj_dir)})
                open_data = json.loads(open_res["content"][0]["text"])["data"]
                self.assertEqual(open_data.get("pdk_context"), "# Demo Context")

                with patch.object(PDKSetupAgent, "verify", return_value={"ok": True, "pdk": "demo_pdk"}):
                    ver_res = ctx.call_tool("pdk", {"action": "verify", "pdk_name": "demo_pdk"})
                    ver_data = json.loads(ver_res["content"][0]["text"])["data"]
                    self.assertEqual(ver_data.get("pdk_context"), "# Demo Context")

                with patch.object(PDKSetupAgent, "list_installed", return_value={"demo_pdk": {}, "freepdk45": {}}):
                    lst_res = ctx.call_tool("pdk", {"action": "list"})
                    lst_data = json.loads(lst_res["content"][0]["text"])["data"]
                    self.assertTrue(lst_data["pdks"]["demo_pdk"]["has_context"])
                    self.assertFalse(lst_data["pdks"]["freepdk45"]["has_context"])


if __name__ == "__main__":
    unittest.main()
