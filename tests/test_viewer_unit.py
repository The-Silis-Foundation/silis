import os
import tempfile
import unittest

os.environ.setdefault("SILIS_HEADLESS_TEST", "1")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pdkmanagers.pdk.manager import SSAForge
from backendflow.siliconpeeker.peeker import DEFParser


class TestViewerUnit(unittest.TestCase):
    def test_01_metal_stack_per_pdk(self):
        self.assertEqual([m["name"] for m in SSAForge.get_metal_stack("sky130A")], ["met1", "met2", "met3", "met4", "met5"])
        self.assertEqual([m["name"] for m in SSAForge.get_metal_stack("gf180mcuD")], ["Metal1", "Metal2", "Metal3", "Metal4", "Metal5"])
        self.assertEqual([m["name"] for m in SSAForge.get_metal_stack("asap7")], [f"M{i}" for i in range(1, 10)])

    def test_02_dbu_scaling_across_pdks(self):
        self.assertEqual(SSAForge.get_site_config("sky130A")["dbu"], 1000)
        self.assertIn("dbu", SSAForge.get_site_config("gf180mcuD"))
        self.assertIn("dbu", SSAForge.get_site_config("asap7"))

    def test_03_clock_period_and_voltage_per_pdk(self):
        for pdk in ("sky130A", "gf180mcuD", "asap7"):
            period = SSAForge.get(pdk, "default_clock_period_ns", default=10.0)
            self.assertGreater(float(period), 0.0)
            volt = SSAForge.get(pdk, "nominal_voltage", default=1.8)
            self.assertGreater(float(volt), 0.0)

    def test_04_def_parser_diearea_and_units(self):
        with tempfile.TemporaryDirectory() as tmp:
            def_p = os.path.join(tmp, "unit.def")
            with open(def_p, "w") as f:
                f.write(
                    "VERSION 5.8 ;\n"
                    "DESIGN unit_test ;\n"
                    "UNITS DISTANCE MICRONS 1000 ;\n"
                    "DIEAREA ( 0 0 ) ( 120000 120000 ) ;\n"
                    "END DESIGN\n"
                )
            parser = DEFParser(def_p)
            self.assertIsNotNone(parser)
            self.assertIsNotNone(parser.die_rect)


if __name__ == "__main__":
    unittest.main()
