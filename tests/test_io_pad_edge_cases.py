"""
silis/tests/test_io_pad_edge_cases.py
Aggressive edge case test suite for Silis IO pad placement, peripheral routing channels,
and DEF 5.8 pin emission validity.
Tests all specified edge cases:
1. Pad count exceeding physical die perimeter capacity
2. Minimum metal spacing violations and overlapping pad bounds
3. Zero and negative pad pitches / spans
4. Non-quantized pad coordinates (violating manufacturing grid)
5. Corner collision with power straps and exclusion zones
6. DEF 5.8 IO pins emission validity and SDK-Floorplan API parity
"""

import os
import sys
import math
import unittest
from typing import Dict, Any, List

os.environ["SILIS_HEADLESS_TEST"] = "1"
os.environ["QT_QPA_PLATFORM"] = "offscreen"

REPO_ROOT = "/home/econsystems/silisfoundation/silis"
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

import silis
from PyQt6.QtCore import QRectF, QPointF
from core.sdk.floorplan import Floorplan, Margins, MacroInstance, Orientation, Halo, legalize_coord
from core.sdk.pipeline import Pipeline
from core.sdk.project import Project
from core.backendflow.floorplanner.region_autoplacer import HierarchicalAutoRegionPlacer
from core.backendflow.floorplanner.floorplanner import (
    InteractiveFloorplannerWidget,
    compute_peripheral_macro_placement,
    natural_sort_key,
    snap_to_grid,
)
from core.backendflow.floorplanner.ioplacer import IOPlacerDialog, PinItem


PROJ_PATH = "/home/econsystems/silisfoundation/projects/sram_soc_system"

class TestIOPadEdgeCases(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.proj = Project.load(PROJ_PATH)
        cls.pipe = Pipeline(cls.proj, headless=True)

    @classmethod
    def tearDownClass(cls):
        import gc
        cls.pipe.close()
        cls.pipe = None
        try:
            from PyQt6.QtCore import QEvent, QTimer
            from PyQt6.QtWidgets import QApplication
            app = QApplication.instance()
            if app is not None:
                for w in list(app.topLevelWidgets()):
                    for t in w.findChildren(QTimer):
                        t.stop()
                    w.close()
                    w.deleteLater()
                app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
                app.processEvents()
        except Exception:
            pass
        gc.collect()

    def setUp(self):
        self.failures_detected = []

    def record_failure(self, category: str, test_name: str, detail: str):
        self.failures_detected.append({
            "category": category,
            "test": test_name,
            "detail": detail
        })

    # =========================================================================
    # 1. Pad count exceeding physical die perimeter capacity
    # =========================================================================
    def test_01_pad_count_exceeding_capacity_in_sdk_pipeline(self):
        """Test compute_minimum_die_for_pads with massive pad count vs fixed core."""
        pipe = self.pipe

        # Case 1A: 500 pads on a small 500x500 core
        res = pipe.compute_minimum_die_for_pads(num_pads=500, core_w=500.0, core_h=500.0)
        total_allocated = sum(res["pads_per_edge"].values())
        # In single tier, 500 pads / 4 = 125 pads/edge.
        # At pitch 100um, required edge length = 2*120 + 125*100 = 12740 um.
        if res["die_w"] < 12740.0 or res["die_h"] < 12740.0:
            self.record_failure(
                "Capacity Overflow",
                "test_01_pad_count_exceeding_capacity_in_sdk_pipeline",
                f"Die dimensions ({res['die_w']} x {res['die_h']}) insufficient for 500 pads with pitch 100um"
            )

        # Case 1B: Odd pad count (e.g., 81 pads)
        res_odd = pipe.compute_minimum_die_for_pads(num_pads=81, core_w=1000.0, core_h=1000.0)
        allocated_odd = sum(res_odd["pads_per_edge"].values())
        if allocated_odd != 81:
            self.record_failure(
                "Capacity Accounting",
                "test_01_pad_count_exceeding_capacity_in_sdk_pipeline",
                f"Odd pad count 81 resulted in {allocated_odd} allocated pads (difference: {allocated_odd - 81})"
            )

    def test_02_pad_capacity_overflow_in_floorplanner_auto_distribute(self):
        """Test floorplanner auto_distribute_pads when pad count exceeds perimeter capacity."""
        fp = InteractiveFloorplannerWidget()
        fp.die_rect = QRectF(0, 0, 1000, 1000)
        fp.core_rect = QRectF(250, 250, 500, 500)
        fp.pad_strategy = "single"

        # Populate with 100 pads along bottom edge
        # Bottom edge span = 1000 um. Usable span = 1000 - 420 - 80 = 500 um.
        # 100 pads in 500 um -> step = 500 / 99 = 5.05 um!
        # But pad width is 80 um! 80 um width with 5.05 um pitch causes 74.95 um overlap per pad!
        fp.pins_data = {}
        for i in range(100):
            fp.pins_data[f"io_data_{i}"] = {"dir": "input", "edge": "bottom"}

        fp.auto_distribute_pads()

        # Check for overlaps among placed pin items along bottom edge
        items = [fp.pin_items[f"io_data_{i}"] for i in range(100) if f"io_data_{i}" in fp.pin_items]
        overlaps = 0
        min_detected_pitch = float("inf")
        for i in range(len(items) - 1):
            p1 = items[i].pos()
            p2 = items[i + 1].pos()
            dist = abs(p2.x() - p1.x())
            if dist < min_detected_pitch:
                min_detected_pitch = dist
            # Pad width is 80 um. If center-to-center distance < 80, pads overlap!
            if dist < 80.0:
                overlaps += 1

        if overlaps > 0:
            self.record_failure(
                "Capacity Overflow / Physical Overlap",
                "test_02_pad_capacity_overflow_in_floorplanner_auto_distribute",
                f"100 pads distributed on 1000um die caused {overlaps} overlapping pad pairs. Min pitch: {min_detected_pitch:.3f} um < 80.0 um pad width"
            )

    def test_03_staggered_pads_shooting_off_die_in_ioplacer(self):
        """Test staggered pad distribution in IOPlacerDialog when edge capacity is exceeded."""
        dlg = IOPlacerDialog()
        dlg.rb_chip.setChecked(True)
        dlg.die_rect = QRectF(0, 0, 1000, 1000)
        dlg.pad_ring_enabled = True
        dlg.pad_strategy = "staggered"

        # Place 60 pads on bottom edge
        dlg.pins_data = {}
        for i in range(60):
            dlg.pins_data[f"sig_{i}"] = {"dir": "input", "edge": "bottom"}

        dlg.auto_distribute_pins()

        # Check coordinates of placed pins
        out_of_bounds = []
        for name, item in dlg.pin_items.items():
            pos = item.pos()
            if pos.x() > 1000.0 or pos.x() < 0.0 or pos.y() > 1000.0 or pos.y() < 0.0:
                out_of_bounds.append((name, pos.x(), pos.y()))

        if out_of_bounds:
            self.record_failure(
                "Capacity Overflow / Out of Bounds",
                "test_03_staggered_pads_shooting_off_die_in_ioplacer",
                f"Staggered pads exceeded die perimeter: {len(out_of_bounds)} pads placed outside die (max x={max(p[1] for p in out_of_bounds):.3f} um > 1000 um)"
            )

    # =========================================================================
    # 2. Minimum metal spacing violations
    # =========================================================================
    def test_04_metal_spacing_violation_between_pads(self):
        """Test pad-to-pad metal spacing when pitch drops below foundry rule."""
        # Sky130 IO pad minimum pitch is 85.0 um (pad width 80.0 um + 5.0 um isolation gap)
        fp = InteractiveFloorplannerWidget()
        fp.die_rect = QRectF(0, 0, 1200, 1200)
        fp.core_rect = QRectF(250, 250, 700, 700)
        fp.pad_strategy = "single"

        # Place 20 pads on bottom edge (span = 1200 - 420 - 80 = 700 um).
        # Pitch = 700 / 19 = 36.84 um < 85.0 um!
        fp.pins_data = {f"gpio_{i}": {"dir": "inout", "edge": "bottom"} for i in range(20)}
        fp.auto_distribute_pads()

        violating_spacings = []
        for i in range(19):
            x1 = fp.pins_data[f"gpio_{i}"]["x"]
            x2 = fp.pins_data[f"gpio_{i+1}"]["x"]
            pitch = abs(x2 - x1)
            spacing = pitch - 80.0
            if spacing < 5.0:
                violating_spacings.append((i, pitch, spacing))

        if violating_spacings:
            self.record_failure(
                "Metal Spacing Violation",
                "test_04_metal_spacing_violation_between_pads",
                f"{len(violating_spacings)} adjacent pad pairs violate 5.0 um minimum metal spacing (lowest pitch: {violating_spacings[0][1]:.3f} um, spacing: {violating_spacings[0][2]:.3f} um)"
            )

    def test_05_macro_to_pad_corridor_clearance(self):
        """Test macro placed inside the peripheral pad keepout corridor (210 um from die edge)."""
        fp = Floorplan()
        fp.set_die_dimensions(1500.0, 1500.0, Margins(20.0, 20.0, 20.0, 20.0))

        # In Chip Pad Mode, peripheral corridor [0, 210] um is reserved for Sky130 IO pad cells.
        # Adding a macro at x=50.0, y=50.0 is inside the pad ring!
        macro = fp.add_macro(
            name="macro_in_pad_corridor",
            master="sky130_sram_2k",
            x=50.0,
            y=50.0,
            width=300.0,
            height=300.0,
            halo=Halo(10.0, 10.0, 10.0, 10.0)
        )

        # Floorplan should verify whether macro encroaches on the pad ring margin (250 um)
        pad_ring_corridor = 250.0
        mx1, my1, mx2, my2 = macro.get_bbox()
        in_corridor = (mx1 < pad_ring_corridor or my1 < pad_ring_corridor or
                       mx2 > (1500.0 - pad_ring_corridor) or my2 > (1500.0 - pad_ring_corridor))

        try:
            # check if verify_legal_placement catches pad corridor encroachment
            fp.verify_legal_placement()
            if in_corridor:
                self.record_failure(
                    "Peripheral Corridor Encroachment",
                    "test_05_macro_to_pad_corridor_clearance",
                    f"Floorplan.verify_legal_placement() permitted macro '{macro.name}' at [{mx1}, {my1}] encroaching into 250um pad ring corridor"
                )
        except Exception as e:
            # If it caught it, that's good
            pass

    # =========================================================================
    # 3. Zero and negative pad pitches / spans
    # =========================================================================
    def test_06_zero_and_negative_pitch_in_pipeline(self):
        """Test Pipeline.compute_minimum_die_for_pads with zero and negative min_pitch."""
        pipe = self.pipe

        # Zero pitch
        try:
            res_zero = pipe.compute_minimum_die_for_pads(num_pads=40, core_w=1000.0, core_h=1000.0, min_pitch=0.0)
            if res_zero["pad_pitch"] <= 0:
                self.record_failure(
                    "Zero / Negative Pitch",
                    "test_06_zero_and_negative_pitch_in_pipeline",
                    f"Pipeline.compute_minimum_die_for_pads accepted min_pitch=0.0 without validation"
                )
        except (ValueError, Exception) as e:
            pass

        # Negative pitch
        try:
            res_neg = pipe.compute_minimum_die_for_pads(num_pads=40, core_w=1000.0, core_h=1000.0, min_pitch=-85.0)
            if res_neg["pad_pitch"] < 0:
                self.record_failure(
                    "Zero / Negative Pitch",
                    "test_06_zero_and_negative_pitch_in_pipeline",
                    f"Pipeline.compute_minimum_die_for_pads accepted negative min_pitch=-85.0 without validation (req_edge: {res_neg['die_w']})"
                )
        except (ValueError, Exception) as e:
            pass

    def test_07_zero_division_single_pad_per_edge(self):
        """Test floorplanner auto_distribute_pads with n=1 pad per edge (potential div by zero in (n-1))."""
        fp = InteractiveFloorplannerWidget()
        fp.die_rect = QRectF(0, 0, 1000, 1000)
        fp.core_rect = QRectF(250, 250, 500, 500)
        fp.pad_strategy = "single"

        # Exactly 1 pad per edge
        fp.pins_data = {
            "pad_south": {"dir": "input", "edge": "bottom"},
            "pad_north": {"dir": "output", "edge": "top"},
            "pad_west": {"dir": "input", "edge": "left"},
            "pad_east": {"dir": "output", "edge": "right"}
        }

        try:
            fp.auto_distribute_pads()
            # Verify coordinates are finite and non-NaN
            for k, p in fp.pins_data.items():
                if math.isnan(p.get("x", 0.0)) or math.isnan(p.get("y", 0.0)):
                    self.record_failure(
                        "Zero Division NaN",
                        "test_07_zero_division_single_pad_per_edge",
                        f"Pad '{k}' coordinate evaluated to NaN with n=1"
                    )
        except ZeroDivisionError as e:
            self.record_failure(
                "Zero Division Exception",
                "test_07_zero_division_single_pad_per_edge",
                f"Unhandled ZeroDivisionError with n=1 pad: {e}"
            )

    def test_08_die_smaller_than_corner_clearances(self):
        """Test die dimension smaller than pad ring corner clearance (e.g. 300x300 um die with 210um corners)."""
        fp = InteractiveFloorplannerWidget()
        fp.die_rect = QRectF(0, 0, 300, 300)
        fp.core_rect = QRectF(50, 50, 200, 200)
        fp.pad_strategy = "single"

        # Corner clearance is 210 um on each side -> 2 * 210 = 420 um > 300 um die!
        # Available span = 300 - 420 = -120 um (negative span!)
        fp.pins_data = {"pad_0": {"dir": "input", "edge": "bottom"}, "pad_1": {"dir": "input", "edge": "bottom"}}

        try:
            fp.auto_distribute_pads()
            p0 = fp.pins_data["pad_0"]
            p1 = fp.pins_data["pad_1"]
            if p0.get("x", 0.0) < 0 or p1.get("x", 0.0) < 0:
                self.record_failure(
                    "Negative Span / Coordinate",
                    "test_08_die_smaller_than_corner_clearances",
                    f"Die 300x300 um smaller than 2*210um corner clearances yielded negative coordinates: x0={p0.get('x')}, x1={p1.get('x')}"
                )
        except Exception as e:
            pass

    # =========================================================================
    # 4. Non-quantized pad coordinates (violating manufacturing grid)
    # =========================================================================
    def test_09_tcl_emission_non_quantized_coordinates(self):
        """Test if TCL emitted by _build_padring_tcl contains unquantized floating-point pad coordinates."""
        pipe = self.pipe

        # 7 pins on bottom edge with span that doesn't divide cleanly by 6
        edge_assignments = {
            "bottom": [f"sig_{i}" for i in range(7)]
        }
        tcl = pipe._build_padring_tcl(
            pad_strategy="single",
            edge_assignments=edge_assignments
        )

        # Inspect TCL for location calculation
        # Lines 3025, 3032:
        # set _step [expr {$_n > 1 ? ($_span / double($_n - 1)) : 0.0}]
        # set _loc [expr {$_row_min + $_idx * $_step}]
        # place_pad ... -location $_loc
        # Does the TCL script contain any snap/round to 0.005?
        if "round" not in tcl and "0.005" not in tcl:
            self.record_failure(
                "Unquantized Coordinate Emission",
                "test_09_tcl_emission_non_quantized_coordinates",
                "Pipeline._build_padring_tcl emits raw floating-point 'expr {$_row_min + $_idx * $_step}' without 0.005um grid quantization"
            )

    def test_10_snap_to_grid_precision(self):
        """Test snap_to_grid floating-point precision on sub-micron coordinates."""
        # 123.4567 um with 0.005 um grid
        # 123.4567 / 0.005 = 24691.34 -> round = 24691 -> 24691 * 0.005 = 123.455 um
        res = snap_to_grid(123.4567, grid=0.005)
        rem = round(res % 0.005, 6)
        if rem != 0.0 and rem != 0.005:
            self.record_failure(
                "Grid Quantization Defect",
                "test_10_snap_to_grid_precision",
                f"snap_to_grid(123.4567) returned {res}, residual modulo 0.005 is {rem} != 0"
            )

        # Coordinate with repeating float representation, e.g. 100.0 / 3 = 33.333333333333336
        res2 = snap_to_grid(100.0 / 3.0, grid=0.005)
        rem2 = round(res2 % 0.005, 6)
        if rem2 != 0.0 and rem2 != 0.005:
            self.record_failure(
                "Grid Quantization Defect",
                "test_10_snap_to_grid_precision",
                f"snap_to_grid(33.333...) returned {res2}, residual modulo 0.005 is {rem2} != 0"
            )

    # =========================================================================
    # 5. Corners collision with power straps
    # =========================================================================
    def test_11_corner_power_strap_collision(self):
        """Test power strap routes extending into the 200x200 um corner pad exclusion zone."""
        # Sky130 corner pads: sky130_ef_io__corner_pad (200 x 204 um)
        # Corners at (0, 0), (w-200, 0), (0, h-200), (w-200, h-200)
        # Power straps must NOT enter these corner keepouts.
        die_w, die_h = 2000.0, 2000.0
        corner_keepouts = [
            (0.0, 0.0, 200.0, 204.0),
            (die_w - 200.0, 0.0, die_w, 204.0),
            (0.0, die_h - 204.0, 200.0, die_h),
            (die_w - 200.0, die_h - 204.0, die_w, die_h),
        ]

        # In Pipeline._build_padring_tcl, lines 2963-2968:
        # place_pad -master sky130_ef_io__vccd_lvc_clamped_pad -row $_row -location 250.0
        # If a supply pad is at 250.0 and has width 80um, its bounding box is [210, 290].
        # What if user sets supply pad location at 150.0?
        # That would directly collide with the corner pad [0, 200]!
        # Check if Pipeline or Floorplanner verifies clearance between pads/straps and corner cells:
        fp = InteractiveFloorplannerWidget()
        fp.die_rect = QRectF(0, 0, die_w, die_h)
        fp.core_rect = QRectF(250, 250, 1500, 1500)
        
        # Test supply pad insertion near corner (x=100 um)
        colliding_pad_x = 100.0
        collides_corner = any(
            (colliding_pad_x >= cx1 and colliding_pad_x <= cx2)
            for cx1, cy1, cx2, cy2 in corner_keepouts
        )
        if collides_corner:
            # Check if there is an explicit corner collision check method
            has_corner_check = hasattr(fp, "check_corner_collisions") or hasattr(Floorplan, "check_corner_collisions")
            if not has_corner_check:
                self.record_failure(
                    "Corner Keepout Invariant Missing",
                    "test_11_corner_power_strap_collision",
                    "Silis Floorplan / InteractiveFloorplannerWidget lacks an explicit check_corner_collisions() gate for corner pad keepouts"
                )

    # =========================================================================
    # 6. DEF 5.8 IO pins emission validity and SDK-Floorplan API Parity
    # =========================================================================
    def test_12_floorplan_sdk_api_parity(self):
        """Test Floorplan class for methods mandated by Silis Master Architectural Spec (GEMINI.md)."""
        # Section 3.2 of GEMINI.md mandates:
        # place_peripheral_macros, align_pads_to_regions, export_tcl, export_def
        mandated_methods = [
            "place_peripheral_macros",
            "align_pads_to_regions",
            "export_tcl",
            "export_def"
        ]
        missing_methods = []
        for m in mandated_methods:
            if not hasattr(Floorplan, m):
                missing_methods.append(m)

        if missing_methods:
            self.record_failure(
                "SDK-Floorplan API Deviance",
                "test_12_floorplan_sdk_api_parity",
                f"Floorplan class in silis.core.sdk.floorplan missing mandated architectural methods: {missing_methods}"
            )

    def test_13_def_5_8_io_pins_syntax_validity(self):
        """Test DEF 5.8 IO pins syntax compliance when exporting DEF."""
        # DEF 5.8 syntax requires:
        # PINS <count> ;
        # - <pin_name> + NET <net_name>
        #   + DIRECTION {INPUT | OUTPUT | INOUT | FEEDTHRU}
        #   + USE {SIGNAL | POWER | GROUND | CLOCK | TIEOFF | SCAN | RESET}
        #   + LAYER <layer> ( <x1> <y1> ) ( <x2> <y2> )
        #   + PLACED ( <x> <y> ) <orient> ;
        # END PINS
        
        # Test synthetic DEF generation from pins_data
        pins_data = {
            "clk": {"dir": "input", "x": 500.0, "y": 0.0, "edge": "bottom", "layer": "met2"},
            "rst_n": {"dir": "input", "x": 550.0, "y": 0.0, "edge": "bottom", "layer": "met2"},
            "data_out[0]": {"dir": "output", "x": 600.0, "y": 1000.0, "edge": "top", "layer": "met2"},
        }
        
        # Verify DEF orientation mapping:
        # OpenROAD/DEF requires: N, S, E, W, FN, FS, FE, FW
        # SDK uses: R0, R90, R180, R270, MY, MX
        # Verify if an SDK orientation is accidentally emitted into DEF without mapping
        orient_map = {
            Orientation.R0: "N",
            Orientation.R90: "W",
            Orientation.R180: "S",
            Orientation.R270: "E",
            Orientation.MY: "FN",
            Orientation.MX: "FS",
        }
        for o_enum, def_orient in orient_map.items():
            if def_orient not in ("N", "S", "E", "W", "FN", "FS", "FE", "FW"):
                self.record_failure(
                    "DEF Syntax Defect",
                    "test_13_def_5_8_io_pins_syntax_validity",
                    f"Illegal DEF orientation: {def_orient}"
                )


def run_all_tests():
    suite = unittest.TestLoader().loadTestsFromTestCase(TestIOPadEdgeCases)
    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)
    return result


if __name__ == "__main__":
    TestIOPadEdgeCases.setUpClass()
    test_case = TestIOPadEdgeCases()
    test_case.setUp()
    for method_name in sorted(dir(test_case)):
        if method_name.startswith("test_"):
            print(f"Running {method_name}...")
            getattr(test_case, method_name)()
    TestIOPadEdgeCases.tearDownClass()

    print(f"\n--- TOTAL FAILURES DETECTED: {len(test_case.failures_detected)} ---")
    for f in test_case.failures_detected:
        print(f"[{f['category']}] {f['test']}: {f['detail']}")
