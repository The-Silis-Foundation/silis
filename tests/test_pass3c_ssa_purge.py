import json
import os
import sys
import tempfile
import unittest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
SILIS_DIR = os.path.join(REPO_ROOT, "silis")
if SILIS_DIR not in sys.path:
    sys.path.insert(0, SILIS_DIR)
if os.path.join(SILIS_DIR, "core") not in sys.path:
    sys.path.insert(0, os.path.join(SILIS_DIR, "core"))


class TestPass3CSSAPurge(unittest.TestCase):
    """Verify Pass 3C SSA-only first-boot, PDKSelector, LVSEngine macro resolution, and 5-PDK manifest parity."""

    def test_01_setup_wizard_ssa_only_first_boot(self):
        from core import setup_wizard

        orig_home = os.environ.get("SILIS_HOME")
        try:
            for pdk_id in ("gf180mcuD", "asap7"):
                with tempfile.TemporaryDirectory(prefix=f"silis_3c_{pdk_id}_") as td:
                    os.environ["SILIS_HOME"] = td
                    self.assertTrue(setup_wizard.is_first_boot_needed())

                    os.makedirs(os.path.join(td, "pdks", pdk_id), exist_ok=True)
                    with open(os.path.join(td, "pdks", pdk_id, "dummy.lef"), "w") as f:
                        f.write("VERSION 5.8 ;\n")
                    with open(os.path.join(td, ".initialized"), "w") as f:
                        f.write("SILIS_INITIALIZED=1\n")

                    self.assertFalse(
                        setup_wizard.is_first_boot_needed(),
                        f"Expected first_boot_needed=False when {pdk_id} is installed without sky130A/volare",
                    )
        finally:
            if orig_home is None:
                os.environ.pop("SILIS_HOME", None)
            else:
                os.environ["SILIS_HOME"] = orig_home

    def test_02_pdk_selector_non_blocking_ssa_controls(self):
        from PyQt6.QtWidgets import QApplication
        from core.pdkmanagers.pdk.manager import PDKManager, PDKSelector

        app = QApplication.instance() or QApplication([])
        self.assertIsNotNone(app)
        mgr = PDKManager()
        dlg = PDKSelector(mgr)
        self.assertTrue(hasattr(dlg, "btn_sync_catalog"))
        self.assertTrue(hasattr(dlg, "btn_install_pdk"))
        self.assertTrue(hasattr(dlg, "btn_verify_pdk"))
        self.assertTrue(hasattr(dlg, "trigger_sync_catalog"))
        self.assertTrue(hasattr(dlg, "trigger_install_pdk"))
        self.assertTrue(hasattr(dlg, "trigger_verify_pdk"))
        dlg.close()

    def test_03_lvs_engine_resolves_project_hard_macros(self):
        from core.lvs.lvs_engine import LVSEngine

        with tempfile.TemporaryDirectory(prefix="silis_3c_lvs_") as td:
            os.makedirs(os.path.join(td, "source"), exist_ok=True)
            os.makedirs(os.path.join(td, "netlist"), exist_ok=True)
            os.makedirs(os.path.join(td, "results"), exist_ok=True)
            with open(os.path.join(td, "silis.silisproj"), "w") as f:
                json.dump({"name": "lvs_m", "top_module": "top", "pdk": "sky130A", "macros": ["my_sram_macro"]}, f)
            open(os.path.join(td, "source", "my_sram_macro.lef"), "w").write("MACRO my_sram_macro\nEND my_sram_macro\n")
            open(os.path.join(td, "source", "my_sram_macro.gds"), "wb").write(b"GDSDUMMY")
            open(os.path.join(td, "netlist", "top_netlist.v"), "w").write(
                "module top(input clk, output q);\n"
                "  my_sram_macro u_mem(.CLK(clk), .Q(q));\n"
                "endmodule\n"
            )
            eng = LVSEngine(td, top_module="top", pdk="sky130A")
            self.assertTrue(any("my_sram_macro.lef" in p for p in eng.pdk_paths.get("macro_lefs", [])))
            self.assertTrue(any("my_sram_macro.gds" in p for p in eng.pdk_paths.get("macro_gds", [])))
            sp_path = eng.convert_verilog_to_spice()
            sp_txt = open(sp_path).read()
            self.assertIn("X u_mem", sp_txt.replace("Xu_mem", "X u_mem"))
            self.assertIn(".subckt my_sram_macro", sp_txt)

    def test_04_ssa_pdks_parity_with_silis_pdk_configs(self):
        pdks = ("sky130A", "sky130B", "gf180mcuD", "asap7", "freepdk45")
        for pdk in pdks:
            bundled = os.path.join(SILIS_DIR, "assets", "ssa", "pdks", pdk, "config.json")
            upstream = os.path.join(REPO_ROOT, "silis-pdk-configs", "pdks", pdk, "config.json")
            self.assertTrue(os.path.isfile(bundled), f"Missing bundled manifest: {bundled}")
            self.assertTrue(os.path.isfile(upstream), f"Missing upstream manifest: {upstream}")
            with open(bundled, "r") as fb, open(upstream, "r") as fu:
                self.assertEqual(json.load(fb), json.load(fu), f"Manifest mismatch for {pdk}")

    def test_05_fill_widest_first_and_nonverbose_check(self):
        from types import SimpleNamespace
        from unittest import mock
        from core.sdk.pipeline import Pipeline

        with tempfile.TemporaryDirectory(prefix="silis_fill_unit_") as td:
            os.makedirs(os.path.join(td, "results"), exist_ok=True)
            open(os.path.join(td, "results", "temp.def"), "w").write("DESIGN top ;\nEND DESIGN\n")
            captured = {}

            class _FakeRunner:
                _design_loaded = True

                def run_step(self, step_name, tcl_arg=None):
                    captured["step"] = step_name
                    captured["tcl"] = tcl_arg
                    return True

            class _FakePipe(Pipeline):
                def __init__(self):
                    self.project = SimpleNamespace(
                        pdk="sky130A",
                        results_dir=os.path.join(td, "results"),
                        get_floorplan=lambda: SimpleNamespace(core_width=100.0, core_height=100.0, die_width=140.0, die_height=140.0),
                    )
                    self.runner = _FakeRunner()

                def process_events(self):
                    pass

            p = _FakePipe()
            self.assertTrue(p.fill())

            tcl = captured["tcl"]
            self.assertIn("catch { check_placement }", tcl)
            self.assertNotIn("check_placement -verbose", tcl)
            m_line = next(l for l in tcl.splitlines() if l.startswith("set fill_masters "))
            masters = m_line.split('"')[1].split()
            self.assertEqual(masters, [
                "sky130_fd_sc_hd__decap_12",
                "sky130_fd_sc_hd__decap_8",
                "sky130_fd_sc_hd__decap_6",
                "sky130_fd_sc_hd__decap_4",
                "sky130_fd_sc_hd__decap_3",
                "sky130_fd_sc_hd__fill_8",
                "sky130_fd_sc_hd__fill_4",
                "sky130_fd_sc_hd__fill_2",
                "sky130_fd_sc_hd__fill_1",
            ])

            # Large sparse die (>250k sites) restricts to >=4 width masters
            open(os.path.join(td, "results", "temp.def"), "w").write("DESIGN top ;\nEND DESIGN\n")
            p.project.get_floorplan = lambda: SimpleNamespace(core_width=2600.0, core_height=2600.0, die_width=3100.0, die_height=3100.0)
            self.assertTrue(p.fill())
            m_line2 = next(l for l in captured["tcl"].splitlines() if l.startswith("set fill_masters "))
            self.assertEqual(m_line2.split('"')[1].split(), [
                "sky130_fd_sc_hd__decap_12",
                "sky130_fd_sc_hd__decap_8",
                "sky130_fd_sc_hd__decap_6",
                "sky130_fd_sc_hd__decap_4",
                "sky130_fd_sc_hd__fill_8",
                "sky130_fd_sc_hd__fill_4",
            ])


if __name__ == "__main__":
    unittest.main()
