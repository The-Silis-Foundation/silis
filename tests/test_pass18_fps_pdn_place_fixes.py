import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

os.environ.setdefault("SILIS_HEADLESS_TEST", "1")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[2]
SILIS_DIR = ROOT / "silis"
for p in (str(ROOT), str(SILIS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)


class TestPass18FpsPdnPlaceFixes(unittest.TestCase):
    def test_stale_silis_fps_power_cache_invalidated_when_domain_areas_cleared_or_out_of_bounds(self):
        from silis.core.sdk.pipeline import Pipeline

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            (root / "results").mkdir()
            (root / "power").mkdir()
            (root / "floorplan").mkdir()

            cache_p = root / "results" / ".silis_fps_power.json"
            cache_p.write_text(json.dumps({
                "active_pds": [{"name": "PD_ALU", "box": [100.0, 100.0, 900.0, 900.0]}]
            }), encoding="utf-8")

            da_p = root / "power" / "domain_areas.tcl"
            da_p.write_text("# PD_ALU\n", encoding="utf-8")

            fps_p = root / "floorplan" / "fps_spec.json"
            fps_p.write_text(json.dumps({"floorplan": {"die_area": [0, 0, 720, 720], "core_margin": 65}}), encoding="utf-8")

            recomputed = {"active_pds": [{"name": "PD_ALU", "box": [80.0, 80.0, 300.0, 300.0]}]}
            pipe = SimpleNamespace(
                _spec_fps=None,
                project=SimpleNamespace(
                    root_dir=str(root),
                    results_dir=str(root / "results"),
                    power_dir=str(root / "power"),
                ),
                _resolve_power_and_shifter_config=MagicMock(return_value=recomputed),
            )

            # Out-of-bounds box (900 > 655) invalidates cache
            res1 = Pipeline._load_fps_power_spec(pipe)
            self.assertEqual(res1, recomputed)
            pipe._resolve_power_and_shifter_config.assert_called_once()

            # Emptying domain_areas.tcl invalidates cache even if box fits
            pipe._resolve_power_and_shifter_config.reset_mock()
            cache_p.write_text(json.dumps(recomputed), encoding="utf-8")
            time.sleep(0.01)
            da_p.write_text("", encoding="utf-8")
            res2 = Pipeline._load_fps_power_spec(pipe)
            self.assertEqual(res2, recomputed)
            pipe._resolve_power_and_shifter_config.assert_called_once()

    def test_silis_fp_tcl_clamps_regions_inset_and_halos_inside_core(self):
        fp_tcl = (SILIS_DIR / "core" / "backendflow" / "floorplanner" / "silis_fp.tcl").read_text(encoding="utf-8")
        self.assertIn("set inset_x 1.84", fp_tcl)
        self.assertIn("set inset_y 5.44", fp_tcl)
        self.assertIn("set safe_x2 [_silis_snap [expr {$core_urx - $inset_x}]]", fp_tcl)
        self.assertIn("set bx1 [_silis_snap [expr {max($core_llx, $x1 - $hl)}]]", fp_tcl)
        self.assertIn("_silis_strip_clears_macros", fp_tcl)

    def test_switched_domain_power_switch_clearance_and_tighter_met4_pitch(self):
        pipe_src = (SILIS_DIR / "core" / "sdk" / "pipeline.py").read_text(encoding="utf-8")
        self.assertIn("$_rx1 + 12.0", pipe_src)
        self.assertIn("$_rx2 - 12.0", pipe_src)
        self.assertIn("if spd.get(\"enable_physical_switch\"):", pipe_src)
        self.assertIn("min(float(_dom_vp), 12.0)", pipe_src)

    def test_place_tcl_defines_null_compatibility_helper(self):
        place_tcl = (SILIS_DIR / "core" / "backendflow" / "flow" / "place.tcl").read_text(encoding="utf-8")
        self.assertIn('proc NULL {args} { return "NULL" }', place_tcl)
        self.assertIn('set ::NULL "NULL"', place_tcl)
        self.assertLess(place_tcl.find("proc NULL"), place_tcl.find("set block [::ord::get_db_block]"))


if __name__ == "__main__":
    unittest.main()
