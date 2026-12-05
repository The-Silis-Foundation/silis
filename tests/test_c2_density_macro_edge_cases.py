"""
silis/tests/test_c2_density_macro_edge_cases.py
Cycle 2 Comprehensive Edge-Case Verification Suite for Silis EDA Floorplanning.
Focus Areas:
1. High-density macro packing exceeding 70% utilization (overflow, congestion warning).
2. Macro orientations (R0, R90, R180, R270, MX, MY, MX90, MY90) with dynamic dimension swapping,
   halo bounding box expansion, and site row snapping (2.72 um for Sky130 unithd).
3. Facing channel corridors: rectilinear spacing calculations with mixed orientation macros
   and narrow diagonal unroutable channels (< 2 * halo + 15 tracks).
4. Corner keepout clearances (200 x 204 um) and peripheral pad ring corridor encroachment
   (250 um keepout on dies >= 1200 um).
"""

import os
import sys
import math
import unittest

os.environ["SILIS_HEADLESS_TEST"] = "1"
os.environ["QT_QPA_PLATFORM"] = "offscreen"

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
SILIS_REPO = os.path.dirname(TESTS_DIR)
if SILIS_REPO not in sys.path:
    sys.path.insert(0, SILIS_REPO)
if os.path.join(SILIS_REPO, "core") not in sys.path:
    sys.path.insert(0, os.path.join(SILIS_REPO, "core"))

from silis.core.sdk.floorplan import (
    Floorplan,
    MacroInstance,
    Margins,
    Halo,
    Orientation,
    legalize_coord,
    snap_to_site_row,
)
from silis.core.sdk.exceptions import DRCViolationError, OverlappingHaloError
from silis.core.backendflow.floorplanner.floorplanner import compute_peripheral_macro_placement


class TestHighDensityAndUtilization(unittest.TestCase):
    """Target 1: High-density macro packing exceeding 70% utilization."""

    def test_utilization_calculation_and_congestion_warning(self):
        """Verify core utilization computation and congestion warning for > 70% utilization."""
        fp = Floorplan()
        fp.set_die_dimensions(1000.0, 1000.0, Margins(20.0, 20.0, 20.0, 20.0))
        # Core is 960 x 960 = 921,600 um^2
        cw, ch = fp.get_core_dimensions()
        self.assertAlmostEqual(cw, 960.0)
        self.assertAlmostEqual(ch, 960.0)

        # Place macro occupying 75% of core area
        # 0.75 * 921,600 = 691,200 um^2 -> 800 x 864
        m1 = fp.add_macro("m_dense", "sram", 100.0, 100.0, 800.0, 864.0)
        
        self.assertTrue(hasattr(fp, "get_utilization"), "Floorplan missing get_utilization method")
        util_info = fp.get_utilization()
        self.assertIn("macro_utilization", util_info)
        self.assertIn("congestion_warning", util_info)
        self.assertGreater(util_info["macro_utilization"], 0.70)
        self.assertTrue(util_info["congestion_warning"])

    def test_utilization_with_std_cells_exceeding_threshold(self):
        """Verify total utilization check when standard cell area pushes total > 70%."""
        fp = Floorplan()
        fp.set_die_dimensions(1000.0, 1000.0, Margins(20.0, 20.0, 20.0, 20.0))
        # 50% macro area
        fp.add_macro("m_half", "sram", 100.0, 100.0, 600.0, 768.0)
        # std cell area 250,000 um^2 (approx 27%) -> total 77%
        util_info = fp.get_utilization(std_cell_area=250000.0)
        self.assertGreater(util_info["total_utilization"], 0.70)
        self.assertTrue(util_info["congestion_warning"])

    def test_core_area_overflow_rejection(self):
        """Verify that macros exceeding total core area trigger DRC/overflow errors."""
        fp = Floorplan()
        fp.set_die_dimensions(500.0, 500.0, Margins(20.0, 20.0, 20.0, 20.0))
        # Core is 460 x 460 = 211,600 um^2
        # Try to place macro larger than core
        with self.assertRaises((DRCViolationError, ValueError)):
            fp.add_macro("m_huge", "sram", 50.0, 50.0, 480.0, 480.0)
            fp.verify_legal_placement()

    def test_peripheral_macro_placement_density_scaling(self):
        """Verify peripheral macro placement handles 8+ macros without stacking or collisions."""
        from silis.core.sdk.exceptions import GridLegalizationError

        fp = Floorplan()
        fp.set_die_dimensions(2000.0, 2000.0, Margins(20.0, 20.0, 20.0, 20.0))
        # Add 8 macros at non-overlapping staging coordinates before peripheral packing
        for i in range(8):
            col = i % 4
            row = i // 4
            fp.add_macro(
                f"mem_{i}",
                "sram_2k",
                250.0 + col * 200.0,
                250.24 + row * 204.0,
                150.0,
                150.0,
                halo=Halo(10.0, 10.0, 10.0, 10.0),
            )

        res = fp.place_peripheral_macros()
        self.assertEqual(res["placed"], 8)
        self.assertTrue(fp.verify_legal_placement())

    def test_backend_compute_peripheral_macro_placement_no_stacking(self):
        """Verify backend compute_peripheral_macro_placement places without stacking, and raises overflow when full."""
        # 4 macros fit within perimeter
        macros_fit = [
            {"inst_name": f"m_{i}", "master_name": "sram_4k", "w": 250.0, "h": 200.0, "halo": [10.0, 10.0, 10.0, 10.0]}
            for i in range(4)
        ]
        die_w, die_h, placed = compute_peripheral_macro_placement(
            macros_fit, die_w=1200.0, die_h=1200.0, margins=(20.0, 20.0, 20.0, 20.0)
        )
        self.assertEqual(len(placed), 4)
        positions = [(p["x"], p["y"]) for p in placed]
        self.assertEqual(len(positions), len(set(positions)), "Macros were stacked at duplicate positions")

        # Exceeding capacity must raise placement overflow error rather than silently stacking macros
        macros_overflow = [
            {"inst_name": f"m_{i}", "master_name": "sram_4k", "w": 250.0, "h": 200.0, "halo": [10.0, 10.0, 10.0, 10.0]}
            for i in range(16)
        ]
        with self.assertRaises(ValueError):
            compute_peripheral_macro_placement(
                macros_overflow, die_w=1200.0, die_h=1200.0, margins=(20.0, 20.0, 20.0, 20.0)
            )


class TestMacroOrientationsAndSnapping(unittest.TestCase):
    """Target 2: Macro orientations and dynamic dimension swapping."""

    def test_orientation_enum_case_insensitivity_and_aliases(self):
        """Verify Orientation enum accepts lowercase, aliases, and standard DEF strings."""
        test_cases = [
            ("R0", Orientation.R0),
            ("r0", Orientation.R0),
            ("n", Orientation.R0),
            ("R90", Orientation.R90),
            ("r90", Orientation.R90),
            ("w", Orientation.R90),
            ("R180", Orientation.R180),
            ("s", Orientation.R180),
            ("R270", Orientation.R270),
            ("e", Orientation.R270),
            ("MX", Orientation.MX),
            ("mx", Orientation.MX),
            ("fs", Orientation.MX),
            ("MY", Orientation.MY),
            ("my", Orientation.MY),
            ("fn", Orientation.MY),
            ("MX90", Orientation.MX90),
            ("mx90", Orientation.MX90),
            ("fe", Orientation.MX90),
            ("MY90", Orientation.MY90),
            ("my90", Orientation.MY90),
            ("fw", Orientation.MY90),
        ]
        for val, expected in test_cases:
            o = Orientation(val)
            self.assertEqual(o, expected, f"Failed parsing orientation string: {val}")

    def test_dimension_swapping_all_orientations(self):
        """Verify effective_width and effective_height across all 8 orientations."""
        fp = Floorplan()
        m = fp.add_macro("m_orient", "macro_a", 100.0, 108.8, 120.0, 80.0)
        # Dimensions are width=120.0, height=80.0
        
        # Swapped orientations: R90, R270, MX90, MY90
        swapped = [Orientation.R90, Orientation.R270, Orientation.MX90, Orientation.MY90]
        unswapped = [Orientation.R0, Orientation.R180, Orientation.MX, Orientation.MY]

        for o in swapped:
            m.set_orientation(o)
            self.assertEqual(m.effective_width, 80.0, f"effective_width incorrect for {o}")
            self.assertEqual(m.effective_height, 120.0, f"effective_height incorrect for {o}")
            bbox = m.get_bbox()
            self.assertAlmostEqual(bbox[2] - bbox[0], 80.0)
            self.assertAlmostEqual(bbox[3] - bbox[1], 120.0)

        for o in unswapped:
            m.set_orientation(o)
            self.assertEqual(m.effective_width, 120.0, f"effective_width incorrect for {o}")
            self.assertEqual(m.effective_height, 80.0, f"effective_height incorrect for {o}")
            bbox = m.get_bbox()
            self.assertAlmostEqual(bbox[2] - bbox[0], 120.0)
            self.assertAlmostEqual(bbox[3] - bbox[1], 80.0)

    def test_site_row_snapping_invariance(self):
        """Verify site row snapping (2.72 um for Sky130 unithd) and grid (0.005 um) on all orientations."""
        fp = Floorplan()
        # Row height 2.72 um
        rh = fp.site_row_height
        self.assertAlmostEqual(rh, 2.72)

        from silis.core.sdk.exceptions import GridLegalizationError

        # add_macro enforces strict manufacturing grid quantization (0.005 um)
        with self.assertRaises(GridLegalizationError):
            fp.add_macro("m_bad", "macro_snap", 100.1234, 150.7777, 100.0, 100.0)

        # Legal X grid coordinate with arbitrary Y snaps Y to standard-cell row height (2.72 um)
        m = fp.add_macro("m_snap", "macro_snap", 100.125, 150.7777, 100.0, 100.0)
        # Verify manufacturing grid quantization for X
        self.assertAlmostEqual(round(m.x / 0.005) * 0.005, m.x, places=3)
        # Verify site row snapping for Y
        self.assertAlmostEqual(round(m.y / rh) * rh, m.y, places=3)

        # Re-move macro with move_to
        m.move_to(200.3333, 305.1111)
        self.assertAlmostEqual(round(m.x / 0.005) * 0.005, m.x, places=3)
        self.assertAlmostEqual(round(m.y / rh) * rh, m.y, places=3)

    def test_halo_expansion_under_rotations(self):
        """Verify halo bounding box expansion with asymmetric halos under orientations."""
        fp = Floorplan()
        # Asymmetric halo: left=5.0, bottom=10.0, right=15.0, top=20.0
        h = Halo(left=5.0, bottom=10.0, right=15.0, top=20.0)
        m = fp.add_macro("m_halo", "macro_h", 100.0, 108.8, 100.0, 80.0, orientation=Orientation.R0, halo=h)
        
        # In R0: bbox is [100, 108.8, 200, 188.8]
        # halo_bbox: [100-5, 108.8-10, 200+15, 188.8+20] = [95, 98.8, 215, 208.8]
        hx1, hy1, hx2, hy2 = m.get_halo_bbox()
        self.assertAlmostEqual(hx1, 95.0)
        self.assertAlmostEqual(hy1, 98.8)
        self.assertAlmostEqual(hx2, 215.0)
        self.assertAlmostEqual(hy2, 208.8)

    def test_macro_rotation_near_core_boundary_triggers_drc(self):
        """Verify rotating a macro near core boundary catches boundary violations."""
        fp = Floorplan()
        fp.set_die_dimensions(1000.0, 1000.0, Margins(20.0, 20.0, 20.0, 20.0))
        # Core is [20, 20, 980, 980]
        # Place macro at (500.0, 897.6) with width 100, height 50
        # In R0: top is 897.6 + 50 = 947.6 <= 980 (legal)
        m = fp.add_macro("m_rot_edge", "ram", 500.0, 897.6, 100.0, 50.0, orientation=Orientation.R0)
        self.assertTrue(fp.verify_legal_placement())

        # Rotate to R90: effective height becomes 100.0 -> top is 897.6 + 100 = 997.6 > 980 (breaches core!)
        m.set_orientation(Orientation.R90)
        with self.assertRaises(DRCViolationError):
            fp.verify_legal_placement()

    def test_negative_halo_rejection(self):
        """Verify negative halo values are rejected with ValueError."""
        with self.assertRaises(ValueError):
            Halo(left=-5.0, bottom=0.0, right=0.0, top=0.0)
        with self.assertRaises(ValueError):
            Halo(left=0.0, bottom=-1.0, right=0.0, top=0.0)
        with self.assertRaises(ValueError):
            Halo(left=0.0, bottom=0.0, right=-2.5, top=0.0)
        with self.assertRaises(ValueError):
            Halo(left=0.0, bottom=0.0, right=0.0, top=-10.0)

    def test_legalize_coord_edge_cases(self):
        """Verify manufacturing grid quantization and invalid coordinate handling."""
        self.assertAlmostEqual(legalize_coord(0.007, 0.005), 0.005)
        self.assertAlmostEqual(legalize_coord(0.008, 0.005), 0.010)
        with self.assertRaises(ValueError):
            legalize_coord(float("nan"), 0.005)
        with self.assertRaises(ValueError):
            legalize_coord(float("inf"), 0.005)


class TestFacingChannelCorridors(unittest.TestCase):
    """Target 3: Facing channel corridors and diagonal unroutable channels."""

    def test_rectilinear_vertical_facing_channel_spacing(self):
        """Verify vertical corridor spacing deficit detection (< 2 * halo + 15 tracks)."""
        fp = Floorplan()
        fp.set_die_dimensions(1000.0, 1000.0)
        # Macro A at (100, 108.8), width 100, height 100, halo 5 all around
        # Top of A = 208.8. Top halo = 5, bottom halo of B = 5. Required channel = 10 + 15 = 25 um.
        # Legal spacing requires B.y >= 208.8 + 25 = 233.8 um.
        m_a = fp.add_macro("m_a", "sram", 100.0, 108.8, 100.0, 100.0, halo=Halo(5, 5, 5, 5))
        # Place B at y = 220.32 (snapped to 81 * 2.72). Gap = 220.32 - 208.8 = 11.52 um < 25 um!
        m_b = fp.add_macro("m_b", "sram", 100.0, 220.32, 100.0, 100.0, halo=Halo(5, 5, 5, 5))

        with self.assertRaises(OverlappingHaloError):
            fp.check_collisions(min_routing_tracks_um=15.0)

    def test_rectilinear_horizontal_facing_channel_spacing(self):
        """Verify horizontal corridor spacing deficit detection (< 2 * halo + 15 tracks)."""
        fp = Floorplan()
        fp.set_die_dimensions(1000.0, 1000.0)
        # Macro A at (100, 108.8), width 100, height 100, halo 5
        # Right of A = 200. Facing halos = 5 + 5 = 10. Required channel = 25 um.
        # Place B at x = 215. Gap = 15 um < 25 um!
        m_a = fp.add_macro("m_a", "sram", 100.0, 108.8, 100.0, 100.0, halo=Halo(5, 5, 5, 5))
        m_b = fp.add_macro("m_b", "sram", 215.0, 108.8, 100.0, 100.0, halo=Halo(5, 5, 5, 5))

        with self.assertRaises(OverlappingHaloError):
            fp.check_collisions(min_routing_tracks_um=15.0)

    def test_narrow_diagonal_unroutable_channel(self):
        """Verify narrow diagonal corridor (< 2 * halo + 15 tracks) between adjacent corners is detected."""
        fp = Floorplan()
        fp.set_die_dimensions(1000.0, 1000.0)
        # Macro A at (100, 108.8), width 100, height 100 -> [100, 108.8, 200, 208.8]
        # Diagonal adjacent Macro B at (210, 217.6) -> dx = 10, dy = 8.8.
        # Corner-to-corner distance = hypot(10, 8.8) = 13.3 um < 25 um required!
        m_a = fp.add_macro("m_a", "sram", 100.0, 108.8, 100.0, 100.0, halo=Halo(5, 5, 5, 5))
        m_b = fp.add_macro("m_b", "sram", 210.0, 217.6, 100.0, 100.0, halo=Halo(5, 5, 5, 5))

        with self.assertRaises(OverlappingHaloError):
            fp.check_collisions(min_routing_tracks_um=15.0)

    def test_disjoint_distant_macros_no_false_positive_bottleneck(self):
        """Verify macros separated far vertically/horizontally do NOT trigger false positive channel errors."""
        fp = Floorplan()
        fp.set_die_dimensions(1000.0, 1000.0)
        # Macro A at bottom: x in [100, 200], y in [108.8, 208.8]
        # Macro B at top: x in [215, 315], y in [707.2, 807.2]
        # X-gap is 15 um, but Y-gap is ~500 um! This is not a bottleneck channel.
        m_a = fp.add_macro("m_a", "sram", 100.0, 108.8, 100.0, 100.0, halo=Halo(5, 5, 5, 5))
        m_b = fp.add_macro("m_b", "sram", 215.0, 707.2, 100.0, 100.0, halo=Halo(5, 5, 5, 5))

        # This MUST pass without raising OverlappingHaloError
        try:
            fp.check_collisions(min_routing_tracks_um=15.0)
        except OverlappingHaloError as e:
            self.fail(f"False positive bottleneck detected on distant macros: {e}")


class TestCornerKeepoutAndPadRingCorridor(unittest.TestCase):
    """Target 4: Corner keepout clearances and peripheral pad ring corridors."""

    def test_corner_keepout_collision_detected_in_verify_legal_placement(self):
        """Verify 200 x 204 um corner keepout encroachment is caught during verify_legal_placement."""
        fp = Floorplan()
        fp.set_die_dimensions(1000.0, 1000.0, Margins(20.0, 20.0, 20.0, 20.0))
        # Place macro inside bottom-left corner keepout: [0..200, 0..204]
        # Core allows (20, 21.76), macro placed at (25.0, 21.76) with size 100x100
        m = fp.add_macro("m_corner", "sram", 25.0, 21.76, 100.0, 100.0)

        with self.assertRaises(DRCViolationError):
            fp.verify_legal_placement()

    def test_all_four_corner_keepouts(self):
        """Verify all 4 die corners (BL, BR, TL, TR) enforce 200 x 204 um keepouts."""
        corner_coords = [
            (25.0, 21.76),        # Bottom-Left
            (875.0, 21.76),       # Bottom-Right (1000 - 125)
            (25.0, 875.84),       # Top-Left (1000 - 125)
            (875.0, 875.84),      # Top-Right
        ]
        for idx, (cx, cy) in enumerate(corner_coords):
            fp = Floorplan()
            fp.set_die_dimensions(1000.0, 1000.0, Margins(20.0, 20.0, 20.0, 20.0))
            fp.add_macro(f"m_c_{idx}", "sram", cx, cy, 100.0, 100.0)
            with self.assertRaises(DRCViolationError, msg=f"Corner {idx} at ({cx}, {cy}) not caught"):
                fp.check_corner_collisions()

    def test_peripheral_pad_ring_corridor_all_four_edges(self):
        """Verify 250 um pad ring corridor on dies >= 1200 um is enforced on all 4 edges."""
        # Test on 1400 x 1400 die with asymmetric margins
        # Left edge
        fp_left = Floorplan()
        fp_left.set_die_dimensions(1400.0, 1400.0, Margins(20.0, 250.0, 250.0, 250.0))
        fp_left.add_macro("m_left", "sram", 100.0, 300.0, 100.0, 100.0)
        with self.assertRaises(DRCViolationError):
            fp_left.verify_legal_placement()

        # Bottom edge
        fp_bot = Floorplan()
        fp_bot.set_die_dimensions(1400.0, 1400.0, Margins(250.0, 20.0, 250.0, 250.0))
        fp_bot.add_macro("m_bot", "sram", 300.0, 100.0, 100.0, 100.0)
        with self.assertRaises(DRCViolationError):
            fp_bot.verify_legal_placement()

        # Right edge
        fp_right = Floorplan()
        fp_right.set_die_dimensions(1400.0, 1400.0, Margins(250.0, 250.0, 20.0, 250.0))
        fp_right.add_macro("m_right", "sram", 1250.0, 300.0, 100.0, 100.0)
        with self.assertRaises(DRCViolationError):
            fp_right.verify_legal_placement()

        # Top edge
        fp_top = Floorplan()
        fp_top.set_die_dimensions(1400.0, 1400.0, Margins(250.0, 250.0, 250.0, 20.0))
        fp_top.add_macro("m_top", "sram", 300.0, 1250.0, 100.0, 100.0)
        with self.assertRaises(DRCViolationError):
            fp_top.verify_legal_placement()

    def test_halo_encroachment_into_pad_corridor(self):
        """Verify macro halo extending into 250 um pad ring corridor triggers DRC violation."""
        fp = Floorplan()
        fp.set_die_dimensions(1400.0, 1400.0, Margins(20.0, 20.0, 20.0, 20.0))
        # Macro at x = 255.0 (body inside legal area), but left halo = 15.0 -> halo reaches 240.0 um (< 250 um)!
        m = fp.add_macro("m_halo_encroach", "sram", 255.0, 300.0, 100.0, 100.0, halo=Halo(15.0, 5.0, 5.0, 5.0))
        with self.assertRaises(DRCViolationError):
            fp.verify_legal_placement()

    def test_interactive_floorplanner_corner_collisions_with_macros(self):
        """Verify InteractiveFloorplannerWidget.check_corner_collisions validates macros on canvas."""
        from PyQt6.QtWidgets import QApplication
        from PyQt6.QtCore import QRectF
        from silis.core.backendflow.floorplanner.floorplanner import InteractiveFloorplannerWidget, MacroItem

        app = QApplication.instance() or QApplication([])
        w = InteractiveFloorplannerWidget()
        w.die_rect = QRectF(0.0, 0.0, 1000.0, 1000.0)
        w.pins_data = {}

        # Place macro inside bottom-left corner keepout [0..200, 0..204]
        m = MacroItem("m_test", 100.0, 100.0, QRectF(20.0, 20.0, 960.0, 960.0), w)
        m.setPos(50.0, 50.0)
        w.scene.addItem(m)

        # check_corner_collisions must return False (collision detected)
        self.assertFalse(w.check_corner_collisions())

        # Move macro outside corner keepouts -> (300.0, 300.0)
        m.setPos(300.0, 300.0)
        self.assertTrue(w.check_corner_collisions())


if __name__ == "__main__":
    unittest.main()
