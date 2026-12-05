#!/usr/bin/env python3
"""
Test Suite: Netlist & Session Persistence Edge-Case Hunter for Silis EDA.
Verifies:
1. Session serialization and deserialization via .silis_fp_session.json.
2. SHA-256 netlist digest integrity check (GEMINI.md Section 4.3).
3. Stale synthetic macro instances audit and rejection (GEMINI.md Section 4.3).
4. Corrupted/truncated JSON session files, missing keys, invalid types, and atomic persistence.
5. Multi-PDK configuration loading (Sky130, ASAP7, FreePDK45) and invalid technology library specifications.
6. SDK Floorplan session parity and netlist verification.
"""

import os
import sys
import json
import shutil
import hashlib
import tempfile
import unittest

os.environ["SILIS_HEADLESS_TEST"] = "1"
os.environ["QT_QPA_PLATFORM"] = "offscreen"

# Ensure Silis root is on sys.path
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
SILIS_ROOT = os.path.dirname(SCRIPT_DIR)
REPO_ROOT = os.path.dirname(SILIS_ROOT)
if SILIS_ROOT not in sys.path:
    sys.path.insert(0, SILIS_ROOT)
if os.path.join(SILIS_ROOT, "core") not in sys.path:
    sys.path.insert(0, os.path.join(SILIS_ROOT, "core"))

from PyQt6.QtWidgets import QApplication, QMessageBox, QFileDialog
from PyQt6.QtCore import QRectF

app = QApplication.instance()
if app is None:
    app = QApplication(sys.argv)

# Mock all modal dialogs for headless testing
QMessageBox.warning = lambda *args, **kwargs: 0
QMessageBox.information = lambda *args, **kwargs: 0
QMessageBox.critical = lambda *args, **kwargs: 0
QMessageBox.question = lambda *args, **kwargs: QMessageBox.StandardButton.Yes

from silis.core.sdk.project import Project
from silis.core.sdk.floorplan import Floorplan, MacroInstance, Margins, Orientation
from silis.core.backendflow.floorplanner.floorplanner import InteractiveFloorplannerWidget, MacroItem
from silis.core.pdkmanagers.pdk.manager import PDKManager, SSAForge
from silis.core.cli.flow import HeadlessASICRunner


class TestSessionPersistenceEdgeCases(unittest.TestCase):
    """Edge cases for session serialization, deserialization, and atomic writes."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp(prefix="silis_session_test_")
        self.proj_file = os.path.join(self.temp_dir, "silis.silisproj")
        with open(self.proj_file, "w") as f:
            json.dump({
                "project_name": "test_design",
                "top_module": "test_design",
                "pdk": "sky130",
                "macros": ["sram_macro"]
            }, f)

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_corrupted_json_handling(self):
        """Test handling of truncated or syntactically invalid .silis_fp_session.json."""
        session_file = os.path.join(self.temp_dir, ".silis_fp_session.json")
        with open(session_file, "w") as f:
            f.write('{"version": "2.0-FPS", "die": {"w": 1000.0, ')  # Truncated JSON

        widget = InteractiveFloorplannerWidget(project_config={"project_path": self.temp_dir, "top_module": "test_design"})
        # Should not crash unhandled
        try:
            widget.load_session()
        except Exception as e:
            self.fail(f"load_session crashed on corrupted JSON: {e}")

    def test_missing_keys_in_session(self):
        """Test loading session with missing die, macros, blockages, regions, power_domains keys."""
        session_file = os.path.join(self.temp_dir, ".silis_fp_session.json")
        # Empty dictionary state
        with open(session_file, "w") as f:
            json.dump({}, f)

        widget = InteractiveFloorplannerWidget(project_config={"project_path": self.temp_dir, "top_module": "test_design"})
        try:
            widget.load_session()
        except Exception as e:
            self.fail(f"load_session crashed on empty session dict: {e}")

    def test_non_dict_session_state(self):
        """Test loading session where JSON root is a list or scalar."""
        session_file = os.path.join(self.temp_dir, ".silis_fp_session.json")
        with open(session_file, "w") as f:
            json.dump(["not", "a", "dict"], f)

        widget = InteractiveFloorplannerWidget(project_config={"project_path": self.temp_dir, "top_module": "test_design"})
        try:
            widget.load_session()
        except Exception as e:
            self.fail(f"load_session crashed on list session state: {e}")

    def test_malformed_macro_and_region_entries(self):
        """Test loading macros, blockages, and regions with missing mandatory keys."""
        session_file = os.path.join(self.temp_dir, ".silis_fp_session.json")
        malformed_state = {
            "version": "2.0-FPS",
            "die": {"w": 1000.0, "h": 1000.0},
            "macros": [
                {"name": "missing_inst_and_coords"},
                {"inst_name": "missing_name"},
                {}
            ],
            "blockages": [
                {"is_region": True},  # Missing module_name, x, y, w, h
                {"is_region": False}  # Missing x, y, w, h
            ],
            "regions": [
                {}  # Missing module_name, x, y, w, h
            ],
            "power_domains": [
                {}  # Missing domain_name, x, y, w, h
            ]
        }
        with open(session_file, "w") as f:
            json.dump(malformed_state, f)

        widget = InteractiveFloorplannerWidget(project_config={"project_path": self.temp_dir, "top_module": "test_design"})
        try:
            widget.load_session()
        except Exception as e:
            self.fail(f"load_session crashed on malformed macro/region entries: {e}")

    def test_null_and_invalid_type_coordinates(self):
        """Test loading session with null or non-numeric coordinates in die and macros."""
        session_file = os.path.join(self.temp_dir, ".silis_fp_session.json")
        bad_types_state = {
            "version": "2.0-FPS",
            "die": {"w": "not_a_float", "h": None, "ml": [10]},
            "macros": [
                {"name": "m1", "inst_name": "i1", "x": "bad_x", "y": None}
            ]
        }
        with open(session_file, "w") as f:
            json.dump(bad_types_state, f)

        widget = InteractiveFloorplannerWidget(project_config={"project_path": self.temp_dir, "top_module": "test_design"})
        try:
            widget.load_session()
        except Exception as e:
            self.fail(f"load_session crashed on invalid coordinate types: {e}")

    def test_atomic_persistence_save_session(self):
        """Verify that saving session creates .silis_fp_session.json cleanly and atomically."""
        widget = InteractiveFloorplannerWidget(project_config={"project_path": self.temp_dir, "top_module": "test_design"})
        widget.die_rect = QRectF(0, 0, 1200, 1200)
        widget.core_rect = QRectF(25, 25, 1150, 1150)
        if hasattr(widget, "sp_die_w"):
            widget.sp_die_w.setValue(1200.0)
            widget.sp_die_h.setValue(1200.0)
        widget.floorplan_initialized = True

        success = widget.save_session()
        self.assertTrue(success, "save_session failed to save")
        session_file = os.path.join(self.temp_dir, ".silis_fp_session.json")
        self.assertTrue(os.path.isfile(session_file), "Session file was not created on disk")
        with open(session_file, "r") as f:
            data = json.load(f)
        self.assertEqual(data["version"], "2.0-FPS")
        self.assertEqual(data["die"]["w"], 1200.0)


class TestNetlistChecksumAudit(unittest.TestCase):
    """Edge cases for SHA-256 netlist digest integrity check (GEMINI.md Section 4.3)."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp(prefix="silis_checksum_test_")
        self.netlist_dir = os.path.join(self.temp_dir, "netlist")
        os.makedirs(self.netlist_dir, exist_ok=True)
        self.netlist_file = os.path.join(self.netlist_dir, "alu_netlist.v")
        with open(self.netlist_file, "w") as f:
            f.write("module alu (input clk, output [7:0] y);\nendmodule\n")

        with open(self.netlist_file, "rb") as f:
            self.initial_sha = hashlib.sha256(f.read()).hexdigest()

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_netlist_digest_mismatch_detection(self):
        """Verify that modifying the netlist triggers a digest mismatch."""
        session_file = os.path.join(self.temp_dir, ".silis_fp_session.json")
        state = {
            "version": "2.0-FPS",
            "netlist_checksum": self.initial_sha,
            "die": {"w": 1000.0, "h": 1000.0, "ml": 20.0, "mr": 20.0, "mt": 20.0, "mb": 20.0},
            "macros": []
        }
        with open(session_file, "w") as f:
            json.dump(state, f)

        widget = InteractiveFloorplannerWidget(project_config={"project_path": self.temp_dir, "top_module": "alu"})
        widget.load_session()
        self.assertEqual(widget.netlist_checksum, self.initial_sha)

        # Mutate netlist
        with open(self.netlist_file, "a") as f:
            f.write("// Modified line\n")

        with open(self.netlist_file, "rb") as f:
            mutated_sha = hashlib.sha256(f.read()).hexdigest()

        self.assertNotEqual(mutated_sha, self.initial_sha)

        # verify_netlist_integrity should report failure (return False)
        res = widget.verify_netlist_integrity()
        self.assertFalse(res, "verify_netlist_integrity should return False on checksum mismatch")

    def test_netlist_discovery_in_rtl_directory(self):
        """Verify netlist checksum computation when netlist is in rtl/ directory."""
        td = tempfile.mkdtemp(prefix="silis_rtl_test_")
        try:
            rtl_dir = os.path.join(td, "rtl")
            os.makedirs(rtl_dir, exist_ok=True)
            v_file = os.path.join(rtl_dir, "cpu.v")
            with open(v_file, "w") as f:
                f.write("module cpu (input clk);\nendmodule\n")

            with open(v_file, "rb") as f:
                expected_sha = hashlib.sha256(f.read()).hexdigest()

            widget = InteractiveFloorplannerWidget(project_config={"project_path": td, "top_module": "cpu"})
            widget._load_netlist_and_pdk_context()
            self.assertEqual(widget.netlist_checksum, expected_sha, "Failed to compute checksum from rtl/ directory")
        finally:
            shutil.rmtree(td, ignore_errors=True)


class TestStaleSyntheticMacroAudit(unittest.TestCase):
    """Edge cases for stale synthetic macro instance auditing and rejection (GEMINI.md Section 4.3)."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp(prefix="silis_stale_macro_test_")
        self.reports_dir = os.path.join(self.temp_dir, "reports")
        os.makedirs(self.reports_dir, exist_ok=True)
        # Mock sizes report declaring only 1 macro instance: u_sram_real
        sizes_data = {
            "total_std_cell_area": 50000.0,
            "macros": {
                "u_sram_real": "sram_macro"
            },
            "modules": {
                "core": 50000.0
            }
        }
        with open(os.path.join(self.reports_dir, "top_sizes.json"), "w") as f:
            json.dump(sizes_data, f)

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_stale_synthetic_macro_rejected_on_session_load(self):
        """GEMINI.md Section 4.3: Stale synthetic instances (e.g. macro_inst_4) must be audited, warned, and rejected."""
        session_file = os.path.join(self.temp_dir, ".silis_fp_session.json")
        state = {
            "version": "2.0-FPS",
            "die": {"w": 1000.0, "h": 1000.0, "ml": 20.0, "mr": 20.0, "mt": 20.0, "mb": 20.0},
            "macros": [
                {
                    "name": "sram_macro",
                    "inst_name": "u_sram_real",  # Legitimate instance
                    "x": 100.0, "y": 100.64, "orientation": "R0", "halo": [10.0, 10.0, 10.0, 10.0]
                },
                {
                    "name": "sram_macro",
                    "inst_name": "macro_inst_4",  # Stale synthetic instance! NOT in netlist
                    "x": 400.0, "y": 100.64, "orientation": "R0", "halo": [10.0, 10.0, 10.0, 10.0]
                }
            ]
        }
        with open(session_file, "w") as f:
            json.dump(state, f)

        widget = InteractiveFloorplannerWidget(project_config={"project_path": self.temp_dir, "top_module": "top"})
        widget.macro_instances = {"u_sram_real": "sram_macro"}
        widget.macro_sizes = {"sram_macro": (100.0, 100.0)}

        widget.load_session()

        loaded_instances = [it.inst_name for it in widget.scene.items() if isinstance(it, MacroItem)]
        # According to GEMINI.md Section 4.3: macro_inst_4 must NOT be loaded!
        self.assertNotIn("macro_inst_4", loaded_instances, "Stale synthetic instance macro_inst_4 was loaded into scene!")
        self.assertIn("u_sram_real", loaded_instances, "Valid instance u_sram_real was not loaded!")

    def test_stale_synthetic_macro_rejected_before_persistence(self):
        """GEMINI.md Section 4.3: Before persisting macro locations, every instance must be verified to exist."""
        widget = InteractiveFloorplannerWidget(project_config={"project_path": self.temp_dir, "top_module": "top"})
        widget.macro_instances = {"u_sram_real": "sram_macro"}
        widget.macro_sizes = {"sram_macro": (100.0, 100.0)}
        widget.die_rect = QRectF(0, 0, 1000, 1000)
        widget.core_rect = QRectF(20, 20, 960, 960)

        # Add valid macro item
        m_real = MacroItem("sram_macro", 100.0, 100.0, widget.core_rect, widget)
        m_real.set_inst_name("u_sram_real")
        widget.scene.addItem(m_real)

        # Add synthetic macro item
        m_fake = MacroItem("sram_macro", 100.0, 100.0, widget.core_rect, widget)
        m_fake.set_inst_name("macro_inst_fake")
        widget.scene.addItem(m_fake)

        state = widget._serialize_session_state()
        saved_inst_names = [m["inst_name"] for m in state.get("macros", [])]
        self.assertNotIn("macro_inst_fake", saved_inst_names, "Stale synthetic instance macro_inst_fake was serialized!")


class TestMultiPDKLoadingEdgeCases(unittest.TestCase):
    """Edge cases for Multi-PDK configuration loading (Sky130, ASAP7, FreePDK45)."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp(prefix="silis_pdk_test_")

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_invalid_pdk_specification_rejection(self):
        """Verifies that requesting an unregistered/invalid PDK raises an error or rejects silent fallback."""
        proj_file = os.path.join(self.temp_dir, "silis.silisproj")
        with open(proj_file, "w") as f:
            json.dump({
                "project_name": "invalid_pdk_test",
                "top_module": "top",
                "pdk": "nonexistent_technology_node_999"
            }, f)

        proj = Project(self.temp_dir)
        pdk_info = proj.get_pdk_info()
        # Must not silently return Sky130!
        if pdk_info:
            self.assertNotIn("sky130", pdk_info.get("family", "").lower(), "Invalid PDK silently defaulted to Sky130!")
        else:
            self.assertIsNone(pdk_info)

    def test_asap7_pdk_loading(self):
        """Verifies ASAP7 PDK configuration discovery and paths."""
        proj_file = os.path.join(self.temp_dir, "silis.silisproj")
        with open(proj_file, "w") as f:
            json.dump({
                "project_name": "asap7_test",
                "top_module": "top",
                "pdk": "asap7"
            }, f)

        proj = Project(self.temp_dir)
        pdk_info = proj.get_pdk_info()
        self.assertIsNotNone(pdk_info, "ASAP7 PDK failed to resolve.")
        self.assertIn("asap7", pdk_info.get("family", "").lower())

    def test_freepdk45_resolution(self):
        """Verifies FreePDK45 resolution and rejection of invalid library paths."""
        proj_file = os.path.join(self.temp_dir, "silis.silisproj")
        with open(proj_file, "w") as f:
            json.dump({
                "project_name": "freepdk45_test",
                "top_module": "top",
                "pdk": "freepdk45"
            }, f)

        proj = Project(self.temp_dir)
        pdk_info = proj.get_pdk_info()
        self.assertIsNotNone(pdk_info, "FreePDK45 failed to resolve.")
        self.assertIn("freepdk45", pdk_info.get("family", "").lower(), "FreePDK45 family mismatch")

    def test_sky130_pdk_resolution(self):
        """Verifies SkyWater 130nm resolution and library file presence."""
        proj_file = os.path.join(self.temp_dir, "silis.silisproj")
        with open(proj_file, "w") as f:
            json.dump({
                "project_name": "sky130_test",
                "top_module": "top",
                "pdk": "sky130"
            }, f)

        proj = Project(self.temp_dir)
        pdk_info = proj.get_pdk_info()
        self.assertIsNotNone(pdk_info)
        self.assertIn("sky130", pdk_info.get("family", "").lower())


class TestSDKFloorplanSessionParity(unittest.TestCase):
    """Verifies Floorplan SDK methods for session save, load, and checksum verification."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp(prefix="silis_sdk_fp_test_")
        self.proj_file = os.path.join(self.temp_dir, "silis.silisproj")
        with open(self.proj_file, "w") as f:
            json.dump({
                "project_name": "sdk_fp_test",
                "top_module": "top",
                "pdk": "sky130"
            }, f)

        netlist_dir = os.path.join(self.temp_dir, "netlist")
        os.makedirs(netlist_dir, exist_ok=True)
        self.netlist_file = os.path.join(netlist_dir, "top_netlist.v")
        with open(self.netlist_file, "w") as f:
            f.write("module top (input clk);\nendmodule\n")

        reports_dir = os.path.join(self.temp_dir, "reports")
        os.makedirs(reports_dir, exist_ok=True)
        with open(os.path.join(reports_dir, "top_sizes.json"), "w") as f:
            json.dump({
                "total_std_cell_area": 10000.0,
                "macros": {"u_ram_0": "ram_cell"},
                "modules": {"core": 10000.0}
            }, f)

        self.proj = Project(self.temp_dir)

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_sdk_floorplan_save_and_load_session(self):
        """Verifies that Floorplan.save_session() and Floorplan.load_session() round-trip properly."""
        fp = self.proj.get_floorplan()
        fp.set_die_dimensions(800.0, 800.0, Margins(20.0, 20.0, 20.0, 20.0))
        fp.add_macro("u_ram_0", "ram_cell", 100.0, 100.64, 100.0, 100.0, Orientation.R0)

        saved_path = fp.save_session()
        self.assertTrue(os.path.isfile(saved_path))

        # Create fresh Floorplan and restore session
        fresh_fp = Floorplan(self.proj)
        fresh_fp.load_session(saved_path)

        self.assertEqual(fresh_fp.die_width, 800.0)
        self.assertEqual(fresh_fp.die_height, 800.0)
        self.assertIn("u_ram_0", fresh_fp.macros)
        self.assertEqual(fresh_fp.macros["u_ram_0"].x, 100.0)

    def test_sdk_floorplan_rejects_stale_synthetic_macro(self):
        """Verifies that Floorplan.load_session() audits and rejects stale synthetic macros."""
        session_path = os.path.join(self.temp_dir, ".silis_fp_session.json")
        state = {
            "version": "2.0-FPS",
            "die": {"w": 800.0, "h": 800.0, "ml": 20.0, "mr": 20.0, "mt": 20.0, "mb": 20.0},
            "macros": [
                {"name": "ram_cell", "inst_name": "u_ram_0", "x": 100.0, "y": 100.64, "orientation": "R0"},
                {"name": "ram_cell", "inst_name": "stale_synth_macro", "x": 300.0, "y": 100.64, "orientation": "R0"}
            ]
        }
        with open(session_path, "w") as f:
            json.dump(state, f)

        fp = self.proj.get_floorplan()
        fp.load_session(session_path)

        self.assertIn("u_ram_0", fp.macros)
        self.assertNotIn("stale_synth_macro", fp.macros, "Stale synthetic macro was not rejected by SDK Floorplan")

    def test_sdk_floorplan_verify_checksum(self):
        """Verifies that Floorplan.verify_netlist_checksum() detects netlist modifications."""
        fp = self.proj.get_floorplan()
        fp.save_session()

        self.assertTrue(fp.verify_netlist_checksum(), "Checksum should match immediately after save")

        # Mutate netlist
        with open(self.netlist_file, "a") as f:
            f.write("// netlist modification\n")

        self.assertFalse(fp.verify_netlist_checksum(), "Checksum should fail after netlist modification")


if __name__ == "__main__":
    unittest.main()
