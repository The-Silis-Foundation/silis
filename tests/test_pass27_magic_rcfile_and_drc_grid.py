import os
import queue
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


class _FakeSignal:
    def connect(self, fn):
        pass


class _FakeWorker:
    def __init__(self, fn):
        self.fn = fn
        self.finished_signal = _FakeSignal()

    def start(self):
        self.fn()


class TestPass27MagicRcfileAndDrcGrid(unittest.TestCase):
    def test_sky130_gds_and_drc_use_rcfile_and_set_pdk_root_and_grid_guard(self):
        from core.backendflow.flow.backendflow import BackendWidget

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "results").mkdir()
            (root / "reports").mkdir()
            pdk_dir = root / "pdks" / "sky130A"
            magic_dir = pdk_dir / "libs.tech" / "magic"
            magic_dir.mkdir(parents=True)
            tech_file = magic_dir / "sky130A.tech"
            tech_file.write_text("tech sky130A\n")
            rc_file = magic_dir / "sky130A.magicrc"
            rc_file.write_text("scalegrid 1 2\n")
            tlef = pdk_dir / "tech.tlef"
            tlef.write_text("VERSION 5.8 ;\n")
            lef = pdk_dir / "std.lef"
            lef.write_text("VERSION 5.8 ;\n")
            gds = pdk_dir / "std.gds"
            gds.write_bytes(b"GDS" * 200)
            def_p = root / "results" / "temp.def"
            def_p.write_text("VERSION 5.8 ;\nDESIGN counter8 ;\nEND DESIGN\n")
            out_gds = root / "results" / "design.gds"
            out_gds.write_bytes(b"GDS" * 200)

            bw = BackendWidget.__new__(BackendWidget)
            bw.ide = SimpleNamespace(queue=queue.Queue())
            bw.term_log = SimpleNamespace(append=lambda m: None)
            bw.start_spinner = lambda: None
            bw.stop_spinner = lambda: None
            bw.active_pdk = {
                "name": "sky130A",
                "root": str(pdk_dir),
                "gds": str(gds),
                "tech": str(tech_file),
                "tlef": str(tlef),
                "lef": str(lef),
            }
            bw._resolve_magic_bin = lambda: ("/usr/bin/magic", {})
            bw._get_active_pdk_ssa_paths = lambda: ("sky130A", {"pdk_root": str(pdk_dir), "extra_lefs": [], "gds_files": []})
            bw._get_io_lefs = lambda: []
            bw._get_io_gds = lambda: []
            bw._get_macro_files = lambda kind: []

            merge_call = {}
            def _fake_subproc_run(cmd, **kwargs):
                merge_call["cmd"] = cmd
                merge_call["env"] = kwargs.get("env", {})
                return SimpleNamespace(returncode=0, stdout="ok\n", stderr="")

            with patch("core.backendflow.flow.backendflow.FlowWorker", _FakeWorker), \
                 patch("core.backendflow.flow.backendflow.SSAForge.get_site_config", return_value={"name": "unithd"}), \
                 patch("core.backendflow.flow.backendflow.subprocess.run", side_effect=_fake_subproc_run):
                bw.trigger_magic_merge(str(root), str(def_p))

            self.assertIn("-rcfile", merge_call["cmd"])
            self.assertIn(str(rc_file), merge_call["cmd"])
            self.assertNotIn("-T", merge_call["cmd"])
            self.assertEqual(merge_call["env"].get("PDK_ROOT"), str(root / "pdks"))

            merge_tcl = (root / "merge_magic.tcl").read_text()
            self.assertIn("scalegrid 1 2", merge_tcl)
            self.assertIn("cif istyle sky130(vendor)", merge_tcl)

            drc_call = {}
            class _FakePopen:
                def __init__(self, cmd, **kwargs):
                    drc_call["cmd"] = cmd
                    drc_call["env"] = kwargs.get("env", {})
                    self.stdout = iter(["SILIS_DRC_VIOLATIONS: 0\n"])

                def wait(self):
                    return 0

            with patch("core.backendflow.flow.backendflow.FlowWorker", _FakeWorker), \
                 patch("core.backendflow.flow.backendflow.subprocess.Popen", _FakePopen):
                bw.trigger_magic_drc(str(root), str(out_gds))

            self.assertIn("-rcfile", drc_call["cmd"])
            self.assertIn(str(rc_file), drc_call["cmd"])
            run_drc_tcl = (root / "run_drc.tcl").read_text()
            self.assertIn("instance list children", run_drc_tcl)
            self.assertNotIn("cellname list children", run_drc_tcl)

    def test_non_sky130_without_magicrc_falls_back_to_dash_t_and_no_sky130_istyle(self):
        from core.backendflow.flow.backendflow import BackendWidget

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "results").mkdir()
            (root / "reports").mkdir()
            pdk_dir = root / "gf180mcuD"
            pdk_dir.mkdir()
            tech_file = pdk_dir / "gf180mcuD.tech"
            tech_file.write_text("tech gf180mcuD\n")
            tlef = pdk_dir / "tech.tlef"
            tlef.write_text("VERSION 5.8 ;\n")
            lef = pdk_dir / "std.lef"
            lef.write_text("VERSION 5.8 ;\n")
            gds = pdk_dir / "std.gds"
            gds.write_bytes(b"GDS" * 200)
            def_p = root / "results" / "temp.def"
            def_p.write_text("VERSION 5.8 ;\nDESIGN top ;\nEND DESIGN\n")

            bw = BackendWidget.__new__(BackendWidget)
            bw.ide = SimpleNamespace(queue=queue.Queue())
            bw.term_log = SimpleNamespace(append=lambda m: None)
            bw.start_spinner = lambda: None
            bw.stop_spinner = lambda: None
            bw.active_pdk = {
                "name": "gf180mcuD",
                "root": str(pdk_dir),
                "gds": str(gds),
                "tech": str(tech_file),
                "tlef": str(tlef),
                "lef": str(lef),
            }
            bw._resolve_magic_bin = lambda: ("/usr/bin/magic", {})
            bw._get_active_pdk_ssa_paths = lambda: ("gf180mcuD", {"pdk_root": str(pdk_dir), "extra_lefs": [], "gds_files": []})
            bw._get_io_lefs = lambda: []
            bw._get_io_gds = lambda: []
            bw._get_macro_files = lambda kind: []

            merge_call = {}
            def _fake_subproc_run(cmd, **kwargs):
                merge_call["cmd"] = cmd
                return SimpleNamespace(returncode=0, stdout="ok\n", stderr="")

            with patch("core.backendflow.flow.backendflow.FlowWorker", _FakeWorker), \
                 patch("core.backendflow.flow.backendflow.SSAForge.get_site_config", return_value={"name": "gf180mcu_fd_sc_mcu7t5v0__endcap"}), \
                 patch("core.backendflow.flow.backendflow.subprocess.run", side_effect=_fake_subproc_run):
                bw.trigger_magic_merge(str(root), str(def_p))

            self.assertIn("-T", merge_call["cmd"])
            self.assertIn(str(tech_file), merge_call["cmd"])
            self.assertNotIn("-rcfile", merge_call["cmd"])
            merge_tcl = (root / "merge_magic.tcl").read_text()
            self.assertNotIn("sky130(vendor)", merge_tcl)


if __name__ == "__main__":
    unittest.main()
