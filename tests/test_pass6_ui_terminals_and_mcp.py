"""
Pass 6 verification suite (pure-Python, laptop-safe, <15s).
Covers:
1. Non-blocking MCP read/status tools (flow status/list_jobs, project list) & SSE keepalive <= 10s & split-chunk SILIS_FLOORPLAN_DONE fix.
2. refresh_layout_viewers() refreshing fast_peeker + layer_panel (deferred pending reload + same-second size-change cache invalidation).
3. launch_native_gui() & launch_magic_gui() resolving floorplan.def/*.odb/*.gds without temp.def + clear diagnostics.
4. TerminalWidget.cpp QEvent::ShortcutOverride + single canonical terminal_engine .so import.
5. fps(inspect) hydrating target_util from floorplan/fps_spec.json on a freshly opened Pipeline.
"""

import json
import os
import re
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

_SILIS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _SILIS_DIR not in sys.path:
    sys.path.insert(0, _SILIS_DIR)


def _make_real_project(root: str, top_module: str = "alu_top"):
    from core.sdk.project import Project

    for d in ("rtl", "tb", "constr", "floorplan", "results", "reports", "scripts"):
        os.makedirs(os.path.join(root, d), exist_ok=True)
    with open(os.path.join(root, "pass6_test.silisproj"), "w", encoding="utf-8") as f:
        json.dump(
            {
                "name": "pass6_test",
                "top_module": top_module,
                "pdk": "sky130A",
                "rtl_files": [],
                "tb_files": [],
                "sdc_files": [],
                "macros": [],
            },
            f,
        )
    return Project.load(root)


class TestPass6NonBlockingMCPAndKeepalive(unittest.TestCase):
    def test_status_list_jobs_and_project_list_never_call_dispatcher(self):
        from core.mcp.registry import SilisMCPContext

        with tempfile.TemporaryDirectory() as tmp:
            proj = _make_real_project(tmp)
            ctx = SilisMCPContext(ide=None)
            ctx._project = proj
            ctx._pipeline = MagicMock()
            with patch.object(ctx._dispatcher, "call", side_effect=AssertionError("Must not block on Qt dispatcher!")), \
                 patch.object(ctx.jobs, "get_status", return_value={"job_id": "j1", "status": "RUNNING"}):
                st_out = ctx._c_flow({"action": "status", "job_id": "j1"})
                jobs_out = ctx._c_flow({"action": "list_jobs"})
                plist_out = ctx._c_project({"action": "list"})
            self.assertTrue(st_out.get("ok"))
            self.assertTrue(jobs_out.get("ok"))
            self.assertTrue(plist_out.get("ok"))

    def test_sse_keepalive_interval_le_10s(self):
        proto_path = os.path.join(_SILIS_DIR, "core", "mcp", "protocol.py")
        with open(proto_path, "r", encoding="utf-8") as f:
            txt = f.read()
        m = re.search(r"session\.events\.get\(timeout=([0-9.]+)\)", txt)
        self.assertIsNotNone(m)
        self.assertLessEqual(float(m.group(1)), 10.0)


class TestPass6LayoutViewerRefresh(unittest.TestCase):
    def test_refresh_layout_viewers_and_deferred_layer_flush(self):
        os.environ["SILIS_HEADLESS_TEST"] = "1"
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from silis import SilisIDE
        from core.backendflow.flow.backendflow import BackendWidget

        with tempfile.TemporaryDirectory() as tmp:
            res_dir = os.path.join(tmp, "results")
            os.makedirs(res_dir, exist_ok=True)
            fp_def = os.path.join(res_dir, "floorplan.def")
            with open(fp_def, "w", encoding="utf-8") as f:
                f.write("DESIGN alu_top ;\nEND DESIGN\n")

            bw = SimpleNamespace(
                fast_peeker=MagicMock(),
                layer_panel=MagicMock(),
                sidebar_stack=MagicMock(),
                viz_stack=MagicMock(),
                update_layer_view=MagicMock(),
                update_view=MagicMock(),
            )
            bw.layer_panel.isVisible.return_value = False

            fake_ide = SimpleNamespace(
                cwd=tmp,
                project_config={"top_module": "alu_top"},
                backend_widget=bw,
            )

            # First refresh: fast_peeker loads immediately; layer_panel is hidden -> deferred
            SilisIDE.refresh_layout_viewers(fake_ide)
            bw.fast_peeker.load_def_file.assert_called_once_with(fp_def)
            bw.layer_panel.load_def_async.assert_not_called()
            self.assertIsNotNone(getattr(bw, "_pending_layer_def", None))

            # Same-second size-change invalidates cache and reloads fast_peeker
            with open(fp_def, "w", encoding="utf-8") as f:
                f.write("DESIGN alu_top ;\nUNITS DISTANCE MICRONS 1000 ;\nEND DESIGN\n")
            SilisIDE.refresh_layout_viewers(fake_ide)
            self.assertEqual(bw.fast_peeker.load_def_file.call_count, 2)

            # Switching to Layer Viewer flushes _pending_layer_def immediately
            bw.ide = fake_ide
            BackendWidget.set_viewer_mode(bw, "layer")
            bw.layer_panel.load_def_async.assert_called_once_with(fp_def)
            self.assertIsNone(bw._pending_layer_def)


class TestPass6OpenROADAndMagicButtons(unittest.TestCase):
    def test_launch_native_gui_and_magic_gui_without_temp_def(self):
        from core.backendflow.flow.backendflow import BackendWidget

        with tempfile.TemporaryDirectory() as tmp:
            res_dir = os.path.join(tmp, "results")
            os.makedirs(res_dir, exist_ok=True)
            fp_def = os.path.join(res_dir, "floorplan.def")
            with open(fp_def, "w", encoding="utf-8") as f:
                f.write("DESIGN alu_top ;\nEND DESIGN\n")

            logs = []
            bw = SimpleNamespace(
                active_pdk=None,
                ide=SimpleNamespace(
                    get_proj_root=lambda _n: tmp,
                    get_context=lambda: ("pass6_test", "alu_top"),
                ),
                term_log=MagicMock(),
                _get_macro_files=lambda _k: [],
                _resolve_magic_bin=lambda: ("/usr/bin/magic", os.environ.copy()),
            )
            bw.append_output = lambda msg: logs.append(str(msg))

            # OpenROAD button finds floorplan.def even when results/temp.def does not exist
            with patch("shutil.which", return_value="/usr/bin/openroad"), patch("subprocess.Popen") as mock_popen:
                BackendWidget.launch_native_gui(bw)
                self.assertTrue(mock_popen.called)
                cmd = mock_popen.call_args[0][0]
                self.assertEqual(cmd[1], "-gui")
                self.assertTrue(os.path.isfile(cmd[2]))
                with open(cmd[2], "r", encoding="utf-8") as f:
                    self.assertIn("floorplan.def", f.read())

            # Magic button falls back to floorplan.def when no .gds exists
            with patch("subprocess.Popen") as mock_popen:
                BackendWidget.launch_magic_gui(bw)
                self.assertTrue(mock_popen.called)
                m_cmd = mock_popen.call_args[0][0]
                self.assertTrue(m_cmd[-1].endswith("_magic_gui_launch.tcl"))
                self.assertTrue(any("DEF fallback" in ln for ln in logs))

            # Missing binary logs clear diagnostic
            logs.clear()
            with patch("shutil.which", return_value=None), patch("os.path.isfile", return_value=False):
                BackendWidget.launch_native_gui(bw)
                self.assertTrue(any("OpenROAD binary not found" in ln for ln in logs))


class TestPass6TerminalShortcutOverrideAndCanonicalSo(unittest.TestCase):
    def test_cpp_shortcut_override_and_single_so_import(self):
        cpp_path = os.path.join(_SILIS_DIR, "core", "terminal", "TerminalWidget.cpp")
        with open(cpp_path, "r", encoding="utf-8") as f:
            cpp = f.read()
        self.assertIn("TerminalWidget::event(QEvent* e)", cpp)
        self.assertIn("QEvent::ShortcutOverride", cpp)

        term_dir = os.path.join(_SILIS_DIR, "core", "terminal")
        build_dir = os.path.join(term_dir, "build")
        if build_dir not in sys.path:
            sys.path.insert(0, build_dir)
        import hashlib
        import PyQt6.QtDBus  # noqa: F401
        import terminal_engine

        self.assertTrue(hasattr(terminal_engine, "TerminalWidgetCore"))
        build_sos = [fn for fn in os.listdir(build_dir) if fn.startswith("terminal_engine") and fn.endswith(".so")]
        self.assertTrue(build_sos)
        build_so_path = os.path.join(build_dir, build_sos[0])
        with open(build_so_path, "rb") as f1, open(terminal_engine.__file__, "rb") as f2:
            self.assertEqual(hashlib.sha256(f1.read()).hexdigest(), hashlib.sha256(f2.read()).hexdigest())


class TestPass6FpsTargetUtilHydration(unittest.TestCase):
    def test_fps_inspect_hydrates_target_util_on_fresh_pipeline(self):
        from core.mcp.fps_tool import handle_fps
        from core.sdk.pipeline import Pipeline

        orig_cwd = os.getcwd()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                proj = _make_real_project(tmp)
                pipe1 = Pipeline(proj)
                handle_fps(
                    MagicMock(),
                    proj,
                    pipe1,
                    {
                        "action": "declare",
                        "section": "floorplan",
                        "spec": {
                            "die_area": [0.0, 0.0, 400.0, 400.0],
                            "core_margin": 15.0,
                            "target_util": 0.48,
                        },
                    },
                )

                # Simulate freshly opened project / Pipeline
                proj2 = _make_real_project(tmp)
                pipe2 = Pipeline(proj2)
                insp = handle_fps(MagicMock(), proj2, pipe2, {"action": "inspect", "section": "floorplan"})
                self.assertAlmostEqual(insp["config"]["target_util"], 0.48)
        finally:
            os.chdir(orig_cwd)


if __name__ == "__main__":
    unittest.main()
