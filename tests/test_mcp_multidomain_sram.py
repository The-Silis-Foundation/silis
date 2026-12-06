"""
silis/tests/test_mcp_multidomain_sram.py
Pass 3B end-to-end verification for multi-domain + SRAM macro SoCs over MCP:
  1. Nested-paren parameterized instance parsing (lowp_alu #(.W(16)) u_alu(...))
  2. Raw write_upf hydration into flow + fps(inspect)
  3. UPF-aware Yosys hierarchy preservation (ssa_synth.py)
  4. fps(budget) io_perimeter_budget & UNPLACED_MACROS pre-flight check
  5. Full E2E oki_casio_mips3-style design on sky130A via 10 canonical tools:
     compile_openram -> define_rtl -> define_sdc + write_upf -> synth -> auto_plan(chip) -> fps + place -> def_verify_all + def_trace_electrons (0 violations)
"""

import os
import sys
import tempfile
import unittest

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_SILIS_DIR = os.path.abspath(os.path.join(_TESTS_DIR, ".."))
_CORE_DIR = os.path.join(_SILIS_DIR, "core")
for _p in (_SILIS_DIR, _CORE_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from mcp.registry import SilisMCPContext
from synthesisscripts.ssa_synth import build_ssa_synthesis_scripts


class TestMCPMultidomainSRAM(unittest.TestCase):
    def setUp(self) -> None:
        self._ctxs = []
        self._orig_cwd = os.getcwd()

    def tearDown(self) -> None:
        for ctx in self._ctxs:
            pipe = getattr(ctx, "_pipeline", None)
            if pipe is not None:
                try:
                    pipe.close()
                except Exception:
                    pass
                ctx._pipeline = None
        try:
            os.chdir(self._orig_cwd)
        except OSError:
            pass

    def _call(self, ctx: SilisMCPContext, name: str, args: dict) -> dict:
        res = ctx.call_tool(name, args)
        return res["structuredContent"]

    def _wait_job(self, ctx: SilisMCPContext, sc: dict, timeout_s: float = 180.0) -> dict:
        job = sc["data"]["job"]
        if job["status"] in ("PENDING", "RUNNING"):
            job = self._call(ctx, "flow", {"action": "wait", "job_id": job["job_id"], "timeout_s": timeout_s})["data"]["job"]
        return job

    def test_01_nested_paren_ast_and_ssa_synth_hierarchy(self) -> None:
        ctx = SilisMCPContext(ide=None)
        self._ctxs.append(ctx)
        with tempfile.TemporaryDirectory(prefix="silis_3b_ast_") as td:
            self._call(ctx, "project", {"action": "create", "name": "ast_p", "top": "top_soc", "pdk": "sky130A", "loc": td})
            self._call(ctx, "rtl", {
                "action": "define_rtl",
                "filename": "lowp_alu.v",
                "lint": False,
                "content": "module lowp_alu #(parameter W=16)(input [W-1:0] a, input [W-1:0] b, output [W-1:0] y); assign y = a + b; endmodule\n",
            })
            self._call(ctx, "rtl", {
                "action": "define_rtl",
                "filename": "top_soc.v",
                "lint": False,
                "content": (
                    "module top_soc(input [15:0] alu_a, input [15:0] alu_b, output [15:0] alu_y);\n"
                    "  lowp_alu #(.W(16)) u_alu(.a(alu_a), .b(alu_b), .y(alu_y));\n"
                    "endmodule\n"
                ),
            })
            ast_r = self._call(ctx, "workspace", {"action": "read_ast", "path": "rtl/top_soc.v", "max_depth": 2})
            self.assertTrue(ast_r["ok"])
            children = ast_r["data"]["files"][0]["nodes"][0]["children"]
            insts = {c["name"]: c["master"] for c in children if c["kind"] == "instance"}
            self.assertEqual(insts.get("u_alu"), "lowp_alu")

            sym_r = self._call(ctx, "workspace", {"action": "read_symbol", "path": "rtl/top_soc.v", "symbol": "u_alu", "kind": "instance"})
            self.assertTrue(sym_r["ok"])
            self.assertEqual(sym_r["data"]["name"], "u_alu")

            # Verify UPF-aware ssa_synth preserves u_alu / lowp_alu hierarchy
            upf_p = os.path.join(td, "power", "top_soc.upf")
            os.makedirs(os.path.dirname(upf_p), exist_ok=True)
            with open(upf_p, "w", encoding="utf-8") as f:
                f.write("create_power_domain PD_TOP -include_scope\ncreate_power_domain PD_ALU -elements {u_alu}\n")
            ys, _, _ = build_ssa_synthesis_scripts(
                root=td,
                base="top_soc",
                repo_root=_SILIS_DIR,
                pdk_name="sky130A",
                active_pdk=None,
                read_cmd=f"read_verilog {td}/rtl/lowp_alu.v\nread_verilog {td}/rtl/top_soc.v\n",
                upf_file=upf_p,
            )
            self.assertIn("synth -top top_soc", ys)
            self.assertIn("setattr -set keep_hierarchy 1 lowp_alu", ys)

    def test_02_full_multidomain_sram_oki_casio_mips3_e2e(self) -> None:
        ctx = SilisMCPContext(ide=None)
        self._ctxs.append(ctx)
        with tempfile.TemporaryDirectory(prefix="silis_3b_e2e_") as td:
            r_c = self._call(ctx, "project", {"action": "create", "name": "oki_mips_3b", "top": "oki_mips_top", "pdk": "sky130A", "loc": td})
            self.assertTrue(r_c["ok"])

            # 1. Compile OpenRAM 512B (cached SRAM macro on sky130A)
            ram_sc = self._call(ctx, "flow", {
                "action": "run",
                "steps": ["compile_openram"],
                "word_size": 32,
                "num_words": 128,
                "write_size": 8,
                "num_rw_ports": 1,
                "wait_seconds": 120,
            })
            ram_job = self._wait_job(ctx, ram_sc, timeout_s=120.0)
            self.assertEqual(ram_job["status"], "DONE", ram_job)
            ram_info = ram_job["result"]["openram"]
            macro_name = ram_info["macro_name"]
            self.assertIn("width_um", ram_info)
            self.assertIn("height_um", ram_info)

            # 2. Author multi-domain RTL + hierarchical SRAM wrapper
            self._call(ctx, "rtl", {
                "action": "define_rtl",
                "filename": "lowp_alu.v",
                "lint": True,
                "content": (
                    "module lowp_alu #(parameter W=16)(\n"
                    "  input clk, input rst_n, input [W-1:0] a, input [W-1:0] b, output reg [W-1:0] y\n"
                    ");\n"
                    "  always @(posedge clk or negedge rst_n) begin\n"
                    "    if (!rst_n) y <= {W{1'b0}};\n"
                    "    else y <= a + b;\n"
                    "  end\n"
                    "endmodule\n"
                ),
            })
            self._call(ctx, "rtl", {
                "action": "define_rtl",
                "filename": "switched_disp_ctrl.v",
                "lint": True,
                "content": (
                    "module switched_disp_ctrl(input clk, input rst_n, input [7:0] din, output reg [7:0] dout);\n"
                    "  always @(posedge clk or negedge rst_n) begin\n"
                    "    if (!rst_n) dout <= 8'd0;\n"
                    "    else dout <= din ^ 8'h5A;\n"
                    "  end\n"
                    "endmodule\n"
                ),
            })
            self._call(ctx, "rtl", {
                "action": "define_rtl",
                "filename": "sram_1k_wrapper.v",
                "lint": False,
                "content": (
                    f"module sram_1k_wrapper(input clk, input csb, input web, input [6:0] addr, input [31:0] din, output [31:0] dout);\n"
                    f"  {macro_name} u_bank0(.clk0(clk), .csb0(csb), .web0(web), .wmask0(4'hF), .addr0(addr), .din0(din), .dout0(dout));\n"
                    f"endmodule\n"
                ),
            })
            self._call(ctx, "rtl", {
                "action": "define_rtl",
                "filename": "oki_mips_top.v",
                "lint": False,
                "content": (
                    "module oki_mips_top(\n"
                    "  input clk, input rst_n, input csb, input web, input [6:0] addr,\n"
                    "  input [15:0] a, input [15:0] b, output [15:0] alu_y, output [7:0] disp_out, output [31:0] sram_q\n"
                    ");\n"
                    "  lowp_alu #(.W(16)) u_alu(.clk(clk), .rst_n(rst_n), .a(a), .b(b), .y(alu_y));\n"
                    "  switched_disp_ctrl u_disp(.clk(clk), .rst_n(rst_n), .din(alu_y[7:0]), .dout(disp_out));\n"
                    "  sram_1k_wrapper u_sram_1k(.clk(clk), .csb(csb), .web(web), .addr(addr), .din({16'd0, alu_y}), .dout(sram_q));\n"
                    "endmodule\n"
                ),
            })

            # 3. Author SDC + raw UPF (verifying hydration into fps(inspect))
            self._call(ctx, "constraints", {
                "action": "define_sdc",
                "clocks": [{"name": "clk", "port": "clk", "period_ns": 20.0}],
                "input_delay_ns": 2.0,
                "output_delay_ns": 2.0,
            })
            upf_res = self._call(ctx, "constraints", {
                "action": "write_upf",
                "stage_into_flow": True,
                "content": (
                    "create_supply_port VDD -direction in\n"
                    "create_supply_port VSS -direction in\n"
                    "create_supply_port VDD_ALU -direction in\n"
                    "create_power_domain PD_TOP -include_scope\n"
                    "create_supply_net VDD -domain PD_TOP\n"
                    "create_supply_net VSS -domain PD_TOP\n"
                    "set_domain_supply_net PD_TOP -primary_power_net VDD -primary_ground_net VSS -voltage 1.80\n"
                    "create_power_domain PD_ALU -elements {u_alu}\n"
                    "create_supply_net VDD_ALU -domain PD_ALU\n"
                    "set_domain_supply_net PD_ALU -primary_power_net VDD_ALU -primary_ground_net VSS -voltage 1.20\n"
                    "create_power_domain PD_DISP -elements {u_disp}\n"
                    "create_supply_net VDD_DISP_SW -domain PD_DISP\n"
                    "set_domain_supply_net PD_DISP -primary_power_net VDD_DISP_SW -primary_ground_net VSS -voltage 1.80\n"
                    "create_power_switch PSW_DISP -domain PD_DISP -input_supply_port {VIN VDD} -output_supply_port {VOUT VDD_DISP_SW} -control_port {SLEEP_N disp_iso_en}\n"
                    "set_isolation ISO_DISP -domain PD_DISP -applies_to outputs -clamp_value 0\n"
                    "set_level_shifter LS_ALU -domain PD_ALU -applies_to outputs -rule low_to_high -location parent\n"
                ),
            })
            self.assertTrue(upf_res["ok"], upf_res)

            insp = self._call(ctx, "fps", {"action": "inspect"})
            dom_names = [d["name"] for d in insp["data"]["config"]["power"]["domains"]]
            self.assertIn("PD_ALU", dom_names)
            self.assertIn("PD_DISP", dom_names)

            # 4. Run synth
            s_job = self._wait_job(ctx, self._call(ctx, "flow", {"action": "run", "steps": ["synth"], "wait_seconds": 120}))
            self.assertEqual(s_job["status"], "DONE", s_job)

            # 5. Budget check includes io_perimeter_budget; unplaced macro pre-flight fails fast
            bud = self._call(ctx, "fps", {"action": "budget", "kind": "core_budget"})
            self.assertIn("io_perimeter_budget", bud["data"]["budget"])
            self.assertGreater(bud["data"]["budget"]["io_perimeter_budget"]["min_chip_die_um"], 500.0)

            unplaced_res = ctx.call_tool("flow", {"action": "run", "steps": ["fps"], "wait_seconds": 30})
            self.assertTrue(unplaced_res.get("isError"))
            self.assertEqual(unplaced_res["structuredContent"]["error"]["code"], "UNPLACED_MACROS")

            # 6. auto_plan(mode="chip", apply=True) -> flow(["fps", "place"]) -> def_verify_all + def_trace_electrons
            ap = self._call(ctx, "fps", {"action": "auto_plan", "mode": "chip", "apply": True})
            self.assertTrue(ap["ok"], ap)
            self.assertTrue(ap["data"]["applied"])
            self.assertTrue(os.path.isfile(os.path.join(td, ".silis_fp_session.json")))
            self.assertEqual(ap["data"]["collision_check"]["total_violations"], 0, ap["data"]["collision_check"])

            fp_job = self._wait_job(ctx, self._call(ctx, "flow", {"action": "run", "steps": ["fps", "place"], "wait_seconds": 180}), timeout_s=180.0)
            self.assertEqual(fp_job["status"], "DONE", fp_job)

            ver = self._call(ctx, "debug", {"action": "def_verify_all", "stage": "placed", "max_items": 10})
            self.assertTrue(ver["ok"], ver)
            self.assertEqual(ver["data"]["check"]["total_violations"], 0, ver)

            elec = self._call(ctx, "debug", {"action": "def_trace_electrons", "stage": "placed"})
            self.assertTrue(elec["ok"], elec)
            te = elec["data"]["trace_electrons"]
            self.assertEqual(len(te.get("starved_domains") or []), 0, elec)

    def test_03_compact_multidomain_cts_route_fill_and_lvs(self):
        """Compact block-mode multi-domain design runs cts -> route -> fill and LVSEngine macro resolution cleanly."""
        with tempfile.TemporaryDirectory(prefix="silis_3c_compact_") as td:
            ctx = SilisMCPContext(ide=None)
            self._ctxs.append(ctx)
            self.assertTrue(self._call(ctx, "project", {"action": "create", "location": td, "name": "compact_3c", "pdk": "sky130A", "top_module": "cmp_top"})["ok"])
            self.assertTrue(self._call(ctx, "rtl", {"action": "define_rtl", "filename": "lowp_alu.v", "top_module": "cmp_top", "content": (
                "module lowp_alu(input clk, input rst_n, input [3:0] a, input [3:0] b, output reg [3:0] y);\n"
                "  always @(posedge clk or negedge rst_n) begin\n"
                "    if (!rst_n) y <= 4'h0;\n"
                "    else y <= a ^ b;\n"
                "  end\n"
                "endmodule\n"
            )})["ok"])
            self.assertTrue(self._call(ctx, "rtl", {"action": "define_rtl", "filename": "cmp_top.v", "top_module": "cmp_top", "content": (
                "module cmp_top(input clk, input rst_n, input [3:0] a, input [3:0] b, output [3:0] y);\n"
                "  lowp_alu u_alu(.clk(clk), .rst_n(rst_n), .a(a), .b(b), .y(y));\n"
                "endmodule\n"
            )})["ok"])
            self._call(ctx, "constraints", {"action": "define_sdc", "clocks": [{"name": "clk", "port": "clk", "period_ns": 20.0}]})
            self._call(ctx, "constraints", {
                "action": "write_upf",
                "stage_into_flow": True,
                "content": (
                    "create_power_domain PD_TOP -include_scope\n"
                    "create_supply_net VDD -domain PD_TOP\n"
                    "set_domain_supply_net PD_TOP -primary_power_net VDD -primary_ground_net VSS -voltage 1.80\n"
                    "create_power_domain PD_ALU -elements {u_alu}\n"
                    "create_supply_net VDD_ALU -domain PD_ALU\n"
                    "set_domain_supply_net PD_ALU -primary_power_net VDD_ALU -primary_ground_net VSS -voltage 1.20\n"
                    "set_isolation iso_alu -domain PD_ALU -clamp_value 0 -applies_to outputs\n"
                    "set_level_shifter ls_alu -domain PD_ALU -applies_to outputs -rule low_to_high -location parent\n"
                ),
            })
            self._wait_job(ctx, self._call(ctx, "flow", {"action": "run", "steps": ["synth"], "wait_seconds": 120}), timeout_s=120.0)
            ap = self._call(ctx, "fps", {"action": "auto_plan", "mode": "block", "apply": True})
            self.assertTrue(ap["ok"], ap)

            post_job = self._wait_job(
                ctx,
                self._call(ctx, "flow", {"action": "run", "steps": ["fps", "place", "cts", "route", "fill"], "wait_seconds": 240}),
                timeout_s=240.0,
            )
            self.assertEqual(post_job["status"], "DONE", post_job)

            from core.lvs.lvs_engine import LVSEngine
            lvs_eng = LVSEngine(td, top_module="cmp_top", pdk="sky130A")
            schem_sp = lvs_eng.convert_verilog_to_spice()
            self.assertTrue(os.path.isfile(schem_sp), schem_sp)


if __name__ == "__main__":
    unittest.main()
