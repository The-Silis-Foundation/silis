import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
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


class TestPass15DebugPromptAndBlockHierarchy(unittest.TestCase):
    def test_ui_trace_silent_by_default_and_buffers_while_paused(self):
        from silis.core.debug_trace import (
            emit_terminal_line,
            pause_terminal_output,
            resume_terminal_output,
            ui_trace,
        )

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SILIS_DEBUG", None)
            buf = io.StringIO()
            with redirect_stderr(buf):
                ui_trace("should not print")
            self.assertEqual(buf.getvalue(), "")

            os.environ["SILIS_DEBUG"] = "1"
            buf2 = io.StringIO()
            with redirect_stderr(buf2):
                pause_terminal_output()
                ui_trace("buffered trace")
                emit_terminal_line("[REMOTE-MCP] POST /mcp -> 200")
                self.assertEqual(buf2.getvalue(), "")
                resume_terminal_output()
            out = buf2.getvalue()
            self.assertIn("[UI-TRACE] buffered trace", out)
            self.assertIn("[REMOTE-MCP] POST /mcp -> 200", out)

        silis_src = (SILIS_DIR / "silis.py").read_text(encoding="utf-8")
        self.assertIn("pause_terminal_output()", silis_src)
        self.assertIn("resume_terminal_output()", silis_src)

    def test_no_unconditional_ui_trace_prints_remain_in_silis(self):
        offenders = []
        for py_path in SILIS_DIR.rglob("*.py"):
            rel = py_path.relative_to(SILIS_DIR)
            parts = set(rel.parts)
            if parts & {"tests", "docs", "third-party", "build", "dist", "build_appimage", "__pycache__"}:
                continue
            if rel.as_posix() == "core/debug_trace.py":
                continue
            text = py_path.read_text(encoding="utf-8", errors="ignore")
            for idx, line in enumerate(text.splitlines(), 1):
                if "[UI-TRACE]" in line:
                    offenders.append(f"{rel}:{idx}: {line.strip()}")
        self.assertEqual(offenders, [], f"Unconditional [UI-TRACE] prints found: {offenders}")

    def test_qt_logging_rules_and_coordinate_cli_state_skips_stray_autoload(self):
        silis_src = (SILIS_DIR / "silis.py").read_text(encoding="utf-8")
        self.assertIn("qt.webenginecontext.debug=false;qt.webenginecontext.info=false", silis_src)

        import silis.silis as silis_mod

        with tempfile.TemporaryDirectory() as tmpdir:
            # No .silisproj in tmpdir, agent_mode=True -> tab_waves.auto_load() MUST NOT be called
            fake_ide = SimpleNamespace(
                headless=False,
                agent_mode=True,
                project_config=None,
                cwd=tmpdir,
                tab_synth=MagicMock(),
                backend_widget=MagicMock(),
                tab_waves=MagicMock(),
            )
            silis_mod.SilisIDE._coordinate_cli_state(fake_ide)
            fake_ide.tab_waves.auto_load.assert_not_called()

            # With project_config set -> tab_waves.auto_load() runs normally
            fake_ide.project_config = {"top_module": "oki_casio_mips3_proc"}
            silis_mod.SilisIDE._coordinate_cli_state(fake_ide)
            fake_ide.tab_waves.auto_load.assert_called_once()

    def test_block_hierarchy_grouping_in_yosys_bridge_and_html(self):
        bridge_src = (SILIS_DIR / "core" / "schematicviewer" / "web" / "yosys_bridge.js").read_text(encoding="utf-8")
        self.assertIn("_collapse_core_primitives_in_block_mode", bridge_src)
        self.assertIn("if (subCount < 1 || primCount <= 25)", bridge_src)
        self.assertIn("Core_Logic_Control", bridge_src)
        self.assertIn('if (!options || options.mode !== "gate")', bridge_src)

        html_src = (SILIS_DIR / "core" / "schematicviewer" / "digitaljs.html").read_text(encoding="utf-8")
        self.assertIn("window.processYosys(yosysData, { top: topName, mode: reqMode })", html_src)


if __name__ == "__main__":
    unittest.main()
