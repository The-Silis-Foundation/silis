import os
import sys
import tempfile
import unittest
from types import SimpleNamespace

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)
SILIS_DIR = os.path.join(REPO_ROOT, "silis")
if SILIS_DIR not in sys.path:
    sys.path.insert(0, SILIS_DIR)


class TestPass3FSiliconGuards(unittest.TestCase):
    def test_01_cts_and_pat_include_io_pad_bridge_and_propagated_clock(self):
        from silis.core.sdk.pipeline import Pipeline

        with tempfile.TemporaryDirectory() as td:
            res_dir = os.path.join(td, "results")
            nl_dir = os.path.join(td, "netlist")
            os.makedirs(res_dir, exist_ok=True)
            os.makedirs(nl_dir, exist_ok=True)
            open(os.path.join(res_dir, "temp.def"), "w").write("DESIGN top ;\nEND DESIGN\n")

            p = object.__new__(Pipeline)
            p.project = SimpleNamespace(
                root_dir=td,
                results_dir=res_dir,
                netlist_dir=nl_dir,
                top_module="top",
                pdk="sky130A",
            )
            p._load_fps_power_spec = lambda: {}
            p._build_global_connect_tcl = lambda _gc: []
            p._cross_verify_step = lambda *_a, **_kw: None
            p.process_events = lambda: None
            captured = {}
            p.runner = SimpleNamespace(
                _design_loaded=True,
                run_step=lambda step, tcl_arg=None: captured.update({"step": step, "tcl": tcl_arg}) or True,
            )

            self.assertTrue(p.cts())
            self.assertEqual(captured["step"], "cts")
            self.assertIn("create_generated_clock", captured["tcl"])
            self.assertIn("set_propagated_clock [all_clocks]", captured["tcl"])

        with open(os.path.join(SILIS_DIR, "core", "backendflow", "flow", "backendflow.py"), "r", encoding="utf-8") as f:
            bf_src = f.read()
        self.assertIn("_build_io_pad_clock_guard_tcl", bf_src)
        self.assertIn("set_propagated_clock [all_clocks]", bf_src)

    def test_02_level_shifter_unithd_master_and_inset_placement(self):
        import json
        from silis.core.pdkmanagers.pdk.manager import SSAForge
        from silis.core.sdk.pipeline import Pipeline

        with open(os.path.join(SILIS_DIR, "assets", "ssa", "pdks", "sky130A", "config.json"), "r", encoding="utf-8") as f:
            sky_cfg = json.load(f)
        ls_cfg = sky_cfg["ssa"]["level_shifters"]
        self.assertEqual(ls_cfg.get("site_name"), "unithd")
        for m in (ls_cfg.get("masters") or {}).values():
            self.assertNotIn("unithvdbl", m)
            self.assertNotIn("_hvl__", m)
            self.assertIn("sky130_fd_sc_hd__lpflow_lsbuf_", m)

        pc_ls = SSAForge.get_power_cell_config("sky130A").get("level_shifters", {})
        self.assertIn("sky130_fd_sc_hd__lpflow_lsbuf_", pc_ls.get("default", ""))

        tcl_lines = Pipeline._build_level_shifter_tcl({
            "pdk_name": "sky130A",
            "ls_rules": [{"source": "PD_ALU", "target": "PD_TOP"}],
            "active_pds": [{"name": "PD_ALU", "box": [100.0, 100.0, 300.0, 300.0], "elements": ["u_alu"], "primary_power_net": "VDD_ALU"}],
            "ls_spec": {},
        })
        tcl_txt = "\n".join(tcl_lines)
        self.assertIn("array unset _row_sites", tcl_txt)
        self.assertIn("_in_margin_x", tcl_txt)
        self.assertIn("_in_margin_y", tcl_txt)
        self.assertIn("addInst $_ls_inst", tcl_txt)

        tcl_lines = Pipeline._build_level_shifter_tcl({
            "pdk_name": "sky130A",
            "ls_rules": [{"source": "PD_ALU", "target": "PD_TOP"}],
            "active_pds": [{"name": "PD_ALU", "box": [100.0, 100.0, 300.0, 300.0], "elements": ["u_alu"], "primary_power_net": "VDD_ALU"}],
            "ls_spec": {},
        })
        tcl_txt = "\n".join(tcl_lines)
        self.assertIn("array unset _row_sites", tcl_txt)
        self.assertIn("_in_margin_x", tcl_txt)
        self.assertIn("_in_margin_y", tcl_txt)
        self.assertIn("addInst $_ls_inst", tcl_txt)

    def test_03_antenna_signoff_and_gate_single_source_of_truth(self):
        from silis.core.sdk.exceptions import AntennaViolationError
        from silis.core.sdk.introspection import PhysicalDesignIntrospector
        from silis.core.sdk.pipeline import Pipeline
        from silis.core.sdk.report import AntennaSignoffReport

        with tempfile.TemporaryDirectory() as td:
            rep_dir = os.path.join(td, "reports")
            os.makedirs(rep_dir, exist_ok=True)
            rpt_path = os.path.join(rep_dir, "antenna.rpt")

            proj = SimpleNamespace(
                root_dir=td,
                reports_dir=rep_dir,
                get_netlist=lambda: None,
                get_def=lambda: None,
                get_gds=lambda: None,
                get_drc_report=lambda: None,
                get_signoff_report=lambda: None,
                get_dft_report=lambda: None,
                get_lvs_report=lambda: None,
                get_gls_report=lambda: None,
                get_antenna_report=lambda: AntennaSignoffReport.load(rpt_path, "top"),
            )
            p = object.__new__(Pipeline)
            p.project = proj
            p.process_events = lambda: None
            p.runner = SimpleNamespace(run_step=lambda *_a, **_kw: True)
            intro = PhysicalDesignIntrospector(p)

            # Dirty antenna report -> signoff("antenna") raises AND gate reports FAIL
            with open(rpt_path, "w") as f:
                f.write("Net: net_bad\n  Pin: u1/A\n    met2  ratio 450.0 > 400.0 (VIOLATION)\n")
            with self.assertRaises(AntennaViolationError):
                p.signoff("antenna")
            gate_dirty = intro.inspect_signoff_gate()
            self.assertEqual(gate_dirty["gates"]["ANTENNA"]["status"], "FAIL")

            # Clean antenna report -> signoff("antenna") returns clean AND gate reports PASS
            with open(rpt_path, "w") as f:
                f.write("Antenna check complete: 0 antenna violations found.\n")
            rep_clean = p.signoff("antenna")
            self.assertTrue(rep_clean.is_clean)
            gate_clean = intro.inspect_signoff_gate()
            self.assertEqual(gate_clean["gates"]["ANTENNA"]["status"], "PASS")


if __name__ == "__main__":
    unittest.main()
