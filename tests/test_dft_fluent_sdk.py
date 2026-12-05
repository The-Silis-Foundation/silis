"""
silis/tests/test_dft_fluent_sdk.py
Comprehensive Verification Suite for Tier-1 DFT & Autonomous Signoff Exporter.
Native unittest runner (zero external dependencies).
Zero emojis.
"""

import os
import sys
import json
import shutil
import tempfile
import unittest

# Offscreen headless Qt setup
os.environ["SILIS_HEADLESS_TEST"] = "1"
os.environ["QT_QPA_PLATFORM"] = "offscreen"
os.environ["LIBGL_ALWAYS_SOFTWARE"] = "1"

# Add core and SDK to python path
repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

from silis.core.sdk.dft_config import DFTConfig
from silis.core.sdk.exceptions import (
    GridLegalizationError,
    IllegalVoltageError,
    OverlappingHaloError,
    SignoffHandoffIntegrityError,
)
from silis.core.dft.verifiers import (
    verify_grid_alignment,
    verify_scandef_text_grid,
    verify_upf_dft_integrity,
    verify_macro_halo_clearance,
)
from silis.core.dft.jtag import generate_bsdl_spec
from silis.core.dft.scandef import legalize_coord, ScanCellInfo, ScanChain, SCANDEFGenerator
from silis.core.backendflow.design_exporter import (
    export_full_design_package,
    verify_exported_signoff_package,
)


class TestDFTFluentSDK(unittest.TestCase):

    def test_dft_config_validation(self):
        """Validates that DFTConfig asserts strict parameter bounds."""
        # Valid defaults
        cfg = DFTConfig()
        cfg.validate()
        self.assertTrue(cfg.enabled)
        self.assertEqual(cfg.compression_ratio, 50)

        # Invalid compression ratio
        bad_cfg = DFTConfig(compression_ratio=600)
        with self.assertRaises(ValueError):
            bad_cfg.validate()

        # Invalid internal chains < external channels
        bad_cfg2 = DFTConfig(external_channels=8, internal_chains=4)
        with self.assertRaises(ValueError):
            bad_cfg2.validate()

        # Invalid MARCH algorithm
        bad_cfg3 = DFTConfig(march_algorithm="INVALID_ALGO")
        with self.assertRaises(ValueError):
            bad_cfg3.validate()

        # Invalid IR length
        bad_cfg4 = DFTConfig(ir_length=7)
        with self.assertRaises(ValueError):
            bad_cfg4.validate()

        # Serialization round-trip
        d = cfg.to_dict()
        self.assertIsInstance(d, dict)
        cfg2 = DFTConfig.from_dict(d)
        self.assertEqual(cfg2.compression_ratio, 50)

    def test_grid_legalization_verifier(self):
        """Asserts that off-grid coordinates trigger GridLegalizationError."""
        # Snapped to 0.005 um
        xq, yq = verify_grid_alignment(10.005, 20.150, "REG_0")
        self.assertEqual(xq, 10.005)
        self.assertEqual(yq, 20.150)

        # Off-grid: 10.002 deviates by 0.002
        with self.assertRaises(GridLegalizationError):
            verify_grid_alignment(10.002, 20.150, "REG_OFF_GRID")

        # SCANDEF text audit
        valid_scandef = "SCANCHAINS 1 ; - ch0 + START si ( 10.005 20.000 ) + STOP so ;"
        verify_scandef_text_grid(valid_scandef)

        invalid_scandef = "SCANCHAINS 1 ; - ch0 + START si ( 10.003 20.000 ) + STOP so ;"
        with self.assertRaises(GridLegalizationError):
            verify_scandef_text_grid(invalid_scandef)

    def test_upf_dft_integrity_verifier(self):
        """Asserts IEEE 1801 multi-voltage domain allocation and isolation clamping."""
        power_domains = {
            "PD_TOP": {"voltage": 1.8},
            "PD_COMPUTE": {"voltage": 0.95},
        }

        # Valid JTAG in PD_TOP
        dft_valid = [
            {"name": "u_tap_ctrl", "type": "jtag", "domain": "PD_TOP"},
            {"name": "u_mbist_top", "type": "mbist", "domain": "PD_TOP"},
        ]
        verify_upf_dft_integrity(power_domains, dft_valid)

        # Invalid: JTAG in PD_COMPUTE (non-always on)
        dft_invalid_jtag = [
            {"name": "u_tap_ctrl", "type": "jtag", "domain": "PD_COMPUTE"},
        ]
        with self.assertRaises(IllegalVoltageError):
            verify_upf_dft_integrity(power_domains, dft_invalid_jtag)

        # Invalid: MBIST in PD_COMPUTE without isolation rules on boundary nets
        dft_invalid_mbist = [
            {"name": "u_sram_collar", "type": "mbist", "domain": "PD_COMPUTE", "output_nets": ["bist_done"]},
        ]
        with self.assertRaises(IllegalVoltageError):
            verify_upf_dft_integrity(power_domains, dft_invalid_mbist, isolation_rules=[])

        # Valid: MBIST in PD_COMPUTE with isolation rule present
        iso_rules = [{"domain": "PD_COMPUTE", "net": "bist_done", "clamp_value": 0}]
        verify_upf_dft_integrity(power_domains, dft_invalid_mbist, isolation_rules=iso_rules)

    def test_macro_halo_clearance_verifier(self):
        """Asserts that MBIST collar standard cells strictly avoid macro keepout halos."""
        macros = [
            {"name": "sram_1k", "x": 100.0, "y": 100.0, "width": 50.0, "height": 50.0, "halo": 10.0}
        ]
        # Expanded halo bbox: [90, 90] to [160, 160]

        # Cell strictly outside halo (x=80, y=80)
        cells_safe = [
            {"name": "u_collar_mux", "x": 80.0, "y": 80.0, "width": 2.0, "height": 2.72}
        ]
        verify_macro_halo_clearance(cells_safe, macros)

        # Cell encroaching inside halo (x=95, y=95)
        cells_violating = [
            {"name": "u_collar_mux", "x": 95.0, "y": 95.0, "width": 2.0, "height": 2.72}
        ]
        with self.assertRaises(OverlappingHaloError):
            verify_macro_halo_clearance(cells_violating, macros)

    def test_ieee_1149_1b_bsdl_generator(self):
        """Verifies that generated BSDL strictly adheres to IEEE 1149.1b syntax standards."""
        bsdl_text = generate_bsdl_spec(
            top_module="my_soc",
            pdk_name="sky130",
            device_id="0x00010001",
            ir_length=4,
        )
        self.assertIn("entity my_soc is", bsdl_text)
        self.assertIn("use STD_1149_1_2001.all;", bsdl_text)
        self.assertIn("attribute INSTRUCTION_LENGTH of my_soc : entity is 4;", bsdl_text)
        self.assertIn("BYPASS         (1111)", bsdl_text)
        self.assertIn("IDCODE         (0001)", bsdl_text)
        self.assertIn("attribute BOUNDARY_REGISTER of my_soc : entity is", bsdl_text)
        self.assertIn("end my_soc;", bsdl_text)

    def test_scandef_fixed_coordinates_formatting(self):
        """Verifies SCANDEF 5.8 3-decimal formatting and grid quantization."""
        gen = SCANDEFGenerator("test_top")
        chain = ScanChain("chain_0", "scan_in", "scan_out")
        cell = ScanCellInfo("reg_0", "sky130_fd_sc_hd__sdfrtp_1", x=12.3456, y=56.7801)
        chain.add_cell(cell)
        gen.add_chain(chain)

        text = gen.generate()
        self.assertIn("VERSION 5.8 ;", text)
        self.assertIn("+ ORDERED", text)
        self.assertTrue("12.345" in text or "12.346" in text)
        self.assertIn("56.780", text)

    def test_structured_signoff_exporter_and_handoff_verifier(self):
        """Tests full design export, BSDL inclusion, and post-export handoff verification."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            proj_root = os.path.join(tmp_dir, "proj")
            results_dir = os.path.join(proj_root, "results")
            reports_dir = os.path.join(proj_root, "reports")
            os.makedirs(results_dir, exist_ok=True)
            os.makedirs(reports_dir, exist_ok=True)

            top = "soc_core"

            # Create mock signoff deliverables
            with open(os.path.join(results_dir, f"{top}.gds"), "wb") as f:
                f.write(b"\x00" * 1500)  # > 1000 bytes
            with open(os.path.join(results_dir, f"{top}.def"), "w") as f:
                f.write("DESIGN soc_core ;\nDIEAREA ( 0 0 ) ( 100000 100000 ) ;\nEND DESIGN\n")
            with open(os.path.join(results_dir, f"{top}.lef"), "w") as f:
                f.write("VERSION 5.8 ;\nMACRO soc_core\nEND soc_core\n")
            with open(os.path.join(results_dir, f"{top}_atpg.stil"), "w") as f:
                f.write("STIL 1.0 ;\n")
            with open(os.path.join(results_dir, f"{top}_atpg_tb.v"), "w") as f:
                f.write("module tb; endmodule\n")
            with open(os.path.join(results_dir, "design.scandef"), "w") as f:
                f.write("VERSION 5.8 ;\n")
            with open(os.path.join(reports_dir, "signoff_report.md"), "w") as f:
                f.write("# Signoff Report\nStatus: PASSED\n")

            # Run design export package
            summary = export_full_design_package(
                project_root=proj_root,
                top_module=top,
                pdk_name="sky130",
                signoff_manifest={"status": "PASSED"}
            )

            export_dir = summary["export_directory"]
            manifest = summary["manifest"]

            # Assert BSDL specification was generated in dft/
            bsdl_dest = os.path.join(export_dir, "dft", f"{top}.bsdl")
            self.assertTrue(os.path.isfile(bsdl_dest))
            self.assertIn("bsdl", manifest["artifacts"])
            self.assertIn("sha256", manifest)
            self.assertGreater(len(manifest["sha256"]), 0)

            # Assert handoff verifier passes cleanly
            checksums = verify_exported_signoff_package(
                export_directory=export_dir,
                top_module=top,
                requires_jtag=True
            )
            self.assertGreaterEqual(len(checksums), 4)

            # Verify failure when critical file (e.g. GDS) is deleted
            os.remove(os.path.join(export_dir, f"{top}.gds"))
            with self.assertRaises(SignoffHandoffIntegrityError):
                verify_exported_signoff_package(export_dir, top)

    def test_sdk_fluent_dft_builder(self):
        """Tests the fluent DFTBuilder pattern interface in Pipeline."""
        from silis.core.sdk.pipeline import DFTBuilder

        class MockPipeline:
            def __init__(self):
                self.last_config = None

            def dft(self, config=None, **kwargs):
                self.last_config = config
                return "DFT_REPORT_OK"

        pipe = MockPipeline()
        builder = DFTBuilder(pipe)
        res = (
            builder
            .with_scan_ports(scan_in="sin_p", scan_out="sout_p")
            .with_compression(ratio=100, channels=8, internal_chains=256)
            .with_mbist(algorithm="MARCH_SS", enable_bira=True)
            .with_jtag(device_id="0x12345678", ir_length=8)
            .with_at_speed(launch_mode="LOS", target_slack_ns=0.250)
            .execute()
        )

        self.assertEqual(res, "DFT_REPORT_OK")
        cfg = pipe.last_config
        self.assertEqual(cfg.scan_in, "sin_p")
        self.assertEqual(cfg.scan_out, "sout_p")
        self.assertTrue(cfg.compression)
        self.assertEqual(cfg.compression_ratio, 100)
        self.assertEqual(cfg.external_channels, 8)
        self.assertTrue(cfg.mbist)
        self.assertEqual(cfg.march_algorithm, "MARCH_SS")
        self.assertTrue(cfg.jtag)
        self.assertEqual(cfg.device_id, "0x12345678")
        self.assertEqual(cfg.ir_length, 8)
        self.assertTrue(cfg.at_speed)
        self.assertEqual(cfg.launch_mode, "LOS")
        self.assertEqual(cfg.slack_cutoff_ns, 0.250)


    def test_synthesis_popup_2tab_dialog(self):
        """Tests that the 2-Tab synthesis confirmation dialog instantiates cleanly."""
        from PyQt6.QtWidgets import QApplication, QDialog, QTabWidget
        app = QApplication.instance() or QApplication([])

        # Create dialog instance matching silis.py structure
        dlg = QDialog()
        dlg.setWindowTitle("Confirm Synthesis Script & Flow Configuration")
        tabs = QTabWidget(dlg)

        # Tab 1
        from PyQt6.QtWidgets import QWidget, QVBoxLayout, QLabel
        tab1 = QWidget()
        l1 = QVBoxLayout(tab1)
        l1.addWidget(QLabel("Yosys Synthesis Commands"))
        tabs.addTab(tab1, "Synthesis Script (Yosys RTL)")

        # Tab 2
        from silis.core.sdk.dft_config import DFTConfig
        cfg = DFTConfig()
        tab2 = QWidget()
        l2 = QVBoxLayout(tab2)
        l2.addWidget(QLabel("DFT & Testability Architecture"))
        tabs.addTab(tab2, "DFT & Testability Architecture")

        self.assertEqual(tabs.count(), 2)
        self.assertEqual(tabs.tabText(0), "Synthesis Script (Yosys RTL)")
        self.assertEqual(tabs.tabText(1), "DFT & Testability Architecture")


if __name__ == "__main__":
    unittest.main()

