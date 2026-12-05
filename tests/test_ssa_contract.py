import os
import subprocess
import sys
import unittest
from pathlib import Path

SILIS_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = SILIS_ROOT.parent
if str(SILIS_ROOT) not in sys.path:
    sys.path.insert(0, str(SILIS_ROOT))

from core.pdkmanagers.pdk.manager import (  # noqa: E402
    PDKCapabilityError,
    PDKConfigError,
    SSAForge,
)


class TestSSAContract(unittest.TestCase):
    ALL_PDKS = ("sky130A", "sky130B", "gf180mcuD", "asap7", "freepdk45")

    def test_01_pdk_configs_repo_validates_cleanly(self):
        validator = REPO_ROOT / "silis-pdk-configs" / "scripts" / "validate_repo.py"
        if not validator.is_file():
            self.skipTest("silis-pdk-configs checkout not present alongside silis")
        proc = subprocess.run(
            [sys.executable, str(validator)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"validate_repo.py failed:\n{proc.stdout}\n{proc.stderr}",
        )

    def test_02_bundled_assets_contain_only_sky130(self):
        pdks_dir = SILIS_ROOT / "assets" / "ssa" / "pdks"
        dirs = sorted(p.name for p in pdks_dir.iterdir() if p.is_dir())
        self.assertEqual(dirs, ["sky130A", "sky130B"])

    def test_03_all_5_pdks_resolve_required_ssa_blocks(self):
        for pdk in self.ALL_PDKS:
            with self.subTest(pdk=pdk):
                grid = SSAForge.get_grid_config(pdk)
                self.assertGreater(grid["dbu_per_micron"], 0)
                self.assertGreater(grid["manufacturing_grid_um"], 0.0)

                site = SSAForge.get_site_config(pdk)
                self.assertTrue(site["name"])
                self.assertGreater(site["width"], 0.0)
                self.assertGreater(site["height"], 0.0)

                ic = SSAForge.get_interconnect(pdk)
                for key in (
                    "min_layer",
                    "max_layer",
                    "rail_layer",
                    "v_stripe_layer",
                    "h_stripe_layer",
                    "ring_v_layer",
                    "ring_h_layer",
                    "trunk_layer",
                ):
                    self.assertTrue(ic[key], f"{pdk} missing {key}")

                stack = SSAForge.get_metal_stack(pdk)
                self.assertGreaterEqual(len(stack), 5)

                pp = SSAForge.get_power_pin_rules(pdk)
                for key in (
                    "std_power_regex",
                    "std_ground_regex",
                    "well_power_regex",
                    "well_ground_regex",
                    "macro_pg_power_regex",
                    "macro_pg_ground_regex",
                ):
                    self.assertTrue(pp[key], f"{pdk} missing {key}")

                pdn = SSAForge.get_pdn_defaults(pdk)
                self.assertGreater(pdn["v_pitch"], 0.0)
                self.assertGreater(pdn["h_pitch"], 0.0)
                self.assertGreater(pdn["ring_spacing"], 0.0)

    def test_04_gf180_and_asap7_exact_physical_contracts(self):
        gf_grid = SSAForge.get_grid_config("gf180mcuD")
        gf_pdn = SSAForge.get_pdn_defaults("gf180mcuD")
        self.assertEqual(gf_grid["dbu_per_micron"], 2000)
        self.assertAlmostEqual(gf_pdn["v_pitch"], 50.4, places=3)

        a7_grid = SSAForge.get_grid_config("asap7")
        a7_pdn = SSAForge.get_pdn_defaults("asap7")
        self.assertEqual(a7_grid["dbu_per_micron"], 1000)
        self.assertAlmostEqual(a7_pdn["ring_spacing"], 0.096, places=4)

    def test_05_missing_pdk_or_missing_required_keys_raise_pdk_config_error(self):
        with self.assertRaises(PDKConfigError):
            SSAForge.get_grid_config("nonexistent_pdk_999")
        with self.assertRaises(PDKConfigError):
            SSAForge.get_pdn_defaults("nonexistent_pdk_999")

        # Temporarily inject an incomplete PDK entry and verify strict failure
        SSAForge._ensure_initialized()
        SSAForge._CONFIGS["_broken_test_pdk"] = {
            "id": "_broken_test_pdk",
            "ssa": {"site_config": {"name": "s", "width": 0.1, "height": 1.0}},
        }
        try:
            with self.assertRaises(PDKConfigError):
                SSAForge.get_grid_config("_broken_test_pdk")
            with self.assertRaises(PDKConfigError):
                SSAForge.get_power_pin_rules("_broken_test_pdk")
            with self.assertRaises(PDKConfigError):
                SSAForge.get_interconnect("_broken_test_pdk")
            with self.assertRaises(PDKConfigError):
                SSAForge.get_pdn_defaults("_broken_test_pdk")
        finally:
            SSAForge._CONFIGS.pop("_broken_test_pdk", None)

    def test_06_capability_matrix_and_require_capability(self):
        expected = {
            "sky130A": {"padring": True, "power_switches": True, "level_shifters": True},
            "sky130B": {"padring": True, "power_switches": True, "level_shifters": True},
            "gf180mcuD": {"padring": True, "power_switches": False, "level_shifters": False},
            "asap7": {"padring": False, "power_switches": False, "level_shifters": False},
            "freepdk45": {"padring": False, "power_switches": False, "level_shifters": False},
        }
        for pdk, caps in expected.items():
            for cap, flag in caps.items():
                with self.subTest(pdk=pdk, capability=cap):
                    self.assertEqual(SSAForge.has_capability(cap, pdk), flag)
                    if flag:
                        self.assertIsInstance(SSAForge.require_capability(cap, pdk), dict)
                    else:
                        with self.assertRaises(PDKCapabilityError):
                            SSAForge.require_capability(cap, pdk)

        self.assertIsNotNone(SSAForge.get_padring_config("sky130A"))
        self.assertIsNotNone(SSAForge.get_power_switch_config("sky130A"))
        self.assertIsNotNone(SSAForge.get_level_shifter_config("sky130A"))
        self.assertIsNone(SSAForge.get_padring_config("asap7"))
        self.assertIsNone(SSAForge.get_power_switch_config("gf180mcuD"))
        self.assertIsNone(SSAForge.get_level_shifter_config("gf180mcuD"))


if __name__ == "__main__":
    unittest.main()
