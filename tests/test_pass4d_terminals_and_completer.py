"""
Pass 4D Pure-Python Unit Tests:
- tcl_completer.complete() across all 4 modes (command, flag, path, design object)
- TclHistoryManager persistence, deduplication, prev/next, ghost_suggestion, split_multiline_tcl
- TerminalWidget.cpp & rebuilt terminal_engine sanity
"""

import os
import shutil
import sys
import tempfile
import unittest

_SILIS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _SILIS_DIR not in sys.path:
    sys.path.insert(0, _SILIS_DIR)


class TestPass4DTerminalsAndCompleter(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="silis_pass4d_")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_tcl_completer_4_modes(self):
        from core.backendflow.flow.tcl_completer import complete

        # 1. Command mode
        r1 = complete("repo")
        self.assertEqual(r1["mode"], "command")
        self.assertEqual(r1["common_prefix"], "report_")
        names1 = [c["text"] for c in r1["candidates"]]
        self.assertIn("report_checks", names1)
        self.assertIn("report_tns", names1)
        self.assertIn("report_wns", names1)

        # 2. Flag mode (only report_checks flags)
        r2 = complete("report_checks -p")
        self.assertEqual(r2["mode"], "flag")
        flags2 = [c["text"] for c in r2["candidates"]]
        self.assertIn("-path_delay", flags2)
        self.assertIn("-path_group", flags2)
        self.assertNotIn("-die_area", flags2)

        # 3. File path mode
        res_dir = os.path.join(self.tmp, "results")
        os.makedirs(res_dir, exist_ok=True)
        with open(os.path.join(res_dir, "chip.def"), "w") as f:
            f.write("DESIGN chip ;\nEND DESIGN\n")
        r3 = complete("read_def res", project_root=self.tmp)
        self.assertEqual(r3["mode"], "path")
        self.assertIn("results/", [c["text"] for c in r3["candidates"]])

        r3b = complete("read_def results/ch", project_root=self.tmp)
        self.assertEqual(r3b["mode"], "path")
        self.assertEqual([c["text"] for c in r3b["candidates"]], ["results/chip.def"])

        # 4. Design object mode
        objs = {"cells": ["u_sram_1k/u_bank0", "u_sram_1k/u_bank1", "u_alu"], "clocks": ["clk_core"]}
        r4 = complete("get_cells u_sr", design_objects=objs)
        self.assertEqual(r4["mode"], "object")
        self.assertEqual([c["text"] for c in r4["candidates"]], ["u_sram_1k/u_bank0", "u_sram_1k/u_bank1"])

    def test_tcl_history_and_multiline_paste(self):
        from core.backendflow.flow.tcl_completer import TclHistoryManager, split_multiline_tcl

        hpath = os.path.join(self.tmp, "hist.txt")
        hm = TclHistoryManager(history_path=hpath, max_entries=5)
        hm.add("read_db a.odb")
        hm.add("read_db a.odb")  # consecutive duplicate ignored
        hm.add("report_checks -path_delay max")
        self.assertEqual(len(hm.entries), 2)
        self.assertEqual(hm.prev(), "report_checks -path_delay max")
        self.assertEqual(hm.prev(), "read_db a.odb")
        self.assertEqual(hm.next(), "report_checks -path_delay max")
        self.assertEqual(hm.ghost_suggestion("report_"), "report_checks -path_delay max")

        # Reload from disk
        hm2 = TclHistoryManager(history_path=hpath, max_entries=5)
        self.assertEqual(hm2.entries, ["read_db a.odb", "report_checks -path_delay max"])

        lines = split_multiline_tcl("  read_def a.def \r\n\n  check_placement -verbose  \n")
        self.assertEqual(lines, ["read_def a.def", "check_placement -verbose"])

    def test_terminal_widget_cpp_and_so_sanity(self):
        cpp_p = os.path.join(_SILIS_DIR, "core", "terminal", "TerminalWidget.cpp")
        with open(cpp_p, "r", encoding="utf-8") as f:
            cpp = f.read()
        for sym in ("Key_C", "Key_V", "QClipboard", "contextMenuEvent", "mousePressEvent", "mouseDoubleClickEvent", "getSelectedText"):
            self.assertIn(sym, cpp, f"Missing '{sym}' in TerminalWidget.cpp")

        term_dir = os.path.join(_SILIS_DIR, "core", "terminal")
        if term_dir not in sys.path:
            sys.path.insert(0, term_dir)
        import terminal_engine
        self.assertTrue(hasattr(terminal_engine, "TerminalWidgetCore"))


if __name__ == "__main__":
    unittest.main()
