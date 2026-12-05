import os
import tempfile
import unittest

os.environ.setdefault("SILIS_HEADLESS_TEST", "1")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QRectF
from PyQt6.QtWidgets import QApplication
from sdk import create_project
from backendflow.floorplanner.floorplanner import InteractiveFloorplannerWidget
from pdkmanagers.pdk.manager import SSAForge


class TestMultiPDKGuiE2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _check_pdk_gui(self, pdk: str):
        orig_cwd = os.getcwd()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                proj = create_project(name=f"gui_{pdk}", pdk=pdk, top="counter8", loc=tmp)
                fp = InteractiveFloorplannerWidget(
                    project_config={
                        "project_file": proj.proj_file,
                        "pdk": pdk,
                        "top_module": "counter8",
                    }
                )
                fp.pdk_name = pdk
                fp.sdk_project = proj
                fp.floorplan_initialized = True
                fp.die_rect = QRectF(0, 0, 200, 200)
                fp.core_rect = QRectF(10, 10, 180, 180)
                titles = [fp.inspector_tabs.tabText(i) for i in range(fp.inspector_tabs.count())]
                self.assertEqual(titles, ["Floorplan", "Power", "PDN", "I/O & Pads", "Execution & Live TCL"])
                tcl = fp.generate_floorplan_tcl(apply=False)
                site_name = SSAForge.get_site_config(pdk).get("name", "")
                self.assertIn(site_name, tcl)
                fp.close()
        finally:
            os.chdir(orig_cwd)

    def test_gui_e2e_sky130A(self):
        self._check_pdk_gui("sky130A")

    def test_gui_e2e_gf180mcuD(self):
        self._check_pdk_gui("gf180mcuD")

    def test_gui_e2e_asap7(self):
        self._check_pdk_gui("asap7")


if __name__ == "__main__":
    unittest.main()
