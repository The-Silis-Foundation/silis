import json
import os
import queue
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

os.environ.setdefault("SILIS_HEADLESS_TEST", "1")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[2]
SILIS_DIR = ROOT / "silis"
for p in (str(ROOT), str(SILIS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from PyQt6.QtWidgets import QApplication  # noqa: E402

_APP = QApplication.instance() or QApplication([])


class TestPass12SchemWavePolish(unittest.TestCase):
    def test_block_yosys_uses_memory_nomap_and_loads_rtl_module_name(self):
        dsm_src = (SILIS_DIR / "core" / "schematicviewer" / "dotschemmaker.py").read_text(encoding="utf-8")
        cpp_src = (SILIS_DIR / "core" / "schematicviewer" / "YosysWorker.cpp").read_text(encoding="utf-8")
        self.assertIn('f.write("memory -nomap\\n")', dsm_src)
        self.assertIn('out << "memory -nomap\\n";', cpp_src)

        import silis.silis as silis_mod

        with tempfile.TemporaryDirectory() as tmpdir:
            alu_v = Path(tmpdir) / "lowp_alu.v"
            alu_v.write_text("module lowp_alu(input a, output y); assign y = a; endmodule\n", encoding="utf-8")

            shown = []
            fake_ide = SimpleNamespace(
                queue=queue.Queue(),
                cwd=tmpdir,
                project_config={"top_module": "oki_casio_mips3_proc"},
                tab_compile=MagicMock(),
                tab_waves=MagicMock(),
                tab_schem=MagicMock(),
                switch_world=MagicMock(),
                show_module_schematic=lambda m: shown.append(m),
                _trace_geom=lambda: (None, None, None),
            )
            fake_ide.queue.put(("LOAD_SCHEMATIC", str(alu_v)))
            silis_mod.SilisIDE.process_queue(fake_ide)
            self.assertEqual(shown, ["lowp_alu"])

    def test_signalpeeker_no_auto_add_and_deduplicates_unchanged_vcd(self):
        from silis.core.signalpeeker.code import SignalPeeker

        sp = SimpleNamespace(_auto_add_default_signals=MagicMock())
        fake_view = MagicMock()
        fake_page = MagicMock()
        fake_view.page.return_value = fake_page

        with tempfile.TemporaryDirectory() as tmpdir:
            vcd_path = Path(tmpdir) / "sim.vcd"
            vcd_path.write_text("$timescale 1ps $end\n$enddefinitions $end\n#0\n", encoding="utf-8")

            first = SignalPeeker._push_vcd_js(sp, fake_view, str(vcd_path))
            second = SignalPeeker._push_vcd_js(sp, fake_view, str(vcd_path))

            self.assertTrue(first)
            self.assertFalse(second)
            self.assertEqual(fake_page.runJavaScript.call_count, 1)
            sp._auto_add_default_signals.assert_not_called()

    def test_rohd_index_html_regionizes_wheel_zoom_to_waveform_canvas(self):
        html_src = (SILIS_DIR / "core" / "signalpeeker" / "web" / "rohd" / "index.html").read_text(encoding="utf-8")
        self.assertIn("_isOverWaveformCanvas", html_src)
        self.assertIn("if (!_isOverWaveformCanvas(e))", html_src)
        self.assertIn("_getWaveformCanvasLeftX", html_src)

    def test_rohd_timescale_both_formatters_include_microseconds(self):
        js_src = (SILIS_DIR / "core" / "signalpeeker" / "web" / "rohd" / "main.dart.js").read_text(encoding="utf-8")
        self.assertIn('if(s>=1e12){r=a/1e12\nq="s"}else if(s>=1e9){r=a/1e9\nq="ms"}else if(s>=1e6){r=a/1e6\nq="\\u00b5s"}', js_src)
        self.assertIn('if(s>=1e12){r="s"\nq=1e12}else if(s>=1e9){r="ms"\nq=1e9}else if(s>=1e6){r="\\u00b5s"\nq=1e6}', js_src)

    def test_monaco_markdown_preview_tab_exposes_run_js(self):
        from silis.core.editor.editor import MonacoMarkdownPreviewTab

        tab = SimpleNamespace(core=MagicMock())
        MonacoMarkdownPreviewTab.run_js(tab, "window.scrollTo(0, 0);")
        tab.core.run_js.assert_called_once_with("window.scrollTo(0, 0);")


if __name__ == "__main__":
    unittest.main()
