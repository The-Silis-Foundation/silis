"""
Pass 9 verification suite (pure-Python, laptop-safe, <15s).
Covers:
1. _discover_latest_schematic() skips reports/*_floorplan_save.json and non-Yosys JSONs without 'modules',
   returning None so LOAD_SCHEMATIC invokes generate_schematic(), while accepting valid Yosys build/structural_*.json.
2. SchematicTab.load_from_path() rejects invalid JSON (missing 'modules') and falls back to invoke_engine().
3. SharedWebEngineManager.attach_to() / SignalPeeker.ensure_viewer() + _send_vcd_to_webview() resolves a non-None
   view on both first attach and repeated re-attach (same parent) instead of hitting DEFERRED (no WebEngine view).
"""

import json
import os
import queue
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

_SILIS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _SILIS_DIR not in sys.path:
    sys.path.insert(0, _SILIS_DIR)


class TestPass9SchematicValidation(unittest.TestCase):
    def test_discover_skips_floorplan_json_and_accepts_yosys_structural_json(self):
        from silis import SilisIDE
        from core.schematicviewer.graphiccanvas import SchematicTab

        with tempfile.TemporaryDirectory() as tmp:
            rep_dir = os.path.join(tmp, "reports")
            build_dir = os.path.join(tmp, "build")
            os.makedirs(rep_dir, exist_ok=True)
            os.makedirs(build_dir, exist_ok=True)

            fp_save = os.path.join(rep_dir, "oki_casio_mips3_proc_floorplan_save.json")
            with open(fp_save, "w", encoding="utf-8") as f:
                json.dump({"die_width": 1000.0, "macros": []}, f)

            # Without build/structural_*.json, _discover_latest_schematic MUST return None
            self.assertIsNone(SilisIDE._discover_latest_schematic(SimpleNamespace(), tmp, "oki_casio_mips3_proc"))

            # process_queue.LOAD_SCHEMATIC with None falls back to generate_schematic()
            fake_ide = SimpleNamespace(
                cwd=tmp,
                project_config={"top_module": "oki_casio_mips3_proc"},
                queue=queue.Queue(),
                switch_world=MagicMock(),
                generate_schematic=MagicMock(),
                act_view_schematic=MagicMock(),
            )
            fake_ide.queue.put(("LOAD_SCHEMATIC", None))
            SilisIDE.process_queue(fake_ide)
            fake_ide.generate_schematic.assert_called_once()

            # SchematicTab.load_from_path with floorplan JSON falls back to invoke_engine()
            tab = SchematicTab.__new__(SchematicTab)
            tab.invoke_engine = MagicMock()
            tab.view = MagicMock()
            tab.load_from_path(fp_save, "oki_casio_mips3_proc", "block")
            tab.invoke_engine.assert_called_once_with("oki_casio_mips3_proc", "block")

            # Valid Yosys build/structural_<top>.json is accepted
            struct_json = os.path.join(build_dir, "structural_oki_casio_mips3_proc.json")
            with open(struct_json, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "creator": "Yosys 0.40",
                        "modules": {"oki_casio_mips3_proc": {"ports": {}, "cells": {}}},
                    },
                    f,
                )
            self.assertEqual(
                SilisIDE._discover_latest_schematic(SimpleNamespace(), tmp, "oki_casio_mips3_proc"),
                struct_json,
            )


class TestPass9SignalPeekerWebEngineAttach(unittest.TestCase):
    def test_ensure_viewer_and_send_vcd_resolve_view_on_first_and_repeat_attach(self):
        from core.gui_shared_webengine import SharedWebEngineManager
        from core.signalpeeker.code import SignalPeeker

        with tempfile.TemporaryDirectory() as tmp:
            vcd_p = os.path.join(tmp, "wave.vcd")
            with open(vcd_p, "w", encoding="utf-8") as f:
                f.write("$timescale 1ns $end\n$scope module top $end\n$var wire 1 ! clk $end\n$upscope $end\n$enddefinitions $end\n#0\n")

            fake_view = MagicMock()
            fake_view.parentWidget.return_value = None
            fake_view.isVisible.return_value = False
            mgr = SharedWebEngineManager()

            wc = MagicMock()
            with patch.object(mgr, "get_view", return_value=fake_view):
                v1 = mgr.attach_to(wc, "rohd_wave_viewer")
                self.assertIs(v1, fake_view)
                # Simulate already attached to wc on second call
                fake_view.parentWidget.return_value = wc
                fake_view.isVisible.return_value = True
                v2 = mgr.attach_to(wc, "rohd_wave_viewer")
                self.assertIs(v2, fake_view)

            sp = SignalPeeker.__new__(SignalPeeker)
            sp.ide = SimpleNamespace(log_system=MagicMock())
            sp.web_container = wc
            sp._server = MagicMock()
            sp._server.get_url.return_value = "http://127.0.0.1:9999/"
            sp._is_initialized = False
            sp._page_loaded = True
            sp._pending_vcd_path = None
            sp._js_retry_count = 0
            sp._vcd_tracker = None
            sp.add_signal_by_name = MagicMock()

            with patch("core.signalpeeker.code.SharedWebEngineManager.get_instance", return_value=mgr), \
                 patch.object(mgr, "get_view", return_value=fake_view):
                sp._send_vcd_to_webview(vcd_p)
                self.assertIs(sp.web_view, fake_view)
                self.assertTrue(fake_view.page.return_value.runJavaScript.called)


if __name__ == "__main__":
    unittest.main()
