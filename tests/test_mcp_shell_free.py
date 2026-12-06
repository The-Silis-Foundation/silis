import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_SILIS_DIR = os.path.dirname(_TESTS_DIR)
_CORE_DIR = os.path.join(_SILIS_DIR, "core")
for _p in (_SILIS_DIR, _CORE_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from mcp.flow_state import compute_flow_state
from mcp.registry import SilisMCPContext


def _parse_tool_res(res: dict) -> dict:
    return json.loads(res["content"][0]["text"])


class TestMCPShellFree(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_cwd = os.getcwd()
        self._tmpdir = tempfile.mkdtemp(prefix="silis_mcp_sf_")
        self._ctxs = []

    def tearDown(self) -> None:
        for c in getattr(self, "_ctxs", []):
            pipe = getattr(c, "_pipeline", None)
            if pipe is not None:
                try:
                    pipe.close()
                except Exception:
                    pass
                c._pipeline = None
        try:
            from PyQt6.QtWidgets import QApplication
            app = QApplication.instance()
            if app:
                app.processEvents()
        except Exception:
            pass
        try:
            os.chdir(self._orig_cwd)
        except OSError:
            pass
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    @classmethod
    def tearDownClass(cls) -> None:
        import gc
        try:
            from PyQt6.QtWidgets import QApplication
            app = QApplication.instance()
            if app:
                for w in app.topLevelWidgets():
                    try:
                        w.close()
                        w.deleteLater()
                    except Exception:
                        pass
                app.processEvents()
                gc.collect()
                app.processEvents()
        except Exception:
            pass

    def _new_ctx_and_proj(self, name: str = "sf_proj", pdk: str = "sky130A", top: str = "cnt4"):
        ctx = SilisMCPContext(ide=None)
        self._ctxs.append(ctx)
        pdir = os.path.join(self._tmpdir, name)
        ctx.call_tool("project_manage", {"action": "create", "name": name, "top": top, "pdk": pdk, "loc": pdir})
        return ctx, pdir

    def test_01_authoring_tools_define_rtl_tb_sdc_upf_pin(self) -> None:
        ctx, pdir = self._new_ctx_and_proj("auth_proj", pdk="sky130A", top="cnt4")

        # define_rtl: lint FAIL on syntax error
        bad_rtl = _parse_tool_res(ctx.call_tool("define_rtl", {
            "filename": "cnt4.v",
            "content": "module cnt4(input clk, output reg [3:0] q); always @(posedge clk) q <= q + 1'b1; BAD_TOKEN endmodule\n",
            "lint": True,
        }))
        self.assertTrue(bad_rtl["ok"])
        self.assertFalse(bad_rtl["lint"]["ok"])
        self.assertTrue(len(bad_rtl["lint"]["errors"]) > 0)

        # define_rtl: lint PASS
        good_rtl = _parse_tool_res(ctx.call_tool("define_rtl", {
            "filename": "cnt4.v",
            "content": (
                "module cnt4(input clk, input rst_n, output reg [3:0] q);\n"
                "  always @(posedge clk or negedge rst_n) begin\n"
                "    if (!rst_n) q <= 4'd0;\n"
                "    else q <= q + 4'd1;\n"
                "  end\n"
                "endmodule\n"
            ),
            "lint": True,
            "return_ast_summary": True,
        }))
        self.assertTrue(good_rtl["ok"])
        self.assertTrue(good_rtl["lint"]["ok"])
        self.assertIn("cnt4", good_rtl["ast_summary"]["tree"])

        # define_tb: missing $dumpfile / $finish gentle warnings
        tb_warn = _parse_tool_res(ctx.call_tool("define_tb", {
            "filename": "tb_cnt4.v",
            "content": "module tb_cnt4; reg clk = 0; endmodule\n",
            "lint": False,
        }))
        self.assertTrue(tb_warn["ok"])
        self.assertTrue(any("$dumpfile" in w for w in tb_warn["warnings"]))
        self.assertTrue(any("$finish" in w for w in tb_warn["warnings"]))

        # define_sdc: structured + port validation warning on unknown port
        sdc_res = _parse_tool_res(ctx.call_tool("define_sdc", {
            "clocks": [{"name": "clk", "port": "clk", "period_ns": 10.0}],
            "input_delay_ns": 2.0,
            "output_delay_ns": 2.0,
            "validate_ports": True,
        }))
        self.assertTrue(sdc_res["ok"])
        self.assertEqual(sdc_res["port_warnings"], [])

        sdc_bad_port = _parse_tool_res(ctx.call_tool("define_sdc", {
            "filename": "bad.sdc",
            "content": "create_clock -name clk -period 10.0 [get_ports nonexistent_clk]\n",
            "validate_ports": True,
            "set_primary": False,
        }))
        self.assertTrue(any("nonexistent_clk" in w for w in sdc_bad_port["port_warnings"]))

        # write_upf: valid sky130A UPF
        upf_res = _parse_tool_res(ctx.call_tool("write_upf", {
            "domains": [{"name": "PD_TOP", "voltage": 1.8}],
            "validate_pdk": True,
        }))
        self.assertTrue(upf_res["ok"])
        self.assertTrue(os.path.isfile(upf_res["upf_path"]))

        # write_pin_config: valid + invalid directive warning + port warning
        pin_res = _parse_tool_res(ctx.call_tool("write_pin_config", {
            "edges": {"N": ["clk", "rst_n"], "S": ["q"]},
            "min_distance": 2.0,
            "bus_sort": True,
            "validate_against_ports": True,
        }))
        self.assertTrue(pin_res["ok"])
        self.assertEqual(pin_res["directive_warnings"], [])
        self.assertEqual(pin_res["port_warnings"], [])

        # write_upf on asap7 with power_switches must reject cleanly
        ctx_a, _ = self._new_ctx_and_proj("asap7_upf", pdk="asap7", top="cnt4")
        upf_a = ctx_a.call_tool("write_upf", {
            "domains": [{"name": "PD_CORE", "voltage": 0.7, "power_switches": [{"name": "sw1"}]}],
        })
        self.assertTrue(upf_a.get("isError"))
        self.assertEqual(_parse_tool_res(upf_a)["error_code"], "PDK_CAPABILITY_UNSUPPORTED")

    def test_02_workspace_file_ops_ast_and_symbol(self) -> None:
        ctx, pdir = self._new_ctx_and_proj("ws_proj", pdk="sky130A", top="alu")
        ctx.call_tool("define_rtl", {
            "filename": "alu.sv",
            "lint": False,
            "content": (
                "module alu #(parameter W = 8) (input logic clk, input logic [W-1:0] a, output logic [W-1:0] y);\n"
                "  function automatic logic [W-1:0] inc(input logic [W-1:0] v);\n"
                "    return v + 1;\n"
                "  endfunction\n"
                "  always_ff @(posedge clk) begin\n"
                "    y <= inc(a);\n"
                "  end\n"
                "endmodule\n"
            ),
        })

        # list
        ls = _parse_tool_res(ctx.call_tool("workspace_file", {"action": "list"}))
        self.assertIn(os.path.join("rtl", "alu.sv"), ls["files"])

        # read with line range & binary guard
        rd = _parse_tool_res(ctx.call_tool("workspace_file", {
            "action": "read", "path": "rtl/alu.sv", "start_line": 2, "max_lines": 3,
        }))
        self.assertTrue(rd["truncated"])
        self.assertEqual(rd["next_start_line"], 5)
        self.assertIn("2:   function automatic", rd["content"])
        sha0 = rd["sha256"]

        bin_path = os.path.join(pdir, "rtl", "blob.bin")
        with open(bin_path, "wb") as f:
            f.write(b"\x00\x01\x02")
        rd_bin = ctx.call_tool("workspace_file", {"action": "read", "path": "rtl/blob.bin"})
        self.assertTrue(rd_bin.get("isError"))

        # patch: expected_sha256 mismatch refused, exact patch succeeds
        bad_patch = ctx.call_tool("workspace_file", {
            "action": "patch", "path": "rtl/alu.sv",
            "old_text": "return v + 1;", "new_text": "return v + 2;",
            "expected_sha256": "0" * 64,
        })
        self.assertTrue(bad_patch.get("isError"))

        good_patch = _parse_tool_res(ctx.call_tool("workspace_file", {
            "action": "patch", "path": "rtl/alu.sv",
            "old_text": "return v + 1;", "new_text": "return v + 2;",
            "expected_sha256": sha0,
        }))
        self.assertTrue(good_patch["ok"])
        self.assertIn("-    return v + 1;", good_patch["diff"])
        self.assertIn("+    return v + 2;", good_patch["diff"])

        # search
        srch = _parse_tool_res(ctx.call_tool("workspace_file", {
            "action": "search", "pattern": "return v + 2;",
        }))
        self.assertEqual(len(srch["hits"]), 1)

        # read_ast (tree & json)
        ast_tree = _parse_tool_res(ctx.call_tool("workspace_file", {
            "action": "read_ast", "max_depth": 2, "format": "tree",
        }))
        self.assertIn("module alu", ast_tree["tree"])
        self.assertIn("function inc", ast_tree["tree"])

        # read_symbol
        sym = _parse_tool_res(ctx.call_tool("workspace_file", {
            "action": "read_symbol", "symbol": "alu.inc", "kind": "function",
        }))
        self.assertEqual(sym["start_line"], 2)
        self.assertEqual(sym["end_line"], 4)
        self.assertIn("return v + 2;", sym["content"])

        # delete silis.silisproj blocked + symlink escape blocked
        del_proj = ctx.call_tool("workspace_file", {"action": "delete", "path": "silis.silisproj"})
        self.assertTrue(del_proj.get("isError"))

        ext_file = os.path.join(self._tmpdir, "outside.v")
        with open(ext_file, "w") as f:
            f.write("module out; endmodule\n")
        sym_link = os.path.join(pdir, "rtl", "escape.v")
        os.symlink(ext_file, sym_link)
        esc_read = ctx.call_tool("workspace_file", {"action": "read", "path": "rtl/escape.v"})
        self.assertTrue(esc_read.get("isError"))

    def test_03_rtl_verify_and_waveform_debugging(self) -> None:
        ctx, pdir = self._new_ctx_and_proj("wave_proj", pdk="sky130A", top="cnt4")
        ctx.call_tool("define_rtl", {
            "filename": "cnt4.v",
            "lint": True,
            "content": (
                "module cnt4(input clk, input rst_n, output reg [3:0] q);\n"
                "  always @(posedge clk or negedge rst_n) begin\n"
                "    if (!rst_n) q <= 4'd0;\n"
                "    else q <= q + 4'd1;\n"
                "  end\n"
                "endmodule\n"
            ),
        })
        ctx.call_tool("define_tb", {
            "filename": "tb_cnt4.v",
            "lint": False,
            "content": (
                "`timescale 1ns/1ps\n"
                "module tb_cnt4;\n"
                "  reg clk = 0; reg rst_n = 0; wire [3:0] q;\n"
                "  cnt4 dut(.clk(clk), .rst_n(rst_n), .q(q));\n"
                "  always #5 clk = ~clk;\n"
                "  initial begin\n"
                "    $dumpfile(\"wave.vcd\"); $dumpvars(0, tb_cnt4);\n"
                "    #12 rst_n = 1;\n"
                "    #50 $finish;\n"
                "  end\n"
                "endmodule\n"
            ),
        })

        # Simulate (universal envelope from canonical rtl_verify)
        sim_env = _parse_tool_res(ctx.call_tool("rtl_verify", {
            "action": "simulate", "timeout_sec": 60, "wait_seconds": 60,
        }))
        self.assertEqual(sim_env["data"]["job"]["status"], "DONE")

        # wave_signals
        sigs = _parse_tool_res(ctx.call_tool("rtl_verify", {"action": "wave_signals"}))
        self.assertTrue(sigs["ok"])
        self.assertGreaterEqual(sigs["data"]["total_signals"], 3)

        # wave_sample
        samp = _parse_tool_res(ctx.call_tool("rtl_verify", {
            "action": "wave_sample", "signals": ["q", "rst_n"], "at_time": "25ns", "radix": "dec",
        }))
        self.assertEqual(samp["data"]["samples"][0]["values"]["rst_n"], "1")

        # wave_find
        wf = _parse_tool_res(ctx.call_tool("rtl_verify", {
            "action": "wave_find", "signal": "q", "value": 2, "occurrence": "first",
            "context_signals": ["rst_n"],
        }))
        self.assertEqual(wf["data"]["count"], 1)

        # wave_window
        ww = _parse_tool_res(ctx.call_tool("rtl_verify", {
            "action": "wave_window", "signals": ["q"], "clock": "posedge:clk", "max_rows": 10, "radix": "dec",
        }))
        self.assertGreaterEqual(ww["data"]["row_count"], 2)

        # wave_assert PASS and FAIL
        wa_pass = _parse_tool_res(ctx.call_tool("rtl_verify", {
            "action": "wave_assert",
            "checks": [{"signal": "rst_n", "expect": 0, "at_time": "5ns"}, {"signal": "rst_n", "expect": 1, "at_time": "20ns"}],
        }))
        self.assertTrue(wa_pass["data"]["passed"])

        wa_fail = ctx.call_tool("rtl_verify", {
            "action": "wave_assert",
            "checks": [{"signal": "rst_n", "expect": 1, "at_time": "5ns"}],
        })
        self.assertTrue(wa_fail.get("isError"))
        self.assertFalse(_parse_tool_res(wa_fail)["ok"])

    def test_04_def_inspect_and_bugs_fixed(self) -> None:
        ctx, pdir = self._new_ctx_and_proj("def_proj", pdk="asap7", top="blk")
        # Write a block-mode DEF (0 pads, core ring/stripes)
        def_p = os.path.join(pdir, "results", "blk_filled.def")
        os.makedirs(os.path.dirname(def_p), exist_ok=True)
        with open(def_p, "w") as f:
            f.write(
                "VERSION 5.8 ;\nDIVIDERCHAR \"/\" ;\nBUSBITCHARS \"[]\" ;\nDESIGN blk ;\n"
                "UNITS DISTANCE MICRONS 1000 ;\nDIEAREA ( 0 0 ) ( 100000 100000 ) ;\n"
                "COMPONENTS 1 ;\n- u0 BUFx3_ASAP7_75t_R + PLACED ( 10000 10000 ) N ;\nEND COMPONENTS\n"
                "SPECIALNETS 2 ;\n"
                "- VDD ( * VDD ) + USE POWER + ROUTED M5 1000 + SHAPE STRIPE ( 0 10000 ) ( 100000 10000 ) ;\n"
                "- VSS ( * VSS ) + USE GROUND + ROUTED M5 1000 + SHAPE STRIPE ( 0 20000 ) ( 100000 20000 ) ;\n"
                "END SPECIALNETS\nEND DESIGN\n"
            )

        for act in ("summary", "check", "pdn", "placement", "trace_electrons", "verify_all", "map", "components"):
            res = _parse_tool_res(ctx.call_tool("def_inspect", {"action": act, "max_items": 5}))
            self.assertTrue(res["ok"], msg=f"def_inspect({act}) failed: {res}")

        # Verify Bug 2 fix: block-mode asap7 must NOT report PD_TOP starved
        te = _parse_tool_res(ctx.call_tool("def_inspect", {"action": "trace_electrons"}))
        self.assertEqual(te["trace_electrons"]["starved_domains"], [])

    def test_05_flow_state_dag_job_wait_and_tools_list(self) -> None:
        # 1. no_project
        ctx = SilisMCPContext(ide=None)
        self._ctxs.append(ctx)
        fs0 = compute_flow_state(None, None)
        self.assertEqual(fs0["phase"], "no_project")
        self.assertEqual(fs0["next_step"]["tool"], "project")

        # 2. Pass 2B: 10 canonical tools in tools/list; legacy aliases callable in call_tool
        listed_names = [t["name"] for t in ctx.list_tools()]
        self.assertEqual(
            listed_names,
            ["pdk", "project", "workspace", "rtl", "constraints", "rtl_verify", "fps", "flow", "debug", "gui"],
        )

        # 3. DAG transitions + staleness rewind + asap7 unsupported_for_pdk
        pdir = os.path.join(self._tmpdir, "dag_asap7")
        ctx.call_tool("project_manage", {"action": "create", "name": "dag_asap7", "top": "top", "pdk": "asap7", "loc": pdir})
        proj, pipe = ctx._require_project()
        self.assertEqual(compute_flow_state(proj, pipe)["next_step"]["tool"], "rtl")

        rtl_r = _parse_tool_res(ctx.call_tool("define_rtl", {
            "filename": "top.v", "lint": False,
            "content": "module top(input clk, output reg y); always @(posedge clk) y <= ~y; endmodule\n",
        }))
        self.assertEqual(rtl_r["flow_state"]["next_step"]["tool"], "flow")
        self.assertEqual(rtl_r["flow_state"]["next_step"]["args"]["steps"], ["synth"])
        self.assertIn("gds", rtl_r["flow_state"]["unsupported_for_pdk"])
        self.assertIn("drc", rtl_r["flow_state"]["unsupported_for_pdk"])
        self.assertIn("padring", rtl_r["flow_state"]["unsupported_for_pdk"])

        # Simulate synth netlist creation -> next_step becomes fps
        nl_p = os.path.join(proj.netlist_dir, "top_netlist.v")
        os.makedirs(proj.netlist_dir, exist_ok=True)
        with open(nl_p, "w") as f:
            f.write("module top(input clk, output y); endmodule\n")
        self.assertEqual(compute_flow_state(proj, pipe)["next_step"]["tool"], "fps")

        # Staleness rewind: touch RTL newer than netlist
        time.sleep(0.02)
        with open(os.path.join(proj.rtl_dir, "top.v"), "a") as f:
            f.write("// edited\n")
        fs_stale = compute_flow_state(proj, pipe)
        self.assertEqual(fs_stale["artifacts"]["netlist"], "stale")
        self.assertEqual(fs_stale["next_step"]["args"]["steps"], ["synth"])

        # 4. job_control(action="wait")
        gate = threading.Event()
        def _bg(_p, _c):
            gate.wait(timeout=2.0)
            return {"ok": True}
        j = ctx.jobs.submit("wait_test", _bg, wait_seconds=0.0)
        threading.Timer(0.1, gate.set).start()
        w_res = _parse_tool_res(ctx.call_tool("job_control", {"action": "wait", "job_id": j["job_id"], "timeout_s": 5}))
        self.assertEqual(w_res["job"]["status"], "DONE")
        self.assertIn("flow_state", w_res)

    def test_06_silis_help_neutral_top_loaded(self) -> None:
        silis_py = os.path.join(_SILIS_DIR, "silis.py")
        res = subprocess.run(["/usr/bin/python3", silis_py, "-h"], capture_output=True, text=True, timeout=15)
        self.assertEqual(res.returncode, 0)
        out = res.stdout
        self.assertNotIn("AI Agents", out)
        self.assertNotIn("Human", out)
        self.assertIn("MCP Server & Python SDK", out)
        self.assertIn("--install-sdk", out)
        self.assertLess(out.index("MCP Server & Python SDK"), out.index("Interactive Shell & GUI"))


if __name__ == "__main__":
    unittest.main()
