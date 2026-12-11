import queue
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


class TestPass29OpenstaSdcAndExitFixes(unittest.TestCase):
    def test_sdc_builder_emits_all_inputs_no_clocks_and_all_outputs(self):
        from core.sdk.sdc import SDCBuilder

        sdc = SDCBuilder("uart_top")
        sdc.create_clock("clk", period=10.0, pin="clk")
        sdc.inputs(2.0, "[all_inputs]")
        sdc.outputs(2.0, "[all_outputs]")
        sdc.inputs(1.2, "rx_i")
        txt = sdc.to_string()

        self.assertNotIn("remove_from_collection", txt)
        self.assertNotIn("[get_ports {[all_inputs]}]", txt)
        self.assertNotIn("[get_ports {[all_outputs]}]", txt)
        self.assertIn("set_input_delay -max 2.000 -clock [get_clocks clk] [all_inputs -no_clocks]", txt)
        self.assertIn("set_output_delay -max 2.000 -clock [get_clocks clk] [all_outputs]", txt)
        self.assertIn("set_input_delay -max 1.200 -clock [get_clocks clk] [get_ports {rx_i}]", txt)

    def test_standalone_sta_runner_uses_exit_no_init_and_devnull_and_surfaces_errors(self):
        from core.synthesisscripts.ssa_synth import build_sta_cmd, run_sta_subprocess

        cmd = build_sta_cmd("/usr/local/bin/sta", "sta.tcl")
        self.assertEqual(cmd, ["/usr/local/bin/sta", "-no_init", "-exit", "sta.tcl"])

        with tempfile.TemporaryDirectory() as td:
            q = queue.Queue()
            seen = {}

            class _FakeProc:
                def __init__(self, c, **kw):
                    seen["cmd"] = c
                    seen["stdin"] = kw.get("stdin")
                    seen["cwd"] = kw.get("cwd")
                    import io as _io
                    self.stdout = _io.StringIO("Error: sta.tcl line 4, invalid port\n")
                    self.returncode = 1

                def wait(self):
                    return 1

            with patch("subprocess.Popen", side_effect=lambda c, **kw: _FakeProc(c, **kw)):
                with self.assertRaises(RuntimeError) as ctx:
                    run_sta_subprocess("/usr/local/bin/sta", td, "sta.tcl", queue_obj=q, timeout_s=5.0)

            self.assertEqual(seen["cmd"], ["/usr/local/bin/sta", "-no_init", "-exit", "sta.tcl"])
            self.assertEqual(seen["stdin"], subprocess.DEVNULL)
            self.assertIn("Error: sta.tcl line 4, invalid port", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
