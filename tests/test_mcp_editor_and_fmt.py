"""
silis/tests/test_mcp_editor_and_fmt.py
Tests for Pass 3A:
  - format_verilog: minified RTL -> clean 2-space indented code, preserves for(...) & comments/directives, idempotent, Verilator-clean
  - define_rtl(subdir="rtl") & define_tb(subdir="tb") zero double-nesting
  - Diff computation + live Monaco apply_mcp_file_edit (new tab + in-place reload) & debounced/non-blocking IDE sync
  - InteractiveFloorplannerWidget responsive layout & reload_from_session()
"""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_SILIS_DIR = os.path.abspath(os.path.join(_TESTS_DIR, ".."))
_CORE_DIR = os.path.join(_SILIS_DIR, "core")
for _p in (_SILIS_DIR, _CORE_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from mcp.registry import SilisMCPContext
from mcp.verilog_fmt import format_verilog
from mcp.workspace import _compute_diff_meta


class TestMCPEditorAndFmt(unittest.TestCase):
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

    def test_01_format_verilog_idempotent_and_verilator_clean(self) -> None:
        minified = (
            "`timescale 1ns/1ps\n"
            "// Compressed processor block\n"
            "module oki_mini #(parameter W=8)(input clk, input rst_n, input [W-1:0] d, output reg [W-1:0] q, output reg [W-1:0] mem_out);\n"
            "reg [W-1:0] mem [0:63]; integer i;\n"
            "always @(posedge clk or negedge rst_n) begin if(!rst_n) begin q<=0; mem_out<=0; for(i=0; i<64; i=i+1) mem[i]<=0; end else begin q<=d; mem_out<=mem[d[5:0]]; end end\n"
            "endmodule\n"
        )
        fmt1 = format_verilog(minified)
        fmt2 = format_verilog(fmt1)
        self.assertEqual(fmt1, fmt2)
        self.assertIn("`timescale 1ns/1ps\n", fmt1)
        self.assertIn("// Compressed processor block\n", fmt1)
        self.assertIn("for(i=0; i<64; i=i+1)", fmt1)
        self.assertGreater(len(fmt1.splitlines()), 12)
        self.assertTrue(any(ln.startswith("  ") for ln in fmt1.splitlines()))

        verilator_bin = os.path.join(_SILIS_DIR, "third-party", "bin", "verilator")
        if os.path.isfile(verilator_bin):
            with tempfile.TemporaryDirectory(prefix="silis_fmt_v_") as td:
                vpath = os.path.join(td, "oki_mini.v")
                with open(vpath, "w", encoding="utf-8") as f:
                    f.write(fmt1)
                proc = subprocess.run([verilator_bin, "--lint-only", "-Wall", vpath], capture_output=True, text=True, timeout=15)
                self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_02_subdir_normalization_and_auto_format_in_workspace(self) -> None:
        ctx = SilisMCPContext(ide=None)
        self._ctxs.append(ctx)
        with tempfile.TemporaryDirectory(prefix="silis_sub_") as td:
            ctx.call_tool("project", {"action": "create", "name": "sub_p", "top": "mini", "pdk": "sky130A", "loc": td})
            r_rtl = ctx.call_tool("rtl", {
                "action": "define_rtl",
                "subdir": "rtl",
                "filename": "rtl/mini.v",
                "lint": True,
                "content": "module mini(input clk, input rst_n, output reg q); always @(posedge clk or negedge rst_n) begin if(!rst_n) q<=0; else q<=~q; end endmodule\n",
            })
            sc_rtl = r_rtl["structuredContent"]
            self.assertTrue(sc_rtl["ok"], sc_rtl)
            self.assertEqual(sc_rtl["data"]["file"]["rel_path"], "rtl/mini.v")
            self.assertFalse(os.path.exists(os.path.join(td, "rtl", "rtl")))
            with open(os.path.join(td, "rtl", "mini.v"), "r", encoding="utf-8") as f:
                saved_v = f.read()
            self.assertGreater(len(saved_v.splitlines()), 5)

            r_tb = ctx.call_tool("rtl", {
                "action": "define_tb",
                "subdir": "tb",
                "filename": "tb/tb_mini.v",
                "lint": False,
                "content": "`timescale 1ns/1ps\nmodule tb_mini; reg clk=0, rst_n=0; wire q; mini dut(.clk(clk),.rst_n(rst_n),.q(q)); always #5 clk=~clk; initial begin $dumpfile(\"w.vcd\"); $dumpvars(0,tb_mini); #10 rst_n=1; #20 $finish; end endmodule\n",
            })
            sc_tb = r_tb["structuredContent"]
            self.assertTrue(sc_tb["ok"], sc_tb)
            self.assertEqual(sc_tb["data"]["file"]["rel_path"], "tb/tb_mini.v")
            self.assertFalse(os.path.exists(os.path.join(td, "tb", "tb")))

    def test_03_diff_meta_monaco_apply_and_nonblocking_route(self) -> None:
        meta = _compute_diff_meta("a\nb\nc\n", "a\nb2\nc\nd\n", "define_rtl")
        self.assertEqual(meta["modified_lines"], [2])
        self.assertEqual(meta["added_lines"], [4])
        self.assertEqual(meta["summary"], "MCP · define_rtl · +2 / -1")

        # Verify VSCodeEditorTabs.apply_mcp_file_edit opens new tab and reloads already-open tab in-place
        from PyQt6.QtWidgets import QApplication
        app = QApplication.instance() or QApplication([])

        from core.editor.editor import VSCodeEditorTabs
        tabs = VSCodeEditorTabs()
        tabs.editor_backend = "scintilla"
        try:
            with tempfile.TemporaryDirectory(prefix="silis_ed_") as td:
                fp = os.path.join(td, "foo.v")
                with open(fp, "w", encoding="utf-8") as f:
                    f.write("module foo; endmodule\n")

                fake_js_calls = []
                tabs.apply_mcp_file_edit(fp, "module foo(input a); endmodule\n", meta)
                real_fp = os.path.realpath(fp)
                self.assertIn(real_fp, tabs.files)

                # Attach a mock run_js on the open tab to verify in-place reload without stale cache
                tabs.files[real_fp].run_js = lambda js: fake_js_calls.append(js)
                tabs.apply_mcp_file_edit(fp, "module foo(input a, output y); endmodule\n", meta)
                self.assertEqual(len(fake_js_calls), 1)
                self.assertIn("window.applyMcpEdit", fake_js_calls[0])
        finally:
            tabs.close()
            app.processEvents()

        # Verify _route_gui uses wait=False and schedule_route_agent_context
        fake_ide = mock.MagicMock()
        ctx = SilisMCPContext(ide=None)
        self._ctxs.append(ctx)
        ctx.ide = fake_ide
        with mock.patch.object(ctx, "_run_gui") as m_rg:
            ctx._route_gui(0, "editor", artifact_path="/tmp/x.v")
            m_rg.assert_called_once()
            self.assertIs(m_rg.call_args.kwargs.get("wait"), False)

    def test_04_fps_studio_layout_and_reload_from_session(self) -> None:
        from PyQt6.QtWidgets import QApplication, QScrollArea
        app = QApplication.instance() or QApplication([])
        from core.backendflow.floorplanner.floorplanner import InteractiveFloorplannerWidget

        with tempfile.TemporaryDirectory(prefix="silis_fps_ui_") as td:
            ctx = SilisMCPContext(ide=None)
            self._ctxs.append(ctx)
            r_p = ctx.call_tool("project", {"action": "create", "name": "fp_ui", "top": "top", "pdk": "sky130A", "loc": td})
            proj_cfg = dict(r_p["structuredContent"]["data"]["project"])
            proj_cfg["project_dir"] = td
            dlg = InteractiveFloorplannerWidget(project_config=proj_cfg)
            try:
                self.assertGreaterEqual(dlg.inspector_tabs.minimumWidth(), 360)
                self.assertFalse(dlg.main_splitter.childrenCollapsible())
                scrolls = dlg.inspector_tabs.findChildren(QScrollArea)
                self.assertTrue(all(sa.widgetResizable() for sa in scrolls))
                self.assertTrue(callable(getattr(dlg, "reload_from_session", None)))
                dlg.reload_from_session()
            finally:
                dlg.close()
                app.processEvents()


if __name__ == "__main__":
    unittest.main()
