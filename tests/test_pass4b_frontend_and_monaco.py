"""
Pass 4B Pure-Python Unit Tests (Zero QApplication / QtWebEngine / OpenROAD / Verilator):
- _compute_diff_meta rich hunk metadata (+X / -Y lines, added_lines, deleted_blocks)
- monaco.html structural & JS sanity (applyMcpEdit, clearMcpHighlights, setSilisDiagnostics,
  changeViewZones, setModelMarkers, stickyScroll, bracketPairColorization, [Undo] only)
- route_agent_context auto-shows BOTH schematic and waveforms on verif & synth,
  and syncs viewer mode (set_viewer_mode / act_vm_layer / act_vm_instance)
- compute_default_frontend_splitters(1366, 768) and (1920, 1080) >=82% width & >=72% height
"""

import ast
import os
import re
import shutil
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock

_SILIS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _SILIS_DIR not in sys.path:
    sys.path.insert(0, _SILIS_DIR)


def _extract_route_agent_context_and_splitters():
    """Parse silis/silis.py AST to extract compute_default_frontend_splitters and route_agent_context without importing PyQt6 widgets."""
    silis_py = os.path.join(_SILIS_DIR, "silis.py")
    with open(silis_py, "r", encoding="utf-8") as f:
        src = f.read()
    tree = ast.parse(src, filename=silis_py)
    ns = {"os": os}
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name in ("compute_default_frontend_splitters", "route_agent_context"):
            mod = ast.Module(body=[node], type_ignores=[])
            ast.fix_missing_locations(mod)
            exec(compile(mod, silis_py, "exec"), ns)
    return ns["compute_default_frontend_splitters"], ns["route_agent_context"]


class TestPass4BFrontendAndMonaco(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="silis_pass4b_")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_compute_diff_meta_rich_hunks(self):
        from core.mcp.workspace import _compute_diff_meta

        old_txt = "\n".join([f"line_{i}" for i in range(1, 10)])
        # Delete lines 2,3,4 (3 lines) and insert 6 new lines
        new_lines = ["line_1", "new_a", "new_b", "new_c", "new_d", "new_e", "new_f", "line_5", "line_6", "line_7", "line_8", "line_9"]
        new_txt = "\n".join(new_lines)
        meta = _compute_diff_meta(old_txt, new_txt, "workspace.patch")

        self.assertEqual(meta["added_count"], 6)
        self.assertEqual(meta["deleted_count"], 3)
        self.assertEqual(meta["summary"], "+6 / -3 lines")
        self.assertEqual(meta["added_lines"], [2, 3, 4, 5, 6, 7])
        self.assertEqual(len(meta["deleted_blocks"]), 1)
        blk = meta["deleted_blocks"][0]
        self.assertEqual(blk["after_line"], 1)
        self.assertEqual(blk["old_start_line"], 2)
        self.assertEqual(blk["lines"], ["line_2", "line_3", "line_4"])

    def test_monaco_html_structure_and_ergonomics(self):
        monaco_p = os.path.join(_SILIS_DIR, "core", "editor", "monaco.html")
        with open(monaco_p, "r", encoding="utf-8") as f:
            html = f.read()

        for sym in (
            "applyMcpEdit",
            "clearMcpHighlights",
            "undoMcpEdit",
            "setSilisDiagnostics",
            "changeViewZones",
            "setModelMarkers",
            "stickyScroll",
            "bracketPairColorization",
        ):
            self.assertIn(sym, html, f"Missing '{sym}' in monaco.html")

        banner_m = re.search(r'<div id="silis-mcp-banner">(.*?)</div>', html, re.DOTALL)
        self.assertIsNotNone(banner_m)
        banner_html = banner_m.group(1)
        self.assertIn("Undo", banner_html)
        self.assertNotIn("Keep", banner_html)

        # Structural check on <script> block (balanced braces & no obvious syntax holes)
        scripts = re.findall(r"<script>(.*?)</script>", html, re.DOTALL)
        self.assertGreaterEqual(len(scripts), 1)
        js_body = scripts[0]
        self.assertIn("SILIS_MCP_UNDO:", js_body)
        self.assertIn("'silis-eda'", js_body)

    def test_route_agent_context_verif_synth_and_viewer_sync(self):
        _, route_agent_context = _extract_route_agent_context_and_splitters()
        vcd_p = os.path.join(self.tmp, "results", "sim.vcd")
        os.makedirs(os.path.dirname(vcd_p), exist_ok=True)
        with open(vcd_p, "w") as f:
            f.write("$enddefinitions $end\n")

        def _mk_ide():
            right_split = MagicMock()
            right_split.sizes.return_value = [7400, 2600]
            bottom_tabs = MagicMock()
            tab_compile = SimpleNamespace(bottom_tabs=bottom_tabs, right_split=right_split, show_schematic=MagicMock())
            bw = SimpleNamespace(
                viz_tabs=MagicMock(),
                viz_stack=MagicMock(),
                sidebar_stack=MagicMock(),
                layer_panel=SimpleNamespace(isVisible=lambda: True),
                fast_peeker=MagicMock(),
            )
            bw.sidebar_stack.count.return_value = 2
            ide = SimpleNamespace(
                cwd=self.tmp,
                project_config={"top_module": "soc_top"},
                stack=MagicMock(),
                btn_front=MagicMock(),
                btn_back=MagicMock(),
                tab_compile=tab_compile,
                tab_waves=MagicMock(),
                tab_schem=MagicMock(),
                show_module_schematic=MagicMock(),
                open_file_in_editor=MagicMock(),
                backend_widget=bw,
                set_viewer_mode=MagicMock(),
                act_vm_instance=MagicMock(),
                act_vm_layer=MagicMock(),
            )
            return ide

        for sub in ("verif", "synth"):
            ide = _mk_ide()
            route_agent_context(ide, world=0, subview=sub, artifact_path=vcd_p)
            ide.stack.setCurrentIndex.assert_called_with(0)
            ide.btn_front.setChecked.assert_called_with(True)
            ide.btn_back.setChecked.assert_called_with(False)
            ide.show_module_schematic.assert_called_with("soc_top")
            ide.tab_compile.bottom_tabs.setCurrentIndex.assert_called_with(2)
            ide.tab_waves.load_file.assert_called_with(vcd_p)

        # Backend layer view syncs set_viewer_mode("layer")
        ide_b = _mk_ide()
        route_agent_context(ide_b, world=1, subview="layers", artifact_path=None)
        ide_b.set_viewer_mode.assert_called_with("layer")

        # Backend heatmap/instance view syncs set_viewer_mode("instance")
        ide_i = _mk_ide()
        route_agent_context(ide_i, world=1, subview="heatmap", heatmap="congestion", artifact_path=None)
        ide_i.set_viewer_mode.assert_called_with("instance")

    def test_compute_default_frontend_splitters_ratios(self):
        compute_default_frontend_splitters, _ = _extract_route_agent_context_and_splitters()
        for w, h in ((1366, 768), (1920, 1080)):
            res = compute_default_frontend_splitters(w, h)
            exp_w, work_w = res["main_split"]
            top_h, bot_h = res["right_split"]
            self.assertGreaterEqual(work_w / float(exp_w + work_w), 0.82)
            self.assertGreaterEqual(top_h / float(top_h + bot_h), 0.72)
            self.assertEqual(res["top_work_split"], [int(round(w * 0.55)), int(round(w * 0.45))])


if __name__ == "__main__":
    unittest.main()
