import os
import tempfile
import unittest

os.environ.setdefault("SILIS_HEADLESS_TEST", "1")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication, QPushButton

from silis.core.backendflow.floorplanner.floorplanner import InteractiveFloorplannerWidget
from silis.core.backendflow.flow.backendflow import BackendWidget
from silis.core.sdk.pipeline import Pipeline
from silis.core.sdk.project import Project


class TestFPSCommitButton(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_load_fps_session_maps_die_and_block_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj = Project(tmp)
            proj.top_module = "top"
            state = {
                "is_pad_mode": False,
                "die": {"w": 600.0, "h": 500.0, "ml": 15.0, "mr": 15.0, "mb": 15.0, "mt": 15.0},
                "macros": [],
                "blockages": [],
                "regions": [],
                "power_domains": [],
            }
            tcl = Pipeline(proj).load_fps_session(state).render_fps_tcl()
            self.assertIn("0 0 600.0 500.0", tcl)
            self.assertIn("15.0 15.0 585.0 485.0", tcl)

            # Chip/pad-ring mode must define _silis_find_via_for_layers before calling it
            chip_state = dict(state, is_pad_mode=True)
            chip_tcl = Pipeline(proj).load_fps_session(chip_state).render_fps_tcl()
            if "_silis_find_via_for_layers" in chip_tcl:
                self.assertIn("proc _silis_find_via_for_layers", chip_tcl)

            # Undersized die (1086x1086) with 21+ IO pins in chip mode must auto-expand
            pins_21 = {f"p{i}": {"direction": "input"} for i in range(21)}
            small_chip_state = {
                "is_pad_mode": True,
                "die": {"w": 1086.0, "h": 1086.0, "ml": 250.0, "mr": 250.0, "mb": 250.0, "mt": 250.0},
                "pins": pins_21,
                "macros": [],
                "blockages": [],
                "regions": [],
                "power_domains": [{"name": "PD_ALU", "voltage": 1.6, "is_top": False}],
            }
            expanded_tcl = Pipeline(proj).load_fps_session(small_chip_state).render_fps_tcl()
            self.assertNotIn('initialize_floorplan -die_area "0 0 1086.0 1086.0"', expanded_tcl)

    def test_commit_floorplan_button_click_executes_flow(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "results"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "reports"), exist_ok=True)
            with open(os.path.join(tmp, "run_init.tcl"), "w", encoding="utf-8") as f:
                f.write("# init\n")

            class DummyIde:
                def get_context(self):
                    return ("proj", "top")

                def get_proj_root(self, _name):
                    return tmp

            class DummyBackend:
                def __init__(self):
                    self.ide = DummyIde()
                    self.term_log = []
                    self.cmds = []

                def send_command_internal(self, cmd):
                    self.cmds.append(cmd)

                def _execute_floorplan_tcl(self, run_fp_tcl):
                    return BackendWidget._execute_floorplan_tcl(self, run_fp_tcl)

            parent = DummyBackend()
            dlg = InteractiveFloorplannerWidget({"project_path": tmp, "top_module": "top"}, None, None)
            dlg.parent = lambda: parent
            dlg.sp_die_w.setValue(720.0)
            dlg.sp_die_h.setValue(720.0)
            dlg.init_floorplan()
            accepted = []
            dlg.accept = lambda: accepted.append(True)

            commit_btns = [b for b in dlg.findChildren(QPushButton) if "Commit Floorplan" in b.text()]
            self.assertEqual(len(commit_btns), 1)
            self.assertTrue(commit_btns[0].isEnabled())
            commit_btns[0].click()

            self.assertEqual(len(parent.cmds), 1)
            cmd = parent.cmds[0]
            self.assertIn("log_begin", cmd)
            self.assertIn("run_init.tcl", cmd)
            self.assertIn("run_floorplan.tcl", cmd)
            self.assertIn("top_floorplan.def", cmd)
            self.assertIn("floorplan.odb", cmd)
            self.assertIn("SILIS_FLOORPLAN_DONE", cmd)
            with open(os.path.join(tmp, "run_floorplan.tcl"), "r", encoding="utf-8") as f:
                self.assertIn("0 0 720.0 720.0", f.read())
            self.assertTrue(os.path.isfile(os.path.join(tmp, ".silis_fp_session.json")))
            self.assertEqual(accepted, [True])

    def test_execute_floorplan_tcl_generates_init_pdk_when_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "results"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "reports"), exist_ok=True)
            fp_tcl = os.path.join(tmp, "run_floorplan.tcl")
            with open(fp_tcl, "w", encoding="utf-8") as f:
                f.write("# fp\n")

            class DummyIde:
                def get_context(self):
                    return ("proj", "top")

                def get_proj_root(self, _name):
                    return tmp

            class DummyBackend:
                def __init__(self):
                    self.ide = DummyIde()
                    self.cmds = []
                    self.init_called = []

                def run_flow_step(self, step_name, bypass_prompt=False):
                    self.init_called.append((step_name, bypass_prompt, getattr(self, "_generate_init_only", False)))
                    with open(os.path.join(tmp, "init_pdk.tcl"), "w", encoding="utf-8") as f:
                        f.write("# generated init_pdk\n")

                def send_command_internal(self, cmd):
                    self.cmds.append(cmd)

            bw = DummyBackend()
            BackendWidget._execute_floorplan_tcl(bw, fp_tcl)
            self.assertEqual(bw.init_called, [("Init", True, True)])
            self.assertEqual(len(bw.cmds), 1)
            self.assertIn("init_pdk.tcl", bw.cmds[0])
            self.assertIn("ord::get_db_chip", bw.cmds[0])


if __name__ == "__main__":
    unittest.main()
