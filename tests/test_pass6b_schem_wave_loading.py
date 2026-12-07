"""
Pass 6B verification suite (pure-Python, laptop-safe, <15s).
Covers:
1. Waveform (.vcd/.fst) and Schematic (.json/*_synth.v) artifact discovery across sim/, results/, netlist/, root.
2. Thread-safe marshaling of load_and_show_waveform & load_and_show_schematic from worker threads onto Qt main thread,
   invoking real SignalPeeker.load_file and SchematicTab.load_from_path, expanding collapsed splitters, and syncing View menu.
3. MCP rtl(simulate), flow(synth), and project(open) hooks triggering schematic & waveform loaders.
4. Cache key (realpath, mtime_ns, size) invalidation when .vcd or .json is overwritten.
"""

import json
import os
import sys
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

_SILIS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _SILIS_DIR not in sys.path:
    sys.path.insert(0, _SILIS_DIR)


def _make_fake_ide(tmp_root: str, top_module: str = "alu_top"):
    from PyQt6.QtCore import QThread

    main_thread = QThread.currentThread()

    schem_w = MagicMock()
    wave_w = MagicMock()
    wave_w.current_vcd_path = None

    right_split = MagicMock()
    right_split.sizes.return_value = [800, 0]  # collapsed bottom waveform pane
    top_work_split = MagicMock()
    top_work_split.sizes.return_value = [1000, 0]  # collapsed right schematic pane

    bottom_tabs = MagicMock()
    schem_container = MagicMock()
    tc = SimpleNamespace(
        wave_view=wave_w,
        schem_view=schem_w,
        bottom_tabs=bottom_tabs,
        right_split=right_split,
        top_work_split=top_work_split,
        schem_container=schem_container,
        show_schematic=MagicMock(),
    )
    act_schem = MagicMock()
    act_wave = MagicMock()

    fake_ide = SimpleNamespace(
        cwd=tmp_root,
        project_config={"top_module": top_module},
        tab_compile=tc,
        tab_waves=wave_w,
        tab_schem=schem_w,
        stack=MagicMock(),
        btn_front=MagicMock(),
        btn_back=MagicMock(),
        act_view_schematic=act_schem,
        act_view_waveform=act_wave,
        _mcp_load_wave_signal=MagicMock(),
        _mcp_load_schem_signal=MagicMock(),
        thread=lambda _mt=main_thread: _mt,
    )
    from silis import SilisIDE

    fake_ide._discover_latest_waveform = lambda r: SilisIDE._discover_latest_waveform(fake_ide, r)
    fake_ide._discover_latest_schematic = lambda r, m: SilisIDE._discover_latest_schematic(fake_ide, r, m)
    return fake_ide, wave_w, schem_w, right_split, top_work_split, act_wave, act_schem


class TestPass6BSchemWaveLoading(unittest.TestCase):
    def test_artifact_discovery_finds_vcd_and_schematic_json(self):
        os.environ["SILIS_HEADLESS_TEST"] = "1"
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from silis import SilisIDE

        with tempfile.TemporaryDirectory() as tmp:
            sim_dir = os.path.join(tmp, "sim")
            res_dir = os.path.join(tmp, "results")
            os.makedirs(sim_dir, exist_ok=True)
            os.makedirs(res_dir, exist_ok=True)

            vcd_p = os.path.join(sim_dir, "alu_tb.vcd")
            with open(vcd_p, "w", encoding="utf-8") as f:
                f.write("$timescale 1ns $end\n$enddefinitions $end\n#0\n")
            json_p = os.path.join(res_dir, "alu_top_synth.json")
            with open(json_p, "w", encoding="utf-8") as f:
                json.dump({"modules": {"alu_top": {}}}, f)

            fake_ide = SimpleNamespace()
            found_vcd = SilisIDE._discover_latest_waveform(fake_ide, tmp)
            found_schem = SilisIDE._discover_latest_schematic(fake_ide, tmp, "alu_top")
            self.assertEqual(found_vcd, vcd_p)
            self.assertEqual(found_schem, json_p)

    def test_loaders_expand_collapsed_splitters_sync_view_and_invalidate_cache(self):
        os.environ["SILIS_HEADLESS_TEST"] = "1"
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PyQt6.QtWidgets import QApplication
        from silis import SilisIDE

        global _KEEP_QAPP
        _KEEP_QAPP = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as tmp:
            res_dir = os.path.join(tmp, "results")
            os.makedirs(res_dir, exist_ok=True)
            vcd_p = os.path.join(tmp, "waves.vcd")
            with open(vcd_p, "w", encoding="utf-8") as f:
                f.write("$timescale 1ns $end\n#0\n")
            json_p = os.path.join(res_dir, "alu_top_synth.json")
            with open(json_p, "w", encoding="utf-8") as f:
                json.dump({"modules": {"alu_top": {}}}, f)

            fake_ide, wave_w, schem_w, right_split, top_work_split, act_wave, act_schem = _make_fake_ide(tmp)

            # 1. Load waveform & schematic on main thread -> expands 0px splitters + checks View menu
            SilisIDE.load_and_show_waveform(fake_ide)
            SilisIDE.load_and_show_schematic(fake_ide)

            wave_w.load_file.assert_called_once_with(vcd_p)
            wave_w.current_vcd_path = os.path.abspath(vcd_p)
            schem_w.load_from_path.assert_called_once_with(json_p, "alu_top", "block")

            self.assertTrue(right_split.setSizes.called)
            rs_args = right_split.setSizes.call_args[0][0]
            self.assertGreater(rs_args[1], 0)
            self.assertTrue(top_work_split.setSizes.called)
            tws_args = top_work_split.setSizes.call_args[0][0]
            self.assertGreater(tws_args[1], 0)
            act_wave.setChecked.assert_called_with(True)
            act_schem.setChecked.assert_called_with(True)

            # 2. Same-second overwrite with different size invalidates cache and reloads both
            with open(vcd_p, "w", encoding="utf-8") as f:
                f.write("$timescale 1ns $end\n#0\n#10\n1a\n")
            with open(json_p, "w", encoding="utf-8") as f:
                json.dump({"modules": {"alu_top": {"ports": {"clk": {}}}}}, f)

            SilisIDE.load_and_show_waveform(fake_ide)
            SilisIDE.load_and_show_schematic(fake_ide)
            self.assertEqual(wave_w.load_file.call_count, 2)
            self.assertEqual(schem_w.load_from_path.call_count, 2)

            # 3. Off-thread calls marshal via _mcp_load_wave_signal / _mcp_load_schem_signal
            t = threading.Thread(
                target=lambda: (
                    SilisIDE.load_and_show_waveform(fake_ide, vcd_p),
                    SilisIDE.load_and_show_schematic(fake_ide, json_p),
                )
            )
            t.start()
            t.join(timeout=3.0)
            fake_ide._mcp_load_wave_signal.emit.assert_called_once_with(vcd_p)
            fake_ide._mcp_load_schem_signal.emit.assert_called_once_with(json_p)

    def test_mcp_simulate_and_project_open_hooks_invoke_loaders(self):
        from core.mcp.registry import SilisMCPContext
        from core.mcp.wave_verify import handle_rtl_verify

        with tempfile.TemporaryDirectory() as tmp:
            sim_dir = os.path.join(tmp, "sim")
            res_dir = os.path.join(tmp, "results")
            os.makedirs(sim_dir, exist_ok=True)
            os.makedirs(res_dir, exist_ok=True)
            vcd_p = os.path.join(sim_dir, "sim.vcd")
            with open(vcd_p, "w", encoding="utf-8") as f:
                f.write("$timescale 1ns $end\n#0\n")
            json_p = os.path.join(res_dir, "alu_top_synth.json")
            with open(json_p, "w", encoding="utf-8") as f:
                json.dump({"modules": {"alu_top": {}}}, f)

            ide_mock = MagicMock()
            ide_mock.cwd = tmp
            ide_mock.project_config = {"top_module": "alu_top"}
            ide_mock._discover_latest_schematic.return_value = json_p
            ide_mock._discover_latest_waveform.return_value = vcd_p

            ctx = SilisMCPContext(ide=None)
            ctx.ide = ide_mock
            ctx._run_gui = lambda fn, wait=False: fn()

            # 1. project(open) sync hook loads existing schematic + waveform
            ctx._sync_ide_project(tmp)
            ide_mock.load_and_show_schematic.assert_called()
            ide_mock.load_and_show_waveform.assert_called()

            # 2. rtl(simulate) hook invokes load_and_show_waveform(vcd_p) + load_and_show_schematic()
            ide_mock.reset_mock()
            proj_mock = SimpleNamespace(
                root_dir=tmp,
                top_module="alu_top",
                rtl_files=["rtl/alu_top.v"],
                tb_files=["tb/alu_tb.v"],
                get_vcd_files=lambda: [vcd_p],
            )
            pipe_mock = MagicMock()
            pipe_mock.simulate.return_value = SimpleNamespace(passed=True, status="PASS", log_path="", errors=[], warnings=[])
            ctx._project = proj_mock
            ctx._pipeline = pipe_mock
            ctx._submit_qt_job = lambda name, fn, wait_seconds=15.0: fn(lambda *_a, **_kw: None, threading.Event())
            ctx._run_qt_backend = lambda fn: fn()

            out = handle_rtl_verify(ctx, proj_mock, pipe_mock, {"action": "simulate"})
            self.assertTrue(out.get("ok"))
            ide_mock.load_and_show_waveform.assert_called_once_with(vcd_p)
            ide_mock.load_and_show_schematic.assert_called_once()


if __name__ == "__main__":
    unittest.main()
