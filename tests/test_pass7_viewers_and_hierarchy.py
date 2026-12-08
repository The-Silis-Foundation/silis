"""
Pass 7 verification suite (pure-Python, laptop-safe, <15s).
Covers:
1. SignalPeeker default signal selector picks only clk/rst + shallow top-level DUT ports (<= 10, never 154+ internals)
   and flushes _pending_vcd_path via JS readiness polling even when _page_loaded is False.
2. route_agent_context(0, "", artifact_path=".../build/structural_foo.json") routes to load_and_show_schematic()
   instead of open_file_in_editor().
3. Block-mode Yosys script generation uses hierarchical RTL commands without flatten/abc/techmap/fsm/memory_map.
4. Unprefixed results/floorplan.def / results/routed.def discovery and pending layer_panel flush on World 1 switch.
"""

import json
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

_SILIS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _SILIS_DIR not in sys.path:
    sys.path.insert(0, _SILIS_DIR)


class TestPass7WaveformTopPortsAndPolling(unittest.TestCase):
    def test_extract_default_vcd_signals_caps_at_shallow_dut_ports(self):
        from core.signalpeeker.code import _extract_default_vcd_signals

        with tempfile.TemporaryDirectory() as tmp:
            vcd_p = os.path.join(tmp, "deep.vcd")
            lines = [
                "$timescale 1ns $end",
                "$scope module tb_top $end",
                "$var wire 1 ! clk $end",
                "$var wire 1 \" rst_n $end",
                "$scope module dut $end",
                "$var wire 32 # instr_i [31:0] $end",
                "$var wire 32 $ data_o [31:0] $end",
                "$var wire 1 % valid_o $end",
                "$scope module u_alu $end",
            ]
            # Add 160 deep internal submodule signals that MUST NOT be auto-selected
            for idx in range(160):
                lines.append(f"$var wire 32 s{idx} internal_wire_{idx} [31:0] $end")
            lines.extend([
                "$upscope $end",
                "$upscope $end",
                "$upscope $end",
                "$enddefinitions $end",
                "#0",
            ])
            with open(vcd_p, "w", encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n")

            sigs = _extract_default_vcd_signals(vcd_p, limit=8)
            self.assertLessEqual(len(sigs), 8)
            self.assertIn("tb_top.clk", sigs)
            self.assertIn("tb_top.rst_n", sigs)
            self.assertIn("tb_top.dut.instr_i", sigs)
            self.assertFalse(any("internal_wire_" in s for s in sigs))

    def test_send_vcd_polls_js_readiness_even_without_load_finished(self):
        os.environ["SILIS_HEADLESS_TEST"] = "1"
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PyQt6.QtWidgets import QApplication
        from core.signalpeeker.code import SignalPeeker

        global _KEEP_QAPP_7
        _KEEP_QAPP_7 = QApplication.instance() or QApplication([])

        with tempfile.TemporaryDirectory() as tmp:
            vcd_p = os.path.join(tmp, "sim.vcd")
            with open(vcd_p, "w", encoding="utf-8") as f:
                f.write("$timescale 1ns $end\n$scope module top $end\n$var wire 1 ! clk $end\n$upscope $end\n$enddefinitions $end\n#0\n")

            class _FakePage:
                def __init__(self):
                    self.calls = []
                    self.ready = False

                def runJavaScript(self, script, cb=None):
                    self.calls.append(script)
                    if cb is not None:
                        cb(self.ready)

            fake_page = _FakePage()
            fake_view = SimpleNamespace(page=lambda: fake_page)
            fake_mgr = MagicMock()
            fake_mgr.attach_to.return_value = fake_view
            fake_mgr.get_view.return_value = fake_view

            sp = SignalPeeker.__new__(SignalPeeker)
            sp.ide = SimpleNamespace(log_system=MagicMock())
            sp.web_container = MagicMock()
            sp.current_vcd_path = vcd_p
            sp._page_loaded = False  # Simulates SharedWebEngineManager already loaded earlier
            sp._pending_vcd_path = None
            sp._js_retry_count = 0
            sp._vcd_tracker = None
            sp.add_signal_by_name = MagicMock()

            with patch("core.signalpeeker.code.SharedWebEngineManager.get_instance", return_value=fake_mgr), \
                 patch("core.signalpeeker.code.QTimer.singleShot") as mock_timer:
                # 1. JS not ready yet -> schedules retry instead of silently dropping
                sp._send_vcd_to_webview(vcd_p)
                self.assertEqual(sp._pending_vcd_path, vcd_p)
                self.assertTrue(mock_timer.called)

                # 2. JS becomes ready -> flushes VCD and adds default signals without loadFinished
                fake_page.ready = True
                sp._send_vcd_to_webview(vcd_p)
                self.assertTrue(sp._page_loaded)
                self.assertIsNone(sp._pending_vcd_path)
                self.assertTrue(any("window.loadVcdContent" in c for c in fake_page.calls))
                sp.add_signal_by_name.assert_any_call("top.clk")


class TestPass7SchematicRoutingAndHierarchy(unittest.TestCase):
    def test_structural_json_never_opens_in_monaco_editor(self):
        from silis import SilisIDE

        with tempfile.TemporaryDirectory() as tmp:
            bdir = os.path.join(tmp, "build")
            os.makedirs(bdir, exist_ok=True)
            sjson = os.path.join(bdir, "structural_foo.json")
            with open(sjson, "w", encoding="utf-8") as f:
                json.dump({"modules": {"foo": {}}}, f)

            fake_ide = SimpleNamespace(
                stack=MagicMock(),
                btn_front=MagicMock(),
                btn_back=MagicMock(),
                load_and_show_schematic=MagicMock(),
                open_file_in_editor=MagicMock(),
                tab_compile=MagicMock(),
            )
            SilisIDE.route_agent_context(fake_ide, 0, "", artifact_path=sjson)
            fake_ide.load_and_show_schematic.assert_called_once_with(netlist_or_json_path=os.path.abspath(sjson))
            fake_ide.open_file_in_editor.assert_not_called()

    def test_block_yosys_script_is_hierarchical_without_flatten_or_abc(self):
        from core.schematicviewer.dotschemmaker import YosysStructuralWorker

        with tempfile.TemporaryDirectory() as tmp:
            rtl_f = os.path.join(tmp, "top.v")
            with open(rtl_f, "w", encoding="utf-8") as f:
                f.write("module top(input clk); endmodule\n")

            worker = YosysStructuralWorker(tmp, [rtl_f], "top", mode="block")
            fake_qproc = MagicMock()
            fake_qproc.exitCode.return_value = 1
            with patch("core.schematicviewer.dotschemmaker.QProcess", return_value=fake_qproc):
                worker.run()

            ys_path = os.path.join(tmp, "build", "temp_synth.ys")
            self.assertTrue(os.path.isfile(ys_path))
            with open(ys_path, "r", encoding="utf-8") as f:
                ys = f.read()
            self.assertIn("hierarchy -check -top top", ys)
            self.assertIn("proc\n", ys)
            self.assertIn("opt_clean", ys)
            for forbidden in ("flatten", "techmap", "abc", "memory_map", "prep "):
                self.assertNotIn(forbidden, ys)


class TestPass7BackendLayerViewerAutoLoad(unittest.TestCase):
    def test_unprefixed_def_discovery_and_world1_pending_flush(self):
        from silis import SilisIDE

        with tempfile.TemporaryDirectory() as tmp:
            res_dir = os.path.join(tmp, "results")
            os.makedirs(res_dir, exist_ok=True)
            fp_def = os.path.join(res_dir, "floorplan.def")
            with open(fp_def, "w", encoding="utf-8") as f:
                f.write("DESIGN oki_casio_mips3_proc ;\nEND DESIGN\n")

            bw = SimpleNamespace(
                fast_peeker=MagicMock(),
                layer_panel=MagicMock(),
                force_refresh_view=MagicMock(),
            )
            bw.layer_panel.isVisible.return_value = False

            fake_ide = SimpleNamespace(
                cwd=tmp,
                project_config={"top_module": "oki_casio_mips3_proc"},
                backend_widget=bw,
                stack=MagicMock(),
                btn_front=MagicMock(),
                btn_back=MagicMock(),
                _agent_view_state={"world": 0},
            )

            # On open_project (in World 0), layer_panel is hidden -> fast_peeker loads and _pending_layer_def is queued
            SilisIDE.refresh_layout_viewers(fake_ide)
            bw.fast_peeker.load_def_file.assert_called_once_with(fp_def)
            self.assertIsNotNone(getattr(bw, "_pending_layer_def", None))

            # Switching to World 1 with visible layer_panel flushes _pending_layer_def immediately
            bw.layer_panel.isVisible.return_value = True
            SilisIDE.switch_world(fake_ide, 1)
            bw.layer_panel.load_def_async.assert_called_once_with(fp_def)
            self.assertIsNone(bw._pending_layer_def)


class TestPass7UnifiedQueueAndSharedWebEngine(unittest.TestCase):
    def test_queue_dispatch_load_waves_load_schematic_and_open_report(self):
        import queue as _q
        from silis import SilisIDE

        with tempfile.TemporaryDirectory() as tmp:
            bdir = os.path.join(tmp, "build")
            os.makedirs(bdir, exist_ok=True)
            vcd_p = os.path.join(tmp, "sim.vcd")
            with open(vcd_p, "w", encoding="utf-8") as f:
                f.write("$timescale 1ns $end\n#0\n")
            sjson = os.path.join(bdir, "structural_top.json")
            with open(sjson, "w", encoding="utf-8") as f:
                json.dump({"creator": "Yosys", "modules": {"top": {"ports": {}, "cells": {}, "attributes": {"top": "00000000000000000000000000000001"}}}}, f)
            rpt_p = os.path.join(tmp, "verification_report.md")
            with open(rpt_p, "w", encoding="utf-8") as f:
                f.write("# Report\n")

            qt = MagicMock()
            qt.isActive.return_value = True
            wave_w = MagicMock()
            wave_w.current_vcd_path = None
            schem_w = MagicMock()
            schem_w.view._resolve_top_module_from_json.return_value = "top"
            right_split = MagicMock()
            right_split.sizes.return_value = [800, 0]
            top_work_split = MagicMock()
            top_work_split.sizes.return_value = [1000, 0]
            tc = SimpleNamespace(
                wave_view=wave_w,
                schem_view=schem_w,
                bottom_tabs=MagicMock(),
                right_split=right_split,
                top_work_split=top_work_split,
                show_schematic=MagicMock(),
            )
            fake_ide = SimpleNamespace(
                cwd=tmp,
                project_config={"top_module": "top"},
                queue=_q.Queue(),
                queue_timer=qt,
                tab_compile=tc,
                tab_waves=wave_w,
                tab_schem=schem_w,
                act_view_waveform=MagicMock(),
                act_view_schematic=MagicMock(),
                switch_world=MagicMock(),
                open_file_in_editor=MagicMock(),
            )
            fake_ide._discover_latest_waveform = lambda r: vcd_p
            fake_ide._discover_latest_schematic = lambda r, m: sjson

            # Enqueue via canonical loaders
            SilisIDE.load_and_show_waveform(fake_ide, vcd_p)
            SilisIDE.load_and_show_schematic(fake_ide, sjson)
            fake_ide.queue.put(("OPEN_REPORT", rpt_p))

            # Drain queue via process_queue
            SilisIDE.process_queue(fake_ide)
            wave_w.load_file.assert_called_once_with(os.path.abspath(vcd_p))
            schem_w.load_from_path.assert_called_once_with(sjson, "top", "block")
            fake_ide.open_file_in_editor.assert_called_once_with(rpt_p)

    def test_shared_webengine_does_not_detach_same_owner_and_md_uses_own_view(self):
        from core.gui_shared_webengine import SharedWebEngineManager
        from core.editor.editor import MonacoMarkdownPreviewTab
        import inspect

        # Markdown preview does NOT use SharedWebEngineManager
        src = inspect.getsource(MonacoMarkdownPreviewTab)
        self.assertNotIn("SharedWebEngineManager", src)

        # attach_to does not remove/re-add widget when parent == target_widget
        mgr = SharedWebEngineManager()
        target = MagicMock()
        fake_view = MagicMock()
        fake_view.parentWidget.return_value = target
        fake_view.isVisible.return_value = True
        with patch.object(mgr, "get_view", return_value=fake_view):
            out = mgr.attach_to(target, "rohd_wave_viewer")
        self.assertIs(out, fake_view)
        target.layout.return_value.removeWidget.assert_not_called()
        target.layout.return_value.addWidget.assert_not_called()


if __name__ == "__main__":
    unittest.main()
