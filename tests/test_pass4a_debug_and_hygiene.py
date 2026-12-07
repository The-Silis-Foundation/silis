"""
Pass 4A Pure-Python Unit Tests:
- debug(action="scan_log") universal log parser + cache
- Log-gated flow_state (.silis_flow_state.json) + STALE invalidation
- rtl(action="probe_waves") over synthetic VCD
- debug(action="arch_audit")
- workspace(tree/write/move), Project path dedup/prune, generated_macros info
- PlacementContainmentError, atomic fps(declare) rollback, SilisEDAError in call_tool,
  DefInspector LRU cache, and retired tool-name purge from MCP_INSTRUCTIONS / prompts.
"""

import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

_SILIS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _SILIS_DIR not in sys.path:
    sys.path.insert(0, _SILIS_DIR)


class TestPass4ADebugAndHygiene(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="silis_pass4a_")
        self.proj_dir = os.path.join(self.tmp, "demo_chip")
        for d in ("rtl", "tb", "constr", "power", "io", "macros", "results", "reports", "netlist"):
            os.makedirs(os.path.join(self.proj_dir, d), exist_ok=True)
        self.proj_cfg = {
            "name": "demo_chip",
            "top_module": "demo_top",
            "pdk": "sky130A",
            "rtl_files": [],
            "tb_files": [],
            "sdc_files": [],
            "macros": {},
        }
        with open(os.path.join(self.proj_dir, "demo_chip.silisproj"), "w") as f:
            json.dump(self.proj_cfg, f)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    # 1. Universal log_scanner
    def test_scan_log_parses_all_tools_and_caches(self):
        from core.sdk.log_scanner import scan_stage_log, scan_all_logs

        with open(os.path.join(self.proj_dir, "reports", "lint.log"), "w") as f:
            f.write("%Warning-WIDTH: rtl/a.v:12:3: Operator ASSIGN expects 8 bits\n%Error: rtl/a.v:20: syntax error\n")
        with open(os.path.join(self.proj_dir, "reports", "synthesis.log"), "w") as f:
            f.write("Warning: Latch inferred for signal 'q_reg'\nERROR: Module 'missing_blk' not found.\n")
        with open(os.path.join(self.proj_dir, "reports", "place.log"), "w") as f:
            f.write("[WARNING DPL-0034] Detailed placement warning\n[ERROR DPL-0036] Could not legalize cell u1\n")
        with open(os.path.join(self.proj_dir, "reports", "drc.rpt"), "w") as f:
            f.write("Total DRC violations: 3\nMetal1 spacing < 0.14um (2 violations)\n")

        proj = SimpleNamespace(root_dir=self.proj_dir, results_dir=os.path.join(self.proj_dir, "results"))
        lint_res = scan_stage_log(proj, "lint", max_items=10)
        self.assertEqual(lint_res["status"], "ERROR")
        self.assertEqual(lint_res["error_count"], 1)
        self.assertEqual(lint_res["warning_count"], 1)

        # Second call hits cache (identical object/values)
        lint_res2 = scan_stage_log(proj, "lint", max_items=10)
        self.assertEqual(lint_res["error_count"], lint_res2["error_count"])

        all_res = scan_all_logs(proj, max_items=10)
        self.assertEqual(all_res["status"], "ERROR")
        self.assertGreaterEqual(all_res["error_count"], 3)
        self.assertIn("drc", all_res["stages"])
        self.assertEqual(all_res["stages"]["drc"]["status"], "ERROR")

    # 2. Flow state persistence, log_check gates, and STALE invalidation
    def test_flow_state_gates_and_staleness(self):
        from core.mcp.flow_state import (
            ORDERED_FLOW_GATES,
            compute_flow_state,
            record_flow_stage,
            record_debug_audit,
        )

        self.assertIn("log_check:lint", ORDERED_FLOW_GATES)
        self.assertIn("log_check:synth", ORDERED_FLOW_GATES)

        from core.sdk.project import Project
        rtl_a = os.path.join(self.proj_dir, "rtl", "a.v")
        with open(rtl_a, "w") as f:
            f.write("module a; endmodule\n")
        proj = Project.load(self.proj_dir)
        proj.add_rtl(rtl_a)
        proj.get_def = lambda stage=None: def_p

        with open(os.path.join(self.proj_dir, "reports", "lint.log"), "w") as f:
            f.write("%Error: rtl/a.v:1:1: syntax error\n")
        def_p = os.path.join(self.proj_dir, "results", "temp.def")
        with open(def_p, "w") as f:
            f.write("DESIGN demo_top ;\nEND DESIGN\n")

        record_flow_stage(proj, "lint", status="PASS")
        st = compute_flow_state(proj, None)
        self.assertIn("scan_log", st.get("recommended_next_action", ""))

        # Record debug audit against def_p, then touch def_p to trigger STALE
        record_debug_audit(proj, "def_check", {"total_violations": 0}, def_path=def_p)
        st_fresh = compute_flow_state(proj, None)
        self.assertEqual(st_fresh["debug_audits"]["def_check"]["status"], "PASS")

        # Advance mtime_ns on DEF
        ns_now = os.stat(def_p).st_mtime_ns + 5_000_000_000
        os.utime(def_p, ns=(ns_now, ns_now))
        st_stale = compute_flow_state(proj, None)
        self.assertEqual(st_stale["debug_audits"]["def_check"]["status"], "STALE")

    # 3. rtl(action="probe_waves") over synthetic VCD
    def test_probe_waves_vcd(self):
        from core.mcp.wave_verify import handle_rtl_verify

        vcd_p = os.path.join(self.proj_dir, "results", "sim.vcd")
        with open(vcd_p, "w") as f:
            f.write(
                "$timescale 1ns $end\n"
                "$scope module tb $end\n"
                "$var wire 1 ! clk $end\n"
                "$var wire 8 \" data [7:0] $end\n"
                "$upscope $end\n"
                "$enddefinitions $end\n"
                "#0\n0!\nb00000000 \"\n"
                "#5\n1!\nb00001010 \"\n"
                "#10\n0!\n"
                "#15\n1!\nb11111111 \"\n"
                "#20\n0!\n"
            )
        proj = SimpleNamespace(
            root_dir=self.proj_dir,
            top_module="demo_top",
            results_dir=os.path.join(self.proj_dir, "results"),
        )
        res = handle_rtl_verify(
            None,
            proj,
            None,
            {
                "action": "probe_waves",
                "vcd_path": vcd_p,
                "signals": ["clk", "data"],
                "trigger": "clk == 1",
                "window_before": 5,
                "window_after": 5,
                "max_events": 10,
            },
        )
        self.assertTrue(res["ok"])
        self.assertGreaterEqual(len(res["transitions"]), 2)
        self.assertEqual(res["trigger_time"], 5)

    # 4. debug(action="arch_audit")
    def test_arch_audit(self):
        from core.sdk.introspection import PhysicalDesignIntrospector

        with open(os.path.join(self.proj_dir, "reports", "area.rpt"), "w") as f:
            json.dump(
                {
                    "design": {
                        "area": 12000.0,
                        "num_cells": 450,
                        "num_cells_by_type": {"sky130_fd_sc_hd__dfxtp_1": 100, "sky130_fd_sc_hd__nand2_1": 350},
                    },
                    "modules": {
                        "\\sub_alu": {"area": 8000.0, "num_cells": 300},
                        "\\sub_ctrl": {"area": 4000.0, "num_cells": 150},
                    },
                },
                f,
            )
        with open(os.path.join(self.proj_dir, "reports", "synthesis.log"), "w") as f:
            f.write("Warning: Latch inferred for signal 'bad_latch'\nModule `sram_32x128' is not part of the design.\n")
        nl_p = os.path.join(self.proj_dir, "netlist", "demo_top_netlist.v")
        with open(nl_p, "w") as f:
            f.write(
                "module demo_top(input clk, input a, output q);\n"
                "  wire n1;\n"
                "  sky130_fd_sc_hd__nand2_1 u_comb (.A(a), .B(a), .Y(n1));\n"
                "  sky130_fd_sc_hd__dfxtp_1 u_seq (.CLK(clk), .D(n1), .Q(q));\n"
                "endmodule\n"
            )

        fp_stub = SimpleNamespace(
            _discover_netlist_instances=lambda: [
                ("u_comb", "sky130_fd_sc_hd__nand2_1"),
                ("u_seq", "sky130_fd_sc_hd__dfxtp_1"),
            ]
        )
        proj = SimpleNamespace(
            root_dir=self.proj_dir,
            top_module="demo_top",
            pdk="sky130A",
            get_netlist=lambda: nl_p,
            get_floorplan=lambda: fp_stub,
            macros=[],
        )
        intro = PhysicalDesignIntrospector(SimpleNamespace(project=proj))
        audit = intro.arch_audit()
        self.assertEqual(audit["stdcell_area_um2"], 12000.0)
        self.assertEqual(audit["sequential_cells"], 1)
        self.assertEqual(audit["combinational_cells"], 1)
        self.assertTrue(any("bad_latch" in str(x) for x in audit["inferred_latches"]))
        self.assertIn("sram_32x128", audit["blackboxes"])
        self.assertIsNotNone(audit["recommended_compact_core_um"])

    # 5. workspace(tree/write/move), Project dedup/prune, generated_macros
    def test_workspace_tree_write_move_and_project_hygiene(self):
        from core.mcp.workspace import handle_workspace_file, _strip_subdir_prefix
        from core.sdk.project import Project

        self.assertEqual(_strip_subdir_prefix("./rtl/rtl/foo.v", "rtl"), "foo.v")

        proj = Project.load(self.proj_dir)
        reg = SimpleNamespace(ide=None, _run_gui=lambda fn, wait=False: None)

        w_res = handle_workspace_file(
            reg,
            proj,
            {"action": "write", "path": "rtl/sub/unit.v", "content": "module unit; endmodule\n"},
        )
        self.assertTrue(w_res["ok"])
        self.assertIn("file", w_res)
        self.assertEqual(len(proj.rtl_files), 1)

        # Duplicate add_rtl should not duplicate
        proj.add_rtl(os.path.join(self.proj_dir, "rtl", "sub", "unit.v"))
        self.assertEqual(len(proj.rtl_files), 1)

        m_res = handle_workspace_file(
            reg,
            proj,
            {"action": "move", "src": "rtl/sub/unit.v", "dst": "rtl/unit_moved.v"},
        )
        self.assertTrue(m_res["ok"])
        self.assertTrue(os.path.isfile(os.path.join(self.proj_dir, "rtl", "unit_moved.v")))
        self.assertFalse(os.path.isfile(os.path.join(self.proj_dir, "rtl", "sub", "unit.v")))
        self.assertTrue(any(p.endswith("unit_moved.v") for p in proj.rtl_files))

        t_res = handle_workspace_file(reg, proj, {"action": "tree", "max_depth": 3})
        self.assertTrue(any("unit_moved.v" in e for e in t_res["entries"]))

        # OpenRAM generated macro metadata
        stub_v = os.path.join(self.proj_dir, "macros", "sram_32x64.v")
        with open(stub_v, "w") as f:
            f.write("module sram_32x64(); endmodule\n")
        proj.macros.append({"name": "sram_32x64", "verilog": stub_v, "lef": "macros/sram_32x64.lef"})
        gm = proj.get_generated_macros_info()
        self.assertEqual(len(gm), 1)
        self.assertEqual(gm[0]["macro_name"], "sram_32x64")

    # 6. Backend fixes: PlacementContainmentError, atomic fps rollback, SilisEDAError, DefInspector cache, retired names
    def test_backend_guards_and_retired_tool_purge(self):
        from core.sdk.exceptions import PlacementContainmentError, SilisEDAError
        from core.mcp.fps_tool import handle_fps
        from core.mcp.protocol import SilisMCPServer, _MCPSession
        from core.mcp.registry import SilisMCPContext

        err = PlacementContainmentError("u_ram", (10, 10, 200, 200), (20, 20, 150, 150), "core")
        self.assertIn("u_ram", str(err))
        self.assertEqual(err.instance_name, "u_ram")

        # Atomic fps(declare) rollback when verify_legal_placement raises PlacementContainmentError
        saved_macros = [{"inst": "u0", "x": 30.0, "y": 30.0}]
        fp_mock = MagicMock()
        fp_mock.verify_legal_placement.side_effect = PlacementContainmentError("u_bad", (0, 0, 10, 10), (20, 20, 100, 100))
        pipe_mock = MagicMock()
        pipe_mock._spec_fps = {"floorplan": {"die_w": 500.0, "die_h": 500.0}}
        pipe_mock.fp = fp_mock
        proj_mock = SimpleNamespace(
            root_dir=self.proj_dir,
            top_module="demo_top",
            pdk="sky130A",
            rtl_files=[],
            tb_files=[],
            sdc_files=[],
            results_dir=os.path.join(self.proj_dir, "results"),
            get_def=lambda stage=None: None,
            get_upf_file=lambda: None,
            get_floorplan=lambda: fp_mock,
            get_macro_lefs_and_libs=lambda: ([], []),
            saved_floorplan={"macros": list(saved_macros), "die": {"w": 500.0, "h": 500.0}},
            save=MagicMock(),
        )
        with self.assertRaises(PlacementContainmentError):
            handle_fps(
                SimpleNamespace(ide=None, _run_gui=lambda fn, wait=False: None),
                proj_mock,
                pipe_mock,
                {
                    "action": "declare",
                    "spec": {
                        "floorplan": {
                            "die_w": 600.0,
                            "die_h": 600.0,
                            "macros": [{"inst": "u_bad", "master": "sram", "x": 0.0, "y": 0.0}],
                        }
                    },
                },
            )
        self.assertEqual(proj_mock.saved_floorplan["macros"], saved_macros)

        # Retired pre-10-tool names purged from initialize instructions and prompts
        retired = ("sources_manage", "flow_run", "job_control", "floorplan_patch", "io_configure", "pdn_configure", "rtl_synth", "project_manage")
        reg = SilisMCPContext(project_path=None, ide=None)
        srv = SilisMCPServer(reg)
        init_resp = srv._dispatch_rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}, _MCPSession(session_id="test"))
        instr = init_resp["result"]["instructions"]
        for rname in retired:
            self.assertNotIn(rname, instr, f"Retired tool '{rname}' leaked into initialize instructions")

        for pname in ("silis_rtl_to_gds", "silis_fix_drc_or_timing"):
            ptxt = reg.get_prompt(pname, {"project_name": "demo"})["messages"][0]["content"]["text"]
            for rname in retired:
                self.assertNotIn(rname, ptxt, f"Retired tool '{rname}' leaked into prompt '{pname}'")

        # call_tool treats SilisEDAError as expected structured error
        reg._c_debug = MagicMock(side_effect=SilisEDAError("Synthetic EDA violation"))
        reg._tools["debug"] = ("desc", {"type": "object", "properties": {"action": {"type": "string", "enum": ["qor"]}}}, reg._c_debug)
        resp = reg.call_tool("debug", {"action": "qor"})
        self.assertTrue(resp["isError"])
        body = json.loads(resp["content"][0]["text"])
        self.assertFalse(body["ok"])
        self.assertEqual(body["error"]["code"], "SILISEDAERROR")

        # DefInspector LRU cache in _t_def_inspect
        def_p = os.path.join(self.proj_dir, "results", "temp.def")
        with open(def_p, "w") as f:
            f.write("VERSION 5.8 ;\nDESIGN demo_top ;\nUNITS DISTANCE MICRONS 1000 ;\nDIEAREA ( 0 0 ) ( 100000 100000 ) ;\nEND DESIGN\n")
        reg._project = proj_mock
        reg._pipeline = pipe_mock
        proj_mock.get_def = lambda stage=None: def_p
        with patch("core.sdk.def_inspector.DefInspector") as mock_di:
            mock_di.return_value.get_summary.return_value = {"design": "demo_top"}
            reg._t_def_inspect({"action": "summary"})
            reg._t_def_inspect({"action": "summary"})
            self.assertEqual(mock_di.call_count, 1)
            ns_now = os.stat(def_p).st_mtime_ns + 5_000_000_000
            os.utime(def_p, ns=(ns_now, ns_now))
            reg._t_def_inspect({"action": "summary"})
            self.assertEqual(mock_di.call_count, 2)


if __name__ == "__main__":
    unittest.main()
