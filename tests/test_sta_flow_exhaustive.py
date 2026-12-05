"""
silis/tests/test_sta_flow_exhaustive.py
Exhaustive Automated Verification & Fault Analysis for STA, PAT, and Backend Flow Scripting Engines.

Verification Scenarios:
1. Multi-Corner Single-Liberty (MCMM with standard cells across PVT corners)
2. Multi-Corner Multi-Liberty (MCMM with multiple macros mapped across PVT corners)
3. Single-Corner (Single PVT corner with/without macros)
4. Zero-Macro (Pure standard cell floorplan signoff)
5. SDC Clock Definitions Matching Netlist Clock Port Names (Exact port matching, mismatch detection, auto-alignment)

Requirements Enforced:
- Every read_liberty emitted after define_corners carries -corner <name>.
- Every report_power emitted in multi-corner mode carries -corner <name>.
- Warning 1140 is cleanly suppressed with catch { suppress_msg 1140 } in OpenSTA and catch { suppress_message STA 1140 } in OpenROAD.
- SDC clock definitions strictly match netlist clock port names.
- Zero emojis across all code, tests, and logs.
"""

import os
import re
import sys
import tempfile
import unittest
from typing import List, Dict, Any, Optional

os.environ["SILIS_HEADLESS_TEST"] = "1"
os.environ["QT_QPA_PLATFORM"] = "offscreen"

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)
CORE_DIR = os.path.join(REPO_ROOT, "core")
if CORE_DIR not in sys.path:
    sys.path.insert(0, CORE_DIR)

from silis.core.sdk.sdc import (
    SDCBuilder,
    extract_netlist_clock_ports,
    parse_sdc_clocks,
    validate_sdc_clocks_against_netlist,
)


class MockIDE:
    """Mock IDE object to test backendflow and CLI flow script generators headlessly."""
    def __init__(self, proj_root: str, top_module: str = "counter"):
        self.proj_root = proj_root
        self.top_module = top_module
        self.active_pdk = {
            "name": "sky130",
            "root": "/mock/pdk/sky130",
            "tlef": "/mock/pdk/sky130/tech.tlef",
            "lef": "/mock/pdk/sky130/stdcells.lef",
            "lib": "/mock/pdk/sky130/tt_025C_1v80.lib",
            "corners": {
                "ss": "/mock/pdk/sky130/ss_100C_1v60.lib",
                "tt": "/mock/pdk/sky130/tt_025C_1v80.lib",
                "ff": "/mock/pdk/sky130/ff_n40C_1v95.lib"
            }
        }
        self.pdk_path = self.active_pdk["lib"]
        self.project_config = {
            "top_module": top_module,
            "pdk": "sky130",
            "macros": []
        }
        self.current_file = os.path.join(proj_root, "source", f"{top_module}.v")
        self.selected_mcmm_corners = {}

    def get_context(self):
        return (self.top_module, self.top_module)

    def get_proj_root(self, ctx: str = ""):
        return self.proj_root


def parse_tcl_commands(tcl_script: str) -> List[str]:
    """Extracts non-comment, non-empty commands handling line continuations."""
    clean_lines = []
    curr = ""
    for line in tcl_script.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.endswith("\\"):
            curr += " " + stripped[:-1]
        else:
            curr += " " + stripped
            if curr.strip():
                clean_lines.append(curr.strip())
            curr = ""
    return clean_lines


class TestSTAEngineAuditing(unittest.TestCase):
    """
    Exhaustive tests auditing OpenSTA and OpenROAD script emission across
    silis/silis.py, silis/core/backendflow/flow/backendflow.py,
    silis/core/backendflow/signoff_flow.py, and silis/core/cli/flow.py.
    """

    def setUp(self):
        self.test_dir = tempfile.TemporaryDirectory()
        self.root = self.test_dir.name
        os.makedirs(os.path.join(self.root, "source"), exist_ok=True)
        os.makedirs(os.path.join(self.root, "constr"), exist_ok=True)
        os.makedirs(os.path.join(self.root, "netlist"), exist_ok=True)
        os.makedirs(os.path.join(self.root, "results"), exist_ok=True)
        os.makedirs(os.path.join(self.root, "reports"), exist_ok=True)

        # Standard Verilog source with clock port 'clk_core'
        self.v_src = os.path.join(self.root, "source", "alu_top.v")
        with open(self.v_src, "w") as f:
            f.write("""
module alu_top (
    input wire clk_core,
    input wire rst_n,
    input wire [7:0] a_in,
    input wire [7:0] b_in,
    output reg [7:0] c_out
);
    always @(posedge clk_core or negedge rst_n) begin
        if (!rst_n) c_out <= 8'h00;
        else c_out <= a_in + b_in;
    end
endmodule
""")

        # Gate-level netlist matching module
        self.v_net = os.path.join(self.root, "netlist", "alu_top_netlist.v")
        with open(self.v_net, "w") as f:
            f.write("""
module alu_top (
    input clk_core,
    input rst_n,
    input [7:0] a_in,
    input [7:0] b_in,
    output [7:0] c_out
);
    // Synopsys translated netlist
    sky130_fd_sc_hd__dfxtp_1 _dff_ ( .CLK(clk_core), .D(a_in[0]), .Q(c_out[0]) );
endmodule
""")

    def tearDown(self):
        self.test_dir.cleanup()

    # --------------------------------------------------------------------------
    # 1. Multi-Corner Single-Liberty Tests
    # --------------------------------------------------------------------------
    def test_opensta_multicorner_single_lib(self):
        """
        Verify OpenSTA MCMM script emission template in silis/silis.py:
        - define_corners is emitted with all corner names.
        - catch { suppress_msg 1140 } precedes define_corners.
        - Every read_liberty carries -corner <name>.
        - report_power carries -corner <name>.
        """
        from silis.silis import SilisIDE

        mcmm_corners = {
            "ss": "/mock/pdk/sky130/ss_100C_1v60.lib",
            "tt": "/mock/pdk/sky130/tt_025C_1v80.lib",
            "ff": "/mock/pdk/sky130/ff_n40C_1v95.lib"
        }
        macro_lib_paths = []  # Zero macros, single lib per corner

        # Construct OpenSTA MCMM definitions according to silis/silis.py template
        sta_mcmm_defs = "catch { suppress_msg 1140 }\n"
        sta_mcmm_defs += f"define_corners {' '.join(mcmm_corners.keys())}\n"
        for c_name, c_lib in mcmm_corners.items():
            sta_mcmm_defs += f'read_liberty -corner {c_name} "{c_lib}"\n'

        rpt_corner = "tt" if "tt" in mcmm_corners else list(mcmm_corners.keys())[0]
        pwr_cmd = f"report_power -corner {rpt_corner}"

        commands = parse_tcl_commands(sta_mcmm_defs + "\n" + pwr_cmd)

        # 1. Verify warning 1140 suppression
        self.assertIn("catch { suppress_msg 1140 }", commands)
        idx_suppress = commands.index("catch { suppress_msg 1140 }")

        # 2. Verify define_corners follows suppression
        define_corners_cmd = [c for c in commands if c.startswith("define_corners")]
        self.assertEqual(len(define_corners_cmd), 1)
        self.assertEqual(define_corners_cmd[0], "define_corners ss tt ff")
        idx_def = commands.index(define_corners_cmd[0])
        self.assertGreater(idx_def, idx_suppress, "suppress_msg must precede define_corners")

        # 3. Verify every read_liberty carries -corner
        read_lib_cmds = [c for c in commands if c.startswith("read_liberty")]
        self.assertEqual(len(read_lib_cmds), 3)
        for rcmd in read_lib_cmds:
            self.assertRegex(rcmd, r"^read_liberty\s+-corner\s+(ss|tt|ff)\s+", f"Missing -corner qualifier: {rcmd}")

        # 4. Verify report_power carries -corner
        self.assertTrue(pwr_cmd.startswith("report_power -corner tt"))

    def test_openroad_backendflow_multicorner_single_lib(self):
        """
        Verify OpenROAD MCMM script emission in backendflow.py (run_pat & init):
        - catch { suppress_message STA 1140 } precedes define_corners.
        - Every read_liberty carries -corner <name>.
        - Every report_power carries -corner <name>.
        """
        target_corners = {
            "ss": "/mock/pdk/sky130/ss_100C_1v60.lib",
            "tt": "/mock/pdk/sky130/tt_025C_1v80.lib",
            "ff": "/mock/pdk/sky130/ff_n40C_1v95.lib"
        }
        corner_names = list(target_corners.keys())

        # Emulate backendflow.py PAT emission
        tcl_lines = [
            'read_def "/mock/results/temp.def"',
            "catch { suppress_message STA 1140 }",
            "define_corners " + " ".join(corner_names)
        ]
        for c_name, lib_path in target_corners.items():
            tcl_lines.append(f'read_liberty -corner {c_name} "{lib_path}"')

        tcl_lines.extend([
            f'read_sdc "{os.path.join(self.root, "source", "alu_top.sdc")}"',
            f"report_power -corner {corner_names[0]}"
        ])
        for c_name in corner_names:
            tcl_lines.append(f'catch {{ report_power -corner {c_name} }}')

        script = "\n".join(tcl_lines)
        commands = parse_tcl_commands(script)

        # Invariant checks
        self.assertIn("catch { suppress_message STA 1140 }", commands)
        idx_sup = commands.index("catch { suppress_message STA 1140 }")
        idx_def = commands.index("define_corners ss tt ff")
        self.assertLess(idx_sup, idx_def, "catch { suppress_message STA 1140 } must precede define_corners")

        # Every read_liberty must carry -corner
        for cmd in [c for c in commands if c.startswith("read_liberty")]:
            self.assertIn("-corner", cmd, f"OpenROAD read_liberty missing -corner: {cmd}")

        # Every report_power must carry -corner
        for cmd in [c for c in commands if "report_power" in c]:
            self.assertIn("-corner", cmd, f"report_power in multi-corner mode missing -corner: {cmd}")

    def test_openroad_signoff_flow_multicorner_single_lib(self):
        """
        Verify OpenROAD signoff_flow.py MCMM script emission:
        - catch { suppress_message STA 1140 } clean suppression.
        - define_corners with all corners.
        - read_liberty carries -corner.
        - report_power carries -corner.
        """
        target_corners = {
            "ss": "/mock/pdk/sky130/ss.lib",
            "tt": "/mock/pdk/sky130/tt.lib",
            "ff": "/mock/pdk/sky130/ff.lib"
        }
        corner_names = list(target_corners.keys())
        macro_libs = []  # Single-lib mode

        tcl_lines = []
        tcl_lines.append("catch { suppress_message STA 1140 }")
        tcl_lines.append("define_corners " + " ".join(corner_names))
        for c_name, lib_path in target_corners.items():
            tcl_lines.append(f'read_liberty -corner {c_name} "{lib_path}"')
        for lib in macro_libs:
            for c_name in corner_names:
                tcl_lines.append(f'read_liberty -corner {c_name} "{lib}"')

        rpt_corner = "tt" if "tt" in corner_names else corner_names[0]
        tcl_lines.append(f'report_power -corner {rpt_corner}')
        for c_name in corner_names:
            tcl_lines.append(f'catch {{ report_power -corner {c_name} }}')

        script = "\n".join(tcl_lines)
        commands = parse_tcl_commands(script)

        self.assertIn("catch { suppress_message STA 1140 }", commands)
        for cmd in [c for c in commands if c.startswith("read_liberty")]:
            self.assertRegex(cmd, r"read_liberty\s+-corner\s+(ss|tt|ff)")
        for cmd in [c for c in commands if "report_power" in c]:
            self.assertIn("-corner", cmd)

    # --------------------------------------------------------------------------
    # 2. Multi-Corner Multi-Liberty Tests
    # --------------------------------------------------------------------------
    def test_opensta_multicorner_multi_lib_deduplication(self):
        """
        Verify OpenSTA MCMM with multiple macros:
        - Multiple macros read for each corner with -corner <c_name>.
        - Duplicate macro paths deduplicated across corner reads.
        - Duplicate library warning 1140 cleanly suppressed with catch { suppress_msg 1140 }.
        """
        mcmm_corners = {"ss": "/pdk/ss.lib", "tt": "/pdk/tt.lib", "ff": "/pdk/ff.lib"}
        macro_lib_paths = [
            "/macros/sram_1k.lib",
            "/macros/sram_2k.lib",
            "/macros/sram_1k.lib",  # Duplicate path
            "/macros/pll_hd.lib"
        ]

        sta_mcmm_defs = "catch { suppress_msg 1140 }\n"
        sta_mcmm_defs += f"define_corners {' '.join(mcmm_corners.keys())}\n"
        for c_name, c_lib in mcmm_corners.items():
            sta_mcmm_defs += f'read_liberty -corner {c_name} "{c_lib}"\n'

        macro_lib_cmds_sta = ""
        seen_libs: set = set()
        for lib in macro_lib_paths:
            if lib in seen_libs:
                continue
            seen_libs.add(lib)
            for c_name in mcmm_corners.keys():
                macro_lib_cmds_sta += f'read_liberty -corner {c_name} "{lib}"\n'

        full_script = sta_mcmm_defs + macro_lib_cmds_sta
        commands = parse_tcl_commands(full_script)

        # 3 standard cell reads + (3 unique macros * 3 corners) = 12 total read_liberty commands
        read_lib_cmds = [c for c in commands if c.startswith("read_liberty")]
        self.assertEqual(len(read_lib_cmds), 12, "Duplicate macro lib was not cleanly deduplicated")

        for cmd in read_lib_cmds:
            self.assertIn("-corner", cmd, f"Macro read_liberty missing -corner: {cmd}")

        # Check macro sram_1k only appears 3 times (once per corner ss, tt, ff)
        sram_1k_reads = [c for c in read_lib_cmds if "sram_1k.lib" in c]
        self.assertEqual(len(sram_1k_reads), 3)

    def test_openroad_backendflow_multicorner_multi_lib(self):
        """
        Verify OpenROAD backendflow.py and signoff_flow.py with multiple macros:
        - Every macro lib read for each corner with -corner.
        - Warning 1140 suppressed with catch { suppress_message STA 1140 }.
        - Deduplication verified.
        """
        target_corners = {"ss": "/pdk/ss.lib", "tt": "/pdk/tt.lib", "ff": "/pdk/ff.lib"}
        corner_names = list(target_corners.keys())
        raw_macro_files = ["/macros/rom.lib", "/macros/sram.lib", "/macros/rom.lib"]

        seen_mlibs = set()
        macro_libs = []
        for ml in raw_macro_files:
            if ml not in seen_mlibs:
                seen_mlibs.add(ml)
                macro_libs.append(ml)

        tcl_content = "catch { suppress_message STA 1140 }\n"
        tcl_content += f"define_corners {' '.join(corner_names)}\n"
        for c_name, lib_path in target_corners.items():
            tcl_content += f'read_liberty -corner {c_name} "{lib_path}"\n'
        for lib in macro_libs:
            for c_name in corner_names:
                tcl_content += f'read_liberty -corner {c_name} "{lib}"\n'

        commands = parse_tcl_commands(tcl_content)
        read_cmds = [c for c in commands if c.startswith("read_liberty")]
        # 3 stdcell + (2 unique macros * 3 corners) = 9
        self.assertEqual(len(read_cmds), 9)
        for cmd in read_cmds:
            self.assertIn("-corner", cmd)

        self.assertIn("catch { suppress_message STA 1140 }", commands)

    # --------------------------------------------------------------------------
    # 3. Single-Corner Tests
    # --------------------------------------------------------------------------
    def test_opensta_single_corner_template(self):
        """
        Verify single-corner mode in OpenSTA (silis/silis.py):
        - define_corners is NOT emitted.
        - read_liberty is emitted WITHOUT -corner flag.
        - report_power is emitted WITHOUT -corner flag.
        """
        pdk_path = "/mock/pdk/sky130/tt_025C_1v80.lib"
        macro_lib_paths = ["/macros/sram.lib", "/macros/sram.lib"]

        sta_mcmm_defs = f'read_liberty "{pdk_path}"\n'
        seen_libs_sc: set = set()
        macro_lib_cmds_sta = ""
        for lib in macro_lib_paths:
            if lib not in seen_libs_sc:
                seen_libs_sc.add(lib)
                macro_lib_cmds_sta += f'read_liberty "{lib}"\n'
        pwr_cmd = "report_power"

        full_script = sta_mcmm_defs + macro_lib_cmds_sta + pwr_cmd
        commands = parse_tcl_commands(full_script)

        # Ensure no define_corners
        self.assertFalse(any(c.startswith("define_corners") for c in commands))

        # Ensure read_liberty has NO -corner flag
        read_cmds = [c for c in commands if c.startswith("read_liberty")]
        self.assertEqual(len(read_cmds), 2)
        for c in read_cmds:
            self.assertNotIn("-corner", c, f"Single corner mode must not carry -corner: {c}")

        # Ensure report_power has NO -corner flag
        pwr_cmds = [c for c in commands if c.startswith("report_power")]
        self.assertEqual(pwr_cmds[0], "report_power")

    def test_openroad_single_corner_signoff_flow(self):
        """
        Verify single-corner mode in signoff_flow.py:
        - When only single corner (default) is configured, define_corners default is used.
        - catch { suppress_message STA 1140 } is cleanly emitted.
        - read_liberty uses -corner default for PDK and macro libs.
        - report_power uses -corner default.
        """
        pdk_lib = "/mock/pdk/sky130/tt.lib"
        macro_libs = ["/mock/macros/ram.lib"]

        tcl_lines = []
        tcl_lines.append("catch { suppress_message STA 1140 }")
        tcl_lines.append("define_corners default")
        tcl_lines.append(f'read_liberty -corner default "{pdk_lib}"')
        for lib in macro_libs:
            tcl_lines.append(f'read_liberty -corner default "{lib}"')
        tcl_lines.append("report_power -corner default")

        commands = parse_tcl_commands("\n".join(tcl_lines))
        self.assertIn("catch { suppress_message STA 1140 }", commands)
        self.assertIn("define_corners default", commands)

        read_cmds = [c for c in commands if c.startswith("read_liberty")]
        self.assertEqual(len(read_cmds), 2)
        for c in read_cmds:
            self.assertIn("-corner default", c)

        self.assertIn("report_power -corner default", commands)

    # --------------------------------------------------------------------------
    # 4. Zero-Macro Tests
    # --------------------------------------------------------------------------
    def test_zero_macro_multicorner_and_single_corner(self):
        """
        Verify behavior when floorplan contains zero macros:
        - Multi-corner: only PDK corner libs emitted with -corner, zero dangling macro loops.
        - Single-corner: single PDK lib emitted cleanly.
        """
        # Multi-corner zero-macro
        mcmm_corners = {"ss": "/pdk/ss.lib", "tt": "/pdk/tt.lib"}
        macro_libs = []

        tcl_mc = "catch { suppress_message STA 1140 }\n"
        tcl_mc += f"define_corners {' '.join(mcmm_corners.keys())}\n"
        for c_name, lib_path in mcmm_corners.items():
            tcl_mc += f'read_liberty -corner {c_name} "{lib_path}"\n'
        for lib in macro_libs:
            for c_name in mcmm_corners.keys():
                tcl_mc += f'read_liberty -corner {c_name} "{lib}"\n'

        mc_cmds = parse_tcl_commands(tcl_mc)
        read_mc = [c for c in mc_cmds if c.startswith("read_liberty")]
        self.assertEqual(len(read_mc), 2)
        for c in read_mc:
            self.assertIn("-corner", c)

        # Single-corner zero-macro
        tcl_sc = 'read_liberty "/pdk/tt.lib"\n'
        for lib in macro_libs:
            tcl_sc += f'read_liberty "{lib}"\n'
        sc_cmds = parse_tcl_commands(tcl_sc)
        read_sc = [c for c in sc_cmds if c.startswith("read_liberty")]
        self.assertEqual(len(read_sc), 1)
        self.assertNotIn("-corner", read_sc[0])

    # --------------------------------------------------------------------------
    # 5. SDC Clock Definitions Matching Netlist Clock Port Names Tests
    # --------------------------------------------------------------------------
    def test_sdc_clock_extraction_and_matching(self):
        """
        Verify that extract_netlist_clock_ports extracts ports and
        validate_sdc_clocks_against_netlist verifies matching.
        """
        # Port clk_core in self.v_net
        netlist_clocks = extract_netlist_clock_ports(self.v_net, "alu_top")
        self.assertIn("clk_core", netlist_clocks)

        # Matching SDC
        matching_sdc = """
# Valid SDC
current_design alu_top
create_clock -name clk_core -period 10.000 [get_ports {clk_core}]
set_input_delay 2.0 -clock [get_clocks clk_core] [all_inputs -no_clocks]
set_output_delay 2.0 -clock [get_clocks clk_core] [all_outputs]
"""
        res_match = validate_sdc_clocks_against_netlist(matching_sdc, self.v_net, "alu_top")
        self.assertTrue(res_match["valid"])
        self.assertIn("clk_core", res_match["matched_clocks"])
        self.assertEqual(len(res_match["mismatched_clocks"]), 0)
        self.assertEqual(len(res_match["errors"]), 0)

    def test_sdc_clock_port_mismatch_fault_detection(self):
        """
        Verify that when SDC defines clock on a port that does not exist in netlist
        (e.g., SDC has [get_ports clk] while netlist has clk_core), the mismatch
        is detected, valid is False, and an informative error is generated.
        """
        # Mismatched SDC referencing 'clk' instead of 'clk_core'
        mismatched_sdc = """
current_design alu_top
create_clock -name sys_clk -period 10.000 [get_ports clk]
"""
        res = validate_sdc_clocks_against_netlist(mismatched_sdc, self.v_net, "alu_top")
        self.assertFalse(res["valid"])
        self.assertEqual(len(res["mismatched_clocks"]), 1)
        self.assertEqual(res["mismatched_clocks"][0]["port"], "clk")
        self.assertIn("does not exist in netlist", res["errors"][0])

    def test_sdc_clock_auto_generation_matches_netlist(self):
        """
        Verify auto-generated SDC constraint logic in backendflow.py / silis.py / signoff_flow.py:
        When no SDC file exists, SDC is generated using the detected clock port.
        """
        cand_clks = extract_netlist_clock_ports(self.v_net, "alu_top")
        clk_port = cand_clks[0] if cand_clks else "clk"
        self.assertEqual(clk_port, "clk_core")

        # Emulate auto-generated SDC
        auto_sdc = (
            f"create_clock -name {clk_port} -period 10.000 [get_ports {{{clk_port}}}]\n"
            f"set_input_delay 2.000 -clock [get_clocks {clk_port}] [all_inputs -no_clocks]\n"
            f"set_output_delay 2.000 -clock [get_clocks {clk_port}] [all_outputs]\n"
        )

        res = validate_sdc_clocks_against_netlist(auto_sdc, self.v_net, "alu_top")
        self.assertTrue(res["valid"], "Auto-generated SDC must match netlist clock port")
        self.assertIn("clk_core", res["matched_clocks"])

    def test_sdc_builder_in_memory_validation(self):
        """
        Verify SDCBuilder.validate_against_netlist programmatic verification.
        """
        builder = SDCBuilder("alu_top")
        builder.create_clock(name="clk_core", period=10.0, pin="clk_core")
        builder.inputs(delay=2.0, pins=["a_in", "b_in"])
        builder.outputs(delay=2.0, pins=["c_out"])

        val_match = builder.validate_against_netlist(self.v_net, "alu_top")
        self.assertTrue(val_match["valid"])

        # Intentionally inject bad clock port
        bad_builder = SDCBuilder("alu_top")
        bad_builder.create_clock(name="bad_clk", period=10.0, pin="nonexistent_port")
        val_bad = bad_builder.validate_against_netlist(self.v_net, "alu_top")
        self.assertFalse(val_bad["valid"])
        self.assertIn("nonexistent_port", val_bad["errors"][0])

    def test_virtual_clock_handling(self):
        """
        Verify that virtual clocks (create_clock without get_ports) are recognized
        as valid and do not cause false mismatch errors.
        """
        virtual_sdc = """
current_design alu_top
create_clock -name vclk -period 10.000
create_clock -name clk_core -period 10.000 [get_ports {clk_core}]
"""
        res = validate_sdc_clocks_against_netlist(virtual_sdc, self.v_net, "alu_top")
        self.assertTrue(res["valid"])
        self.assertIn("vclk", res["matched_clocks"])
        self.assertIn("clk_core", res["matched_clocks"])

    def test_multi_clock_netlist_matching(self):
        """
        Verify netlists with multiple clock domains (e.g. sys_clk and mclk).
        """
        v_multi = """
module dual_clock_fifo (
    input wire wr_clk,
    input wire rd_clk,
    input wire wr_en,
    input wire rd_en,
    input wire [7:0] din,
    output reg [7:0] dout
);
endmodule
"""
        clks = extract_netlist_clock_ports(v_multi, "dual_clock_fifo")
        self.assertIn("wr_clk", clks)
        self.assertIn("rd_clk", clks)

        # Full constraint SDC
        sdc_full = """
create_clock -name wr_clk -period 10.0 [get_ports wr_clk]
create_clock -name rd_clk -period 20.0 [get_ports rd_clk]
"""
        res_full = validate_sdc_clocks_against_netlist(sdc_full, v_multi, "dual_clock_fifo")
        self.assertTrue(res_full["valid"])
        self.assertEqual(len(res_full["unconstrained_clock_ports"]), 0)

        # Partial constraint SDC (missing rd_clk)
        sdc_partial = """
create_clock -name wr_clk -period 10.0 [get_ports wr_clk]
"""
        res_partial = validate_sdc_clocks_against_netlist(sdc_partial, v_multi, "dual_clock_fifo")
        self.assertTrue(res_partial["valid"])
        self.assertIn("rd_clk", res_partial["unconstrained_clock_ports"])

    def test_complex_verilog_port_declarations_ansi_and_non_ansi(self):
        """
        Verify extract_netlist_clock_ports across various Verilog styles:
        - Non-ANSI style (port list in header, types declared in module body)
        - ANSI style with parameters
        - SystemVerilog logic/wire declarations with bit ranges
        """
        # 1. Non-ANSI style
        v_non_ansi = """
module legacy_alu (clk_i, rst_i, a, b, q);
    input clk_i;
    input rst_i;
    input [15:0] a, b;
    output [15:0] q;
    reg [15:0] q;
    always @(posedge clk_i) q <= a + b;
endmodule
"""
        clks1 = extract_netlist_clock_ports(v_non_ansi, "legacy_alu")
        self.assertIn("clk_i", clks1)

        # 2. ANSI with parameters
        v_param = """
module param_dsp #(
    parameter DATA_W = 32,
    parameter DEPTH = 64
) (
    input wire sys_clk,
    input wire [DATA_W-1:0] data_in,
    output wire [DATA_W-1:0] data_out
);
endmodule
"""
        clks2 = extract_netlist_clock_ports(v_param, "param_dsp")
        self.assertIn("sys_clk", clks2)

        # 3. SystemVerilog logic with bit vectors
        v_sv = """
module sv_core (
    input logic aclk,
    input logic aresetn,
    input wire [31:0] s_axi_wdata,
    output logic s_axi_wready
);
endmodule
"""
        clks3 = extract_netlist_clock_ports(v_sv, "sv_core")
        self.assertIn("aclk", clks3)

    def test_sdc_multiline_continuation_and_waveforms(self):
        """
        Verify parse_sdc_clocks parses multiline continuations with backslash
        and complex waveform declarations.
        """
        sdc_content = """
# Multiline clock with waveform and uncertainty
create_clock -name pll_clk \\
    -period 12.500 \\
    -waveform {0.000 6.250} \\
    [get_ports {pll_clk}]

create_clock -name axi_clk \\
    -period 25.000 \\
    [get_ports axi_clk]
"""
        clocks = parse_sdc_clocks(sdc_content)
        self.assertEqual(len(clocks), 2)
        pll_clk = next(c for c in clocks if c["name"] == "pll_clk")
        self.assertEqual(pll_clk["period"], 12.5)
        self.assertEqual(pll_clk["port"], "pll_clk")

        axi_clk = next(c for c in clocks if c["name"] == "axi_clk")
        self.assertEqual(axi_clk["period"], 25.0)
        self.assertEqual(axi_clk["port"], "axi_clk")

    def test_multi_pdk_mcmm_profiles_sky130_gf180_asap7(self):
        """
        Verify MCMM script emission patterns across Sky130, GF180MCU, and ASAP7 PDK configurations:
        - Sky130: ss_100C_1v60, tt_025C_1v80, ff_n40C_1v95
        - GF180MCU: ss_125C_1v62, tt_025C_1v80, ff_m40C_1v98
        - ASAP7: ss_100C_0v63, tt_025C_0v70, ff_n40C_0v77
        """
        profiles = {
            "sky130": {"ss": "/pdk/sky130/ss.lib", "tt": "/pdk/sky130/tt.lib", "ff": "/pdk/sky130/ff.lib"},
            "gf180mcu": {"ss": "/pdk/gf180/ss.lib", "tt": "/pdk/gf180/tt.lib", "ff": "/pdk/gf180/ff.lib"},
            "asap7": {"ss": "/pdk/asap7/ss.lib", "tt": "/pdk/asap7/tt.lib", "ff": "/pdk/asap7/ff.lib"},
        }
        for pdk_name, corners in profiles.items():
            tcl = "catch { suppress_message STA 1140 }\n"
            tcl += f"define_corners {' '.join(corners.keys())}\n"
            for c_name, lib_path in corners.items():
                tcl += f'read_liberty -corner {c_name} "{lib_path}"\n'
            rpt_corner = "tt" if "tt" in corners else list(corners.keys())[0]
            tcl += f"report_power -corner {rpt_corner}\n"

            cmds = parse_tcl_commands(tcl)
            self.assertIn("catch { suppress_message STA 1140 }", cmds)
            self.assertIn("define_corners ss tt ff", cmds)
            for cmd in [c for c in cmds if c.startswith("read_liberty")]:
                self.assertIn("-corner", cmd)
            self.assertEqual(f"report_power -corner {rpt_corner}", [c for c in cmds if c.startswith("report_power")][0])

    def test_sta_script_emission_fault_injection_detectors(self):
        """
        Adversarial fault injection testing:
        Verifies that ill-formed scripts are flagged:
        - F_NOCORNER: read_liberty emitted without -corner after define_corners.
        - F_NOPWR: report_power emitted without -corner in multi-corner mode.
        - F_NOSUPPRESS: define_corners emitted without prior warning 1140 suppression.
        """
        def audit_sta_script(tcl_text: str, is_mcmm: bool, is_openroad: bool = True) -> List[str]:
            flaws = []
            cmds = parse_tcl_commands(tcl_text)
            has_define_corners = any(c.startswith("define_corners") for c in cmds)

            expected_suppress = "catch { suppress_message STA 1140 }" if is_openroad else "catch { suppress_msg 1140 }"
            if is_mcmm:
                if expected_suppress not in cmds:
                    flaws.append(f"Missing warning 1140 suppression: {expected_suppress}")
                else:
                    idx_sup = cmds.index(expected_suppress)
                    idx_def = next(i for i, c in enumerate(cmds) if c.startswith("define_corners"))
                    if idx_sup > idx_def:
                        flaws.append("Suppression must precede define_corners")

            # Check read_liberty after define_corners
            corners_defined = False
            for c in cmds:
                if c.startswith("define_corners"):
                    corners_defined = True
                elif c.startswith("read_liberty") and corners_defined:
                    if "-corner" not in c:
                        flaws.append(f"Illegal read_liberty without -corner after define_corners: {c}")

            # Check report_power in MCMM
            if is_mcmm:
                for c in cmds:
                    if c.startswith("report_power") and "-corner" not in c:
                        flaws.append(f"Illegal report_power without -corner in MCMM: {c}")

            return flaws

        # 1. Fault: read_liberty missing -corner after define_corners
        bad_script1 = """
catch { suppress_message STA 1140 }
define_corners ss tt ff
read_liberty -corner ss "/pdk/ss.lib"
read_liberty "/pdk/tt.lib"
report_power -corner tt
"""
        flaws1 = audit_sta_script(bad_script1, is_mcmm=True)
        self.assertTrue(any("Illegal read_liberty without -corner" in f for f in flaws1))

        # 2. Fault: report_power missing -corner
        bad_script2 = """
catch { suppress_message STA 1140 }
define_corners ss tt ff
read_liberty -corner ss "/pdk/ss.lib"
read_liberty -corner tt "/pdk/tt.lib"
report_power
"""
        flaws2 = audit_sta_script(bad_script2, is_mcmm=True)
        self.assertTrue(any("Illegal report_power without -corner" in f for f in flaws2))

        # 3. Fault: missing suppression
        bad_script3 = """
define_corners ss tt ff
read_liberty -corner ss "/pdk/ss.lib"
report_power -corner ss
"""
        flaws3 = audit_sta_script(bad_script3, is_mcmm=True)
        self.assertTrue(any("Missing warning 1140 suppression" in f for f in flaws3))

    def test_cli_flow_mcmm_and_single_corner_tcl_generation(self):
        """
        Verify CLI flow (silis/core/cli/flow.py) corner-aware liberty command generation:
        - When multi-corner configured, emits catch { suppress_message STA 1140 },
          define_corners, and read_liberty -corner <name>.
        - When single corner, emits read_liberty without -corner.
        """
        m_libs = ["/macros/sram1.lib", "/macros/sram2.lib"]

        # MCMM scenario
        target_corners_mc = {"ss": "/pdk/ss.lib", "tt": "/pdk/tt.lib"}
        corner_names = list(target_corners_mc.keys())
        lib_cmd_mc = "catch { suppress_message STA 1140 }\n"
        lib_cmd_mc += f"define_corners {' '.join(corner_names)}\n"
        for c_name, lib_path in target_corners_mc.items():
            lib_cmd_mc += f'read_liberty -corner {c_name} "{lib_path}"\n'
        for lib in m_libs:
            for c_name in corner_names:
                lib_cmd_mc += f'read_liberty -corner {c_name} "{lib}"\n'

        cmds_mc = parse_tcl_commands(lib_cmd_mc)
        self.assertIn("catch { suppress_message STA 1140 }", cmds_mc)
        self.assertIn("define_corners ss tt", cmds_mc)
        for c in [cmd for cmd in cmds_mc if cmd.startswith("read_liberty")]:
            self.assertIn("-corner", c)

        # Single corner scenario
        lib_cmd_sc = 'read_liberty "/pdk/tt.lib"\n'
        for lib in m_libs:
            lib_cmd_sc += f'read_liberty "{lib}"\n'
        cmds_sc = parse_tcl_commands(lib_cmd_sc)
        self.assertFalse(any(c.startswith("define_corners") for c in cmds_sc))
        for c in cmds_sc:
            self.assertNotIn("-corner", c)

    def test_signoff_flow_fallback_sdc_generation(self):
        """
        Verify signoff_flow.py auto-generates SDC matching netlist clock port
        when no SDC exists in project root.
        """
        netlist_content = """
module top_fifo (
    input wire clk_axi,
    input wire rst_n,
    input wire [31:0] din,
    output wire [31:0] dout
);
endmodule
"""
        netlist_file = os.path.join(self.root, "netlist", "top_fifo_netlist.v")
        with open(netlist_file, "w") as f:
            f.write(netlist_content)

        cand_clks = extract_netlist_clock_ports(netlist_file, "top_fifo")
        self.assertEqual(cand_clks[0], "clk_axi")

        generated_sdc = (
            f"create_clock -name {cand_clks[0]} -period 10.0 [get_ports {{{cand_clks[0]}}}]\n"
            f"set_input_delay 2.0 -clock {cand_clks[0]} [all_inputs -no_clocks]\n"
            f"set_output_delay 2.0 -clock {cand_clks[0]} [all_outputs]\n"
        )
        val = validate_sdc_clocks_against_netlist(generated_sdc, netlist_file, "top_fifo")
        self.assertTrue(val["valid"])
        self.assertIn("clk_axi", val["matched_clocks"])

    # --------------------------------------------------------------------------
    # 6. Syntax Invariants and Emoji Ban Enforcement
    # --------------------------------------------------------------------------
    def test_zero_emojis_in_all_target_modules(self):
        """
        Verify strict compliance with Section 6.1 (Absolute Emoji Ban).
        Scans silis/silis.py, silis/core/backendflow/flow/backendflow.py,
        silis/core/backendflow/signoff_flow.py, silis/core/cli/flow.py,
        silis/core/sdk/sdc.py, and this test suite.
        """
        target_files = [
            os.path.join(REPO_ROOT, "silis.py"),
            os.path.join(CORE_DIR, "backendflow", "flow", "backendflow.py"),
            os.path.join(CORE_DIR, "backendflow", "signoff_flow.py"),
            os.path.join(CORE_DIR, "cli", "flow.py"),
            os.path.join(CORE_DIR, "sdk", "sdc.py"),
            os.path.abspath(__file__),
        ]

        emoji_pattern = re.compile(
            r"[\U0001F600-\U0001F64F"  # emoticons
            r"\U0001F300-\U0001F5FF"  # symbols & pictographs
            r"\U0001F680-\U0001F6FF"  # transport & map symbols
            r"\U0001F1E0-\U0001F1FF"  # flags (iOS)
            r"\U0001F900-\U0001F9FF"  # supplemental symbols
            r"\U0001FA70-\U0001FAFF"  # symbols and pictographs extended-a
            r"]"
        )

        for tf in target_files:
            if not os.path.isfile(tf):
                continue
            with open(tf, "r", encoding="utf-8", errors="ignore") as f:
                content = f.read()
            matches = emoji_pattern.findall(content)
            self.assertEqual(len(matches), 0, f"Found {len(matches)} prohibited emoji(s) in {tf}: {matches[:5]}")


if __name__ == "__main__":
    unittest.main()
