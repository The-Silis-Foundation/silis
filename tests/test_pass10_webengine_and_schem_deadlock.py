import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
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


class TestPass10WebEngineAndSchemDeadlock(unittest.TestCase):
    def test_is_offscreen_ignores_stale_env_on_desktop_xcb(self):
        from silis.core.gui_shared_webengine import SharedWebEngineManager
        import silis.core.schematicviewer.graphiccanvas as gc

        mgr = SharedWebEngineManager.get_instance()
        fake_app = MagicMock()
        fake_view = MagicMock()

        with patch.dict(os.environ, {"QT_QPA_PLATFORM": "offscreen"}, clear=False):
            os.environ.pop("SILIS_HEADLESS_TEST", None)
            with patch("PyQt6.QtGui.QGuiApplication.instance", return_value=fake_app), \
                 patch("PyQt6.QtGui.QGuiApplication.platformName", return_value="xcb"), \
                 patch("silis.core.gui_shared_webengine._WEBENGINE_AVAILABLE", True), \
                 patch("silis.core.gui_shared_webengine.QWebEngineView", return_value=fake_view, create=True), \
                 patch("silis.core.gui_shared_webengine.SilisWebEnginePage", return_value=MagicMock(), create=True):
                mgr._view = None
                view = mgr.get_view()
                self.assertIs(view, fake_view)
                mgr._view = None

            with patch("PyQt6.QtGui.QGuiApplication.instance", return_value=fake_app), \
                 patch("PyQt6.QtGui.QGuiApplication.platformName", return_value="xcb"):
                schem = gc.SilisSchematic()
                schem.stack = MagicMock()
                fake_fast = MagicMock()
                fake_fast.get_ptr.return_value = 12345
                fake_native = MagicMock()
                with patch.object(gc, "schematic_engine") as mock_eng, \
                     patch.object(gc.sip, "wrapinstance", return_value=fake_native):
                    mock_eng.SchematicViewerCore.return_value = fake_fast
                    res = schem.ensure_engine()
                    self.assertIs(res, fake_fast)
                    schem._stop_engine_readiness_fallback()

    def test_is_offscreen_logs_ui_trace_when_skipped(self):
        from silis.core.gui_shared_webengine import SharedWebEngineManager
        import silis.core.schematicviewer.graphiccanvas as gc

        mgr = SharedWebEngineManager.get_instance()
        buf = io.StringIO()
        with patch.dict(os.environ, {"SILIS_HEADLESS_TEST": "1", "QT_QPA_PLATFORM": "offscreen"}):
            with redirect_stderr(buf):
                self.assertIsNone(mgr.get_view())
                schem = gc.SilisSchematic()
                self.assertIsNone(schem.ensure_engine())
        err = buf.getvalue()
        self.assertIn("[UI-TRACE] SharedWebEngineManager.get_view skipped (is_offscreen=True", err)
        self.assertIn("[UI-TRACE] SilisSchematic.ensure_engine skipped (is_offscreen=True", err)

    def test_schem_connects_load_finished_before_init_url_and_fallback_flushes(self):
        import silis.core.schematicviewer.graphiccanvas as gc

        call_order = []
        fake_app = MagicMock()
        fake_fast = MagicMock()
        fake_fast.get_ptr.return_value = 999
        fake_fast.init_url.side_effect = lambda url: call_order.append(("init_url", url))

        fake_native = MagicMock()
        fake_native.loadFinished.connect.side_effect = lambda fn: call_order.append(("connect_loadFinished", fn))
        fake_native.loadProgress.return_value = 100

        with tempfile.TemporaryDirectory() as tmpdir:
            json_path = Path(tmpdir) / "top.json"
            json_path.write_text(
                json.dumps({
                    "creator": "Yosys 0.38",
                    "modules": {
                        "top": {
                            "ports": {"clk": {"direction": "input", "bits": [2]}},
                            "cells": {"u1": {"type": "submod"}, "u2": {"type": "submod"}},
                        }
                    },
                }),
                encoding="utf-8",
            )

            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("SILIS_HEADLESS_TEST", None)
                os.environ.pop("QT_QPA_PLATFORM", None)
                with patch("PyQt6.QtGui.QGuiApplication.instance", return_value=fake_app), \
                     patch("PyQt6.QtGui.QGuiApplication.platformName", return_value="xcb"), \
                     patch.object(gc, "schematic_engine") as mock_eng, \
                     patch.object(gc.sip, "wrapinstance", return_value=fake_native):
                    mock_eng.SchematicViewerCore.return_value = fake_fast
                    schem = gc.SilisSchematic()
                    schem.stack = MagicMock()

                    buf = io.StringIO()
                    with redirect_stderr(buf):
                        schem.load_json(str(json_path), "top", "block")

                    # loadFinished must be connected BEFORE init_url
                    names = [c[0] for c in call_order]
                    self.assertIn("connect_loadFinished", names)
                    self.assertIn("init_url", names)
                    self.assertLess(names.index("connect_loadFinished"), names.index("init_url"))

                    # stack.setCurrentWidget(native_fast_view) must be called even when deferred
                    schem.stack.setCurrentWidget.assert_called_with(fake_native)
                    self.assertEqual(schem._pending_load, (str(json_path), "top", "block"))
                    self.assertIn("reason=deferred_pending_load", buf.getvalue())

                    # Simulate loadFinished never firing; fallback poll sees loadProgress() == 100
                    with patch.object(gc.QTimer, "singleShot", side_effect=lambda _ms, fn: fn()):
                        buf2 = io.StringIO()
                        with redirect_stderr(buf2):
                            schem._poll_engine_readiness()
                    self.assertTrue(schem._engine_loaded)
                    fake_fast.load_json.assert_called_once_with(str(json_path), "top", "block")
                    self.assertIn("reason=loaded_ok(mod=top, cells=2)", buf2.getvalue())

    def test_schem_load_json_logs_no_fast_view_and_invalid_json(self):
        import silis.core.schematicviewer.graphiccanvas as gc

        schem = gc.SilisSchematic()
        buf = io.StringIO()
        with redirect_stderr(buf):
            schem.load_json("/nonexistent/file.json", "top", "block")
        self.assertIn("reason=no_fast_view", buf.getvalue())

        schem.fast_view = MagicMock()
        schem.native_fast_view = MagicMock()
        schem.stack = MagicMock()
        schem._engine_loaded = True
        with patch.object(schem, "ensure_engine", return_value=schem.fast_view), \
             patch.object(gc, "schematic_engine", MagicMock()):
            buf2 = io.StringIO()
            with redirect_stderr(buf2):
                schem.load_json("/nonexistent/missing.json", "top", "block")
            self.assertIn("reason=invalid_json", buf2.getvalue())

    def test_agent_mode_does_not_conflate_headless(self):
        import silis.silis as silis_mod

        fake_self = MagicMock()
        fake_self.agent_mode = True
        fake_self.headless = False
        # Verify SilisIDE source separates self.headless from agent_mode
        src = (SILIS_DIR / "silis.py").read_text(encoding="utf-8")
        self.assertNotIn('self.headless = bool(headless or agent_mode', src)
        self.assertIn('getattr(self, "headless", False) or getattr(self, "agent_mode", False)', src)
        self.assertIsNotNone(silis_mod)

    def test_capture_agent_snapshot_targets_schem_and_waves_without_resetting(self):
        from types import SimpleNamespace
        from PyQt6.QtGui import QColor, QPainter, QPixmap
        import silis.silis as silis_mod

        ide = SimpleNamespace(
            stack=MagicMock(),
            project_config=None,
            cwd="",
            tab_schem=MagicMock(),
            tab_waves=MagicMock(),
            tab_compile=MagicMock(),
            backend_widget=None,
            _agent_view_state={"world": 0, "subview": "schem", "artifact": None, "heatmap": None},
            _agent_subview="schem",
            route_agent_context=MagicMock(),
        )
        ide.stack.currentIndex.return_value = 0
        for w in (ide.tab_schem, ide.tab_waves):
            w._load_worker = None
            w._worker = None
            w.core = None
            w.wait_loaded = lambda *_a, **_kw: None
            w.findChildren.return_value = []
        ide.tab_compile.bottom_tabs.currentWidget.return_value = ide.tab_schem

        def _nonblank_pixmap(tag):
            grabbed.append(tag)
            pm = QPixmap(64, 64)
            pm.fill(QColor("#1e90ff" if tag == "schem" else "#32cd32"))
            p = QPainter(pm)
            p.fillRect(8, 8, 24, 24, QColor("#ffffff"))
            p.end()
            return pm

        grabbed = []
        ide.tab_schem.grab.side_effect = lambda: _nonblank_pixmap("schem")
        ide.tab_waves.grab.side_effect = lambda: _nonblank_pixmap("waves")

        with patch("silis.silis.QApplication.processEvents"):
            res1 = silis_mod.SilisIDE.capture_agent_snapshot(ide, view="active")
        self.assertIsNotNone(res1)
        self.assertEqual(grabbed, ["schem"])
        ide.route_agent_context.assert_not_called()

        ide.tab_compile.bottom_tabs.currentWidget.return_value = ide.tab_waves
        with patch("silis.silis.QApplication.processEvents"):
            res2 = silis_mod.SilisIDE.capture_agent_snapshot(ide, view="waveform")
        self.assertIsNotNone(res2)
        self.assertEqual(grabbed, ["schem", "waves"])
        ide.route_agent_context.assert_not_called()


if __name__ == "__main__":
    unittest.main()
