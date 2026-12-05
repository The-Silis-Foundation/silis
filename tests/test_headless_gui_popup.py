#!/usr/bin/env python3
"""
test_headless_gui_popup.py
Headless offscreen verification of the native Qt6 2-Tab Synthesis & DFT confirmation popup in silis.py.
"""

import os
import sys
import unittest

os.environ["QT_QPA_PLATFORM"] = "offscreen"
os.environ["SILIS_HEADLESS_TEST"] = "1"

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
SILIS_REPO = os.path.dirname(TESTS_DIR)
if SILIS_REPO not in sys.path:
    sys.path.insert(0, SILIS_REPO)
if os.path.join(SILIS_REPO, "core") not in sys.path:
    sys.path.insert(0, os.path.join(SILIS_REPO, "core"))

from PyQt6.QtCore import Qt, QCoreApplication
from PyQt6.QtWidgets import (
    QApplication, QDialog, QTabWidget, QGroupBox, QCheckBox,
    QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox
)

class TestHeadlessGUIPopup(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([sys.argv[0], "-platform", "offscreen"])

    def test_synthesis_confirm_dialog_structure_and_mutation(self):
        """Directly tests SynthesisConfirmDialog class in offscreen mode."""
        try:
            from silis import SynthesisConfirmDialog
        except ImportError:
            import importlib.util
            silis_py = os.path.join(SILIS_REPO, "silis.py")
            spec = importlib.util.spec_from_file_location("silis_entry", silis_py)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            SynthesisConfirmDialog = getattr(mod, "SynthesisConfirmDialog")

        sample_ys = "read_liberty -lib sky130.lib\nsynth -top sram_soc_top\nwrite_verilog netlist.v"
        dlg = SynthesisConfirmDialog(None, ys_script=sample_ys, init_dft=False, theme_name="Catppuccin Mocha")

        # 1. Verify window properties
        self.assertEqual(dlg.windowTitle(), "Confirm Synthesis Script & Flow Configuration")
        self.assertGreaterEqual(dlg.width(), 800)
        self.assertGreaterEqual(dlg.height(), 500)

        # 2. Verify Tab Structure
        tabs = dlg.findChild(QTabWidget)
        self.assertIsNotNone(tabs, "QTabWidget must exist in SynthesisConfirmDialog")
        self.assertEqual(tabs.count(), 2)
        self.assertEqual(tabs.tabText(0), "Synthesis Script (Yosys RTL)")
        self.assertEqual(tabs.tabText(1), "DFT & Testability Architecture")

        # Verify Tab 1 editor text
        self.assertEqual(dlg.get_synthesis_script().strip(), sample_ys.strip())

        # 3. Verify Tab 2 (DFT Architecture) Widgets
        tabs.setCurrentIndex(1)
        QCoreApplication.processEvents()

        group_boxes = dlg.findChildren(QGroupBox)
        group_titles = [g.title() for g in group_boxes]
        self.assertIn("Scan Architecture & Primary Controls", group_titles)
        self.assertIn("On-Chip Compression (EDT) & Spatial Compactor", group_titles)
        self.assertIn("Memory BIST & BIRA Self-Repair", group_titles)
        self.assertIn("IEEE 1149.1 JTAG TAP & Boundary Scan", group_titles)
        self.assertIn("At-Speed Delay Testing (LOC / LOS)", group_titles)

        # 4. Initial state assertions
        init_cfg = dlg.get_dft_config()
        self.assertFalse(init_cfg["enabled"])
        self.assertFalse(init_cfg["compression"])
        self.assertFalse(init_cfg["mbist"])
        self.assertFalse(init_cfg["jtag"])
        self.assertFalse(init_cfg["at_speed"])

        # 5. Mutate controls
        dlg.chk_dft_en.setChecked(True)
        dlg.in_sin.setText("test_si")
        dlg.in_sout.setText("test_so")
        dlg.in_sen.setText("test_se")

        dlg.chk_comp_en.setChecked(True)
        dlg.spin_comp_ratio.setValue(80)
        dlg.spin_ext_ch.setValue(6)
        dlg.spin_int_ch.setValue(192)

        dlg.chk_mbist_en.setChecked(True)
        dlg.cmb_march.setCurrentText("MARCH SS")
        dlg.chk_bira.setChecked(True)

        dlg.chk_jtag_en.setChecked(True)
        dlg.in_idcode.setText("0xCAFE0001")
        dlg.cmb_ir_len.setCurrentText("8 bits")
        dlg.chk_bsdl.setChecked(True)

        dlg.chk_at_speed.setChecked(True)
        dlg.cmb_launch.setCurrentText("Launch-off-Shift (LOS)")
        dlg.spin_slack.setValue(0.450)

        QCoreApplication.processEvents()

        # 6. Read back mutated configuration
        cfg = dlg.get_dft_config()
        self.assertTrue(cfg["enabled"])
        self.assertEqual(cfg["scan_in"], "test_si")
        self.assertEqual(cfg["scan_out"], "test_so")
        self.assertEqual(cfg["scan_en"], "test_se")

        self.assertTrue(cfg["compression"])
        self.assertEqual(cfg["compression_ratio"], 80)
        self.assertEqual(cfg["external_channels"], 6)
        self.assertEqual(cfg["internal_chains"], 192)

        self.assertTrue(cfg["mbist"])
        self.assertEqual(cfg["march_algorithm"], "MARCH_SS")
        self.assertTrue(cfg["enable_bira"])

        self.assertTrue(cfg["jtag"])
        self.assertEqual(cfg["device_id"], "0xCAFE0001")
        self.assertEqual(cfg["ir_length"], 8)
        self.assertTrue(cfg["export_bsdl"])

        self.assertTrue(cfg["at_speed"])
        self.assertEqual(cfg["launch_mode"], "LOS")
        self.assertAlmostEqual(cfg["slack_cutoff_ns"], 0.450, places=3)

        dlg.accept()
        self.assertEqual(dlg.result(), QDialog.DialogCode.Accepted)
        print("  [PASS] SynthesisConfirmDialog headless GUI verification completed successfully.")

if __name__ == "__main__":
    unittest.main()
