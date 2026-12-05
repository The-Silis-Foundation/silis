"""
silis/tests/test_vlsi_serial_faults.py
VLSI-Style Serial Fault Analysis and Edge-Case Hunting Regression Suite.

DUT: Silis Python EDA SDK & Physical Design Core Modules
Fault Injection Models:
1. F_GRID: Floating point coordinate snapping and 5nm manufacturing grid invariants.
2. F_ORIENT: Macro rotation and orientation handling (R0, R90, R180, R270, MX, MY, MX90, MY90).
3. F_UPF: Hierarchical UPF power domain boundary collisions and voltage gradients.
4. F_DEF: DEF file parsing edge cases with unusual layer names and malformed tokens.

Zero unhandled exceptions, zero emojis, IEEE semiconductor tapeout integrity.
"""

import math
import os
import sys
import tempfile
import unittest
from typing import List, Dict, Any, Tuple

os.environ["SILIS_HEADLESS_TEST"] = "1"
os.environ["QT_QPA_PLATFORM"] = "offscreen"

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)
CORE_DIR = os.path.join(REPO_ROOT, "core")
if CORE_DIR not in sys.path:
    sys.path.insert(0, CORE_DIR)

from silis.core.sdk.floorplan import (
    Floorplan,
    MacroInstance,
    Margins,
    CoreArea,
    Halo,
    Orientation,
    legalize_coord,
    snap_to_site_row,
)
from silis.core.sdk.power import (
    PowerNetwork,
    PowerDomain,
    IsolationRule,
    LevelShifterRule,
    PowerSwitch,
    PowerStateTable,
)
from silis.core.sdk.exceptions import (
    SilisEDAError,
    DRCViolationError,
    OverlappingHaloError,
    IllegalVoltageError,
)
from silis.core.backendflow.siliconpeeker.peeker import DEFParser
from silis.core.dft.scandef import SCANDEFGenerator, ScanChain, ScanCellInfo


class TestVLSISerialFaults(unittest.TestCase):
    """
    Device Under Test (DUT) exhaustive serial fault excitation suite.
    Validates mathematical and physical pre-flight invariants.
    """

    # =========================================================================
    # SECTION 1: FLOATING POINT COORDINATE SNAPPING & 5NM GRID INVARIANTS (F_GRID)
    # =========================================================================

    def test_f_grid_01_sub_nanometer_drift_quantization(self):
        """Excites sub-nanometer precision drift around manufacturing grid boundaries."""
        grid = 0.005
        test_points = [
            (100.0000000000001, 100.0),
            (100.0049999999999, 100.005),
            (100.0050000000001, 100.005),
            (0.00000000000001, 0.0),
            (50.0100000000002, 50.010),
            (25.0150000000001, 25.015),
        ]
        for val, expected in test_points:
            legal = legalize_coord(val, grid)
            self.assertAlmostEqual(legal, expected, places=5)
            # Manufacturing grid invariant: (x mod g) == 0
            steps = round(legal / grid)
            self.assertAlmostEqual(legal, steps * grid, places=5)

    def test_f_grid_02_halfway_rounding_boundary_excitation(self):
        """Excites exact halfway boundaries between 5nm grid steps."""
        grid = 0.005
        # 0.0025 is halfway between 0.0 and 0.005
        val_0 = legalize_coord(0.0025, grid)
        self.assertIn(val_0, (0.0, 0.005))
        self.assertAlmostEqual((val_0 / grid), round(val_0 / grid), places=4)

        # 0.0075 is halfway between 0.005 and 0.010
        val_1 = legalize_coord(0.0075, grid)
        self.assertIn(val_1, (0.005, 0.010))
        self.assertAlmostEqual((val_1 / grid), round(val_1 / grid), places=4)

        # Negative halfway boundary: -0.0025
        val_neg = legalize_coord(-0.0025, grid)
        self.assertIn(val_neg, (0.0, -0.005))

    def test_f_grid_03_extreme_numeric_edge_cases(self):
        """Excites zero, signed zero, micro-scale, and large die limits."""
        grid = 0.005
        # Signed zero handling
        pos_zero = legalize_coord(0.0, grid)
        neg_zero = legalize_coord(-0.0, grid)
        self.assertEqual(pos_zero, 0.0)
        self.assertEqual(neg_zero, 0.0)

        # Extremely small values below half grid step
        sub_grid = legalize_coord(1e-12, grid)
        self.assertEqual(sub_grid, 0.0)

        # Large die coordinates (e.g. 100 mm die = 100,000 um)
        large_val = 100000.0050000001
        self.assertEqual(legalize_coord(large_val, grid), 100000.005)

    def test_f_grid_04_nan_inf_fault_injection(self):
        """Fault injection with NaN, +Inf, -Inf across all geometric primitives."""
        for bad_val in [float("nan"), float("inf"), float("-inf")]:
            with self.assertRaises(ValueError):
                legalize_coord(bad_val)

            with self.assertRaises(ValueError):
                snap_to_site_row(bad_val, 2.72)

            with self.assertRaises(ValueError):
                Margins(left=bad_val)

            with self.assertRaises(ValueError):
                Margins(top=bad_val)

            with self.assertRaises(ValueError):
                Halo(left=bad_val)

            fp = Floorplan()
            with self.assertRaises(ValueError):
                fp.set_die_dimensions(bad_val, 1000.0)

            with self.assertRaises(ValueError):
                fp.set_die_dimensions(1000.0, bad_val)

    def test_f_grid_05_core_bounding_invariants(self):
        """Verifies core.left, core.right, core.bottom, core.top invariants on Floorplan."""
        fp = Floorplan()
        fp.set_die_dimensions(1200.0, 1000.0, Margins(left=25.0, bottom=30.0, right=35.0, top=40.0))

        core = fp.core
        self.assertIsInstance(core, CoreArea)
        self.assertEqual(core.left, 25.0)
        self.assertEqual(core.bottom, 30.0)
        self.assertEqual(core.right, 1165.0)
        self.assertEqual(core.top, 960.0)
        self.assertEqual(core.width, 1140.0)
        self.assertEqual(core.height, 930.0)

        # Invariants from GEMINI.md Section 4.1:
        # core.left >= die.left + margin.left
        self.assertGreaterEqual(core.left, 0.0 + fp.margins.left)
        # core.bottom >= die.bottom + margin.bottom
        self.assertGreaterEqual(core.bottom, 0.0 + fp.margins.bottom)
        # core.right <= die.right - margin.right
        self.assertLessEqual(core.right, fp.die_width - fp.margins.right)
        # core.top <= die.top - margin.top
        self.assertLessEqual(core.top, fp.die_height - fp.margins.top)

        # Tuple indexing and iteration parity
        self.assertEqual(core[0], 25.0)
        self.assertEqual(core[2], 1165.0)
        self.assertEqual(list(core), [25.0, 30.0, 1165.0, 960.0])

    def test_f_grid_06_unquantized_margin_fault_injection(self):
        """Injects unquantized margins and verifies automatic 5nm legalization."""
        # Unquantized values: 20.001, 25.004, 30.007, 35.009
        margins = Margins(left=20.001, bottom=25.004, right=30.007, top=35.009)
        self.assertEqual(margins.left, 20.000)
        self.assertEqual(margins.bottom, 25.005)
        self.assertEqual(margins.right, 30.005)
        self.assertEqual(margins.top, 35.010)

        fp = Floorplan()
        fp.set_die_dimensions(1000.0, 1000.0, margins)
        core = fp.core
        # Verify all coordinates satisfy manufacturing grid
        for coord in [core.left, core.bottom, core.right, core.top, core.width, core.height]:
            steps = round(coord / 0.005)
            self.assertAlmostEqual(coord, steps * 0.005, places=4)

    def test_f_grid_07_margin_overflow_and_self_healing(self):
        """Excites core collapse where margins exceed die boundaries."""
        fp = Floorplan()
        # Margins (60 + 60 = 120 > 100 die width)
        collapsing_margins = Margins(left=60.0, bottom=60.0, right=60.0, top=60.0)

        # Without auto-heal: raises ValueError
        with self.assertRaises(ValueError):
            fp.set_die_dimensions(100.0, 100.0, collapsing_margins, auto_heal=False)

        # With auto_heal=True: self-heals die bounds to ensure positive core cavity
        fp.set_die_dimensions(100.0, 100.0, collapsing_margins, auto_heal=True)
        self.assertGreater(fp.core.width, 0.0)
        self.assertGreater(fp.core.height, 0.0)
        self.assertGreaterEqual(fp.die_width, collapsing_margins.left + collapsing_margins.right)
        self.assertGreaterEqual(fp.die_height, collapsing_margins.bottom + collapsing_margins.top)

    def test_f_grid_08_site_row_snapping_quantization(self):
        """Excites site row quantization with standard cell row height (2.72 um for Sky130 unithd)."""
        row_h = 2.72
        # Exact multiples
        self.assertEqual(snap_to_site_row(2.72, row_h), 2.72)
        self.assertEqual(snap_to_site_row(5.44, row_h), 5.44)
        self.assertEqual(snap_to_site_row(0.0, row_h), 0.0)

        # Quantization of intermediate values
        self.assertEqual(snap_to_site_row(1.0, row_h), 0.0)
        self.assertEqual(snap_to_site_row(2.0, row_h), 2.72)
        self.assertEqual(snap_to_site_row(4.5, row_h), 5.44)

        # Negative coordinates
        self.assertEqual(snap_to_site_row(-5.44, row_h), -5.44)

        # Zero row height fallback to 5nm grid
        self.assertEqual(snap_to_site_row(10.005, 0.0), 10.005)

    # =========================================================================
    # SECTION 2: MACRO ROTATION & ORIENTATION HANDLING (F_ORIENT)
    # =========================================================================

    def test_f_orient_01_exhaustive_all_8_orientations(self):
        """Verifies state consistency across all 8 standard physical orientations."""
        all_orientations = [
            Orientation.R0,
            Orientation.R90,
            Orientation.R180,
            Orientation.R270,
            Orientation.MX,
            Orientation.MY,
            Orientation.MX90,
            Orientation.MY90,
        ]
        self.assertEqual(len(all_orientations), 8)

        swapping_orientations = {Orientation.R90, Orientation.R270, Orientation.MX90, Orientation.MY90}
        for o in all_orientations:
            if o in swapping_orientations:
                self.assertTrue(o.is_rotated_90(), f"{o} must be marked as rotated 90 degrees")
            else:
                self.assertFalse(o.is_rotated_90(), f"{o} must NOT be marked as rotated 90 degrees")

    def test_f_orient_02_dimension_swapping_invariance(self):
        """Validates macro effective width and height under rotation state changes."""
        w_orig = 120.0
        h_orig = 450.0
        m = MacroInstance("m_dut", "SRAM_BLOCK", 100.0, 100.64, w_orig, h_orig, orientation=Orientation.R0)

        # R0: normal dimensions
        self.assertEqual(m.effective_width, w_orig)
        self.assertEqual(m.effective_height, h_orig)

        # R90: swapped dimensions
        m.set_orientation(Orientation.R90)
        self.assertEqual(m.effective_width, h_orig)
        self.assertEqual(m.effective_height, w_orig)
        self.assertEqual(m.get_bbox(), (100.0, 100.64, 100.0 + h_orig, 100.64 + w_orig))

        # R180: unswapped dimensions
        m.set_orientation(Orientation.R180)
        self.assertEqual(m.effective_width, w_orig)
        self.assertEqual(m.effective_height, h_orig)

        # R270: swapped dimensions
        m.set_orientation(Orientation.R270)
        self.assertEqual(m.effective_width, h_orig)
        self.assertEqual(m.effective_height, w_orig)

        # MX: mirrored X, unswapped dimensions
        m.set_orientation(Orientation.MX)
        self.assertEqual(m.effective_width, w_orig)
        self.assertEqual(m.effective_height, h_orig)

        # MY: mirrored Y, unswapped dimensions
        m.set_orientation(Orientation.MY)
        self.assertEqual(m.effective_width, w_orig)
        self.assertEqual(m.effective_height, h_orig)

        # MX90: swapped dimensions
        m.set_orientation(Orientation.MX90)
        self.assertEqual(m.effective_width, h_orig)
        self.assertEqual(m.effective_height, w_orig)

        # MY90: swapped dimensions
        m.set_orientation(Orientation.MY90)
        self.assertEqual(m.effective_width, h_orig)
        self.assertEqual(m.effective_height, w_orig)

    def test_f_orient_03_string_aliases_and_case_insensitivity(self):
        """Validates string alias parsing (N, W, S, E, FN, FW, FS, FE, case-insensitive)."""
        alias_map = {
            "n": Orientation.R0,
            "N": Orientation.R0,
            "w": Orientation.R90,
            "W": Orientation.R90,
            "s": Orientation.R180,
            "S": Orientation.R180,
            "e": Orientation.R270,
            "E": Orientation.R270,
            "fn": Orientation.MY,
            "FN": Orientation.MY,
            "fw": Orientation.MY90,
            "FW": Orientation.MY90,
            "fs": Orientation.MX,
            "FS": Orientation.MX,
            "fe": Orientation.MX90,
            "FE": Orientation.MX90,
            "mxr90": Orientation.MX90,
            "myr90": Orientation.MY90,
            "r0": Orientation.R0,
            "r90": Orientation.R90,
            "r180": Orientation.R180,
            "r270": Orientation.R270,
        }
        for token, expected in alias_map.items():
            parsed = Orientation(token)
            self.assertEqual(parsed, expected, f"Token '{token}' should parse to {expected}")

    def test_f_orient_04_invalid_orientation_fault_injection(self):
        """Injects invalid orientation tokens and verifies defensive ValueError."""
        invalid_tokens = ["R45", "DIAGONAL", "", "NONE", "UNKNOWN", "FLIP_Z", 123]
        for token in invalid_tokens:
            with self.assertRaises((ValueError, TypeError)):
                Orientation(token)

            with self.assertRaises((ValueError, TypeError)):
                MacroInstance("m_bad", "SRAM", 0.0, 0.0, 100.0, 100.0, orientation=token)

    def test_f_orient_05_rotational_collision_transition(self):
        """Excites dynamic collision state transitions where rotation triggers physical overlap."""
        fp = Floorplan()
        fp.set_die_dimensions(1000.0, 1000.0)

        # Macro A at (100.0, 100.64), width=100.0, height=300.0, R0
        # Bounding box: [100.0, 100.64, 200.0, 400.64]
        ma = fp.add_macro("ma", "BLOCK_A", 100.0, 100.64, 100.0, 300.0, orientation=Orientation.R0)

        # Macro B at (250.0, 150.0), width=100.0, height=100.0, R0
        # Bounding box: [250.0, 150.0, 350.0, 250.0]
        mb = fp.add_macro("mb", "BLOCK_B", 250.0, 150.0, 100.0, 100.0, orientation=Orientation.R0)

        # At R0: X coordinates: A [100, 200], B [250, 350] -> NO COLLISION
        self.assertFalse(ma.overlaps(mb))
        # Collision check passes
        fp.check_collisions()

        # Rotate Macro A to R90:
        # Effective width = 300.0, effective height = 100.0
        # Bounding box A becomes: [100.0, 100.64, 400.0, 200.64]
        # X spans: A [100, 400], B [250, 350] -> X OVERLAPS!
        # Y spans: A [100.64, 200.64], B [150.0, 250.0] -> Y OVERLAPS!
        ma.set_orientation(Orientation.R90)
        self.assertTrue(ma.overlaps(mb))
        with self.assertRaises(OverlappingHaloError):
            fp.check_collisions()

        # Rotate Macro A back to R180: dimensions return to 100x300 -> NO COLLISION
        ma.set_orientation(Orientation.R180)
        self.assertFalse(ma.overlaps(mb))
        fp.check_collisions()

    def test_f_orient_06_asymmetric_halo_rotation_keepout(self):
        """Validates asymmetric halo keepout bounding box calculation across rotations."""
        halo = Halo(left=10.0, bottom=5.0, right=15.0, top=20.0)
        m = MacroInstance("m_halo", "MACRO_1", 200.0, 201.28, 150.0, 250.0, orientation=Orientation.R0, halo=halo)

        # At R0: w=150, h=250
        hx1, hy1, hx2, hy2 = m.get_halo_bbox()
        self.assertEqual(hx1, 200.0 - 10.0)
        self.assertEqual(hy1, 201.28 - 5.0)
        self.assertEqual(hx2, 200.0 + 150.0 + 15.0)
        self.assertEqual(hy2, 201.28 + 250.0 + 20.0)

        # At R90: w=250, h=150
        m.set_orientation(Orientation.R90)
        hx1_r, hy1_r, hx2_r, hy2_r = m.get_halo_bbox()
        self.assertEqual(hx1_r, 200.0 - 10.0)
        self.assertEqual(hy1_r, 201.28 - 5.0)
        self.assertEqual(hx2_r, 200.0 + 250.0 + 15.0)
        self.assertEqual(hy2_r, 201.28 + 150.0 + 20.0)

    # =========================================================================
    # SECTION 3: HIERARCHICAL UPF POWER DOMAIN & VOLTAGE GRADIENTS (F_UPF)
    # =========================================================================

    def test_f_upf_01_element_exclusivity_collision(self):
        """Excites hierarchical element exclusivity violation (same module in two domains)."""
        net = PowerNetwork()
        pd1 = net.create_domain("PD_CORE", primary_voltage=1.80, elements=["u_top/u_alu", "u_top/u_reg"])
        pd2 = net.create_domain("PD_DSP", primary_voltage=1.80, elements=["u_top/u_dsp", "u_top/u_alu"])

        with self.assertRaises(ValueError) as ctx:
            net.verify_power_intent()
        self.assertIn("Domain Element Exclusivity Violation", str(ctx.exception))
        self.assertIn("u_top/u_alu", str(ctx.exception))

    def test_f_upf_02_hierarchical_parent_child_collision(self):
        """Excites hierarchical parent-child collision (parent in PD1, child in PD2)."""
        net = PowerNetwork()
        pd_parent = net.create_domain("PD_A", primary_voltage=1.80, elements=["u_soc/u_cpu"])
        pd_child = net.create_domain("PD_B", primary_voltage=1.80, elements=["u_soc/u_cpu/u_fpu"])

        with self.assertRaises(ValueError) as ctx:
            net.verify_power_intent()
        self.assertIn("Domain Element Exclusivity Violation", str(ctx.exception))

    def test_f_upf_03_shared_prefix_disjoint_hierarchy_pass(self):
        """Verifies modules with shared prefix names (e.g. u_mem vs u_mem_ctrl) do NOT falsely collide."""
        net = PowerNetwork()
        pd_a = net.create_domain("PD_A", primary_voltage=1.80, elements=["u_soc/u_mem"])
        pd_b = net.create_domain("PD_B", primary_voltage=1.80, elements=["u_soc/u_mem_controller"])

        # Should pass without Element Exclusivity Violation
        self.assertTrue(net.verify_power_intent())

    def test_f_upf_04_physical_voltage_fence_collision(self):
        """Excites physical voltage island bounding box collision DRC violation."""
        net = PowerNetwork()
        # Row height 2.72 um
        pda = net.create_domain("PD_A", primary_voltage=1.80)
        pda.set_area([100.0, 108.8, 300.0, 326.4])

        pdb = net.create_domain("PD_B", primary_voltage=1.80)
        # Collides with PDA in [200, 300] X and [217.6, 326.4] Y
        pdb.set_area([200.0, 217.6, 400.0, 435.2])

        with self.assertRaises(DRCViolationError) as ctx:
            net.validate_fence_drc(core_area=[0.0, 0.0, 1000.0, 1000.0])
        self.assertIn("Physical Fence Collision", str(ctx.exception))

    def test_f_upf_05_physical_voltage_fence_touching_edges_pass(self):
        """Validates that adjacent voltage island fences touching at boundary are legal (zero overlap)."""
        net = PowerNetwork()
        pda = net.create_domain("PD_A", primary_voltage=1.80)
        pda.set_area([100.0, 108.8, 200.0, 217.6])

        pdb = net.create_domain("PD_B", primary_voltage=1.80)
        # Exactly abuts at X = 200.0
        pdb.set_area([200.0, 108.8, 300.0, 217.6])

        violations = net.validate_fence_drc(core_area=[0.0, 0.0, 1000.0, 1000.0])
        self.assertEqual(len(violations), 0)

    def test_f_upf_06_voltage_gradient_threshold_violation(self):
        """Excites missing level shifter error across voltage gradient |V1 - V2| > 0.05V."""
        net = PowerNetwork()
        p1 = net.create_domain("PD_CORE", primary_voltage=0.950)
        p2 = net.create_domain("PD_IO", primary_voltage=1.800)
        # Gradient is 0.850 V > 0.05 V, zero level shifters
        with self.assertRaises(ValueError) as ctx:
            net.verify_power_intent()
        self.assertIn("Voltage Gradient Violation", str(ctx.exception))

        # Adding level shifter rules to resolve disparate domains (PD_IO and PD_TOP)
        p1.add_level_shifter_rule(sink_domain="PD_IO", direction="both")
        p1.add_level_shifter_rule(sink_domain="PD_TOP", direction="both")
        self.assertTrue(net.verify_power_intent())

    def test_f_upf_07_voltage_gradient_sub_boundary_pass(self):
        """Validates that voltage gradient <= 0.05V does not require level shifter."""
        net = PowerNetwork()
        p1 = net.create_domain("PD_CORE1", primary_voltage=1.800)
        p2 = net.create_domain("PD_CORE2", primary_voltage=1.830)
        # Gradient is 0.030 V <= 0.050 V
        self.assertTrue(net.verify_power_intent())

    def test_f_upf_08_directional_level_shifter_rules(self):
        """Validates directional level shifter capabilities (step-up, step-down, bidirectional)."""
        ls_up = LevelShifterRule("ls_up", domain="PD_LOW", sink_domain="PD_HIGH", rule_type="low_to_high")
        self.assertTrue(ls_up.is_step_up())
        self.assertFalse(ls_up.is_step_down())

        ls_down = LevelShifterRule("ls_down", domain="PD_HIGH", sink_domain="PD_LOW", rule_type="high_to_low")
        self.assertFalse(ls_down.is_step_up())
        self.assertTrue(ls_down.is_step_down())

        ls_bi = LevelShifterRule("ls_bi", domain="PD_LOW", sink_domain="PD_HIGH", rule_type="both")
        self.assertTrue(ls_bi.is_step_up())
        self.assertTrue(ls_bi.is_step_down())

        # Parameter validation
        with self.assertRaises(ValueError):
            LevelShifterRule("ls_invalid", domain="PD_A", rule_type="sideways")

        with self.assertRaises(ValueError):
            LevelShifterRule("ls_invalid_dir", domain="PD_A", direction="sideways")

    def test_f_upf_09_gated_domain_isolation_rule_enforcement(self):
        """Excites missing isolation rules on power-gated domains."""
        net = PowerNetwork()
        pd_gated = net.create_domain("PD_SWITCHED", primary_voltage=1.80)
        pd_gated.set_power_switch(master="POWER_SWITCH", control_port="sleep")

        with self.assertRaises(ValueError) as ctx:
            net.verify_power_intent()
        self.assertIn("Isolation Policy Violation", str(ctx.exception))

        # Adding isolation rule resolves the policy check
        pd_gated.add_isolation_rule(clamp_value=0, applies_to="outputs")
        self.assertTrue(net.verify_power_intent())

    def test_f_upf_10_power_switch_daisy_chain_broken_link(self):
        """Excites continuity break in power switch daisy chain stage connections."""
        net = PowerNetwork()
        pd = net.create_domain("PD_DAISY", primary_voltage=1.80)
        pd.add_isolation_rule(clamp_value=0)

        # Stage 0
        pd.add_power_switch(name="sw0", stage_index=0, control_net="sleep_in", ack_net="ack_stg0")
        # Stage 1 with broken control net (expects 'ack_stg0', given 'unconnected')
        pd.add_power_switch(name="sw1", stage_index=1, control_net="unconnected", ack_net="ack_stg1")

        with self.assertRaises(ValueError) as ctx:
            net.verify_power_intent()
        self.assertIn("Power Switch Daisy-Chain Break", str(ctx.exception))

    def test_f_upf_11_pst_undeclared_supply_integrity(self):
        """Excites undeclared supply rail in Power State Table (PST)."""
        net = PowerNetwork()
        pst = net.create_pst("SOC_PST", supplies=["VDD", "VDD_GHOST_RAIL"])
        pst.add_state("ALL_ON", ["ON", "ON"])

        with self.assertRaises(ValueError) as ctx:
            net.verify_power_intent()
        self.assertIn("PST Supply Integrity Violation", str(ctx.exception))

    def test_f_upf_12_illegal_voltage_fault_injection(self):
        """Injects invalid voltages (0.0V, negative, >5.0V, NaN, Inf) into PowerDomain."""
        for bad_v in [0.0, -1.8, 5.5, float("nan"), float("inf"), float("-inf")]:
            with self.assertRaises(IllegalVoltageError):
                PowerDomain("PD_TEST", primary_voltage=bad_v)

            pd = PowerDomain("PD_TEST_MUTATE", primary_voltage=1.80)
            with self.assertRaises(IllegalVoltageError):
                pd.set_primary_voltage(bad_v)

    # =========================================================================
    # SECTION 4: DEF FILE PARSING EDGE-CASES & MALFORMED TOKENS (F_DEF)
    # =========================================================================

    def test_f_def_01_multiline_component_continuation(self):
        """Parses multi-line component declarations where + PLACED occurs on line 2."""
        def_content = """VERSION 5.8 ;
DESIGN top ;
UNITS DISTANCE MICRONS 1000 ;
DIEAREA ( 0 0 ) ( 1000000 1000000 ) ;
COMPONENTS 3 ;
- c1 BUF_X1 + PLACED ( 10000 20000 ) N ;
- c2 BUF_X2
  + PLACED ( 30000 40000 ) FS ;
- c3 BUF_X4
  + FIXED ( 50000 60000 ) E ;
END COMPONENTS
END DESIGN
"""
        with tempfile.NamedTemporaryFile("w", suffix=".def", delete=False) as f:
            f.write(def_content)
            def_path = f.name

        try:
            parser = DEFParser(def_path)
            self.assertEqual(len(parser.comps_map), 3)
            self.assertIn("c1", parser.comps_map)
            self.assertIn("c2", parser.comps_map)
            self.assertIn("c3", parser.comps_map)

            # Check parsed positions in DBU
            self.assertEqual(parser.comps_map["c1"].x(), 10000.0)
            self.assertEqual(parser.comps_map["c1"].y(), 20000.0)
            self.assertEqual(parser.comps_map["c2"].x(), 30000.0)
            self.assertEqual(parser.comps_map["c2"].y(), 40000.0)
            self.assertEqual(parser.comps_map["c3"].x(), 50000.0)
            self.assertEqual(parser.comps_map["c3"].y(), 60000.0)
        finally:
            if os.path.exists(def_path):
                os.remove(def_path)

    def test_f_def_02_unusual_layer_names_in_pins(self):
        """Parses pins with unusual layer names (dashes, dots, underscores, brackets)."""
        def_content = """VERSION 5.8 ;
DESIGN top ;
UNITS DISTANCE MICRONS 1000 ;
DIEAREA ( 0 0 ) ( 500000 500000 ) ;
PINS 4 ;
- clk + NET clk + DIRECTION INPUT + USE SIGNAL
  + LAYER metal-1 ( -140 -2000 ) ( 140 2000 )
  + PLACED ( 50000 0 ) N ;
- rst_n + NET rst_n + DIRECTION INPUT
  + LAYER m1.pin ( 0 0 ) ( 280 4000 )
  + FIXED ( 100000 0 ) N ;
- data[0] + NET data[0]
  + LAYER sky130_fd_sc_hd__met1 ( -200 -500 ) ( 200 500 )
  + PLACED ( 150000 0 ) N ;
- io_pad + NET io_pad
  + LAYER layer[3] ( 0 0 ) ( 500 500 )
  + PLACED ( 200000 0 ) N ;
END PINS
END DESIGN
"""
        with tempfile.NamedTemporaryFile("w", suffix=".def", delete=False) as f:
            f.write(def_content)
            def_path = f.name

        try:
            parser = DEFParser(def_path)
            self.assertEqual(len(parser.pins), 4)
            pin_names = [p[1] for p in parser.pins]
            self.assertIn("clk", pin_names)
            self.assertIn("rst_n", pin_names)
            self.assertIn("data[0]", pin_names)
            self.assertIn("io_pad", pin_names)

            # Verify non-zero port rectangles
            for rect, name in parser.pins:
                self.assertGreater(rect.width(), 0.0)
                self.assertGreater(rect.height(), 0.0)
        finally:
            if os.path.exists(def_path):
                os.remove(def_path)

    def test_f_def_03_unusual_routing_layer_names(self):
        """Parses SPECIALNETS and NETS routes with unusual layer names."""
        def_content = """VERSION 5.8 ;
DESIGN top ;
UNITS DISTANCE MICRONS 1000 ;
DIEAREA ( 0 0 ) ( 500000 500000 ) ;
SPECIALNETS 2 ;
- VDD ( PIN VDD )
  + ROUTED sky130_fd_sc_hd__met4 1600 ( 10000 20000 ) ( 50000 * )
  + NEW metal-5 3200 ( 50000 20000 ) ( * 80000 ) ;
- VSS ( PIN VSS )
  + ROUTED layer[4] 1600 ( 15000 25000 ) ( * 90000 ) ;
END SPECIALNETS
NETS 1 ;
- sig1 ( c1 A ) ( c2 Y )
  + ROUTED met-custom ( 20000 30000 ) ( 40000 30000 ) ;
END NETS
END DESIGN
"""
        with tempfile.NamedTemporaryFile("w", suffix=".def", delete=False) as f:
            f.write(def_content)
            def_path = f.name

        try:
            parser = DEFParser(def_path)
            self.assertGreaterEqual(len(parser.power_routes), 2)
            self.assertGreaterEqual(len(parser.signal_routes), 1)

            # Verify route points count >= 2
            for width, pts in parser.power_routes:
                self.assertGreaterEqual(len(pts), 2)
                self.assertGreater(width, 0)
        finally:
            if os.path.exists(def_path):
                os.remove(def_path)

    def test_f_def_04_malformed_tokens_resilience(self):
        """Parses DEF with malformed tokens, missing coordinates, and non-numeric items."""
        def_content = """VERSION 5.8 ;
DESIGN top ;
UNITS DISTANCE MICRONS 1000 ;
DIEAREA ( 0 0 ) ( 1000000 1000000 ) ;
COMPONENTS 4 ;
- good_c BUF_X1 + PLACED ( 10000 20000 ) N ;
- bad_c1 ;
- bad_c2 INV_X1 + PLACED ( abc def ) ;
- bad_c3 INV_X2 + PLACED ( 100 ) ;
END COMPONENTS
PINS 2 ;
- good_pin + PLACED ( 5000 5000 ) N ;
- bad_pin + PLACED ;
END PINS
SPECIALNETS 1 ;
- VDD
  + ROUTED met4 1600 ( * * ) ( 10000 20000 ) ( abc * ) ;
END SPECIALNETS
END DESIGN
"""
        with tempfile.NamedTemporaryFile("w", suffix=".def", delete=False) as f:
            f.write(def_content)
            def_path = f.name

        try:
            # Must parse with zero unhandled exceptions
            parser = DEFParser(def_path)
            self.assertIn("good_c", parser.comps_map)
            # Bad components are safely ignored without crashing
            self.assertNotIn("bad_c1", parser.comps_map)
            self.assertNotIn("bad_c2", parser.comps_map)

            # Good pin is parsed
            pin_names = [p[1] for p in parser.pins]
            self.assertIn("good_pin", pin_names)
        finally:
            if os.path.exists(def_path):
                os.remove(def_path)

    def test_f_def_05_inverted_pin_port_bounding_box(self):
        """Validates that inverted port bounding boxes (x1 > x2, y1 > y2) normalize to positive dimensions."""
        def_content = """VERSION 5.8 ;
DESIGN top ;
UNITS DISTANCE MICRONS 1000 ;
DIEAREA ( 0 0 ) ( 500000 500000 ) ;
PINS 1 ;
- test_pin + NET test_pin + DIRECTION INPUT
  + LAYER met1 ( 200 400 ) ( 100 200 )
  + PLACED ( 10000 10000 ) N ;
END PINS
END DESIGN
"""
        with tempfile.NamedTemporaryFile("w", suffix=".def", delete=False) as f:
            f.write(def_content)
            def_path = f.name

        try:
            parser = DEFParser(def_path)
            self.assertEqual(len(parser.pins), 1)
            rect, name = parser.pins[0]
            # Width and height must be strictly positive: (200 - 100 = 100, 400 - 200 = 200)
            self.assertEqual(rect.width(), 100.0)
            self.assertEqual(rect.height(), 200.0)
        finally:
            if os.path.exists(def_path):
                os.remove(def_path)

    def test_f_def_06_truncated_def_unexpected_eof(self):
        """Verifies graceful handling of truncated DEF files at arbitrary locations."""
        truncated_cases = [
            "",  # Empty file
            "VERSION 5.8 ;\nDESIGN",  # Truncated header
            "VERSION 5.8 ;\nDESIGN top ;\nCOMPONENTS 5 ;\n- c1 BUF_X1",  # Truncated in components
            "VERSION 5.8 ;\nDESIGN top ;\nPINS 2 ;\n- p1 + LAYER met1",  # Truncated in pins
            "VERSION 5.8 ;\nDESIGN top ;\nSPECIALNETS 1 ;\n- VDD + ROUTED met1 1600 ( 100",  # Truncated in route
        ]
        for idx, content in enumerate(truncated_cases):
            with tempfile.NamedTemporaryFile("w", suffix=f"_trunc{idx}.def", delete=False) as f:
                f.write(content)
                tpath = f.name

            try:
                # Must not raise unhandled exception
                parser = DEFParser(tpath)
                self.assertIsInstance(parser.comps_map, dict)
            finally:
                if os.path.exists(tpath):
                    os.remove(tpath)

    def test_f_def_07_relative_routing_asterisk_token(self):
        """Parses route points containing relative asterisk '*' coordinates."""
        def_content = """VERSION 5.8 ;
DESIGN top ;
UNITS DISTANCE MICRONS 1000 ;
DIEAREA ( 0 0 ) ( 500000 500000 ) ;
SPECIALNETS 1 ;
- VDD
  + ROUTED met4 1600 ( 10000 20000 ) ( * 50000 ) ( 40000 * ) ;
END SPECIALNETS
END DESIGN
"""
        with tempfile.NamedTemporaryFile("w", suffix=".def", delete=False) as f:
            f.write(def_content)
            def_path = f.name

        try:
            parser = DEFParser(def_path)
            self.assertEqual(len(parser.power_routes), 1)
            width, pts = parser.power_routes[0]
            self.assertEqual(len(pts), 3)
            # Point 0: (10000, 20000)
            self.assertEqual(pts[0].x(), 10000.0)
            self.assertEqual(pts[0].y(), 20000.0)
            # Point 1: (* 50000) -> (10000, 50000)
            self.assertEqual(pts[1].x(), 10000.0)
            self.assertEqual(pts[1].y(), 50000.0)
            # Point 2: (40000 *) -> (40000, 50000)
            self.assertEqual(pts[2].x(), 40000.0)
            self.assertEqual(pts[2].y(), 50000.0)
        finally:
            if os.path.exists(def_path):
                os.remove(def_path)

    def test_f_def_08_def_export_and_parse_roundtrip(self):
        """Validates DEF roundtrip parity: Floorplan export_def -> DEFParser read."""
        fp = Floorplan()
        fp.set_die_dimensions(800.0, 800.0)
        # Add macros clear of 200x204 um corner keepouts with distinct orientations
        fp.add_macro("m1", "SRAM_32x128", 220.0, 217.60, 150.0, 200.0, orientation=Orientation.R0)
        fp.add_macro("m2", "SRAM_32x128", 400.0, 217.60, 150.0, 200.0, orientation=Orientation.R90)
        fp.add_macro("m3", "SRAM_32x128", 220.0, 435.20, 150.0, 140.0, orientation=Orientation.MX)

        with tempfile.NamedTemporaryFile("w", suffix=".def", delete=False) as f:
            exported_path = f.name

        try:
            fp.export_def(exported_path)
            self.assertTrue(os.path.isfile(exported_path))

            parser = DEFParser(exported_path)
            self.assertEqual(len(parser.comps_map), 3)
            self.assertIn("m1", parser.comps_map)
            self.assertIn("m2", parser.comps_map)
            self.assertIn("m3", parser.comps_map)

            # Verify positions in DBU (1 um = 1000 DBU)
            self.assertEqual(parser.comps_map["m1"].x(), 220000.0)
            self.assertEqual(parser.comps_map["m1"].y(), 217600.0)
            self.assertEqual(parser.comps_map["m2"].x(), 400000.0)
            self.assertEqual(parser.comps_map["m2"].y(), 217600.0)
            self.assertEqual(parser.comps_map["m3"].x(), 220000.0)
            self.assertEqual(parser.comps_map["m3"].y(), 435200.0)

            # Verify DEF 5.8 orientations (R0->N, R90->W, MX->FS)
            self.assertEqual(parser.comp_orients["m1"], "N")
            self.assertEqual(parser.comp_orients["m2"], "W")
            self.assertEqual(parser.comp_orients["m3"], "FS")
        finally:
            if os.path.exists(exported_path):
                os.remove(exported_path)

    def test_f_def_09_scandef_malformed_token_resilience(self):
        """Validates SCANDEF parser resilience on unusual chains, floating cells, and empty files."""
        scandef_content = """VERSION 5.8 ;
DESIGN chip_top ;

SCANCHAINS 2 ;
  - chain1
    + START scan_in_0
    + FLOATING
        ff_inst_0 ( IN SCD OUT Q )
        ff_inst_1 ( IN SI OUT SO )
    + STOP scan_out_0 ;
  - chain_custom$name
    + START custom_in[0]
    + FLOATING
        u_sub/ff_custom ( IN D OUT Q )
    + STOP custom_out[0] ;
END SCANCHAINS

END DESIGN
"""
        with tempfile.NamedTemporaryFile("w", suffix=".scandef", delete=False) as f:
            f.write(scandef_content)
            spath = f.name

        try:
            gen = SCANDEFGenerator.parse_file(spath)
            self.assertEqual(gen.design_name, "chip_top")
            self.assertEqual(len(gen.chains), 2)
            self.assertEqual(gen.chains[0].name, "chain1")
            self.assertEqual(len(gen.chains[0].cells), 2)
            self.assertEqual(gen.chains[1].name, "chain_custom$name")
            self.assertEqual(len(gen.chains[1].cells), 1)
        finally:
            if os.path.exists(spath):
                os.remove(spath)


if __name__ == "__main__":
    unittest.main()
