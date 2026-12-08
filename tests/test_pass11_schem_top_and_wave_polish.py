import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("SILIS_HEADLESS_TEST", "1")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[2]
SILIS_DIR = ROOT / "silis"
for p in (str(ROOT), str(SILIS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from PyQt6.QtWidgets import QApplication  # noqa: E402

_APP = QApplication.instance() or QApplication([])


class TestPass11SchemTopAndWavePolish(unittest.TestCase):
    def test_mcp_entry_skips_select_project_dialog(self):
        src = (SILIS_DIR / "silis.py").read_text(encoding="utf-8")
        self.assertIn("elif not (self.headless or self.agent_mode):", src)

    def test_top_module_resolution_picks_top_over_sky130_blackbox(self):
        import silis.core.schematicviewer.graphiccanvas as gc

        schem = gc.SilisSchematic()
        payload = {
            "creator": "Yosys 0.38",
            "modules": {
                "sky130_sram_512byte_1rw_32x128_8": {
                    "attributes": {"blackbox": "00000000000000000000000000000001"},
                    "ports": {"clk0": {"direction": "input", "bits": [2]}},
                    "cells": {},
                },
                "lowp_alu": {
                    "attributes": {},
                    "ports": {"a": {"direction": "input", "bits": [2]}},
                    "cells": {"c1": {"type": "$add"}},
                },
                "oki_casio_mips3_proc": {
                    "attributes": {"top": "00000000000000000000000000000001"},
                    "ports": {"clk": {"direction": "input", "bits": [2]}},
                    "cells": {"u_alu": {"type": "lowp_alu"}, "u_sram_1k": {"type": "sram_1k_wrapper"}},
                },
            },
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            json_path = Path(tmpdir) / "structural_oki_casio_mips3_proc.json"
            json_path.write_text(json.dumps(payload), encoding="utf-8")

            self.assertEqual(
                schem._resolve_top_module_from_json(str(json_path), None),
                "oki_casio_mips3_proc",
            )
            self.assertEqual(
                schem._resolve_top_module_from_json(str(json_path), "oki_casio_mips3_proc"),
                "oki_casio_mips3_proc",
            )

            # Even without top attribute, blackbox 0-cell sky130_* is skipped
            payload_no_top = json.loads(json.dumps(payload))
            payload_no_top["modules"]["oki_casio_mips3_proc"]["attributes"] = {}
            json_no_top = Path(tmpdir) / "other.json"
            json_no_top.write_text(json.dumps(payload_no_top), encoding="utf-8")
            resolved = schem._resolve_top_module_from_json(str(json_no_top), None)
            self.assertNotEqual(resolved, "sky130_sram_512byte_1rw_32x128_8")

        html_src = (SILIS_DIR / "core" / "schematicviewer" / "digitaljs.html").read_text(encoding="utf-8")
        self.assertIn("window.processYosys(yosysData, { top: topName })", html_src)
        self.assertIn("_isBlackboxMod", html_src)

        bridge_src = (SILIS_DIR / "core" / "schematicviewer" / "web" / "yosys_bridge.js").read_text(encoding="utf-8")
        self.assertIn("options && options.top && out[options.top]", bridge_src)

    def test_extract_default_vcd_signals_clean_dut_ports_and_excludes_noise(self):
        from silis.core.signalpeeker.code import _extract_default_vcd_signals

        vcd_text = "\n".join([
            "$timescale 1ps $end",
            "$scope module tb_oki_casio_mips3 $end",
            "$var wire 1 { clk $end",
            "$var wire 1 \" rst_n $end",
            "$var wire 32 * bit_idx [31:0] $end",
            "$var wire 32 + load_inst__Vstatic__byte_addr [31:0] $end",
            "$var wire 8 ~ sig__BRA__0__KET__ $end",
            "$scope module dut $end",
            "$var wire 1 { clk $end",
            "$var wire 1 \" rst_n $end",
            "$var wire 4 # key_in [3:0] $end",
            "$var wire 1 $ prog_cs_n $end",
            "$var wire 1 % prog_sclk $end",
            "$var wire 1 & prog_mosi $end",
            "$var wire 8 W disp_seg [7:0] $end",
            "$var wire 4 X disp_com [3:0] $end",
            "$var wire 32 Y pc [31:0] $end",
            "$upscope $end",
            "$upscope $end",
            "$enddefinitions $end",
            "#0",
        ])
        with tempfile.TemporaryDirectory() as tmpdir:
            vcd_path = Path(tmpdir) / "sim.vcd"
            vcd_path.write_text(vcd_text, encoding="utf-8")
            sigs = _extract_default_vcd_signals(str(vcd_path), limit=8)

        self.assertEqual(len(sigs), 8)
        self.assertEqual(sigs[0], "tb_oki_casio_mips3.dut.clk")
        self.assertEqual(sigs[1], "tb_oki_casio_mips3.dut.rst_n")
        self.assertTrue(all(s.startswith("tb_oki_casio_mips3.dut.") for s in sigs))
        joined = " ".join(sigs)
        self.assertNotIn("bit_idx", joined)
        self.assertNotIn("__Vstatic__", joined)
        self.assertNotIn("__BRA__", joined)

    def test_rohd_timescale_formatter_includes_microseconds_tier(self):
        js_src = (SILIS_DIR / "core" / "signalpeeker" / "web" / "rohd" / "main.dart.js").read_text(encoding="utf-8")
        idx = js_src.find("aZC(a){")
        self.assertNotEqual(idx, -1)
        snippet = js_src[idx:idx + 220]
        self.assertIn('s>=1e12', snippet)
        self.assertIn('q="\\u00b5s"', snippet)
        self.assertIn('s>=1e9){r=a/1e9\nq="ms"', snippet)
        self.assertIn('s>=1e6){r=a/1e6\nq="\\u00b5s"', snippet)


if __name__ == "__main__":
    unittest.main()
