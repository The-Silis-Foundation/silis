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

    def test_04_domain_pdn_extend_to_boundary_and_pad_continuity(self):
        from silis.core.sdk.def_inspector import DefInspector
        from silis.core.sdk.pipeline import Pipeline

        with tempfile.TemporaryDirectory() as td:
            p = object.__new__(Pipeline)
            p.project = SimpleNamespace(
                root_dir=td,
                results_dir=os.path.join(td, "results"),
                netlist_dir=os.path.join(td, "netlist"),
                power_dir=os.path.join(td, "power"),
                macros_dir=os.path.join(td, "macros"),
                top_module="top",
                pdk="sky130A",
                get_floorplan=lambda: SimpleNamespace(
                    die_width=1000.0,
                    die_height=1000.0,
                    core_width=600.0,
                    core_height=600.0,
                    get_macros=lambda: [],
                ),
            )
            p._spec_fps = {
                "floorplan": {"die_area": [0.0, 0.0, 1000.0, 1000.0], "core_area": [200.0, 200.0, 800.0, 800.0]},
                "iopins": {"mode": "core"},
                "pdn": {"enable_ring": True, "enable_trunks": True},
            }
            p._resolve_power_and_shifter_config = lambda: {
                "pdk_name": "sky130A",
                "regions": [{"name": "PD_ALU", "box": [250.0, 250.0, 550.0, 550.0], "elements": ["u_alu"]}],
                "active_pds": [
                    {
                        "name": "PD_ALU",
                        "box": [250.0, 250.0, 550.0, 550.0],
                        "elements": ["u_alu"],
                        "primary_power_net": "VDD_PD_ALU",
                    }
                ],
                "ls_rules": [],
                "iso_rules": [],
                "pdn_spec": {},
                "power_pads": [],
            }
            p._persist_fps_power_spec = lambda _res: None
            p._build_global_connect_tcl = lambda _res, force=True: []
            p._build_level_shifter_tcl = lambda _res: []
            p.project.get_netlist = lambda: None
            p.project.get_sdc = lambda: None
            p.project.get_upf = lambda: None
            pdn_tcl = p.render_fps_tcl()
            dom_lines = [ln for ln in pdn_tcl.splitlines() if "grid_pd_alu" in ln and "add_pdn_stripe" in ln and "VDD_PD_ALU" in ln]
            self.assertTrue(dom_lines)
            for ln in dom_lines:
                self.assertIn("-extend_to_boundary", ln)
                self.assertNotIn("-extend_to_core_ring", ln)

            # DefInspector domain-aware pad check: connected pad_vccd_alu on VDD_PD_ALU vs disconnected pad_vccd_disp
            insp = object.__new__(DefInspector)
            insp.def_path = os.path.join(td, "results", "temp.def")
            insp.pwr_master_rx = "vccd"
            insp.gnd_master_rx = "vssd"
            insp.switch_master = ""
            insp.tap_master_rx = ""
            insp.top_layer = "met5"
            insp.die_area_um = (0.0, 0.0, 1000.0, 1000.0)
            insp.macros = []
            insp.regions = {
                "PD_ALU": {"type": "FENCE", "boxes": [(250.0, 250.0, 550.0, 550.0)]},
                "PD_DISP": {"type": "FENCE", "boxes": [(600.0, 250.0, 800.0, 550.0)]},
            }
            _insts = [
                {"name": "pad_vccd_alu", "master": "sky130_ef_io__vccd_hvc_pad", "type": "PAD", "x1": 100.0, "y1": 10.0, "x2": 150.0, "y2": 80.0},
                {"name": "pad_vccd_disp", "master": "sky130_ef_io__vccd_hvc_pad", "type": "PAD", "x1": 200.0, "y1": 10.0, "x2": 250.0, "y2": 80.0},
            ]
            insp.get_placed_instances = lambda filter_macros=False: _insts
            _s_nets = {
                "VDD_PD_ALU": [
                    {"layer": "met4", "shape": "STRIPE", "is_via": False, "box": (110.0, 20.0, 140.0, 90.0)},
                    {"layer": "met4", "shape": "RING", "is_via": False, "box": (250.0, 250.0, 550.0, 550.0)},
                ],
                "VDD_PD_DISP": [
                    {"layer": "met4", "shape": "RING", "is_via": False, "box": (600.0, 250.0, 800.0, 550.0)},
                ],
            }
            insp.get_special_nets_geometry = lambda: _s_nets
            insp.parse_upf = lambda _p: {"domains": {"PD_ALU": {}, "PD_DISP": {}}, "level_shifters": [], "isolations": []}
            res = insp.check_pdn_continuity_and_domains()
            self.assertEqual(res["pad_continuity"]["connected_pads"], 1)
            unconn = res["pad_continuity"]["unconnected_pads"]
            self.assertEqual(len(unconn), 1)
            self.assertEqual(unconn[0]["pad_name"], "pad_vccd_disp")
            self.assertEqual(unconn[0]["target_net"], "VDD_PD_DISP")

    def test_05_readme_no_volare_or_cloudflare(self):
        with open(os.path.join(SILIS_DIR, "README.md"), "r", encoding="utf-8") as f:
            txt = f.read().lower()
        for banned in ("volare", "cloudflared", "trycloudflare"):
            self.assertNotIn(banned, txt)
        self.assertIn("ssaforge", txt)
        self.assertIn("tailscale funnel", txt)


if __name__ == "__main__":
    unittest.main()
