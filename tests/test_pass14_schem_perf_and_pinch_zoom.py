import json
import os
import sys
import tempfile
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

from PyQt6.QtCore import QEvent, QPointF, Qt  # noqa: E402
from PyQt6.QtWidgets import QApplication  # noqa: E402

_APP = QApplication.instance() or QApplication([])


class TestPass14SchemPerfAndPinchZoom(unittest.TestCase):
    def test_load_json_deduplicates_unchanged_and_reloads_on_mode_or_mtime_change(self):
        import silis.core.schematicviewer.graphiccanvas as gc

        schem = gc.SilisSchematic()
        schem.fast_view = MagicMock()
        schem.native_fast_view = MagicMock()
        schem.stack = MagicMock()
        schem._engine_loaded = True

        payload = {
            "creator": "Yosys 0.38",
            "modules": {
                "oki_casio_mips3_proc": {
                    "attributes": {"top": "00000000000000000000000000000001"},
                    "ports": {"clk": {"direction": "input", "bits": [2]}},
                    "cells": {"u_alu": {"type": "lowp_alu"}},
                }
            },
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            json_path = Path(tmpdir) / "structural_oki_casio_mips3_proc.json"
            json_path.write_text(json.dumps(payload), encoding="utf-8")

            with patch.object(schem, "ensure_engine", return_value=schem.fast_view), \
                 patch.object(gc, "schematic_engine", MagicMock()):
                schem.load_json(str(json_path), "oki_casio_mips3_proc", "block")
                schem.load_json(str(json_path), "oki_casio_mips3_proc", "block")
                self.assertEqual(schem.fast_view.load_json.call_count, 1)

                # Mode change forces reload
                schem.load_json(str(json_path), "oki_casio_mips3_proc", "gate")
                self.assertEqual(schem.fast_view.load_json.call_count, 2)

                # File content/size change forces reload
                payload["modules"]["oki_casio_mips3_proc"]["cells"]["u_disp"] = {"type": "switched_disp_ctrl"}
                json_path.write_text(json.dumps(payload), encoding="utf-8")
                schem.load_json(str(json_path), "oki_casio_mips3_proc", "gate")
                self.assertEqual(schem.fast_view.load_json.call_count, 3)

    def test_block_yosys_passes_and_yosys_bridge_top_only_stubs(self):
        dsm_src = (SILIS_DIR / "core" / "schematicviewer" / "dotschemmaker.py").read_text(encoding="utf-8")
        cpp_src = (SILIS_DIR / "core" / "schematicviewer" / "YosysWorker.cpp").read_text(encoding="utf-8")
        for needle in ("opt_expr", "opt_muxtree", "memory -nomap", "wreduce", "opt_clean"):
            self.assertIn(needle, dsm_src)
            self.assertIn(needle, cpp_src)

        bridge_src = (SILIS_DIR / "core" / "schematicviewer" / "web" / "yosys_bridge.js").read_text(encoding="utf-8")
        self.assertIn("_build_port_stub_mod", bridge_src)
        self.assertIn("if (reqTop && name !== reqTop)", bridge_src)

    def test_pinch_zoom_guarded_in_html_and_native_gesture_event_filter(self):
        html_src = (SILIS_DIR / "core" / "schematicviewer" / "digitaljs.html").read_text(encoding="utf-8")
        self.assertIn("user-scalable=no", html_src)
        self.assertIn("touch-action: none", html_src)
        self.assertIn("window.zoomSchematicByFactor", html_src)
        self.assertIn("e.ctrlKey && !e._silisSyntheticPinch", html_src)
        self.assertIn("gesturestart", html_src)

        import silis.core.schematicviewer.graphiccanvas as gc
        schem = gc.SilisSchematic()
        fake_view = MagicMock()
        fake_page = MagicMock()
        fake_view.page.return_value = fake_page
        schem.native_fast_view = fake_view

        fake_ev = MagicMock()
        fake_ev.type.return_value = QEvent.Type.NativeGesture
        fake_ev.gestureType.return_value = Qt.NativeGestureType.ZoomNativeGesture
        fake_ev.value.return_value = 0.25
        fake_ev.position.return_value = QPointF(120.0, 80.0)

        handled = schem.eventFilter(fake_view, fake_ev)
        self.assertTrue(handled)
        fake_view.setZoomFactor.assert_called_once_with(1.0)
        fake_page.runJavaScript.assert_called_once()
        self.assertIn("zoomSchematicByFactor(1.25", fake_page.runJavaScript.call_args[0][0])


if __name__ == "__main__":
    unittest.main()
