import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("SILIS_HEADLESS_TEST", "1")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[2]
SILIS_DIR = ROOT / "silis"
for p in (str(ROOT), str(SILIS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)


class TestPass13SchematicMemwrAndDebugFlag(unittest.TestCase):
    def test_ui_trace_gated_behind_silis_debug_and_cli_flag(self):
        from silis.core.debug_trace import is_debug_enabled, ui_trace

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SILIS_DEBUG", None)
            self.assertFalse(is_debug_enabled())
            buf = io.StringIO()
            with redirect_stderr(buf):
                ui_trace("hidden message")
            self.assertEqual(buf.getvalue(), "")

            os.environ["SILIS_DEBUG"] = "1"
            self.assertTrue(is_debug_enabled())
            buf2 = io.StringIO()
            with redirect_stderr(buf2):
                ui_trace("visible message")
            self.assertIn("[UI-TRACE] visible message", buf2.getvalue())

        silis_src = (SILIS_DIR / "silis.py").read_text(encoding="utf-8")
        self.assertIn('if "--debug" in sys.argv:', silis_src)
        self.assertIn('os.environ["SILIS_DEBUG"] = "1"', silis_src)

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

    def test_cache_invalidation_and_yosys_bridge_generic_fallback(self):
        from silis.core.schematicviewer.dotschemmaker import _cache_has_unsupported_cells

        with tempfile.TemporaryDirectory() as tmpdir:
            stale_json = Path(tmpdir) / "stale.json"
            stale_json.write_text(json.dumps({
                "modules": {
                    "top": {"cells": {"u1": {"type": "$memwr_v2"}}}
                }
            }), encoding="utf-8")
            self.assertTrue(_cache_has_unsupported_cells(str(stale_json)))

            clean_json = Path(tmpdir) / "clean.json"
            clean_json.write_text(json.dumps({
                "modules": {
                    "top": {"cells": {"u1": {"type": "$mem_v2"}}}
                }
            }), encoding="utf-8")
            self.assertFalse(_cache_has_unsupported_cells(str(clean_json)))

        bridge_src = (SILIS_DIR / "core" / "schematicviewer" / "web" / "yosys_bridge.js").read_text(encoding="utf-8")
        self.assertNotIn('throw Error("Invalid cell type: " + cell.type)', bridge_src)
        self.assertIn('dev.type = "Subcircuit"', bridge_src)
        self.assertIn('cell.port_directions || cell.connections', bridge_src)


if __name__ == "__main__":
    unittest.main()
