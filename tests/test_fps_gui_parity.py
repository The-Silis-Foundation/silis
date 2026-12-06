import json
import os
import tempfile
import unittest
from types import SimpleNamespace

os.environ.setdefault("SILIS_HEADLESS_TEST", "1")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QRectF
from PyQt6.QtWidgets import QApplication, QScrollArea, QWidget
from backendflow.floorplanner.floorplanner import InteractiveFloorplannerWidget
from backendflow.flow.backendflow import BackendWidget
from sdk.project import Project
from sdk.pipeline import Pipeline


class TestFPSGuiParity(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls._orig_cwd = os.getcwd()

    @classmethod
    def tearDownClass(cls):
        import gc
        try:
            app = QApplication.instance()
            if app:
                for w in app.topLevelWidgets():
                    try:
                        w.close()
                        w.deleteLater()
                    except Exception:
                        pass
                app.processEvents()
                gc.collect()
                app.processEvents()
        except Exception:
            pass

    def setUp(self):
        os.chdir(self._orig_cwd)

    def tearDown(self):
        os.chdir(self._orig_cwd)

    def _make_fp(self, tmp):
        with open(os.path.join(tmp, "silis.silisproj"), "w") as f:
            json.dump({"name": "test_proj", "top_module": "counter8", "pdk": "sky130A"}, f)
        proj = Project(tmp)
        fp = InteractiveFloorplannerWidget(
            project_config={
                "project_file": os.path.join(tmp, "silis.silisproj"),
                "pdk": "sky130A",
                "top_module": "counter8",
            }
        )
        fp.sdk_project = proj
        fp.floorplan_initialized = True
        fp.die_rect = QRectF(0, 0, 1000, 1000)
        fp.core_rect = QRectF(20, 20, 960, 960)
        return proj, fp

    def test_01_five_tabs_and_aliases(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, fp = self._make_fp(tmp)
            titles = [fp.inspector_tabs.tabText(i) for i in range(fp.inspector_tabs.count())]
            self.assertEqual(titles, ["Floorplan", "Power", "PDN", "I/O & Pads", "Execution & Live TCL"])
            self.assertIs(fp.tab_power_pdn, fp.tab_pdn)
            self.assertTrue(len(fp.tab_io.findChildren(QScrollArea)) >= 1)

    def test_02_zero_dead_widgets_and_single_emitter(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj, fp = self._make_fp(tmp)
            fp.cmb_sw_topology.setCurrentText("perimeter_ring")
            fp.cmb_sw_ctrl.setCurrentText("DAISY")
            fp.cmb_sw_feeder.setCurrentText("shortest_ring_only")
            fp.cmb_pin_target.setCurrentText("core_boundary")
            state = fp._serialize_session_state()
            tcl_gui = fp.generate_floorplan_tcl(apply=False)
            tcl_sdk = Pipeline(proj).load_fps_session(state).render_fps_tcl()
            self.assertEqual(tcl_gui, tcl_sdk)
            self.assertNotIn("/PAD", tcl_gui)

    def test_03_legacy_session_compat(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, fp = self._make_fp(tmp)
            legacy_state = {
                "die_w": 800.0,
                "die_h": 800.0,
                "core_x1": 20.0,
                "core_y1": 20.0,
                "core_x2": 780.0,
                "core_y2": 780.0,
                "blockages": [
                    {"name": "u_alu", "x": 100.0, "y": 100.0, "w": 200.0, "h": 200.0, "is_region": True, "is_fence": True}
                ],
                "macros": [],
                "pins": {},
            }
            p_sess = os.path.join(tmp, ".silis_fp_session.json")
            with open(p_sess, "w") as f:
                json.dump(legacy_state, f)
            proj2 = Project(tmp)
            tcl = Pipeline(proj2).load_fps_session(legacy_state).render_fps_tcl()
            self.assertIn("initialize_floorplan", tcl)

    def test_04_backendflow_stage_settings(self):
        bw = BackendWidget.__new__(BackendWidget)
        QWidget.__init__(bw)
        bw.parent_ide = SimpleNamespace(pdk_mgr=None, active_pdk={"name": "sky130"})
        bw._flow_stage_spec = None
        dlg = bw.open_stage_settings_dialog(headless_test=True)
        w = dlg._widgets
        w["ed_ndr"].setText("2W2S")
        w["cmb_clk_min"].setCurrentText("met3")
        w["cmb_clk_max"].setCurrentText("met5")
        w["cmb_rt_bot"].setCurrentText("met1")
        w["cmb_rt_top"].setCurrentText("met4")
        w["ed_rt_adj"].setText("met2:0.15")
        w["apply_fn"]()
        spec = bw._flow_stage_spec
        self.assertEqual(spec.ndr_rule, "2W2S")
        self.assertEqual(spec.clock_min_layer, "met3")
        self.assertEqual(spec.clock_max_layer, "met5")
        self.assertEqual(spec.bottom_layer, "met1")
        self.assertEqual(spec.top_layer, "met4")
        self.assertEqual(spec.layer_adjustments, "met2:0.15")

    def test_05_zero_dead_widgets_all_tabs(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, fp = self._make_fp(tmp)
            fp.cmb_sw_topology.setCurrentText("perimeter_ring")
            fp.cmb_sw_ctrl.setCurrentText("DAISY")
            fp.cmb_sw_feeder.setCurrentText("shortest_ring_only")
            fp.chk_enable_h_stripes.setChecked(False)
            fp.cmb_macro_pdn_mode.setCurrentText("block_over_macros")
            fp.chk_macro_ring_enable.setChecked(True)
            fp.cmb_trunk_mode.setCurrentText("openroad_native")
            fp.sp_endcap_cpp.setValue(4)
            fp.cmb_pin_target.setCurrentText("core_boundary")
            state = fp._serialize_session_state()
            self.assertEqual(state["pdn_config"]["macro_pdn"]["mode"], "block_over_macros")
            self.assertTrue(state["pdn_config"]["macro_pdn"]["ring_enable"])
            self.assertFalse(state["pdn_config"]["enable_h_stripes"])
            self.assertEqual(state["pdn_config"]["trunk_mode"], "openroad_native")
            self.assertEqual(state["tapcells"]["endcap_cpp"], 4)
            self.assertEqual(state["io_config"]["pin_target"], "core_boundary")
            tcl = fp.generate_floorplan_tcl(apply=False)
            self.assertIn("initialize_floorplan", tcl)

    def test_06_multipdk_3decimal_seeding_and_asap7_roundtrip(self):
        from pdkmanagers.pdk.manager import SSAForge
        from sdk import create_project
        fixture_v = os.path.abspath(os.path.join(os.path.dirname(__file__), "fixtures", "counter8.v"))
        orig_cwd = os.getcwd()
        for pdk in ("sky130A", "gf180mcuD", "asap7"):
            with tempfile.TemporaryDirectory() as tmp:
                try:
                    with open(os.path.join(tmp, "silis.silisproj"), "w") as f:
                        json.dump({"name": "test_proj", "top_module": "counter8", "pdk": pdk}, f)
                    proj = Project(tmp)
                    proj.pdk = pdk
                    proj.top_module = "counter8"
                    fp = InteractiveFloorplannerWidget(
                        project_config={
                            "project_file": os.path.join(tmp, "silis.silisproj"),
                            "pdk": pdk,
                            "top_module": "counter8",
                        }
                    )
                    fp.sdk_project = proj
                    fp.floorplan_initialized = True
                    fp.die_rect = QRectF(0, 0, 120, 120)
                    fp.core_rect = QRectF(20, 20, 80, 80)

                    pdn_def = SSAForge.get_pdn_defaults(pdk)
                    self.assertAlmostEqual(fp.sp_ring_spacing.value(), float(pdn_def["ring_spacing"]), places=3)
                    self.assertAlmostEqual(fp.sp_ring_v_width.value(), float(pdn_def.get("ring_v_width") or pdn_def["ring_width"]), places=3)
                    self.assertAlmostEqual(fp.sp_ring_h_width.value(), float(pdn_def.get("ring_h_width") or pdn_def["ring_width"]), places=3)
                    self.assertAlmostEqual(fp.sp_ring_offset.value(), float(pdn_def["ring_core_offset"]), places=3)
                    self.assertAlmostEqual(fp.sp_v_stripe_width.value(), float(pdn_def["v_width"]), places=3)
                    self.assertAlmostEqual(fp.sp_v_stripe_pitch.value(), float(pdn_def["v_pitch"]), places=3)
                    print(
                        f"{pdk}_GUI_SPINBOXES: ring_spacing={fp.sp_ring_spacing.value():.3f} "
                        f"ring_v_w={fp.sp_ring_v_width.value():.3f} ring_h_w={fp.sp_ring_h_width.value():.3f} "
                        f"ring_off={fp.sp_ring_offset.value():.3f} v_w={fp.sp_v_stripe_width.value():.3f} "
                        f"v_sp={fp.sp_v_stripe_spacing.value():.3f} v_pitch={fp.sp_v_stripe_pitch.value():.3f}"
                    )

                    if pdk == "asap7":
                        self.assertAlmostEqual(fp.sp_ring_spacing.value(), 0.096, places=3)
                        self.assertAlmostEqual(fp.sp_ring_v_width.value(), 0.216, places=3)
                        self.assertAlmostEqual(fp.sp_ring_h_width.value(), 0.288, places=3)
                        self.assertAlmostEqual(fp.sp_ring_offset.value(), 0.513, places=3)
                        self.assertAlmostEqual(fp.sp_v_stripe_width.value(), 0.120, places=3)
                        self.assertAlmostEqual(fp.sp_v_stripe_pitch.value(), 5.400, places=3)
                        self.assertAlmostEqual(fp.sp_v_stripe_spacing.value(), 0.072, places=3)
                        proj_real = create_project(name="fps_asap7", pdk="asap7", top="counter8", loc=tmp, rtl=[fixture_v])
                        proj_real.rtl_files = [fixture_v]
                        sdc_p = os.path.join(proj_real.root_dir, "counter8.sdc")
                        with open(sdc_p, "w") as f:
                            f.write("create_clock -name clk -period 1.0 [get_ports clk]\n")
                        proj_real.sdc_files = [sdc_p]
                        pipe = Pipeline(proj_real)
                        pipe.synthesis(corner="tt")
                        state = fp._serialize_session_state()
                        pipe.load_fps_session(state)
                        pipe.io_builder().block_mode().apply()
                        pipe._spec_fps.setdefault("floorplan", {})["die_area"] = [0.0, 0.0, 120.0, 120.0]
                        pipe._spec_fps["floorplan"]["core_area"] = [20.0, 20.0, 100.0, 100.0]
                        pipe.run_fps()
                        tcl = open(os.path.join(proj_real.root_dir, "run_floorplan.tcl")).read()
                        self.assertIn("-spacings {0.096 0.096}", tcl)
                        self.assertIn("-widths {0.216 0.288}", tcl)
                        self.assertIn("-width {0.12} -spacing {0.072}", tcl)
                        for ln in tcl.splitlines():
                            if "add_pdn_ring" in ln:
                                print(f"ASAP7_GUI_RING_TCL: {ln}")
                    else:
                        tcl = Pipeline(proj).load_fps_session(fp._serialize_session_state()).render_fps_tcl()
                        self.assertIn("add_pdn_ring", tcl)
                finally:
                    os.chdir(orig_cwd)


if __name__ == "__main__":
    unittest.main()
