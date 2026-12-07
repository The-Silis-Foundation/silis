"""
Pass 6C verification suite (pure-Python, laptop-safe, <15s).
Covers:
1. MCP rtl(simulate) -> reports/verification_report.md + open_file_in_editor();
   MCP flow(synth) -> reports/synthesis_report.md + open_file_in_editor().
2. _extract_default_vcd_signals() + SignalPeeker queuing before _page_loaded and flushing on _on_page_loaded(True).
3. _discover_latest_schematic() prioritizing build/structural_<top>.json over netlist/*_netlist.v,
   and SilisSchematic.load_json() queuing until _on_engine_load_finished(True).
4. capture_agent_snapshot() screen-grab fallback when widget.grab() is blank,
   and _t_get_gui_snapshot() graceful non-crashing response on frontend-only projects.
"""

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


class TestPass6CMDReportsAndOpen(unittest.TestCase):
    def test_mcp_simulate_and_synth_generate_and_open_md_reports(self):
        from core.mcp.registry import SilisMCPContext
        from core.mcp.wave_verify import handle_rtl_verify

        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "sim"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "reports"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "netlist"), exist_ok=True)
            vcd_p = os.path.join(tmp, "sim", "wave.vcd")
            with open(vcd_p, "w", encoding="utf-8") as f:
                f.write("$timescale 1ns $end\n$enddefinitions $end\n#0\n")

            ide_mock = MagicMock()
            ide_mock.queue_timer = None
            ctx = SilisMCPContext(ide=None)
            ctx.ide = ide_mock
            ctx._run_gui = lambda fn, wait=False: fn()
            ctx._submit_qt_job = lambda name, fn, wait_seconds=15.0: fn(lambda *_a, **_kw: None, threading.Event())
            ctx._run_qt_backend = lambda fn: fn()

            proj_mock = SimpleNamespace(
                name="pass6c_proj",
                root_dir=tmp,
                reports_dir=os.path.join(tmp, "reports"),
                top_module="alu_top",
                pdk="sky130hd",
                rtl_files=["rtl/alu_top.v"],
                tb_files=["tb/alu_tb.v"],
                get_vcd_files=lambda: [vcd_p],
                get_def=lambda: os.path.join(tmp, "results", "floorplan.def"),
                get_gds=lambda: os.path.join(tmp, "results", "design.gds"),
            )
            pipe_mock = MagicMock()
            pipe_mock.simulate.return_value = SimpleNamespace(passed=True, status="PASS", log_path="", errors=[], warnings=[])
            ctx._project = proj_mock
            ctx._pipeline = pipe_mock

            # 1. rtl(simulate) -> verification_report.md + open_file_in_editor
            out_sim = handle_rtl_verify(ctx, proj_mock, pipe_mock, {"action": "simulate"})
            self.assertTrue(out_sim.get("ok"))
            verif_md = os.path.join(tmp, "reports", "verification_report.md")
            self.assertTrue(os.path.isfile(verif_md))
            ide_mock.open_file_in_editor.assert_any_call(verif_md)

            # 2. flow(run, steps=["synth"]) -> synthesis_report.md + open_file_in_editor
            ide_mock.reset_mock()
            with patch("core.mcp.registry.scan_stage_log", return_value={"status": "CLEAN", "error_count": 0, "warning_count": 0, "file_markers": []}):
                out_syn = ctx._t_flow_run({"steps": ["synth"]})
            self.assertTrue(out_syn.get("ok"))
            synth_md = os.path.join(tmp, "reports", "synthesis_report.md")
            self.assertTrue(os.path.isfile(synth_md))
            ide_mock.open_file_in_editor.assert_any_call(synth_md)


class TestPass6CWaveSignalsAndReadiness(unittest.TestCase):
    def test_extract_default_vcd_signals_and_queue_flush_on_page_loaded(self):
        os.environ["SILIS_HEADLESS_TEST"] = "1"
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PyQt6.QtWidgets import QApplication
        from core.signalpeeker.code import SignalPeeker, _extract_default_vcd_signals

        global _KEEP_QAPP_6C
        _KEEP_QAPP_6C = QApplication.instance() or QApplication([])

        with tempfile.TemporaryDirectory() as tmp:
            vcd_p = os.path.join(tmp, "sample.vcd")
            with open(vcd_p, "w", encoding="utf-8") as f:
                f.write(
                    "$timescale 1ns $end\n"
                    "$scope module tb_top $end\n"
                    "$var wire 1 ! data_valid $end\n"
                    "$var wire 1 \" rst_n $end\n"
                    "$var wire 1 # clk $end\n"
                    "$scope module u_dut $end\n"
                    "$var reg 32 $ pc_out [31:0] $end\n"
                    "$upscope $end\n"
                    "$upscope $end\n"
                    "$enddefinitions $end\n"
                    "#0\n0#\n"
                )
            sigs = _extract_default_vcd_signals(vcd_p, limit=12)
            self.assertEqual(sigs[0], "tb_top.clk")
            self.assertEqual(sigs[1], "tb_top.rst_n")
            self.assertIn("tb_top.data_valid", sigs)
            self.assertNotIn("tb_top.u_dut.pc_out", sigs)

            fake_view = MagicMock()
            fake_mgr = MagicMock()
            fake_mgr.get_view.return_value = fake_view

            sp = SignalPeeker.__new__(SignalPeeker)
            sp.ide = SimpleNamespace(log_system=MagicMock())
            sp.current_vcd_path = vcd_p
            sp._page_loaded = False
            sp._pending_vcd_path = None
            sp._js_retry_count = 0
            sp._vcd_tracker = None
            sp.add_signal_by_name = MagicMock()

            with patch("core.signalpeeker.code.SharedWebEngineManager.get_instance", return_value=fake_mgr):
                # When view is not attached yet: defers to _pending_vcd_path without calling runJavaScript
                fake_mgr.get_view.return_value = None
                sp._send_vcd_to_webview(vcd_p)
                self.assertEqual(sp._pending_vcd_path, vcd_p)
                fake_view.page.return_value.runJavaScript.assert_not_called()

                # On _on_page_loaded(True) with attached view: flushes VCD + auto-adds default signals
                fake_mgr.get_view.return_value = fake_view
                sp._on_page_loaded(True)
                self.assertTrue(fake_view.page.return_value.runJavaScript.called)
                sp.add_signal_by_name.assert_any_call("tb_top.clk")
                sp.add_signal_by_name.assert_any_call("tb_top.rst_n")


class TestPass6CSchematicDiscoveryAndQueue(unittest.TestCase):
    def test_discover_build_structural_json_and_queue_until_load_finished(self):
        os.environ["SILIS_HEADLESS_TEST"] = "1"
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from silis import SilisIDE
        from core.schematicviewer import graphiccanvas as gc

        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "build"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "netlist"), exist_ok=True)
            struct_json = os.path.join(tmp, "build", "structural_oki_casio_mips3_proc.json")
            net_v = os.path.join(tmp, "netlist", "oki_casio_mips3_proc_netlist.v")
            with open(struct_json, "w", encoding="utf-8") as f:
                json.dump({"modules": {"oki_casio_mips3_proc": {}}}, f)
            with open(net_v, "w", encoding="utf-8") as f:
                f.write("module oki_casio_mips3_proc; endmodule\n")

            found = SilisIDE._discover_latest_schematic(SimpleNamespace(), tmp, "oki_casio_mips3_proc")
            self.assertEqual(found, struct_json)

            # SilisSchematic queues load_json when _engine_loaded is False and flushes on loadFinished
            schem = gc.SilisSchematic.__new__(gc.SilisSchematic)
            schem.stack = MagicMock()
            schem.fast_view = MagicMock()
            schem.native_fast_view = MagicMock()
            schem._engine_loaded = False
            schem._pending_load = None
            schem.ensure_engine = MagicMock()

            with patch.object(gc, "schematic_engine", MagicMock()):
                schem.load_json(struct_json, "oki_casio_mips3_proc", "block")
                self.assertEqual(schem._pending_load, (struct_json, "oki_casio_mips3_proc", "block"))
                schem.fast_view.load_json.assert_not_called()

                with patch.object(gc.QTimer, "singleShot", side_effect=lambda _ms, fn: fn()):
                    schem._on_engine_load_finished(True)
                schem.fast_view.load_json.assert_called_once_with(struct_json, "oki_casio_mips3_proc", "block")
                schem.fast_view.fit_in_view.assert_called_once()


class TestPass6CGuiSnapshotFallback(unittest.TestCase):
    def test_capture_agent_snapshot_screen_grab_fallback_and_no_crash_without_def(self):
        os.environ["SILIS_HEADLESS_TEST"] = "1"
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PyQt6.QtCore import QPoint
        from PyQt6.QtGui import QImage, QColor, QPixmap, QGuiApplication
        from PyQt6.QtWidgets import QApplication
        from silis import SilisIDE
        from core.mcp.registry import SilisMCPContext

        global _KEEP_QAPP_6C
        _KEEP_QAPP_6C = QApplication.instance() or QApplication([])

        # 1. Screen-grab fallback when widget.grab() returns blank
        blank_img = QImage(100, 100, QImage.Format.Format_ARGB32)
        blank_img.fill(QColor(0, 0, 0))
        nonblank_img = QImage(100, 100, QImage.Format.Format_ARGB32)
        nonblank_img.fill(QColor(0, 0, 0))
        nonblank_img.setPixelColor(50, 50, QColor(255, 128, 0))

        target_w = MagicMock()
        target_w.core = None
        target_w._load_worker = None
        target_w._worker = None
        target_w.findChildren.return_value = []
        target_w.findChild.return_value = None
        target_w.grab.return_value = QPixmap.fromImage(blank_img)
        target_w.width.return_value = 100
        target_w.height.return_value = 100
        target_w.mapTo.return_value = QPoint(0, 0)
        target_w.mapToGlobal.return_value = QPoint(0, 0)
        top_win = MagicMock()
        top_win.winId.return_value = 12345
        target_w.window.return_value = top_win

        fake_screen = MagicMock()
        fake_screen.grabWindow.return_value = QPixmap.fromImage(nonblank_img)

        fake_ide = SimpleNamespace(
            _agent_view_state={"world": 0, "subview": "waveform"},
            stack=MagicMock(),
            tab_compile=MagicMock(),
            tab_waves=target_w,
            project_config={},
            cwd=None,
            _mcp_context=None,
        )
        fake_ide.stack.currentIndex.return_value = 0
        fake_ide.stack.currentWidget.return_value = target_w

        with patch.object(QGuiApplication, "primaryScreen", return_value=fake_screen):
            snap = SilisIDE.capture_agent_snapshot(fake_ide, view="waveform")
        self.assertIsNotNone(snap)
        self.assertIn("data_b64", snap)
        self.assertTrue(fake_screen.grabWindow.called)

        # 2. _t_get_gui_snapshot does NOT crash when no DEF/floorplan exists
        with tempfile.TemporaryDirectory() as tmp:
            ctx = SilisMCPContext(ide=None)
            ctx.ide = SimpleNamespace(capture_agent_snapshot=lambda **_kw: None, _agent_view_state={"world": 0, "subview": "schematic"})
            ctx._run_gui = lambda fn, wait=False: fn()
            ctx._project = SimpleNamespace(root_dir=tmp, top_module="alu_top", get_def=lambda: os.path.join(tmp, "results", "none.def"))
            ctx._pipeline = MagicMock()
            res = ctx._t_get_gui_snapshot({"view": "schematic"})
            text_blk = next(c["text"] for c in res["__mcp_content__"] if c["type"] == "text")
            parsed = json.loads(text_blk)
            self.assertFalse(parsed["snapshot_available"])
            self.assertEqual(parsed["capture_mode"], "unavailable")


if __name__ == "__main__":
    unittest.main()
