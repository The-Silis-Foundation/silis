import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

os.environ.setdefault("SILIS_HEADLESS_TEST", "1")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[2]
SILIS_DIR = ROOT / "silis"
for p in (str(ROOT), str(SILIS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)


class TestPass16PathfinderPromptAndQtQuiet(unittest.TestCase):
    def test_reroll_prompt_breaks_once_on_n_empty_and_eof(self):
        import silis.silis as silis_mod
        import core.debug_trace as dt

        for resp in ("n", "N", "no", ""):
            prompts = []
            srv = MagicMock()
            with patch.object(dt, "pause_terminal_output") as mock_pause, \
                 patch.object(dt, "resume_terminal_output") as mock_resume:
                def _fake_input(p, _r=resp):
                    prompts.append(p)
                    return _r
                silis_mod._run_mcp_reroll_prompt(srv, "https://example.trycloudflare.com", input_fn=_fake_input)
            self.assertEqual(len(prompts), 1, f"Expected 1 prompt for {resp!r}, got {len(prompts)}")
            srv.reroll_mcp_endpoint.assert_not_called()
            mock_pause.assert_called_once()
            mock_resume.assert_called_once()

        # EOFError also breaks immediately after 1 prompt
        prompts_eof = []
        srv_eof = MagicMock()
        with patch.object(dt, "pause_terminal_output"), patch.object(dt, "resume_terminal_output") as mock_resume:
            def _eof_input(p):
                prompts_eof.append(p)
                raise EOFError()
            silis_mod._run_mcp_reroll_prompt(srv_eof, "https://example.trycloudflare.com", input_fn=_eof_input)
        self.assertEqual(len(prompts_eof), 1)
        mock_resume.assert_called_once()

        # 'y' then 'n' re-rolls once and exits cleanly
        seq = iter(["y", "n"])
        prompts_yn = []
        srv_yn = MagicMock()
        srv_yn.reroll_mcp_endpoint.return_value = {"mcp_path": "/mcp/new", "pin_display": "123-456"}
        silis_mod._run_mcp_reroll_prompt(
            srv_yn, "https://example.trycloudflare.com",
            input_fn=lambda p: (prompts_yn.append(p), next(seq))[1],
        )
        self.assertEqual(len(prompts_yn), 2)
        srv_yn.reroll_mcp_endpoint.assert_called_once()

    def test_qt_logging_rules_set_before_pyqt6_and_webengine_import(self):
        src = (SILIS_DIR / "silis.py").read_text(encoding="utf-8")
        idx_rules = src.find("qt.webenginecontext*=false;qt.webengine*=false")
        idx_qt_setup = src.find("import qt_setup")
        idx_pyqt = src.find("from PyQt6.QtWidgets import *")
        idx_web = src.find("import PyQt6.QtWebEngineWidgets")
        self.assertNotEqual(idx_rules, -1)
        self.assertLess(idx_rules, idx_qt_setup)
        self.assertLess(idx_rules, idx_pyqt)
        self.assertLess(idx_rules, idx_web)

    def test_schematic_webview_guards_running_and_yosys_bridge_infers_port_bits(self):
        wv_src = (SILIS_DIR / "core" / "schematicviewer" / "web" / "schematic_webview.js").read_text(encoding="utf-8")
        self.assertIn("get running(){return Boolean(this._engine&&this._engine.running)}", wv_src)
        self.assertIn("stop(c){return this._engine?this._engine.stop(c):void 0}", wv_src)
        self.assertNotIn("get running(){return this._engine.running}", wv_src)

        bridge_src = (SILIS_DIR / "core" / "schematicviewer" / "web" / "yosys_bridge.js").read_text(encoding="utf-8")
        self.assertIn("_infer_endpoint_bits", bridge_src)
        self.assertIn("const bw = _infer_endpoint_bits(", bridge_src)

        # Validate structural_oki_casio_mips3_proc.json schema if present on disk
        json_p = Path("/home/econsystems/silis_projects/oki_casio_mips3/build/structural_oki_casio_mips3_proc.json")
        if json_p.is_file():
            data = json.loads(json_p.read_text(encoding="utf-8"))
            mods = data.get("modules") or {}
            self.assertIn("oki_casio_mips3_proc", mods)
            cells = mods["oki_casio_mips3_proc"].get("cells") or {}
            sub_types = {c.get("type") for c in cells.values() if not str(c.get("type", "")).startswith("$")}
            self.assertTrue({"lowp_alu", "switched_disp_ctrl", "sram_1k_wrapper"} <= sub_types)


if __name__ == "__main__":
    unittest.main()
