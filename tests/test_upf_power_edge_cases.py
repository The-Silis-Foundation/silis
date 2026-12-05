"""
test_upf_power_edge_cases.py
Aggressive edge-case and boundary condition testing for Silis IEEE 1801 UPF 3.0
power network synthesis, PowerDomain, PowerNetwork, IsolationRule, and LevelShifterRule.
Zero emojis.
"""

import math
import os
import sys
import tempfile
from typing import List, Dict, Any

from silis.core.sdk.power import PowerNetwork, PowerDomain, IsolationRule, LevelShifterRule, PowerSwitch, PowerStateTable
from silis.core.sdk.exceptions import IllegalVoltageError, DRCViolationError, SilisEDAError
import silis.core.backendflow.power.upf_engine as upf_engine


def run_all_tests():
    defects = []
    total_tests = 0
    failed_tests = 0

    print("=====================================================================")
    print("SILIS IEEE 1801 UPF 3.0 POWER SYNTHESIS RUNTIME EDGE CASE TEST SUITE")
    print("=====================================================================")

    # -------------------------------------------------------------------------
    # CATEGORY 1: VOLTAGE BOUNDARY CONDITIONS
    # -------------------------------------------------------------------------
    print("\n[CATEGORY 1: VOLTAGE BOUNDARY CONDITIONS]")

    # 1.1 Constructor with 0.0 V
    total_tests += 1
    try:
        pd = PowerDomain("PD_ZERO", primary_voltage=0.0)
        # 0.0V is invalid for active supply rails
        if pd.primary_voltage == 0.0:
            defects.append({
                "category": "Voltage Boundary Conditions",
                "id": "DEFECT-UPF-01",
                "severity": "CRITICAL",
                "component": "silis.core.sdk.power.PowerDomain.__init__",
                "description": "PowerDomain constructor silently accepts 0.0 V without raising IllegalVoltageError. Bypasses voltage validation."
            })
            print("FAIL 1.1: PowerDomain constructor silently accepts 0.0 V.")
            failed_tests += 1
    except IllegalVoltageError:
        print("PASS 1.1: PowerDomain constructor rejected 0.0 V with IllegalVoltageError.")
    except Exception as e:
        print(f"FAIL 1.1: Unexpected error: {type(e).__name__}: {e}")
        failed_tests += 1

    # 1.2 Constructor with negative voltage (-1.8 V)
    total_tests += 1
    try:
        pd = PowerDomain("PD_NEG", primary_voltage=-1.8)
        if pd.primary_voltage < 0:
            defects.append({
                "category": "Voltage Boundary Conditions",
                "id": "DEFECT-UPF-02",
                "severity": "CRITICAL",
                "component": "silis.core.sdk.power.PowerDomain.__init__",
                "description": "PowerDomain constructor silently accepts negative voltage (-1.8 V) without raising IllegalVoltageError."
            })
            print("FAIL 1.2: PowerDomain constructor silently accepts negative voltage (-1.8 V).")
            failed_tests += 1
    except IllegalVoltageError:
        print("PASS 1.2: PowerDomain constructor rejected negative voltage with IllegalVoltageError.")
    except Exception as e:
        print(f"FAIL 1.2: Unexpected error: {type(e).__name__}: {e}")
        failed_tests += 1

    # 1.3 Constructor with NaN / Inf
    total_tests += 1
    try:
        pd_nan = PowerDomain("PD_NAN", primary_voltage=float("nan"))
        pd_inf = PowerDomain("PD_INF", primary_voltage=float("inf"))
        if math.isnan(pd_nan.primary_voltage) or math.isinf(pd_inf.primary_voltage):
            defects.append({
                "category": "Voltage Boundary Conditions",
                "id": "DEFECT-UPF-03",
                "severity": "CRITICAL",
                "component": "silis.core.sdk.power.PowerDomain.__init__",
                "description": "PowerDomain constructor accepts NaN and Inf as primary voltage."
            })
            print("FAIL 1.3: PowerDomain constructor accepts NaN / Inf voltage values.")
            failed_tests += 1
        else:
            print("PASS 1.3: NaN / Inf rejected.")
    except IllegalVoltageError:
        print("PASS 1.3: PowerDomain constructor correctly rejected NaN / Inf voltage with IllegalVoltageError.")
    except Exception as e:
        print(f"FAIL 1.3: Unexpected error: {type(e).__name__}: {e}")
        failed_tests += 1

    # 1.4 set_primary_voltage exception type
    total_tests += 1
    try:
        pd = PowerDomain("PD_TEST", primary_voltage=1.8)
        pd.set_primary_voltage(0.0)
        print("FAIL 1.4: set_primary_voltage(0.0) did not raise an exception.")
        failed_tests += 1
    except IllegalVoltageError:
        print("PASS 1.4: set_primary_voltage(0.0) correctly raised IllegalVoltageError.")
    except ValueError as e:
        defects.append({
            "category": "Voltage Boundary Conditions",
            "id": "DEFECT-UPF-04",
            "severity": "HIGH",
            "component": "silis.core.sdk.power.PowerDomain.set_primary_voltage",
            "description": "set_primary_voltage raises generic ValueError instead of typed IllegalVoltageError mandated by GEMINI.md Section 3.2."
        })
        print("FAIL 1.4: set_primary_voltage raised generic ValueError instead of IllegalVoltageError.")
        failed_tests += 1

    # 1.5 set_primary_voltage with NaN
    total_tests += 1
    try:
        pd = PowerDomain("PD_TEST", primary_voltage=1.8)
        pd.set_primary_voltage(float("nan"))
        if math.isnan(pd.primary_voltage):
            defects.append({
                "category": "Voltage Boundary Conditions",
                "id": "DEFECT-UPF-05",
                "severity": "CRITICAL",
                "component": "silis.core.sdk.power.PowerDomain.set_primary_voltage",
                "description": "set_primary_voltage accepts float('nan') because NaN comparison bypasses 'val <= 0.0 or val > 5.0' check."
            })
            print("FAIL 1.5: set_primary_voltage accepted float('nan') silently.")
            failed_tests += 1
    except Exception as e:
        print(f"PASS 1.5: set_primary_voltage rejected NaN: {e}")

    # 1.6 PowerNetwork.create_domain bypassing voltage validation
    total_tests += 1
    try:
        pn = PowerNetwork()
        pd = pn.create_domain("PD_ZERO", primary_voltage=0.0)
        if pd.primary_voltage == 0.0:
            defects.append({
                "category": "Voltage Boundary Conditions",
                "id": "DEFECT-UPF-06",
                "severity": "HIGH",
                "component": "silis.core.sdk.power.PowerNetwork.create_domain",
                "description": "PowerNetwork.create_domain does not validate voltage when instantiating PowerDomain."
            })
            print("FAIL 1.6: PowerNetwork.create_domain creates 0.0 V domain without error.")
            failed_tests += 1
    except Exception:
        print("PASS 1.6: PowerNetwork.create_domain rejected 0.0 V.")

    # -------------------------------------------------------------------------
    # CATEGORY 2: VOLTAGE GRADIENTS (>0.05 V) WITHOUT LEVEL SHIFTERS
    # -------------------------------------------------------------------------
    print("\n[CATEGORY 2: VOLTAGE GRADIENTS (>0.05 V) WITHOUT LEVEL SHIFTERS]")

    total_tests += 1
    pn2 = PowerNetwork()
    # PD_TOP is 1.80 V
    pd_sub = pn2.create_domain("PD_SUB", primary_voltage=0.95, elements=["u_sub"])
    # Voltage gradient is |1.80 - 0.95| = 0.85 V > 0.05 V. Zero level shifters registered.
    try:
        valid = pn2.verify_power_intent()
        if valid:
            defects.append({
                "category": "Voltage Gradients & Level Shifter Enforcement",
                "id": "DEFECT-UPF-07",
                "severity": "CRITICAL",
                "component": "silis.core.sdk.power.PowerNetwork.verify_power_intent",
                "description": "verify_power_intent docstring claims to enforce voltage gradient level shifters (|V1 - V2| > 0.05V), but the method completely lacks implementation for voltage gradient checks and returns True."
            })
            print("FAIL 2.1: verify_power_intent() returned True with |1.80V - 0.95V| = 0.85V > 0.05V and zero level shifters.")
            failed_tests += 1
        else:
            print("PASS 2.1: verify_power_intent() flagged missing level shifters.")
    except Exception as e:
        print(f"PASS 2.1: verify_power_intent() raised: {e}")

    # 2.2 LevelShifterRule validation: direction and domain check
    total_tests += 1
    try:
        ls = LevelShifterRule("ls_test", domain="PD_NONEXISTENT", direction="diagonal")
        if ls.direction == "diagonal":
            defects.append({
                "category": "Voltage Gradients & Level Shifter Enforcement",
                "id": "DEFECT-UPF-08",
                "severity": "MEDIUM",
                "component": "silis.core.sdk.power.LevelShifterRule.__init__",
                "description": "LevelShifterRule does not validate 'direction' (IEEE 1801 requires 'input', 'output', or 'both'). Invalid strings like 'diagonal' accepted."
            })
            print("FAIL 2.2: LevelShifterRule accepts invalid direction 'diagonal'.")
            failed_tests += 1
        else:
            print("PASS 2.2: LevelShifterRule validated direction.")
    except ValueError:
        print("PASS 2.2: LevelShifterRule correctly rejected invalid direction 'diagonal' with ValueError.")

    # -------------------------------------------------------------------------
    # CATEGORY 3: OVERLAPPING HIERARCHICAL ELEMENT DOMAIN ASSIGNMENTS
    # -------------------------------------------------------------------------
    print("\n[CATEGORY 3: OVERLAPPING HIERARCHICAL ELEMENT DOMAIN ASSIGNMENTS]")

    # 3.1 Overlap between sub-domains (e.g. PD_A and PD_B)
    total_tests += 1
    pn3 = PowerNetwork()
    pn3.create_domain("PD_A", primary_voltage=1.2, elements=["u_shared"])
    pn3.create_domain("PD_B", primary_voltage=1.0, elements=["u_shared"])
    try:
        pn3.verify_power_intent()
        print("FAIL 3.1: verify_power_intent() passed element overlap between PD_A and PD_B.")
        failed_tests += 1
    except ValueError as e:
        # Detected, but check exception type
        print(f"PASS 3.1: verify_power_intent() detected element exclusivity violation: {e}")

    # 3.2 Overlap between PD_TOP and a sub-domain (PD_A)
    total_tests += 1
    pn3_top = PowerNetwork()
    top_dom = pn3_top.get_domain("PD_TOP")
    top_dom.add_element("u_top_sub_shared")
    pn3_top.create_domain("PD_A", primary_voltage=0.95, elements=["u_top_sub_shared"])
    try:
        pn3_top.verify_power_intent()
        defects.append({
            "category": "Element Domain Exclusivity",
            "id": "DEFECT-UPF-09",
            "severity": "CRITICAL",
            "component": "silis.core.sdk.power.PowerNetwork.verify_power_intent",
            "description": "verify_power_intent explicitly skips PD_TOP ('if pd_name == \"PD_TOP\": continue'), so element collisions between PD_TOP and sub-domains are silently ignored!"
        })
        print("FAIL 3.2: Element collision between PD_TOP and PD_A passed silently without detection!")
        failed_tests += 1
    except Exception as e:
        print(f"PASS 3.2: Overlap with PD_TOP detected: {e}")

    # 3.3 Duplicate elements within the same domain
    total_tests += 1
    pd_dup = PowerDomain("PD_DUP", primary_voltage=1.2, elements=["u_alu", "u_alu"])
    if len(pd_dup.elements) == 2 and pd_dup.elements[0] == pd_dup.elements[1]:
        defects.append({
            "category": "Element Domain Exclusivity",
            "id": "DEFECT-UPF-10",
            "severity": "LOW",
            "component": "silis.core.sdk.power.PowerDomain.__init__",
            "description": "PowerDomain constructor does not deduplicate elements list, causing duplicate instances in UPF create_power_domain statements."
        })
        print("FAIL 3.3: Duplicate elements retained in PowerDomain.elements.")
        failed_tests += 1
    else:
        print("PASS 3.3: Elements deduplicated.")

    # 3.4 Hierarchical sub-path overlap (u_core and u_core/u_alu)
    total_tests += 1
    pn3_hier = PowerNetwork()
    pn3_hier.create_domain("PD_CORE", primary_voltage=1.2, elements=["u_core"])
    pn3_hier.create_domain("PD_ALU", primary_voltage=0.95, elements=["u_core/u_alu"])
    try:
        pn3_hier.verify_power_intent()
        defects.append({
            "category": "Element Domain Exclusivity",
            "id": "DEFECT-UPF-11",
            "severity": "HIGH",
            "component": "silis.core.sdk.power.PowerNetwork.verify_power_intent",
            "description": "verify_power_intent only checks exact string equality for elements; hierarchical containment overlap (e.g. u_core in PD_CORE and u_core/u_alu in PD_ALU) is undetected, causing conflicting physical domain assignments in OpenROAD."
        })
        print("FAIL 3.4: Hierarchical containment overlap (u_core vs u_core/u_alu) passed silently.")
        failed_tests += 1
    except Exception as e:
        print(f"PASS 3.4: Hierarchical sub-path overlap detected: {e}")

    # -------------------------------------------------------------------------
    # CATEGORY 4: CIRCULAR AND MALFORMED ISOLATION POLICIES
    # -------------------------------------------------------------------------
    print("\n[CATEGORY 4: CIRCULAR AND MALFORMED ISOLATION POLICIES]")

    # 4.1 Clamp value validation
    total_tests += 1
    try:
        iso = IsolationRule("iso_corrupt", domain="PD_A", clamp_value=42, applies_to="outputs")
        if iso.clamp_value not in (0, 1):
            defects.append({
                "category": "Isolation Policy Invariants",
                "id": "DEFECT-UPF-12",
                "severity": "HIGH",
                "component": "silis.core.sdk.power.IsolationRule.__init__",
                "description": "IsolationRule allows invalid clamp_value (e.g. 42). IEEE 1801 UPF specifies clamp_value must be 0 (clamp-low) or 1 (clamp-high)."
            })
            print("FAIL 4.1: IsolationRule accepts invalid clamp_value=42.")
            failed_tests += 1
        else:
            print("PASS 4.1: IsolationRule validated clamp_value.")
    except ValueError:
        print("PASS 4.1: IsolationRule correctly rejected clamp_value=42 with ValueError.")

    # 4.2 applies_to validation
    total_tests += 1
    try:
        iso2 = IsolationRule("iso_corrupt2", domain="PD_A", clamp_value=0, applies_to="diagonal_signals")
        if iso2.applies_to not in ("inputs", "outputs", "both"):
            defects.append({
                "category": "Isolation Policy Invariants",
                "id": "DEFECT-UPF-13",
                "severity": "MEDIUM",
                "component": "silis.core.sdk.power.IsolationRule.__init__",
                "description": "IsolationRule allows invalid applies_to string ('diagonal_signals'). IEEE 1801 UPF specifies applies_to must be 'inputs', 'outputs', or 'both'."
            })
            print("FAIL 4.2: IsolationRule accepts invalid applies_to string.")
            failed_tests += 1
        else:
            print("PASS 4.2: IsolationRule validated applies_to.")
    except ValueError:
        print("PASS 4.2: IsolationRule correctly rejected invalid applies_to with ValueError.")

    # 4.3 Missing isolation rules on power-gated domain
    total_tests += 1
    pn4 = PowerNetwork()
    pd_gated = pn4.create_domain("PD_GATED", primary_voltage=0.95, elements=["u_gated"])
    pd_gated.set_power_switch("POWER_SWITCH", control_port="sleep")
    pd_gated.add_level_shifter_rule("PD_TOP")
    # Domain is gated, but has 0 isolation rules
    try:
        valid = pn4.verify_power_intent()
        if valid:
            defects.append({
                "category": "Isolation Policy Invariants",
                "id": "DEFECT-UPF-14",
                "severity": "CRITICAL",
                "component": "silis.core.sdk.power.PowerNetwork.verify_power_intent",
                "description": "verify_power_intent passes gated domains with 0 isolation rules. In silicon, un-isolated outputs from a gated domain float to high-Z or mid-rail, causing crowbar current and catastrophic CMOS latchup in always-on receivers."
            })
            print("FAIL 4.3: Gated power domain without isolation rules passes verify_power_intent().")
            failed_tests += 1
        else:
            print("PASS 4.3: Gated domain without isolation rules flagged.")
    except ValueError as e:
        print(f"PASS 4.3: Gated domain without isolation rules flagged: {e}")

    # -------------------------------------------------------------------------
    # CATEGORY 5: MISSING PRIMARY SUPPLY NETS
    # -------------------------------------------------------------------------
    print("\n[CATEGORY 5: MISSING PRIMARY SUPPLY NETS]")

    total_tests += 1
    pd5 = PowerDomain("PD_SUPPLY_TEST")
    has_pwr_attr = hasattr(pd5, "primary_power_net") or hasattr(pd5, "primary_supply_net")
    has_gnd_attr = hasattr(pd5, "primary_ground_net")
    if not has_pwr_attr or not has_gnd_attr:
        defects.append({
            "category": "Supply Net Integrity",
            "id": "DEFECT-UPF-15",
            "severity": "HIGH",
            "component": "silis.core.sdk.power.PowerDomain",
            "description": "PowerDomain does not model explicit primary power net and primary ground net attributes, making it impossible to represent multiple external power rails (e.g. VDDIO vs VDDCORE vs VDDSRAM) per GEMINI.md Section 4.2."
        })
        print("FAIL 5.1: PowerDomain lacks primary_power_net and primary_ground_net attributes.")
        failed_tests += 1
    else:
        print("PASS 5.1: PowerDomain models primary supply nets.")

    # -------------------------------------------------------------------------
    # CATEGORY 6: UPF EMISSION, CORRUPTED SYNTAX, AND PARITY
    # -------------------------------------------------------------------------
    print("\n[CATEGORY 6: UPF EMISSION, CORRUPTED SYNTAX, AND PARITY]")

    # 6.1 SDK vs upf_engine Parity Law violation
    total_tests += 1
    pn6 = PowerNetwork()
    pn6.create_domain("PD_A", primary_voltage=0.95, elements=["u_a"])
    tmp_upf = tempfile.mktemp(suffix=".upf")
    try:
        upf_engine.generate_upf(pn6.get_domains(), tmp_upf)
        print("PASS 6.1: generate_upf accepted sdk.PowerDomain instances.")
    except AttributeError as e:
        defects.append({
            "category": "GUI-SDK Parity Law & UPF Emission",
            "id": "DEFECT-UPF-16",
            "severity": "BLOCKER",
            "component": "silis.core.backendflow.power.upf_engine.generate_upf",
            "description": f"generate_upf crashes with AttributeError when passed silis.core.sdk.PowerDomain instances: {e}. Violates GEMINI.md Section 3.1 (Zero GUI-SDK Deviance Law)."
        })
        print(f"FAIL 6.1: generate_upf crashed on sdk.PowerDomain: {type(e).__name__}: {e}")
        failed_tests += 1
    finally:
        if os.path.exists(tmp_upf):
            os.remove(tmp_upf)

    # 6.2 Missing SDK methods declared in GEMINI.md Section 3.2
    total_tests += 1
    pd6 = PowerDomain("PD_SPEC_TEST")
    has_get_iso = hasattr(pd6, "get_isolation_rules")
    has_get_ls = hasattr(pd6, "get_level_shifters")
    if not has_get_iso or not has_get_ls:
        defects.append({
            "category": "SDK Specification Adherence",
            "id": "DEFECT-UPF-17",
            "severity": "HIGH",
            "component": "silis.core.sdk.power.PowerDomain",
            "description": "PowerDomain is missing get_isolation_rules() and/or get_level_shifters() methods mandated by GEMINI.md Section 3.2 Canonical Silis SDK Hierarchy."
        })
        print("FAIL 6.2: PowerDomain is missing get_isolation_rules() and/or get_level_shifters() methods.")
        failed_tests += 1
    else:
        print("PASS 6.2: PowerDomain provides required getter methods.")

    # 6.3 Corrupted create_power_switch command syntax in generate_upf
    total_tests += 1
    from silis.core.backendflow.power.upf_engine import power_domain
    dom_sw = [
        power_domain("PD_TOP", is_top=True, voltage=1.8),
        power_domain("PD_GATED", is_top=False, voltage=0.95, gated=True, power_switch_master="sky130_fd_sc_hd__power_switch")
    ]
    tmp_sw = tempfile.mktemp(suffix=".upf")
    try:
        upf_engine.generate_upf(dom_sw, tmp_sw)
        with open(tmp_sw, "r") as f:
            upf_text = f.read()
        sw_line = next((l for l in upf_text.splitlines() if "create_power_switch" in l), "")
        # IEEE 1801 create_power_switch requires -input_supply_port and -control_port and -on_state
        has_input = "-input_supply_port" in sw_line
        has_ctrl = "-control_port" in sw_line
        if not has_input or not has_ctrl:
            defects.append({
                "category": "Corrupted UPF Emission",
                "id": "DEFECT-UPF-18",
                "severity": "CRITICAL",
                "component": "silis.core.backendflow.power.upf_engine.generate_upf",
                "description": f"generate_upf emits invalid IEEE 1801 create_power_switch command missing -input_supply_port and -control_port: '{sw_line}'. OpenROAD UPF parser fails syntax check."
            })
            print(f"FAIL 6.3: generate_upf emits incomplete create_power_switch: '{sw_line}'")
            failed_tests += 1
        else:
            print("PASS 6.3: create_power_switch syntax is complete.")
    finally:
        if os.path.exists(tmp_sw):
            os.remove(tmp_sw)

    # 6.4 Special character injection into domain names
    total_tests += 1
    pd_inject = power_domain("PD_INJECT; create_supply_net VDD_HACK", is_top=False, voltage=0.95, elements=["u_test"])
    tmp_inj = tempfile.mktemp(suffix=".upf")
    try:
        upf_engine.generate_upf([pd_inject], tmp_inj)
        with open(tmp_inj, "r") as f:
            content = f.read()
        if "create_power_domain PD_INJECT; create_supply_net VDD_HACK" in content:
            defects.append({
                "category": "Corrupted UPF Emission",
                "id": "DEFECT-UPF-19",
                "severity": "HIGH",
                "component": "silis.core.backendflow.power.upf_engine.generate_upf",
                "description": "generate_upf does not sanitize domain names, allowing semicolons and command injection into downstream TCL/UPF scripts."
            })
            print("FAIL 6.4: generate_upf allows unsanitized domain names with semicolons/commands.")
            failed_tests += 1
    finally:
        if os.path.exists(tmp_inj):
            os.remove(tmp_inj)

    # 6.5 Area box coordinate quantization (GEMINI.md Section 4.1: 5nm grid g = 0.005 um)
    total_tests += 1
    pd_area = PowerDomain("PD_AREA_TEST")
    try:
        pd_area.set_area([0.00123, 0.00456, 100.78912, 100.34567])
        # Did it quantize?
        q_coords = [round(round(v / 0.005) * 0.005, 3) for v in [0.00123, 0.00456, 100.78912, 100.34567]]
        if pd_area.area_box != q_coords:
            defects.append({
                "category": "Manufacturing Grid Legalization",
                "id": "DEFECT-UPF-20",
                "severity": "MEDIUM",
                "component": "silis.core.sdk.power.PowerDomain.set_area",
                "description": "PowerDomain.set_area does not quantize coordinates to the manufacturing grid (g = 0.005 um / 5 DBU), emitting non-grid-aligned domain area boxes to OpenROAD."
            })
            print(f"FAIL 6.5: set_area accepted unquantized coordinates: {pd_area.area_box} != {q_coords}")
            failed_tests += 1
        else:
            print("PASS 6.5: set_area quantized coordinates.")
    except Exception as e:
        print(f"FAIL 6.5: Unexpected error: {e}")
        failed_tests += 1

    # -------------------------------------------------------------------------
    # CATEGORY 7: MULTI-DOMAIN (3+ POWER DOMAINS: PD_TOP, PD_CORE, PD_GPU, PD_AON)
    # -------------------------------------------------------------------------
    print("\n[CATEGORY 7: MULTI-DOMAIN (3+ POWER DOMAINS: PD_TOP, PD_CORE, PD_GPU, PD_AON)]")

    # 7.1 Complex multi-domain network initialization
    total_tests += 1
    pn7 = PowerNetwork()
    pd_core = pn7.create_domain("PD_CORE", primary_voltage=0.95, elements=["u_core"])
    pd_gpu = pn7.create_domain("PD_GPU", primary_voltage=0.80, elements=["u_gpu"])
    pd_aon = pn7.create_domain("PD_AON", primary_voltage=1.80, elements=["u_aon"])
    if len(pn7.get_domains()) != 4:
        defects.append({
            "category": "Multi-Domain Intent",
            "id": "DEFECT-UPF-21",
            "severity": "CRITICAL",
            "component": "silis.core.sdk.power.PowerNetwork",
            "description": f"Expected 4 domains in multi-domain setup, got {len(pn7.get_domains())}"
        })
        print(f"FAIL 7.1: Multi-domain setup failed. Found {len(pn7.get_domains())} domains.")
        failed_tests += 1
    else:
        print("PASS 7.1: Successfully instantiated 4-domain power network (PD_TOP, PD_CORE, PD_GPU, PD_AON).")

    # 7.2 Inter-domain level shifter verification across 3+ domains (false pass prevention)
    total_tests += 1
    # Add level shifter only between PD_TOP and PD_CORE
    pd_core.add_level_shifter_rule("PD_TOP", direction="both")
    pd_core.add_isolation_rule(clamp_value=0, applies_to="outputs")
    pd_gpu.add_isolation_rule(clamp_value=0, applies_to="outputs")
    pd_core.set_power_switch("POWER_SWITCH")
    pd_gpu.set_power_switch("POWER_SWITCH")
    # PD_CORE (0.95V) and PD_GPU (0.80V) have |0.95 - 0.80| = 0.15V > 0.05V, but NO level shifter between them!
    try:
        pn7.verify_power_intent()
        defects.append({
            "category": "Multi-Domain Intent",
            "id": "DEFECT-UPF-22",
            "severity": "CRITICAL",
            "component": "silis.core.sdk.power.PowerNetwork.verify_power_intent",
            "description": "verify_power_intent false pass: Missing level shifter between PD_CORE and PD_GPU was ignored because PD_CORE had a shifter to PD_TOP."
        })
        print("FAIL 7.2: Missing level shifter between PD_CORE and PD_GPU was not detected.")
        failed_tests += 1
    except ValueError as e:
        print(f"PASS 7.2: Correctly detected missing level shifter between disparate sub-domains: {e}")

    # 7.3 Full multi-domain resolution passes verification
    total_tests += 1
    # Add level shifters between all disparate voltage pairs
    pd_gpu.add_level_shifter_rule("PD_TOP", direction="both")
    pd_gpu.add_level_shifter_rule("PD_CORE", direction="both")
    pd_aon.add_level_shifter_rule("PD_CORE", direction="both")
    pd_aon.add_level_shifter_rule("PD_GPU", direction="both")
    try:
        pn7.verify_power_intent()
        print("PASS 7.3: Full 4-domain power intent verified successfully with complete level shifter coverage.")
    except Exception as e:
        defects.append({
            "category": "Multi-Domain Intent",
            "id": "DEFECT-UPF-23",
            "severity": "HIGH",
            "component": "silis.core.sdk.power.PowerNetwork.verify_power_intent",
            "description": f"Complete multi-domain power intent failed verification unexpectedly: {e}"
        })
        print(f"FAIL 7.3: verify_power_intent failed on fully specified network: {e}")
        failed_tests += 1

    # 7.4 Multi-domain un-isolated gated domain detection
    total_tests += 1
    pn7_uniso = PowerNetwork()
    pd_c = pn7_uniso.create_domain("PD_CORE", primary_voltage=0.95, elements=["u_core"])
    pd_g = pn7_uniso.create_domain("PD_GPU", primary_voltage=0.95, elements=["u_gpu"])
    pd_c.set_power_switch("POWER_SWITCH")
    pd_c.add_isolation_rule(clamp_value=0)
    pd_c.add_level_shifter_rule("PD_TOP")
    pd_g.set_power_switch("POWER_SWITCH")
    pd_g.add_level_shifter_rule("PD_TOP")
    # pd_g has NO isolation rules declared
    try:
        pn7_uniso.verify_power_intent()
        defects.append({
            "category": "Multi-Domain Intent",
            "id": "DEFECT-UPF-24",
            "severity": "CRITICAL",
            "component": "silis.core.sdk.power.PowerNetwork.verify_power_intent",
            "description": "verify_power_intent did not flag gated domain PD_GPU which lacked isolation rules."
        })
        print("FAIL 7.4: Gated domain without isolation passed in multi-domain configuration.")
        failed_tests += 1
    except ValueError as e:
        if "Isolation Policy Violation" in str(e):
            print(f"PASS 7.4: Gated domain PD_GPU correctly flagged for missing isolation: {e}")
        else:
            print(f"FAIL 7.4: Expected Isolation Policy Violation, got: {e}")
            failed_tests += 1

    # -------------------------------------------------------------------------
    # CATEGORY 8: INTER-DOMAIN & DIRECTIONAL LEVEL SHIFTER RULES
    # -------------------------------------------------------------------------
    print("\n[CATEGORY 8: INTER-DOMAIN & DIRECTIONAL LEVEL SHIFTER RULES]")

    # 8.1 Step-up shifter (0.95V -> 1.8V)
    total_tests += 1
    ls_up = LevelShifterRule("ls_step_up", domain="PD_CORE", sink_domain="PD_TOP", direction="output", rule_type="low_to_high")
    if not ls_up.is_step_up() or ls_up.is_step_down():
        defects.append({
            "category": "Directional Level Shifter Rules",
            "id": "DEFECT-UPF-25",
            "severity": "HIGH",
            "component": "silis.core.sdk.power.LevelShifterRule",
            "description": "LevelShifterRule query methods return incorrect step-up status."
        })
        print("FAIL 8.1: LevelShifterRule is_step_up / is_step_down status incorrect for low_to_high.")
        failed_tests += 1
    else:
        print("PASS 8.1: Step-up level shifter correctly identified (is_step_up=True, is_step_down=False).")

    # 8.2 Step-down shifter (1.8V -> 0.95V)
    total_tests += 1
    ls_down = LevelShifterRule("ls_step_down", domain="PD_TOP", sink_domain="PD_CORE", direction="output", rule_type="high_to_low")
    if not ls_down.is_step_down() or ls_down.is_step_up():
        defects.append({
            "category": "Directional Level Shifter Rules",
            "id": "DEFECT-UPF-26",
            "severity": "HIGH",
            "component": "silis.core.sdk.power.LevelShifterRule",
            "description": "LevelShifterRule query methods return incorrect step-down status."
        })
        print("FAIL 8.2: LevelShifterRule is_step_down status incorrect for high_to_low.")
        failed_tests += 1
    else:
        print("PASS 8.2: Step-down level shifter correctly identified (is_step_down=True, is_step_up=False).")

    # 8.3 Bidirectional shifter ('both')
    total_tests += 1
    ls_bi = LevelShifterRule("ls_bi", domain="PD_CORE", sink_domain="PD_TOP", direction="both", rule_type="both")
    if not (ls_bi.is_step_up() and ls_bi.is_step_down()):
        defects.append({
            "category": "Directional Level Shifter Rules",
            "id": "DEFECT-UPF-27",
            "severity": "MEDIUM",
            "component": "silis.core.sdk.power.LevelShifterRule",
            "description": "Bidirectional LevelShifterRule does not report both step-up and step-down support."
        })
        print("FAIL 8.3: Bidirectional LevelShifterRule failed dual capability check.")
        failed_tests += 1
    else:
        print("PASS 8.3: Bidirectional level shifter satisfies both step-up and step-down requirements.")

    # 8.4 LevelShifterRule parameter validation (invalid rule_type and location)
    total_tests += 1
    try:
        ls_bad_type = LevelShifterRule("ls_bad", domain="PD_CORE", rule_type="diagonal")
        print("FAIL 8.4: LevelShifterRule accepted invalid rule_type 'diagonal'.")
        failed_tests += 1
    except ValueError:
        try:
            ls_bad_loc = LevelShifterRule("ls_bad2", domain="PD_CORE", location="outside")
            print("FAIL 8.4: LevelShifterRule accepted invalid location 'outside'.")
            failed_tests += 1
        except ValueError:
            print("PASS 8.4: LevelShifterRule validated rule_type and location parameters.")

    # -------------------------------------------------------------------------
    # CATEGORY 9: POWER SWITCH DAISY-CHAINING & CONTROL SIGNALS
    # -------------------------------------------------------------------------
    print("\n[CATEGORY 9: POWER SWITCH DAISY-CHAINING & CONTROL SIGNALS]")

    # 9.1 PowerSwitch entity instantiation
    total_tests += 1
    psw = PowerSwitch(
        name="sw_head",
        domain="PD_CORE",
        cell_master="POWER_SWITCH",
        input_supply_port="vin",
        input_supply_net="VDD",
        output_supply_port="vout",
        output_supply_net="VDD_PD_CORE",
        control_port="sleep",
        control_net="core_sleep",
        ack_port="sleep_out",
        ack_net="core_sleep_ack_0",
        stage_index=0
    )
    if psw.input_supply_net != "VDD" or psw.output_supply_net != "VDD_PD_CORE" or psw.control_net != "core_sleep":
        defects.append({
            "category": "Power Switch Daisy-Chaining",
            "id": "DEFECT-UPF-28",
            "severity": "HIGH",
            "component": "silis.core.sdk.power.PowerSwitch",
            "description": "PowerSwitch fields not stored correctly."
        })
        print("FAIL 9.1: PowerSwitch initialization attributes mismatch.")
        failed_tests += 1
    else:
        print("PASS 9.1: PowerSwitch instantiated with complete input/output supply and control signals.")

    # 9.2 Multi-stage daisy-chain configuration
    total_tests += 1
    pn9 = PowerNetwork()
    pd_daisy = pn9.create_domain("PD_DAISY", primary_voltage=0.95, elements=["u_daisy"])
    stages = pd_daisy.configure_daisy_chain(stages=3, cell_master="POWER_SWITCH")
    if len(stages) != 3:
        defects.append({
            "category": "Power Switch Daisy-Chaining",
            "id": "DEFECT-UPF-29",
            "severity": "CRITICAL",
            "component": "silis.core.sdk.power.PowerDomain.configure_daisy_chain",
            "description": f"Expected 3 daisy-chain stages, got {len(stages)}"
        })
        print(f"FAIL 9.2: configure_daisy_chain generated {len(stages)} stages instead of 3.")
        failed_tests += 1
    else:
        print("PASS 9.2: configure_daisy_chain generated 3 power switch stages.")

    # 9.3 Daisy-chain signal continuity verification
    total_tests += 1
    continuity_ok = (
        stages[0].ack_net == stages[1].control_net and
        stages[1].ack_net == stages[2].control_net
    )
    if not continuity_ok:
        defects.append({
            "category": "Power Switch Daisy-Chaining",
            "id": "DEFECT-UPF-30",
            "severity": "CRITICAL",
            "component": "silis.core.sdk.power.PowerDomain.configure_daisy_chain",
            "description": "Daisy-chain stage continuity broken: control net does not chain from prior stage ack net."
        })
        print("FAIL 9.3: Daisy chain continuity broken.")
        failed_tests += 1
    else:
        print("PASS 9.3: Daisy chain control-to-ack sequence confirmed continuous across all 3 stages.")

    # 9.4 Broken daisy-chain detection
    total_tests += 1
    pn9_broken = PowerNetwork()
    pd_broken = pn9_broken.create_domain("PD_BROKEN", primary_voltage=0.95, elements=["u_broken"])
    pd_broken.add_level_shifter_rule("PD_TOP")
    pd_broken.add_power_switch("sw_0", control_net="sleep", ack_net="ack_0", stage_index=0)
    pd_broken.add_power_switch("sw_1", control_net="unconnected_wire", ack_net="ack_1", stage_index=1)
    pd_broken.add_isolation_rule(0)
    try:
        pn9_broken.verify_power_intent()
        defects.append({
            "category": "Power Switch Daisy-Chaining",
            "id": "DEFECT-UPF-31",
            "severity": "HIGH",
            "component": "silis.core.sdk.power.PowerNetwork.verify_power_intent",
            "description": "Broken daisy-chain with mismatched control net was not detected by verify_power_intent."
        })
        print("FAIL 9.4: Broken daisy chain was not detected.")
        failed_tests += 1
    except ValueError as e:
        if "Power Switch Daisy-Chain Break" in str(e):
            print(f"PASS 9.4: Broken daisy-chain continuity correctly detected: {e}")
        else:
            print(f"FAIL 9.4: Expected Power Switch Daisy-Chain Break, got: {e}")
            failed_tests += 1

    # -------------------------------------------------------------------------
    # CATEGORY 10: POWER STATE TABLE (PST) GENERATION & SUPPLY NET VERIFICATION
    # -------------------------------------------------------------------------
    print("\n[CATEGORY 10: POWER STATE TABLE (PST) GENERATION & SUPPLY NET VERIFICATION]")

    # 10.1 PST creation and state addition
    total_tests += 1
    pn10 = PowerNetwork()
    pd_c10 = pn10.create_domain("PD_CORE", primary_voltage=0.95, elements=["u_core"])
    pd_g10 = pn10.create_domain("PD_GPU", primary_voltage=0.80, elements=["u_gpu"])
    pst = pn10.create_pst("sys_pst", supplies=["VDD", "VDD_PD_CORE", "VDD_PD_GPU"])
    pst.add_state("ALL_ON", ["ON", "ON", "ON"])
    pst.add_state("CORE_OFF", ["ON", "OFF", "ON"])
    pst.add_state("GPU_OFF", ["ON", "ON", "OFF"])
    pst.add_state("SLEEP", ["ON", "OFF", "OFF"])
    if len(pst.get_states()) != 4:
        defects.append({
            "category": "Power State Table (PST)",
            "id": "DEFECT-UPF-32",
            "severity": "CRITICAL",
            "component": "silis.core.sdk.power.PowerStateTable",
            "description": f"Expected 4 PST states, got {len(pst.get_states())}"
        })
        print("FAIL 10.1: PST state count mismatch.")
        failed_tests += 1
    else:
        print("PASS 10.1: PST 'sys_pst' created with 4 valid power states.")

    # 10.2 Rejection of mismatched supply state counts
    total_tests += 1
    try:
        pst.add_state("MALFORMED", ["ON", "ON"])  # 2 states for 3 supplies
        defects.append({
            "category": "Power State Table (PST)",
            "id": "DEFECT-UPF-33",
            "severity": "HIGH",
            "component": "silis.core.sdk.power.PowerStateTable.add_state",
            "description": "PST.add_state accepted mismatched supply state count without ValueError."
        })
        print("FAIL 10.2: PST accepted state with mismatched supply count.")
        failed_tests += 1
    except ValueError:
        print("PASS 10.2: PST correctly rejected mismatched supply count.")

    # 10.3 Rejection of invalid supply state token
    total_tests += 1
    try:
        pst.add_state("CORRUPT", ["ON", "EXPLODE", "OFF"])
        defects.append({
            "category": "Power State Table (PST)",
            "id": "DEFECT-UPF-34",
            "severity": "HIGH",
            "component": "silis.core.sdk.power.PowerStateTable.add_state",
            "description": "PST.add_state accepted invalid state token 'EXPLODE'."
        })
        print("FAIL 10.3: PST accepted invalid state token.")
        failed_tests += 1
    except ValueError:
        print("PASS 10.3: PST correctly rejected invalid state token 'EXPLODE'.")

    # 10.4 Rejection of undeclared supply net in PST during verification
    total_tests += 1
    pn10_bogus = PowerNetwork()
    pn10_bogus.create_pst("pst_bogus", supplies=["VDD", "VDD_GHOST_RAIL"])
    try:
        pn10_bogus.verify_power_intent()
        defects.append({
            "category": "Power State Table (PST)",
            "id": "DEFECT-UPF-35",
            "severity": "CRITICAL",
            "component": "silis.core.sdk.power.PowerNetwork.verify_power_intent",
            "description": "verify_power_intent failed to flag undeclared supply net 'VDD_GHOST_RAIL' in PST."
        })
        print("FAIL 10.4: Undeclared supply net in PST was not detected.")
        failed_tests += 1
    except ValueError as e:
        print(f"PASS 10.4: Undeclared supply net in PST correctly rejected: {e}")

    # 10.5 UPF export of PST commands
    total_tests += 1
    upf_lines = pst.export_upf_commands()
    pst_cmd_ok = (
        any("create_pst sys_pst -supplies { VDD VDD_PD_CORE VDD_PD_GPU }" in l for l in upf_lines) and
        any("add_pst_state ALL_ON -pst sys_pst -state { ON ON ON }" in l for l in upf_lines)
    )
    if not pst_cmd_ok:
        defects.append({
            "category": "Power State Table (PST)",
            "id": "DEFECT-UPF-36",
            "severity": "HIGH",
            "component": "silis.core.sdk.power.PowerStateTable.export_upf_commands",
            "description": f"Malformed UPF PST commands emitted: {upf_lines}"
        })
        print(f"FAIL 10.5: export_upf_commands emitted malformed syntax: {upf_lines}")
        failed_tests += 1
    else:
        print("PASS 10.5: PowerStateTable export_upf_commands matches IEEE 1801 UPF 3.0 specification.")

    # -------------------------------------------------------------------------
    # CATEGORY 11: MULTI-VOLTAGE DRC FENCE GEOMETRY & LEGALIZATION
    # -------------------------------------------------------------------------
    print("\n[CATEGORY 11: MULTI-VOLTAGE DRC FENCE GEOMETRY & LEGALIZATION]")

    # 11.1 Sub-domain bounding box collision detection
    total_tests += 1
    pn11_col = PowerNetwork()
    pd_a = pn11_col.create_domain("PD_A", primary_voltage=0.95, elements=["u_a"])
    pd_b = pn11_col.create_domain("PD_B", primary_voltage=0.80, elements=["u_b"])
    # Set overlapping physical fences
    pd_a.set_area([10.0, 10.88, 50.0, 54.40])
    pd_b.set_area([40.0, 32.64, 80.0, 65.28])  # Overlaps [40, 32.64] to [50, 54.40]
    try:
        pn11_col.validate_fence_drc(core_area=[0.0, 0.0, 100.0, 100.64])
        defects.append({
            "category": "DRC Fence Geometry",
            "id": "DEFECT-UPF-37",
            "severity": "CRITICAL",
            "component": "silis.core.sdk.power.PowerNetwork.validate_fence_drc",
            "description": "validate_fence_drc failed to flag physical collision between sub-domains PD_A and PD_B."
        })
        print("FAIL 11.1: Physical sub-domain fence overlap was not detected.")
        failed_tests += 1
    except DRCViolationError as e:
        print(f"PASS 11.1: Physical fence collision correctly detected with DRCViolationError: {e}")

    # 11.2 Standard cell site row height quantization (2.72 um for unithd)
    total_tests += 1
    pn11_row = PowerNetwork()
    pd_offrow = pn11_row.create_domain("PD_OFFROW", primary_voltage=0.95, elements=["u_off"])
    # y1=10.0 is not a multiple of 2.72 um (10.0 / 2.72 = 3.676)
    pd_offrow.set_area([10.0, 10.0, 50.0, 50.0])
    try:
        pn11_row.validate_fence_drc(core_area=[0.0, 0.0, 100.0, 100.64])
        defects.append({
            "category": "DRC Fence Geometry",
            "id": "DEFECT-UPF-38",
            "severity": "CRITICAL",
            "component": "silis.core.sdk.power.PowerNetwork.validate_fence_drc",
            "description": "validate_fence_drc failed to flag non-row-aligned fence y-coordinates (y=10.0 um, row_h=2.72 um)."
        })
        print("FAIL 11.2: Unaligned site row height was not detected.")
        failed_tests += 1
    except DRCViolationError as e:
        print(f"PASS 11.2: Site row height non-alignment correctly detected with DRCViolationError: {e}")

    # 11.3 Core boundary containment check
    total_tests += 1
    pn11_core = PowerNetwork()
    pd_out = pn11_core.create_domain("PD_OUT", primary_voltage=0.95, elements=["u_out"])
    # 108.80 exceeds core height 100.64
    pd_out.set_area([10.0, 10.88, 50.0, 108.80])
    try:
        pn11_core.validate_fence_drc(core_area=[0.0, 0.0, 100.0, 100.64])
        defects.append({
            "category": "DRC Fence Geometry",
            "id": "DEFECT-UPF-39",
            "severity": "HIGH",
            "component": "silis.core.sdk.power.PowerNetwork.validate_fence_drc",
            "description": "validate_fence_drc failed to flag domain fence exceeding core boundary."
        })
        print("FAIL 11.3: Core boundary fence containment breach was not detected.")
        failed_tests += 1
    except DRCViolationError as e:
        print(f"PASS 11.3: Core boundary fence breach correctly detected with DRCViolationError: {e}")

    # 11.4 Clean legal fences pass verification
    total_tests += 1
    pn11_clean = PowerNetwork()
    pd_c1 = pn11_clean.create_domain("PD_C1", primary_voltage=0.95, elements=["u_c1"])
    pd_c2 = pn11_clean.create_domain("PD_C2", primary_voltage=0.80, elements=["u_c2"])
    # Row snapped: 10.88 = 4 * 2.72, 38.08 = 14 * 2.72, 48.96 = 18 * 2.72, 81.60 = 30 * 2.72
    pd_c1.set_area([10.0, 10.88, 45.0, 38.08])
    pd_c2.set_area([55.0, 48.96, 90.0, 81.60])
    try:
        violations = pn11_clean.validate_fence_drc(core_area=[0.0, 0.0, 100.0, 100.64])
        if len(violations) == 0:
            print("PASS 11.4: Fully legalized domain fences passed DRC validation with 0 violations.")
        else:
            print(f"FAIL 11.4: Unexpected violations on legalized fences: {violations}")
            failed_tests += 1
    except Exception as e:
        print(f"FAIL 11.4: Legalized fences raised unexpected exception: {e}")
        failed_tests += 1

    # -------------------------------------------------------------------------
    # CATEGORY 12: TRANSACTIONAL ATOMIC FILE PERSISTENCE & SDK PARITY
    # -------------------------------------------------------------------------
    print("\n[CATEGORY 12: TRANSACTIONAL ATOMIC FILE PERSISTENCE & SDK PARITY]")

    # 12.1 Atomic UPF generation
    total_tests += 1
    tmp_dir = tempfile.mkdtemp()
    target_upf = os.path.join(tmp_dir, "test_atomic.upf")
    try:
        pn7.export_upf(target_upf)
        if not os.path.isfile(target_upf) or os.path.getsize(target_upf) == 0:
            defects.append({
                "category": "Atomic File Persistence",
                "id": "DEFECT-UPF-40",
                "severity": "CRITICAL",
                "component": "silis.core.sdk.power.PowerNetwork.export_upf",
                "description": "export_upf failed to produce persistent UPF file on disk."
            })
            print("FAIL 12.1: export_upf did not write output file.")
            failed_tests += 1
        else:
            # Verify temp file was cleaned up (only target_upf should exist)
            files = os.listdir(tmp_dir)
            if any(f.endswith(".tmp") for f in files):
                defects.append({
                    "category": "Atomic File Persistence",
                    "id": "DEFECT-UPF-41",
                    "severity": "MEDIUM",
                    "component": "silis.core.backendflow.power.upf_engine._atomic_write_file",
                    "description": f"Dangling temp file left in directory: {files}"
                })
                print(f"FAIL 12.1: Dangling temp file detected: {files}")
                failed_tests += 1
            else:
                print("PASS 12.1: export_upf executed transactionally with atomic file replacement.")
    finally:
        if os.path.exists(target_upf):
            os.remove(target_upf)

    # 12.2 Atomic domain areas TCL export
    total_tests += 1
    target_tcl = os.path.join(tmp_dir, "test_domain_areas.tcl")
    try:
        pn11_clean.export_domain_areas_tcl(target_tcl)
        if not os.path.isfile(target_tcl) or os.path.getsize(target_tcl) == 0:
            defects.append({
                "category": "Atomic File Persistence",
                "id": "DEFECT-UPF-42",
                "severity": "HIGH",
                "component": "silis.core.sdk.power.PowerNetwork.export_domain_areas_tcl",
                "description": "export_domain_areas_tcl failed to produce output file."
            })
            print("FAIL 12.2: export_domain_areas_tcl failed to write output file.")
            failed_tests += 1
        else:
            with open(target_tcl, "r") as f:
                tcl_content = f.read()
            if "set_domain_area PD_C1" in tcl_content and "set_domain_area PD_C2" in tcl_content:
                print("PASS 12.2: export_domain_areas_tcl serialized legal OpenROAD commands transactionally.")
            else:
                print(f"FAIL 12.2: Missing domain area statements in TCL: {tcl_content}")
                failed_tests += 1
    finally:
        if os.path.exists(target_tcl):
            os.remove(target_tcl)
        if os.path.exists(tmp_dir):
            os.rmdir(tmp_dir)

    # -------------------------------------------------------------------------
    # SUMMARY
    # -------------------------------------------------------------------------
    print("\n=====================================================================")
    print(f"TOTAL TESTS: {total_tests}")
    print(f"PASSED: {total_tests - failed_tests}")
    print(f"FAILED (DEFECTS FOUND): {failed_tests}")
    print("=====================================================================")

    return defects


if __name__ == "__main__":
    defects = run_all_tests()
    print(f"\nDiscovered {len(defects)} runtime defects.")
