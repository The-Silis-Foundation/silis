#!/usr/bin/env python3
"""
test_multisession_lifecycle.py
End-to-End Multi-Session Physical Design Lifecycle & Persistence Suite for Silis EDA.
Verifies cold-restart state reconstruction, atomic persistence, SHA-256 netlist digests,
stale instance rejection, and multi-voltage power domain session persistence.
Zero emojis compliant.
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

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
SILIS_REPO = os.path.dirname(TESTS_DIR)
WORKSPACE_ROOT = os.path.dirname(SILIS_REPO)

for p in [SILIS_REPO, os.path.join(SILIS_REPO, "core"), WORKSPACE_ROOT]:
    if p not in sys.path:
        sys.path.insert(0, p)

import silis
from silis.core.sdk import (
    Project,
    SilisProject,
    Floorplan,
    MacroInstance,
    Margins,
    Orientation,
    Halo,
    legalize_coord,
    PowerNetwork,
    PowerDomain,
    IsolationRule,
    LevelShifterRule,
    PowerSwitch,
    OverlappingHaloError,
    DRCViolationError,
)
from silis.core.backendflow.floorplanner.floorplanner import InteractiveFloorplannerWidget

class TestMultisessionLifecycle(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.test_dir = tempfile.mkdtemp(prefix="silis_multisession_test_")
        cls.proj_dir = os.path.join(cls.test_dir, "test_lifecycle_proj")
        os.makedirs(os.path.join(cls.proj_dir, "source"), exist_ok=True)
        os.makedirs(os.path.join(cls.proj_dir, "netlist"), exist_ok=True)
        os.makedirs(os.path.join(cls.proj_dir, "results"), exist_ok=True)

        # Create genuine Verilog netlist
        cls.top_name = "soc_lifecycle_top"
        cls.netlist_path = os.path.join(cls.proj_dir, "netlist", f"{cls.top_name}_netlist.v")
        cls.verilog_src = """
module soc_lifecycle_top (
    input clk,
    input rst_n,
    output [7:0] out_data
);
    wire [7:0] mem_data;
    sky130_sram_1kbyte_1rw1r_32x256_8 u_mem_0 (
        .clk0(clk),
        .csb0(rst_n),
        .dout0(mem_data)
    );
    sky130_sram_1kbyte_1rw1r_32x256_8 u_mem_1 (
        .clk0(clk),
        .csb0(rst_n),
        .dout0(out_data)
    );
endmodule
"""
        with open(cls.netlist_path, "w") as f:
            f.write(cls.verilog_src.strip())

        with open(cls.netlist_path, "rb") as f:
            cls.expected_checksum = hashlib.sha256(f.read()).hexdigest()

        # Create project config
        cls.proj_cfg = {
            "name": "test_lifecycle_proj",
            "top_module": cls.top_name,
            "pdk": "sky130",
            "macros": ["sky130_sram_1kbyte_1rw1r_32x256_8"],
            "rtl_files": [f"netlist/{cls.top_name}_netlist.v"],
        }
        cls.proj_file = os.path.join(cls.proj_dir, "silis.silisproj")
        with open(cls.proj_file, "w") as f:
            json.dump(cls.proj_cfg, f, indent=2)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.test_dir, ignore_errors=True)

    def test_01_atomic_session_serialization_and_checksum(self):
        """Test atomic serialization of floorplan state with netlist checksum."""
        proj = SilisProject(self.proj_file)
        fp = Floorplan(project=proj)
        fp.set_die_dimensions(1200.0, 1200.0, margins=Margins(50.0, 50.0, 50.0, 50.0))
        m0 = fp.add_macro("u_mem_0", "sky130_sram_1kbyte_1rw1r_32x256_8", 100.0, 100.0, 200.0, 150.0, halo=Halo(10.0, 10.0, 10.0, 10.0))
        m1 = fp.add_macro("u_mem_1", "sky130_sram_1kbyte_1rw1r_32x256_8", 400.0, 100.0, 200.0, 150.0, halo=Halo(10.0, 10.0, 10.0, 10.0))

        session_path = os.path.join(self.proj_dir, ".silis_fp_session.json")
        saved_path = fp.save_session(session_path)

        self.assertTrue(os.path.isfile(session_path))
        with open(session_path, "r") as f:
            data = json.load(f)

        self.assertEqual(data.get("netlist_checksum"), self.expected_checksum)
        self.assertEqual(len(data.get("macros", [])), 2)
        self.assertEqual(data["die"]["w"], 1200.0)
        self.assertEqual(data["die"]["h"], 1200.0)

    def test_02_cold_restart_state_reconstruction(self):
        """Test deserializing session in cold environment without loss of precision."""
        proj = SilisProject(self.proj_file)
        session_path = os.path.join(self.proj_dir, ".silis_fp_session.json")
        fp_reloaded = Floorplan(project=proj)
        fp_reloaded.load_session(session_path)

        self.assertEqual(fp_reloaded.die_width, 1200.0)
        self.assertEqual(fp_reloaded.die_height, 1200.0)
        self.assertIn("u_mem_0", fp_reloaded.macros)
        self.assertIn("u_mem_1", fp_reloaded.macros)

        m0 = fp_reloaded.macros["u_mem_0"]
        self.assertEqual(m0.x, 100.0)
        self.assertEqual(m0.y, 100.64)  # site snapped (37 * 2.72)

    def test_03_netlist_mutation_detection_and_checksum_verification(self):
        """Test that modifying netlist triggers checksum mismatch alert."""
        proj = SilisProject(self.proj_file)
        fp = Floorplan(project=proj)
        session_path = os.path.join(self.proj_dir, ".silis_fp_session.json")
        fp.load_session(session_path)

        # Verify against intact netlist
        match = fp.verify_netlist_checksum()
        self.assertTrue(match)

        # Mutate netlist
        with open(self.netlist_path, "a") as f:
            f.write("\n// modified signal netlist\n")

        match_mutated = fp.verify_netlist_checksum()
        self.assertFalse(match_mutated)

        # Restore original netlist
        with open(self.netlist_path, "w") as f:
            f.write(self.verilog_src.strip())

    def test_04_stale_synthetic_macro_rejection_on_session_load(self):
        """Test that stale macro instances not present in netlist are rejected."""
        proj = SilisProject(self.proj_file)
        # Mock get_sizes on project to return only valid instances
        proj.get_sizes = lambda: {"macros": {"u_mem_0": {}, "u_mem_1": {}}}

        corrupted_session = os.path.join(self.proj_dir, "corrupted_session.json")
        with open(os.path.join(self.proj_dir, ".silis_fp_session.json"), "r") as f:
            sdata = json.load(f)

        # Inject stale phantom macro
        sdata["macros"].append({
            "name": "sky130_sram_1kbyte_1rw1r_32x256_8",
            "inst_name": "u_fake_phantom_macro",
            "x": 800.0,
            "y": 800.0,
            "orientation": "R0",
            "halo": [10, 10, 10, 10]
        })

        with open(corrupted_session, "w") as f:
            json.dump(sdata, f, indent=2)

        # Load session with project instance auditing
        fp = Floorplan(project=proj)
        fp.load_session(corrupted_session)

        # Phantom macro must be audited and rejected
        self.assertNotIn("u_fake_phantom_macro", fp.macros)
        self.assertIn("u_mem_0", fp.macros)
        self.assertIn("u_mem_1", fp.macros)

    def test_05_power_domain_multisession_lifecycle(self):
        """Test multi-voltage IEEE 1801 intent round-trip session persistence."""
        session_path = os.path.join(self.proj_dir, ".silis_fp_session.json")
        with open(session_path, "r") as f:
            sdata = json.load(f)

        sdata["power_domains"] = [
            {
                "domain_name": "PD_TOP",
                "voltage": 1.80,
                "domain_type": "Always-On",
                "elements": ["*"],
                "x": 50.0, "y": 54.4, "w": 1100.0, "h": 1090.72,
            },
            {
                "domain_name": "PD_CORE",
                "voltage": 0.95,
                "domain_type": "Internally Gated",
                "elements": ["u_mem_0"],
                "x": 80.0, "y": 81.6, "w": 300.0, "h": 299.2,
                "tapcell_type": "sky130_fd_sc_hd__tapvpwrvgnd_1"
            }
        ]

        with open(session_path, "w") as f:
            json.dump(sdata, f, indent=2)

        # Verify Project level power domain supply type update
        proj = SilisProject(self.proj_file)
        proj.set_power_domain_supply_type("PD_CORE", "Dedicated External Pad")

        with open(session_path, "r") as f:
            updated_data = json.load(f)

        core_entry = next(d for d in updated_data["power_domains"] if d["domain_name"] == "PD_CORE")
        self.assertEqual(core_entry["domain_type"], "Dedicated External Pad")

if __name__ == "__main__":
    unittest.main()
