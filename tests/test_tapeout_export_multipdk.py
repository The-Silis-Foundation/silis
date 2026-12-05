#!/usr/bin/env python3
"""Multi-PDK SSA verification for fill_engine, macro_exporter, design_exporter, and volare retirement."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SILIS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
CORE_DIR = os.path.join(SILIS_DIR, "core")
for p in (os.path.dirname(SILIS_DIR), SILIS_DIR, CORE_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

from pdkmanagers.pdk.manager import SSAForge
from tapeout.fill_engine import TapeoutEngine


class TestTapeoutExportMultiPDK(unittest.TestCase):
    PDKS = ("sky130A", "gf180mcuD", "asap7")

    def test_01_fill_engine_resolves_pdk_specific_cells_and_lefs(self):
        expected_prefixes = {
            "sky130A": "sky130_fd_sc_hd__",
            "gf180mcuD": "gf180mcu_fd_sc_mcu9t5v0__",
            "asap7": "_ASAP7_",
        }
        with tempfile.TemporaryDirectory() as tmpd:
            for pdk in self.PDKS:
                pp = SSAForge.get_pdk_paths(pdk)
                sc_lef = pp.get("std_cell_lef", "")
                tlef = pp.get("tech_lef", "")
                self.assertTrue(os.path.isfile(tlef), f"Missing SSA tech_lef for {pdk}: {tlef}")
                self.assertTrue(os.path.isfile(sc_lef), f"Missing SSA std_cell_lef for {pdk}: {sc_lef}")

                cells = TapeoutEngine.resolve_fill_cells(pdk, sc_lef=sc_lef, insert_decap=True)
                self.assertTrue(len(cells) >= 2, f"Expected filler/decap cells for {pdk}, got {cells}")
                self.assertTrue(
                    all(expected_prefixes[pdk] in c for c in cells),
                    f"Unexpected cell prefix in {pdk}: {cells}",
                )
                if pdk != "sky130A":
                    self.assertFalse(any("sky130" in c.lower() for c in cells), f"Sky130 leaked into {pdk}: {cells}")

                proj_dir = os.path.join(tmpd, pdk)
                os.makedirs(os.path.join(proj_dir, "results"), exist_ok=True)
                (Path(proj_dir) / "results" / "temp.def").write_text("VERSION 5.8 ;\nEND DESIGN\n")
                eng = TapeoutEngine(proj_dir, top_module="counter8", pdk=pdk)
                with mock.patch("tapeout.fill_engine.subprocess.run") as m_run:
                    m_run.return_value = mock.Mock(returncode=0, stdout="", stderr="")
                    res = eng.run_fill(density_target=0.35, insert_decap=True)
                self.assertEqual(res["status"], "PASS")
                tcl_txt = (Path(proj_dir) / "results" / "run_fill.tcl").read_text()
                self.assertIn(tlef, tcl_txt)
                self.assertIn(sc_lef, tcl_txt)
                self.assertNotIn("third-party/pdks/sky130A", tcl_txt)
                if pdk != "sky130A":
                    self.assertNotIn("sky130", tcl_txt)

    def test_02_macro_and_design_exporters_resolve_ssa_paths_multipdk(self):
        from backendflow.macro_exporter import run_macro_package_export
        from backendflow.design_exporter import export_full_design_package

        with tempfile.TemporaryDirectory() as tmpd:
            fake_home = os.path.join(tmpd, "home")
            os.makedirs(fake_home, exist_ok=True)
            with mock.patch("os.path.expanduser", side_effect=lambda p: p.replace("~", fake_home, 1) if p.startswith("~") else p):
                for pdk in self.PDKS:
                    pp = SSAForge.get_pdk_paths(pdk)
                    proj = os.path.join(tmpd, f"proj_{pdk}")
                    os.makedirs(os.path.join(proj, "results"), exist_ok=True)
                    os.makedirs(os.path.join(proj, "reports"), exist_ok=True)
                    os.makedirs(os.path.join(proj, "netlist"), exist_ok=True)
                    def_p = os.path.join(proj, "results", "temp.def")
                    gds_p = os.path.join(proj, "results", "blk.gds")
                    v_p = os.path.join(proj, "netlist", "blk_netlist.v")
                    Path(def_p).write_text("VERSION 5.8 ;\nDIEAREA ( 0 0 ) ( 10000 10000 ) ;\nEND DESIGN\n")
                    Path(gds_p).write_bytes(b"GDS_DATA" * 200)
                    Path(v_p).write_text("module blk(input clk); endmodule\n")

                    def _fake_run(cmd, *args, **kwargs):
                        # Inspect generated Tcl script to verify SSA LEF paths
                        tcl_arg = next((c for c in cmd if isinstance(c, str) and c.endswith(".tcl")), None)
                        if tcl_arg and os.path.isfile(tcl_arg):
                            txt = Path(tcl_arg).read_text()
                            self.assertIn(pp["tech_lef"], txt)
                            self.assertNotIn("third-party/pdks/sky130A", txt)
                            if pdk != "sky130A":
                                self.assertNotIn("sky130_fd_sc_hd", txt)
                        return mock.Mock(returncode=0, stdout="", stderr="")

                    with mock.patch("shutil.which", return_value="/usr/bin/openroad"), \
                         mock.patch("subprocess.run", side_effect=_fake_run):
                        run_macro_package_export(proj, "blk", pdk_name=pdk, def_path=def_p, gds_path=gds_p, verilog_path=v_p)
                        export_full_design_package(proj, "blk", pdk_name=pdk)

    def test_03_volare_widget_retired_and_no_hardcodes_in_exporters(self):
        self.assertFalse(os.path.exists(os.path.join(CORE_DIR, "pdkmanagers", "volare.py")))
        for rel in (
            "tapeout/fill_engine.py",
            "backendflow/macro_exporter.py",
            "backendflow/design_exporter.py",
        ):
            txt = Path(os.path.join(CORE_DIR, rel)).read_text()
            self.assertNotIn("third-party/pdks/sky130A", txt)
            self.assertNotIn("libs.ref", txt)


if __name__ == "__main__":
    unittest.main()
