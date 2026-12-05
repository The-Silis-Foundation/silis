import argparse
import os
import tempfile
import unittest

os.environ.setdefault("SILIS_HEADLESS_TEST", "1")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QRectF
from PyQt6.QtWidgets import QApplication
from sdk.project import Project
from sdk.pipeline import Pipeline
from cli.flow import register_flow_parity_args, build_flow_config_from_args
from backendflow.floorplanner.floorplanner import InteractiveFloorplannerWidget


class Test4SurfaceParity(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls._orig_cwd = os.getcwd()

    def setUp(self):
        os.chdir(self._orig_cwd)

    def tearDown(self):
        os.chdir(self._orig_cwd)

    def test_4surface_parity_sdk_mcp_cli_gui(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "silis.silisproj"), "w") as f:
                f.write('{"name": "top_4s", "top_module": "top_4s", "pdk": "sky130"}\n')
            proj = Project(tmp)
            proj.pdk = "sky130"
            proj.top_module = "top_4s"

            # 1. SDK
            pipe_sdk = Pipeline(proj)
            # 3. GUI
            fp = InteractiveFloorplannerWidget()
            fp.sdk_project = proj
            fp.floorplan_initialized = True
            fp.die_rect = QRectF(0, 0, 2400, 2400)
            fp.core_rect = QRectF(20, 20, 2360, 2360)
            tcl_gui = fp.generate_floorplan_tcl(apply=False)
            tcl_sdk = pipe_sdk.load_fps_session(fp._serialize_session_state()).render_fps_tcl()
            self.assertEqual(tcl_sdk, tcl_gui)

            # 2. CLI
            parser = register_flow_parity_args(argparse.ArgumentParser())
            args = parser.parse_args([
                "--pdn-macro-mode", "block_over_macros",
                "--pdn-obstruct-layers", "met5",
                "--switch-topology", "perimeter_ring",
                "--switch-control", "DAISY",
                "--switch-feeder-mode", "shortest_ring_only",
                "--route-layers", "met1,met4",
                "--route-adj", "met1=0.5,met2=0.3",
                "--clock-ndr", "2W2S",
                "--clock-layers", "met3,met5",
            ])
            cli_cfg = build_flow_config_from_args(args, pdk_name="sky130")
            self.assertEqual(cli_cfg["pdn"]["macro_pdn"]["mode"], "block_over_macros")
            self.assertEqual(cli_cfg["power_switches"]["topology"], "perimeter_ring")
            self.assertEqual(cli_cfg["stages"]["bottom_layer"], "met1")
            self.assertEqual(cli_cfg["stages"]["top_layer"], "met4")

            # 4. MCP
            pipe_mcp = Pipeline(proj).load_fps_session(fp._serialize_session_state())
            tcl_mcp = pipe_mcp.render_fps_tcl()
            self.assertEqual(tcl_sdk, tcl_mcp)

    def test_multipdk_pdn_and_mcp_pdk_tools_parity(self):
        from mcp.registry import SilisMCPContext
        from pdkmanagers.pdk.manager import SSAForge
        for pdk in ("sky130A", "gf180mcuD", "asap7"):
            with tempfile.TemporaryDirectory() as tmp:
                try:
                    with open(os.path.join(tmp, "silis.silisproj"), "w") as f:
                        f.write(f'{{"name": "counter8", "top_module": "counter8", "pdk": "{pdk}"}}\n')
                    proj = Project(tmp)
                    proj.pdk = pdk
                    proj.top_module = "counter8"

                    # SDK vs FPS GUI
                    fp = InteractiveFloorplannerWidget(
                        project_config={
                            "project_file": os.path.join(tmp, "silis.silisproj"),
                            "pdk": pdk,
                            "top_module": "counter8",
                        }
                    )
                    fp.sdk_project = proj
                    fp.floorplan_initialized = True
                    fp.die_rect = QRectF(0, 0, 240, 240)
                    fp.core_rect = QRectF(20, 20, 200, 200)
                    tcl_gui = fp.generate_floorplan_tcl(apply=False)

                    pipe_sdk = Pipeline(proj)
                    if not SSAForge.has_capability("padring", pdk):
                        pipe_sdk.spec_iopins(mode="block")
                    pipe_sdk.spec_pdn()
                    tcl_sdk = pipe_sdk.render_fps_tcl()

                    # MCP pdn_configure with zero args (all defaults None -> resolves from SSAForge)
                    reg = SilisMCPContext()
                    reg._project = proj
                    reg._pipeline = Pipeline(proj)
                    if not SSAForge.has_capability("padring", pdk):
                        reg._pipeline.spec_iopins(mode="block")
                    res_pdn = reg._t_pdn_configure({})
                    self.assertTrue(res_pdn.get("ok"))
                    tcl_mcp = reg._pipeline.render_fps_tcl()
                    self.assertEqual(tcl_sdk, tcl_mcp)

                    pdn_def = SSAForge.get_pdn_defaults(pdk)
                    self.assertIn(f"-spacings {{{pdn_def['ring_spacing']} {pdn_def['ring_spacing']}}}", tcl_gui)
                    self.assertIn(f"-spacings {{{pdn_def['ring_spacing']} {pdn_def['ring_spacing']}}}", tcl_mcp)
                finally:
                    os.chdir(self._orig_cwd)

        reg = SilisMCPContext()
        repo_cfg = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "silis-pdk-configs"))
        old_repo = os.environ.get("SILIS_PDK_CONFIG_REPO")
        try:
            os.environ["SILIS_PDK_CONFIG_REPO"] = repo_cfg
            r_list = reg._t_pdk_list({"remote": True})
            self.assertTrue(r_list.get("ok"))
            self.assertIn("asap7", r_list.get("pdks", {}))
            r_ver = reg._t_pdk_verify({"pdk_name": "asap7"})
            self.assertTrue(r_ver.get("ok"))
            self.assertEqual(r_ver.get("status"), "VERIFIED")
        finally:
            if old_repo is None:
                os.environ.pop("SILIS_PDK_CONFIG_REPO", None)
            else:
                os.environ["SILIS_PDK_CONFIG_REPO"] = old_repo


if __name__ == "__main__":
    unittest.main()
