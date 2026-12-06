import os
import subprocess
import sys
import unittest
from pathlib import Path

SILIS_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = SILIS_ROOT.parent
CORE_ROOT = SILIS_ROOT / "core"
for _p in (str(SILIS_ROOT), str(CORE_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from pdkmanagers.pdk.manager import (  # noqa: E402
    PDKCapabilityError,
    PDKConfigError,
    SSAForge,
)

try:
    from PyQt6.QtCore import QCoreApplication, Qt
    QCoreApplication.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts, True)
except Exception:
    pass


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

    def test_02_bundled_assets_contain_all_5_ssa_pdks(self):
        pdks_dir = SILIS_ROOT / "assets" / "ssa" / "pdks"
        dirs = sorted(p.name for p in pdks_dir.iterdir() if p.is_dir())
        self.assertEqual(dirs, ["asap7", "freepdk45", "gf180mcuD", "sky130A", "sky130B"])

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

    def _make_pipeline(self, tmp, pdk_name):
        import json
        from core.sdk.pipeline import Pipeline
        from core.sdk.project import Project

        proj_file = os.path.join(tmp, "silis.silisproj")
        with open(proj_file, "w") as f:
            json.dump({"name": f"ssa_{pdk_name}", "top_module": "counter8", "pdk": pdk_name}, f)
        proj = Project(tmp)
        proj.pdk = pdk_name
        proj.top_module = "counter8"
        return proj, Pipeline(proj)

    def test_07_asap7_padring_mode_raises_pdk_capability_error(self):
        import tempfile
        orig_cwd = os.getcwd()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                _, pipe = self._make_pipeline(tmp, "asap7")
                try:
                    with self.assertRaises(PDKCapabilityError):
                        pipe.spec_iopins(mode="chip")
                    with self.assertRaises(PDKCapabilityError):
                        pipe._build_padring_lines({"mode": "chip"}, 100.0, 100.0)
                finally:
                    pipe.close()
        finally:
            os.chdir(orig_cwd)

    def test_08_gf180_and_asap7_power_switches_and_shifters_raise_capability_error(self):
        import tempfile
        orig_cwd = os.getcwd()
        for pdk in ("gf180mcuD", "asap7"):
            try:
                with tempfile.TemporaryDirectory() as tmp:
                    _, pipe = self._make_pipeline(tmp, pdk)
                    try:
                        with self.assertRaises(PDKCapabilityError):
                            pipe.spec_power_switches()
                        with self.assertRaises(PDKCapabilityError):
                            pipe.spec_level_shifters()
                    finally:
                        pipe.close()
            finally:
                os.chdir(orig_cwd)

    def test_09_gf180_tcl_uses_dynamic_dbu_and_zero_sky130_literals(self):
        import tempfile
        orig_cwd = os.getcwd()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                _, pipe = self._make_pipeline(tmp, "gf180mcuD")
                try:
                    pipe.spec_floorplan(die_area=[0.0, 0.0, 1200.0, 1200.0], core_margin=400.0)
                    pipe.spec_iopins(mode="chip")
                    pipe.spec_pdn()
                    tcl = pipe.render_fps_tcl()
                    self.assertIn("$_dbu", tcl)
                    for forbidden in ("/ 1000.0", "/ 2000.0", "2.72", "5.44", "0.46", "unithd", "POWER_SWITCH"):
                        self.assertNotIn(forbidden, tcl)
                finally:
                    pipe.close()
        finally:
            os.chdir(orig_cwd)

    def test_10_sky130_padring_and_switch_tcl_preserve_exact_contracts(self):
        import tempfile
        orig_cwd = os.getcwd()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                _, pipe = self._make_pipeline(tmp, "sky130A")
                try:
                    pipe.spec_floorplan(die_area=[0.0, 0.0, 1000.0, 1000.0], core_margin=240.0)
                    pipe.spec_iopins(mode="chip")
                    pipe.spec_power_switches()
                    pipe.spec_pdn()
                    tcl = pipe.render_fps_tcl()
                    self.assertIn("make_fake_io_site -name IO_SITE -width 1 -height 200", tcl)
                    self.assertIn("make_fake_io_site -name IO_CSITE -width 200 -height 204", tcl)
                    self.assertIn("$_dbu", tcl)

                    resolved = {
                        "pdk_name": "sky130A",
                        "active_pds": [{
                            "name": "PD_DISP",
                            "box": [250.0, 250.0, 750.0, 750.0],
                            "enable_physical_switch": True,
                            "primary_power_net": "VDD_PD_DISP",
                            "sleep_en": "sleep_disp",
                        }],
                        "psw_spec": {"cell_master": "POWER_SWITCH", "columns": 2, "pitch_um": 40.0, "domains": ["PD_DISP"]},
                    }
                    sw_tcl = "\n".join(pipe._build_power_switch_tcl(resolved))
                    self.assertIn('findMaster "POWER_SWITCH"', sw_tcl)
                    self.assertIn('findSite "unithddbl"', sw_tcl)
                    self.assertIn("$_dbu", sw_tcl)
                finally:
                    pipe.close()
        finally:
            os.chdir(orig_cwd)

    def test_11_mcp_capability_gates_return_structured_errors(self):
        import tempfile
        from core.mcp.registry import SilisMCPContext

        orig_cwd = os.getcwd()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                self._make_pipeline(tmp, "asap7")
                ctx = SilisMCPContext(project_path=tmp)
                res_io = ctx._t_io_configure({"mode": "chip"})
                self.assertFalse(res_io.get("ok", True))
                self.assertEqual(res_io.get("error_code"), "PDK_CAPABILITY_UNSUPPORTED")

                res_sw = ctx._t_power_intent({
                    "domains": [
                        {"name": "PD_TOP", "voltage": 0.7},
                        {"name": "PD_SW", "voltage": 0.7, "elements": ["u_alu"], "power_switches": {"enable": True}},
                    ],
                    "export": False,
                })
                self.assertFalse(res_sw.get("ok", True))
                self.assertEqual(res_sw.get("error_code"), "PDK_CAPABILITY_UNSUPPORTED")
            os.chdir(orig_cwd)

            with tempfile.TemporaryDirectory() as tmp_gf:
                self._make_pipeline(tmp_gf, "gf180mcuD")
                ctx_gf = SilisMCPContext(project_path=tmp_gf)
                res_gf = ctx_gf._t_power_intent({
                    "domains": [
                        {"name": "PD_TOP", "voltage": 5.0},
                        {"name": "PD_SW", "voltage": 5.0, "elements": ["u_alu"], "power_switches": {"enable": True}},
                    ],
                    "export": False,
                })
                self.assertFalse(res_gf.get("ok", True))
                self.assertEqual(res_gf.get("error_code"), "PDK_CAPABILITY_UNSUPPORTED")
        finally:
            os.chdir(orig_cwd)

    def test_12_fps_gui_pdk_transition_capability_gating(self):
        import json
        import tempfile
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        os.environ.setdefault("SILIS_HEADLESS_TEST", "1")
        from PyQt6.QtCore import QCoreApplication, Qt
        QCoreApplication.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts, True)
        from PyQt6.QtWidgets import QApplication
        from core.backendflow.floorplanner.floorplanner import InteractiveFloorplannerWidget

        app = QApplication.instance() or QApplication([])
        self.__class__._qt_app = app
        orig_cwd = os.getcwd()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                with open(os.path.join(tmp, "silis.silisproj"), "w") as f:
                    json.dump({"name": "gui_cap_test", "top_module": "counter8", "pdk": "sky130A"}, f)
                fp = InteractiveFloorplannerWidget(
                    project_config={"project_file": os.path.join(tmp, "silis.silisproj"), "pdk": "sky130A", "top_module": "counter8"}
                )
                # 1. sky130A: padring, pad_trunks, power_switches all enabled
                self.assertTrue(fp.rb_chip.isEnabled())
                self.assertTrue(fp.chk_enable_trunks.isEnabled())
                self.assertTrue(fp.cmb_sw_topology.isEnabled())

                # 2. sky130A -> gf180mcuD: padring + trunks enabled, switches disabled
                fp.seed_pdk_defaults("gf180mcuD")
                self.assertTrue(fp.rb_chip.isEnabled())
                self.assertTrue(fp.chk_enable_trunks.isEnabled())
                self.assertFalse(fp.cmb_sw_topology.isEnabled())

                # 3. gf180mcuD -> asap7: padring, trunks, switches all disabled
                fp.seed_pdk_defaults("asap7")
                self.assertFalse(fp.rb_chip.isEnabled())
                self.assertFalse(fp.chk_enable_trunks.isEnabled())
                self.assertFalse(fp.cmb_sw_topology.isEnabled())

                # 4. asap7 -> sky130A: all re-enabled cleanly
                fp.seed_pdk_defaults("sky130A")
                self.assertTrue(fp.rb_chip.isEnabled())
                self.assertTrue(fp.chk_enable_trunks.isEnabled())
                self.assertTrue(fp.cmb_sw_topology.isEnabled())
                from PyQt6.QtCore import QEvent
                fp.close()
                fp.deleteLater()
                app.sendPostedEvents(fp, QEvent.Type.DeferredDelete)
                app.processEvents()
        finally:
            os.chdir(orig_cwd)


if __name__ == "__main__":
    unittest.main()
