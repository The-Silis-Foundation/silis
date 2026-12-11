import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


class TestPdkVerifyAndOpenramDiag(unittest.TestCase):
    def test_pdk_verify_resolves_yosys_and_surfaces_structured_error(self):
        from core.pdkmanagers.pdk.setup_agent import PDKSetupAgent
        from core.mcp.registry import SilisMCPContext

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            pdk_dir = home / "pdks" / "demo_pdk"
            ssa_dir = home / "ssa" / "pdks" / "demo_pdk"
            pdk_dir.mkdir(parents=True)
            ssa_dir.mkdir(parents=True)

            tlef = pdk_dir / "tech.lef"
            sclef = pdk_dir / "sc.lef"
            lib = pdk_dir / "sc.lib"
            tlef.write_text("VERSION 5.8 ;\nEND LIBRARY\n")
            sclef.write_text("VERSION 5.8 ;\nEND LIBRARY\n")
            lib.write_text("library(demo) {}\n")

            cfg = {
                "id": "demo_pdk",
                "default_corner": "tt",
                "paths": {
                    "tech_lef": "${PDK_ROOT}/tech.lef",
                    "std_cell_lef": "${PDK_ROOT}/sc.lef",
                },
                "corners": {"tt": {"lib": "${PDK_ROOT}/sc.lib"}},
                "verify": {"required_files": ["${PDK_ROOT}/tech.lef"]},
            }
            (ssa_dir / "config.json").write_text(json.dumps(cfg))

            ag = PDKSetupAgent(silis_home=home)
            seen_cmds = []

            def _fake_run(cmd, **kwargs):
                seen_cmds.append(cmd)
                if "openroad" in Path(cmd[0]).name:
                    return SimpleNamespace(returncode=0, stdout="SILIS_DBU=1000\nSILIS_SITES=unit\nSILIS_LAYERS=\n", stderr="")
                return SimpleNamespace(returncode=2, stdout="", stderr="")

            with patch("core.pdkmanagers.pdk.setup_agent.subprocess.run", side_effect=_fake_run):
                with self.assertRaises(RuntimeError) as cm:
                    ag.verify("demo_pdk", deep=True)
            self.assertIn("rc=2", str(cm.exception))
            self.assertTrue(any("yosys" in Path(c[0]).name for c in seen_cmds))

            ctx = SilisMCPContext(ide=None)
            with patch("core.pdkmanagers.pdk.setup_agent.PDKSetupAgent.verify", side_effect=RuntimeError("Yosys verify failed for demo_pdk (rc=2)")):
                out = ctx.call_tool("pdk", {"action": "verify", "pdk_name": "demo_pdk"})
            payload = json.loads(out["content"][0]["text"])
            self.assertEqual(payload["data"]["status"], "error")
            self.assertIn("rc=2", payload["data"]["error"])

    def test_openram_missing_openram_home_and_dynamic_tech_resolution(self):
        from core.pdkmanagers.macro.openram_compiler import OpenRAMCompiler
        from core.cli.flow import HeadlessASICRunner

        with tempfile.TemporaryDirectory() as td:
            missing_home = os.path.join(td, "no_such_openram", "compiler")
            with patch.dict(os.environ, {"OPENRAM_HOME": missing_home}, clear=False):
                self.assertFalse(OpenRAMCompiler.is_available())
                with self.assertRaises(FileNotFoundError) as cm:
                    OpenRAMCompiler.compile(word_size=32, num_words=128, output_dir=td)
                self.assertIn("OPENRAM_HOME", str(cm.exception))

                runner = HeadlessASICRunner.__new__(HeadlessASICRunner)
                runner.proj_dir = td
                runner.config = {"top_module": "top", "pdk": "sky130A"}
                runner._step_logs = []
                runner._step_errors = []
                runner._step_raw_log = []
                ok = runner.run_step("compile_openram")
                self.assertFalse(ok)
                self.assertTrue(any("OPENRAM_HOME" in e for e in runner._step_errors))

            # Verify dynamic OPENRAM_TECH prefix resolution without PDK if/elif ladders
            tech_dir = os.path.join(td, "tech")
            os.makedirs(os.path.join(tech_dir, "sky130"))
            os.makedirs(os.path.join(tech_dir, "gf180mcu"))
            self.assertEqual(OpenRAMCompiler._resolve_openram_tech("sky130A", tech_dir), "sky130")
            self.assertEqual(OpenRAMCompiler._resolve_openram_tech("gf180mcuD", tech_dir), "gf180mcu")
            with self.assertRaises(ValueError) as vcm:
                OpenRAMCompiler._resolve_openram_tech("asap7", tech_dir)
            self.assertIn("asap7", str(vcm.exception))


if __name__ == "__main__":
    unittest.main()
