import os
import tempfile
import unittest

os.environ.setdefault("SILIS_HEADLESS_TEST", "1")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("LIBGL_ALWAYS_SOFTWARE", "1")
os.environ.setdefault("QT_OPENGL", "software")

from PyQt6.QtWidgets import QApplication
from pdkmanagers.pdk.manager import SSAForge
from backendflow.siliconpeeker.peeker import DEFParser, FastSiliconPeeker
from sdk import create_project
from sdk.opendb_bridge import OpenDBBridge
from sdk.pipeline import Pipeline

FIXTURE_V = os.path.abspath(os.path.join(os.path.dirname(__file__), "fixtures", "counter8.v"))


class TestMultiPDKViewerE2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    @classmethod
    def tearDownClass(cls):
        os.chdir(os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

    def _run_real_pnr_and_parse_def(self, pdk: str):
        layers = [m["name"] for m in SSAForge.get_metal_stack(pdk)]
        self.assertTrue(len(layers) >= 5)
        orig_cwd = os.getcwd()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                proj = create_project(name=f"viewer_{pdk}", pdk=pdk, top="counter8", loc=tmp, rtl=[FIXTURE_V])
                proj.rtl_files = [FIXTURE_V]
                period_ns = float(SSAForge.get(pdk, "default_clock_period_ns", default=10.0) or 10.0)
                sdc_path = os.path.join(proj.root_dir, "counter8.sdc")
                with open(sdc_path, "w") as f:
                    f.write(f"create_clock -name clk -period {period_ns} [get_ports clk]\n")
                proj.sdc_files = [sdc_path]

                pipe = Pipeline(proj)
                pipe.synthesis(corner="tt")
                margin = float(SSAForge.get(pdk, "core_margin", default=10.0) or 10.0)
                die_w = max(120.0, margin * 6.0)
                pipe.io_builder().block_mode().apply()
                pipe._spec_fps.setdefault("floorplan", {})["die_area"] = [0.0, 0.0, die_w, die_w]
                pipe._spec_fps["floorplan"]["core_area"] = [margin, margin, die_w - margin, die_w - margin]
                pipe.run_fps()
                pipe.run_step("place")
                pipe.run_step("route")

                def_path = os.path.join(proj.root_dir, "results", "temp.def")
                self.assertTrue(os.path.isfile(def_path), f"Missing real DEF: {def_path}")

                site_cfg = SSAForge.get_site_config(pdk)
                row_h = float(site_cfg.get("height") or site_cfg.get("row_height") or 0.0)
                expected_dbu = float(site_cfg.get("dbu") or site_cfg.get("dbu_per_micron") or 1000.0)
                self.assertGreater(row_h, 0.0)

                # 1. OpenDBBridge explicit PDK
                odb_exp = OpenDBBridge.extract_layout_geometry(def_path, pdk_name=pdk)
                self.assertTrue(odb_exp and odb_exp.get("die"), f"{pdk}: OpenDBBridge explicit failed")
                self.assertEqual(float(odb_exp["dbu"]), expected_dbu)
                self.assertGreater(len(odb_exp["std_cells"]["x"]), 0)
                self.assertGreater(len(odb_exp["pins"]["x"]), 0)
                self.assertGreater(len(odb_exp["power"]["x"]), 0)
                self.assertGreater(len(odb_exp["signals"]["x1"]), 0)
                for h_dbu in odb_exp["std_cells"]["h"]:
                    self.assertLessEqual(abs((h_dbu / expected_dbu) - row_h) / row_h, 0.01)

                # 2. OpenDBBridge standalone auto-detect (pdk_name=None)
                odb_auto = OpenDBBridge.extract_layout_geometry(def_path, pdk_name=None)
                self.assertTrue(odb_auto and odb_auto.get("die"), f"{pdk}: OpenDBBridge auto-detect failed")
                self.assertEqual(float(odb_auto["dbu"]), expected_dbu)

                # 3. DEFParser fallback with PDK_ROOT unset
                old_pdk_root = os.environ.pop("PDK_ROOT", None)
                try:
                    DEFParser._global_comp_sizes.clear()
                    DEFParser._loaded_pdks.clear()
                    parser = DEFParser(def_path)
                    self.assertIsNotNone(parser)
                    self.assertGreater(len(parser.comp_orients), 0)
                    self.assertEqual(float(parser.dbu), expected_dbu)
                    for r in parser.comps_map.values():
                        self.assertLessEqual(abs((r.height() / parser.dbu) - row_h) / row_h, 0.01)
                finally:
                    if old_pdk_root is not None:
                        os.environ["PDK_ROOT"] = old_pdk_root

                # 4. Offscreen FastSiliconPeeker widget load
                peeker = FastSiliconPeeker()
                peeker.load_def_file(def_path)
                if getattr(peeker, "_load_worker", None) is not None:
                    peeker._load_worker.wait(20000)
                self.app.processEvents()
                self.assertIsNotNone(peeker.def_data, f"{pdk}: FastSiliconPeeker failed to load DEF")
                peeker.deleteLater()
                self.app.processEvents()
        finally:
            os.chdir(orig_cwd)

    def test_viewer_e2e_sky130A(self):
        self._run_real_pnr_and_parse_def("sky130A")

    def test_viewer_e2e_gf180mcuD(self):
        self._run_real_pnr_and_parse_def("gf180mcuD")

    def test_viewer_e2e_asap7(self):
        self._run_real_pnr_and_parse_def("asap7")


if __name__ == "__main__":
    unittest.main()
