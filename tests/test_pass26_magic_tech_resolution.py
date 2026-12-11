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


class TestPass26MagicTechResolution(unittest.TestCase):
    def test_libs_tech_directory_resolves_to_magic_tech_file_in_trigger_magic_merge(self):
        from core.backendflow.flow.backendflow import BackendWidget
        from core.pdkmanagers.pdk.manager import SSAForge

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "results").mkdir()
            (root / "reports").mkdir()
            pdk_dir = root / "sky130A"
            magic_dir = pdk_dir / "libs.tech" / "magic"
            magic_dir.mkdir(parents=True)
            tech_file = magic_dir / "sky130A.tech"
            tech_file.write_text("tech sky130A\n")
            tlef = pdk_dir / "tech.tlef"
            tlef.write_text("VERSION 5.8 ;\n")
            lef = pdk_dir / "std.lef"
            lef.write_text("VERSION 5.8 ;\n")
            gds = pdk_dir / "std.gds"
            gds.write_bytes(b"GDS" * 200)
            def_p = root / "results" / "temp.def"
            def_p.write_text("VERSION 5.8 ;\nDESIGN counter8 ;\nEND DESIGN\n")

            # Direct helper check
            resolved = SSAForge.resolve_magic_tech_file(str(pdk_dir / "libs.tech"), pdk_name="sky130A")
            self.assertEqual(resolved, str(tech_file))

            class _FakeSignal:
                def connect(self, fn):
                    pass

            class _FakeWorker:
                def __init__(self, fn):
                    self.fn = fn
                    self.finished_signal = _FakeSignal()

                def start(self):
                    self.fn()

            bw = BackendWidget.__new__(BackendWidget)
            bw.ide = SimpleNamespace(queue=queue.Queue())
            bw.term_log = SimpleNamespace(append=lambda m: None)
            bw.start_spinner = lambda: None
            bw.stop_spinner = lambda: None
            # Buggy case: active_pdk["tech"] is the libs.tech directory instead of the .tech file
            bw.active_pdk = {
                "gds": str(gds),
                "tech": str(pdk_dir / "libs.tech"),
                "tlef": str(tlef),
                "lef": str(lef),
            }
            bw._resolve_magic_bin = lambda: ("/usr/bin/magic", {})
            bw._get_active_pdk_ssa_paths = lambda: ("sky130A", {"extra_lefs": [], "gds_files": []})
            bw._get_io_lefs = lambda: []
            bw._get_io_gds = lambda: []
            bw._get_macro_files = lambda kind: []

            seen_cmd = {}
            def _fake_run(cmd, **kwargs):
                seen_cmd["cmd"] = cmd
                return SimpleNamespace(returncode=0, stdout="ok\n", stderr="")

            with patch("core.backendflow.flow.backendflow.FlowWorker", _FakeWorker), \
                 patch("core.backendflow.flow.backendflow.SSAForge.get_site_config", return_value={"name": "unithd"}), \
                 patch("core.backendflow.flow.backendflow.subprocess.run", side_effect=_fake_run):
                bw.trigger_magic_merge(str(root), str(def_p))

            self.assertIn("cmd", seen_cmd)
            self.assertEqual(seen_cmd["cmd"][4], str(tech_file))

    def test_early_exit_missing_pdk_files_writes_gds_log(self):
        from core.backendflow.flow.backendflow import BackendWidget

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "results").mkdir()
            def_p = root / "results" / "temp.def"
            def_p.write_text("VERSION 5.8 ;\nDESIGN counter8 ;\nEND DESIGN\n")

            bw = BackendWidget.__new__(BackendWidget)
            bw.ide = SimpleNamespace(queue=queue.Queue())
            bw.term_log = SimpleNamespace(append=lambda m: None)
            bw.active_pdk = {"gds": "/nonexistent.gds", "tech": "/nonexistent_dir", "tlef": "/no.tlef", "lef": "/no.lef"}
            bw._resolve_magic_bin = lambda: ("/usr/bin/magic", {})
            bw._get_active_pdk_ssa_paths = lambda: ("sky130A", {})

            bw.trigger_magic_merge(str(root), str(def_p))
            gds_log = root / "reports" / "gds.log"
            self.assertTrue(gds_log.is_file())
            txt = gds_log.read_text()
            self.assertIn("Missing PDK files", txt)
            self.assertIn("EXIT_CODE: 1", txt)


if __name__ == "__main__":
    unittest.main()
