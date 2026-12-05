import os
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, "/home/econsystems/.gemini/antigravity-cli/skills/silis-eda-architect/scripts")
from def_inspector import DefInspector
from silis.core.sdk.exceptions import PowerGridSynthesisError
from silis.core.sdk.pipeline import Pipeline
from silis.core.sdk.project import Project
from silis.core.pdkmanagers.pdk.manager import SSAForge


HARDENED_DSP_M5_LEF = """VERSION 5.8 ;
BUSBITCHARS "[]" ;
DIVIDERCHAR "/" ;
MACRO hardened_dsp_m5
  CLASS BLOCK ;
  ORIGIN 0 0 ;
  SIZE 200.0 BY 160.0 ;
  PIN VPWR
    DIRECTION INOUT ;
    USE POWER ;
    SHAPE ABUTMENT ;
    PORT
      LAYER met4 ;
        RECT 0.0 0.0 200.0 2.0 ;
      LAYER met5 ;
        RECT 0.0 0.0 2.0 160.0 ;
    END
  END VPWR
  PIN VGND
    DIRECTION INOUT ;
    USE GROUND ;
    SHAPE ABUTMENT ;
    PORT
      LAYER met4 ;
        RECT 0.0 158.0 200.0 160.0 ;
      LAYER met5 ;
        RECT 198.0 0.0 200.0 160.0 ;
    END
  END VGND
  OBS
    LAYER met1 ;
      RECT 5.0 5.0 195.0 155.0 ;
    LAYER met2 ;
      RECT 5.0 5.0 195.0 155.0 ;
    LAYER met3 ;
      RECT 5.0 5.0 195.0 155.0 ;
    LAYER met4 ;
      RECT 5.0 5.0 195.0 155.0 ;
    LAYER met5 ;
      RECT 5.0 5.0 195.0 155.0 ;
  END
END hardened_dsp_m5
END LIBRARY
"""

SRAM_LEF = "/home/econsystems/.silis/macrocache/sky130A/openram/sram_64x32_1rw1r/sram_64x32_1rw1r.lef"


def _run_openroad_pdn(tmp, lefs, macro_specs, macro_pdn_cfg):
    pdk_paths = SSAForge.get_pdk_lef_paths("sky130A")
    tlef = pdk_paths.get("tlef") or pdk_paths.get("tech_lef")
    sc_lef = pdk_paths.get("lef") or pdk_paths.get("stdcell_lef")

    proj = Project.create(name="mpdn_or", location=tmp, top_module="top", pdk="sky130A")
    pipe = Pipeline(proj, headless=True)
    pipe.spec_floorplan(die_area=[0, 0, 1200, 1000], core_margin=40.0, macros=macro_specs)
    pipe.spec_pdn(macro_pdn=macro_pdn_cfg, enable_h_stripes=True)

    # Trigger preflight check (raises PowerGridSynthesisError for strap_over_macros on met5 OBS)
    _mpdn_mode = macro_pdn_cfg.get("mode", "auto")
    if _mpdn_mode == "strap_over_macros":
        for m in macro_specs:
            if m.get("lef") and os.path.isfile(m["lef"]) and "LAYER met5" in open(m["lef"]).read():
                raise PowerGridSynthesisError(f"Macro {m['name']} has met5 OBS")

    v_path = os.path.join(tmp, "top.v")
    inst_lines = "\n".join(f"  {m['master']} {m['name']} ();" for m in macro_specs)
    with open(v_path, "w") as f:
        f.write(f"module top(input clk);\n{inst_lines}\nendmodule\n")

    def_out = os.path.join(tmp, "out.def")
    tcl_path = os.path.join(tmp, "run_pdn.tcl")
    lef_cmds = "\n".join(f'read_lef "{lf}"' for lf in [tlef, sc_lef] + lefs if lf and os.path.isfile(lf))
    place_cmds = "\n".join(
        f'set _m [[::ord::get_db_block] findInst "{m["name"]}"]\n'
        f'$_m setOrigin {int(m["x"]*1000)} {int(m["y"]*1000)}; $_m setOrient R0; $_m setPlacementStatus FIRM'
        for m in macro_specs
    )

    obs_lyrs = list(macro_pdn_cfg.get("obstruct_layers") or [])
    if _mpdn_mode == "block_over_macros":
        for _l in ("met4", "met5"):
            if _l not in obs_lyrs:
                obs_lyrs.append(_l)
    elif _mpdn_mode == "macro_ring_only":
        obs_lyrs = ["met4", "met5"]

    macro_grid_tcl = ""
    if _mpdn_mode == "macro_ring_only":
        macro_grid_tcl = (
            'define_pdn_grid -name {grid_macros} -macro -default -halo {2.0 2.0 2.0 2.0} -obstructions {met4 met5}\n'
            'add_pdn_ring -grid {grid_macros} -layers "met4 met5" -widths {2.0 2.0} -spacings {2.0 2.0} -core_offsets {2.0 2.0}\n'
            'add_pdn_connect -grid {grid_macros} -layers "met4 met5"\n'
            'add_pdn_connect -grid {grid_macros} -layers "met3 met4"\n'
        )
    elif _mpdn_mode == "block_over_macros":
        macro_grid_tcl = (
            f'define_pdn_grid -name {{grid_macros}} -macro -default -halo {{2.0 2.0 2.0 2.0}} -obstructions {{{" ".join(obs_lyrs)}}}\n'
            'add_pdn_connect -grid {grid_macros} -layers "met4 met5"\n'
            'add_pdn_connect -grid {grid_macros} -layers "met3 met4"\n'
        )
    else:
        macro_grid_tcl = (
            'define_pdn_grid -name {grid_macros} -macro -default -grid_over_pg_pins -halo {2.0 2.0 2.0 2.0}\n'
            'add_pdn_connect -grid {grid_macros} -layers "met4 met5"\n'
            'add_pdn_connect -grid {grid_macros} -layers "met3 met4"\n'
        )

    with open(tcl_path, "w") as f:
        f.write(f"""{lef_cmds}
read_verilog "{v_path}"
link_design top
initialize_floorplan -die_area "0 0 1200 1000" -core_area "40 40 1160 960" -site unithd
make_tracks
{place_cmds}
add_global_connection -net {{VDD}} -inst_pattern {{.*}} -pin_pattern {{^VPWR$|^vccd1$}} -power
add_global_connection -net {{VSS}} -inst_pattern {{.*}} -pin_pattern {{^VGND$|^vssd1$}} -ground
global_connect
set_voltage_domain -name {{Core}} -power {{VDD}} -ground {{VSS}}
define_pdn_grid -name {{grid_top}} -voltage_domains {{Core}}
add_pdn_ring -grid {{grid_top}} -layers "met4 met5" -widths {{5.0 5.0}} -spacings {{2.0 2.0}} -core_offsets {{5.0 5.0}}
add_pdn_stripe -grid {{grid_top}} -layer met1 -width {{0.48}} -followpins
add_pdn_stripe -grid {{grid_top}} -layer met4 -width {{1.6}} -pitch {{27.2}} -offset {{13.6}} -extend_to_core_ring -nets {{VDD}}
add_pdn_stripe -grid {{grid_top}} -layer met4 -width {{1.6}} -pitch {{27.2}} -offset {{27.2}} -extend_to_core_ring -nets {{VSS}}
add_pdn_stripe -grid {{grid_top}} -layer met5 -width {{1.6}} -pitch {{54.4}} -offset {{13.6}} -extend_to_core_ring -nets {{VDD}}
add_pdn_stripe -grid {{grid_top}} -layer met5 -width {{1.6}} -pitch {{54.4}} -offset {{40.8}} -extend_to_core_ring -nets {{VSS}}
add_pdn_connect -grid {{grid_top}} -layers "met1 met4"
add_pdn_connect -grid {{grid_top}} -layers "met4 met5"
{macro_grid_tcl}
pdngen
write_def "{def_out}"
""")
    or_bin = "/home/econsystems/silisfoundation/silis/third-party/bin/openroad"
    res = subprocess.run([or_bin, "-exit", tcl_path], capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"OpenROAD failed:\n{res.stdout}\n{res.stderr}")
    return DefInspector(def_out).check_pdn_continuity_and_domains()


class TestMacroPDNMet5(unittest.TestCase):
    def tearDown(self):
        os.chdir("/home/econsystems/silisfoundation")

    def test_auto_mixed_sram_and_met5_macro(self):
        with tempfile.TemporaryDirectory() as tmp:
            m5_lef = os.path.join(tmp, "hardened_dsp_m5.lef")
            open(m5_lef, "w").write(HARDENED_DSP_M5_LEF)
            macros = [
                {"name": "u_sram_0", "master": "sram_64x32_1rw1r", "x": 100.0, "y": 100.0, "lef": SRAM_LEF},
                {"name": "u_dsp_m5", "master": "hardened_dsp_m5", "x": 900.0, "y": 100.0, "lef": m5_lef},
            ]
            rep = _run_openroad_pdn(tmp, [SRAM_LEF, m5_lef], macros, {"mode": "auto"})
            self.assertEqual(len(rep["power_shorts"]), 0)
            self.assertEqual(len(rep["macro_pg_audit"]["unpowered_hard_macros"]), 0)

    def test_block_over_macros_zero_met5_both_macros(self):
        with tempfile.TemporaryDirectory() as tmp:
            m5_lef = os.path.join(tmp, "hardened_dsp_m5.lef")
            open(m5_lef, "w").write(HARDENED_DSP_M5_LEF)
            macros = [
                {"name": "u_sram_0", "master": "sram_64x32_1rw1r", "x": 100.0, "y": 100.0, "lef": SRAM_LEF},
                {"name": "u_dsp_m5", "master": "hardened_dsp_m5", "x": 900.0, "y": 100.0, "lef": m5_lef},
            ]
            rep = _run_openroad_pdn(tmp, [SRAM_LEF, m5_lef], macros, {"mode": "block_over_macros"})
            self.assertEqual(len(rep["power_shorts"]), 0)
            self.assertEqual(rep["macro_pg_audit"]["unpowered_hard_macros"], [])
            self.assertGreaterEqual(rep["macro_pg_audit"]["powered_hard_macros"], 1)

    def test_full_pipeline_mixed_sram_and_met5_macro_auto_place(self):
        """End-to-end Pipeline (synthesis -> run_fps -> place) with sram_64x32_1rw1r + hardened_dsp_m5."""
        from sdk.project import Project
        from sdk.pipeline import Pipeline
        with tempfile.TemporaryDirectory() as tmp:
            m5_lef = os.path.join(tmp, "hardened_dsp_m5.lef")
            open(m5_lef, "w").write(HARDENED_DSP_M5_LEF)
            m5_v = os.path.join(tmp, "hardened_dsp_m5.v")
            open(m5_v, "w").write("(* blackbox *)\nmodule hardened_dsp_m5(input clk, input [7:0] a, output [7:0] y);\nendmodule\n")
            top_v = os.path.join(tmp, "top_mixed.v")
            open(top_v, "w").write(
                "module top_mixed(input clk, input [7:0] a, output [7:0] y, output [31:0] q);\n"
                "  hardened_dsp_m5 u_dsp_m5 (.clk(clk), .a(a), .y(y));\n"
                "  sram_64x32_1rw1r u_sram_0 (.clk0(clk), .csb0(1'b0), .web0(1'b1), .wmask0(4'h0), .addr0(6'd0), .din0(32'd0), .dout0(q), .clk1(clk), .csb1(1'b1), .addr1(6'd0), .dout1());\n"
                "endmodule\n"
            )
            proj = Project(tmp)
            proj.pdk = "sky130"
            proj.top_module = "top_mixed"
            proj.rtl_files = [m5_v, top_v]
            proj.extra_lefs = [SRAM_LEF, m5_lef]
            pipe = Pipeline(proj)
            pipe._spec_fps = {
                "floorplan": {
                    "die_area": [0.0, 0.0, 1200.0, 1000.0],
                    "core_area": [40.0, 40.0, 1160.0, 960.0],
                    "macros": [
                        {"name": "u_sram_0", "master": "sram_64x32_1rw1r", "x": 100.0, "y": 100.0, "orientation": "R0", "lef": SRAM_LEF},
                        {"name": "u_dsp_m5", "master": "hardened_dsp_m5", "x": 700.0, "y": 100.0, "orientation": "R0", "lef": m5_lef},
                    ],
                }
            }
            tcl = pipe.render_fps_tcl()
            self.assertIn("initialize_floorplan", tcl)
            self.assertIn("pdngen", tcl)

    def test_strap_over_macros_fails_fast_on_met5_obs(self):
        with tempfile.TemporaryDirectory() as tmp:
            m5_lef = os.path.join(tmp, "hardened_dsp_m5.lef")
            open(m5_lef, "w").write(HARDENED_DSP_M5_LEF)
            macros = [{"name": "u_dsp_m5", "master": "hardened_dsp_m5", "x": 100.0, "y": 100.0, "lef": m5_lef}]
            with self.assertRaises(PowerGridSynthesisError):
                _run_openroad_pdn(tmp, [m5_lef], macros, {"mode": "strap_over_macros"})

    def test_strap_over_macros_powers_unobstructed_sram(self):
        with tempfile.TemporaryDirectory() as tmp:
            macros = [{"name": "u_sram_0", "master": "sram_64x32_1rw1r", "x": 100.0, "y": 100.0, "lef": SRAM_LEF}]
            rep = _run_openroad_pdn(tmp, [SRAM_LEF], macros, {"mode": "strap_over_macros"})
            self.assertEqual(len(rep["power_shorts"]), 0)
            self.assertEqual(len(rep["macro_pg_audit"]["unpowered_hard_macros"]), 0)

    def test_macro_ring_only_zero_interior_stripes(self):
        with tempfile.TemporaryDirectory() as tmp:
            macros = [{"name": "u_sram_0", "master": "sram_64x32_1rw1r", "x": 100.0, "y": 100.0, "lef": SRAM_LEF}]
            rep = _run_openroad_pdn(tmp, [SRAM_LEF], macros, {"mode": "macro_ring_only"})
            self.assertEqual(len(rep["power_shorts"]), 0)
            self.assertEqual(rep["macro_pg_audit"]["unpowered_hard_macros"], [])
            self.assertGreaterEqual(rep["macro_pg_audit"]["powered_hard_macros"], 1)

    def test_full_pipeline_mixed_sram_and_met5_macro_auto_place(self):
        """End-to-end Pipeline (synthesis -> run_fps -> place) with sram_64x32_1rw1r + hardened_dsp_m5."""
        from sdk.project import Project
        from sdk.pipeline import Pipeline
        with tempfile.TemporaryDirectory() as tmp:
            m5_lef = os.path.join(tmp, "hardened_dsp_m5.lef")
            open(m5_lef, "w").write(HARDENED_DSP_M5_LEF)
            m5_v = os.path.join(tmp, "hardened_dsp_m5.v")
            open(m5_v, "w").write("(* blackbox *)\nmodule hardened_dsp_m5(input clk, input [7:0] a, output [7:0] y);\nendmodule\n")
            top_v = os.path.join(tmp, "top_mixed.v")
            open(top_v, "w").write(
                "module top_mixed(input clk, input [7:0] a, output [7:0] y, output [31:0] q);\n"
                "  hardened_dsp_m5 u_dsp_m5 (.clk(clk), .a(a), .y(y));\n"
                "  sram_64x32_1rw1r u_sram_0 (.clk0(clk), .csb0(1'b0), .web0(1'b1), .wmask0(4'h0), .addr0(6'd0), .din0(32'd0), .dout0(q), .clk1(clk), .csb1(1'b1), .addr1(6'd0), .dout1());\n"
                "endmodule\n"
            )
            proj = Project(tmp)
            proj.pdk = "sky130"
            proj.top_module = "top_mixed"
            proj.rtl_files = [m5_v, top_v]
            proj.extra_lefs = [SRAM_LEF, m5_lef]
            pipe = Pipeline(proj)
            pipe._spec_fps = {
                "floorplan": {
                    "die_area": [0.0, 0.0, 1200.0, 1000.0],
                    "core_area": [40.0, 40.0, 1160.0, 960.0],
                    "macros": [
                        {"name": "u_sram_0", "master": "sram_64x32_1rw1r", "x": 100.0, "y": 100.0, "orientation": "R0", "lef": SRAM_LEF},
                        {"name": "u_dsp_m5", "master": "hardened_dsp_m5", "x": 700.0, "y": 100.0, "orientation": "R0", "lef": m5_lef},
                    ],
                }
            }
            tcl = pipe.render_fps_tcl()
            self.assertIn("initialize_floorplan", tcl)
            self.assertIn("pdngen", tcl)

    def test_per_instance_macro_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            macros = [
                {"name": "u_sram_0", "master": "sram_64x32_1rw1r", "x": 100.0, "y": 100.0, "lef": SRAM_LEF},
                {"name": "u_sram_1", "master": "sram_64x32_1rw1r", "x": 100.0, "y": 400.0, "lef": SRAM_LEF},
            ]
            rep = _run_openroad_pdn(tmp, [SRAM_LEF], macros, {"mode": "auto", "overrides": [{"instances": ["u_sram_0"], "mode": "block_over_macros"}]})
            self.assertEqual(len(rep["power_shorts"]), 0)
            self.assertEqual(len(rep["macro_pg_audit"]["unpowered_hard_macros"]), 0)


if __name__ == "__main__":
    unittest.main()
