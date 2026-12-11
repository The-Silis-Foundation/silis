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


class TestPass30MultiPdkMagicGdsAndGls(unittest.TestCase):
    def test_magicrc_and_tech_variant_matching_picks_gf180mcuD_and_sky130B(self):
        from core.pdkmanagers.pdk.manager import SSAForge

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            gf_magic = root / "gf180mcuD" / "libs.tech" / "magic"
            gf_magic.mkdir(parents=True)
            for v in ("gf180mcuA", "gf180mcuB", "gf180mcuC", "gf180mcuD"):
                (gf_magic / f"{v}.magicrc").write_text(f"# {v}\n")
                (gf_magic / f"{v}.tech").write_text(f"tech {v}\n")

            self.assertEqual(
                SSAForge.resolve_magic_rcfile(str(root / "gf180mcuD" / "libs.tech"), pdk_name="gf180mcuD"),
                str(gf_magic / "gf180mcuD.magicrc"),
            )
            self.assertEqual(
                SSAForge.resolve_magic_tech_file(str(root / "gf180mcuD" / "libs.tech"), pdk_name="gf180mcuD"),
                str(gf_magic / "gf180mcuD.tech"),
            )

            sky_magic = root / "sky130B" / "libs.tech" / "magic"
            sky_magic.mkdir(parents=True)
            (sky_magic / "sky130A.magicrc").write_text("# A\n")
            (sky_magic / "sky130B.magicrc").write_text("# B\n")
            self.assertEqual(
                SSAForge.resolve_magic_rcfile(str(root / "sky130B" / "libs.tech"), pdk_name="sky130B"),
                str(sky_magic / "sky130B.magicrc"),
            )

    def test_stdcell_gds_not_shadowed_by_ip_sram_and_emits_in_merge_magic_tcl(self):
        from core.backendflow.flow.backendflow import BackendWidget
        from core.pdkmanagers.pdk.manager import SSAForge

        with tempfile.TemporaryDirectory() as td:
            pdk_dir = Path(td) / "gf180mcuD"
            (pdk_dir / "libs.tech" / "magic").mkdir(parents=True)
            tech_f = pdk_dir / "libs.tech" / "magic" / "gf180mcuD.tech"
            tech_f.write_text("tech gf180mcuD\n")
            rc_f = pdk_dir / "libs.tech" / "magic" / "gf180mcuD.magicrc"
            rc_f.write_text("# gf180mcuD\n")
            tlef = pdk_dir / "gf180mcu_5LM_1TM_9K_9t_tech.lef"
            tlef.write_text("VERSION 5.8 ;\n")
            slef = pdk_dir / "gf180mcu_5LM_1TM_9K_9t_sc.lef"
            slef.write_text("VERSION 5.8 ;\n")
            sram_gds = pdk_dir / "libs.ref" / "gf180mcu_fd_ip_sram" / "gds" / "gf180mcu_fd_ip_sram__sram256x8m8wm1.gds"
            sram_gds.parent.mkdir(parents=True)
            sram_gds.write_bytes(b"SRAM" * 100)
            sc_gds = pdk_dir / "libs.ref" / "gf180mcu_fd_sc_mcu9t5v0" / "gds" / "gf180mcu_fd_sc_mcu9t5v0.gds"
            sc_gds.parent.mkdir(parents=True)
            sc_gds.write_bytes(b"STDCELL" * 100)

            proj = Path(td) / "proj"
            (proj / "results").mkdir(parents=True)
            (proj / "reports").mkdir(parents=True)
            def_p = proj / "results" / "temp.def"
            def_p.write_text("VERSION 5.8 ;\nDESIGN counter8 ;\nEND DESIGN\n")

            with patch.object(SSAForge, "_CONFIGS", {
                "gf180mcud": {
                    "id": "gf180mcuD",
                    "paths": {
                        "pdk_root": str(pdk_dir),
                        "tech_lef": "gf180mcu_5LM_1TM_9K_9t_tech.lef",
                        "std_cell_lef": "gf180mcu_5LM_1TM_9K_9t_sc.lef",
                        "magic_tech": "libs.tech/magic/gf180mcuD.tech",
                    },
                }
            }), patch.object(SSAForge, "resolve_pdk_key", return_value="gf180mcud"), \
                 patch.object(SSAForge, "_ensure_initialized", return_value=None):
                resolved = SSAForge.get_pdk_paths("gf180mcuD")

            self.assertEqual(resolved["std_cell_gds"], str(sc_gds))

            bw = BackendWidget.__new__(BackendWidget)
            bw.ide = SimpleNamespace(queue=queue.Queue())
            bw.term_log = SimpleNamespace(append=lambda m: None)
            bw.start_spinner = lambda: None
            bw.stop_spinner = lambda: None
            # Even if stale active_pdk["gds"] pointed to ip_sram, std_cell_gds overrides it
            bw.active_pdk = {
                "name": "gf180mcuD",
                "root": str(pdk_dir),
                "gds": str(sram_gds),
                "tech": str(tech_f),
                "tlef": str(tlef),
                "lef": str(slef),
            }
            bw._resolve_magic_bin = lambda: ("/usr/bin/magic", {})
            bw._get_active_pdk_ssa_paths = lambda: ("gf180mcuD", resolved)
            bw._get_io_lefs = lambda: []
            bw._get_io_gds = lambda: []
            bw._get_macro_files = lambda kind: []

            with patch("core.backendflow.flow.backendflow.FlowWorker", _FakeWorker), \
                 patch("core.backendflow.flow.backendflow.SSAForge.get_site_config", return_value={"name": "GF018hv5v_green_sc9"}), \
                 patch("core.backendflow.flow.backendflow.subprocess.run", return_value=SimpleNamespace(returncode=0, stdout="ok\n", stderr="")):
                bw.trigger_magic_merge(str(proj), str(def_p))

            merge_tcl = (proj / "merge_magic.tcl").read_text()
            self.assertIn(f"gds read {sc_gds}", merge_tcl)

    def test_gls_resolves_gf180mcu_sc_mcu9t5v0_verilog_models(self):
        from core.pdkmanagers.pdk.manager import SSAForge
        from core.simulation.gls_engine import GLSEngine

        with tempfile.TemporaryDirectory() as td:
            pdk_dir = Path(td) / "gf180mcuD"
            v_dir = pdk_dir / "libs.ref" / "gf180mcu_fd_sc_mcu9t5v0" / "verilog"
            v_dir.mkdir(parents=True)
            prim_v = v_dir / "primitives.v"
            prim_v.write_text("module gf180_prim; endmodule\n")
            sc_v = v_dir / "gf180mcu_fd_sc_mcu9t5v0.v"
            sc_v.write_text("module gf180mcu_fd_sc_mcu9t5v0__inv_1; endmodule\n")

            proj = Path(td) / "proj"
            (proj / "results").mkdir(parents=True)
            (proj / "reports").mkdir(parents=True)
            (proj / "netlist").mkdir(parents=True)
            (proj / "source").mkdir(parents=True)

            from pdkmanagers.pdk.manager import SSAForge as _ModSSAForge
            mock_paths = {
                "pdk_root": str(pdk_dir),
                "tech_lef": str(pdk_dir / "gf180mcu_5LM_1TM_9K_9t_tech.lef"),
                "std_cell_lef": str(pdk_dir / "gf180mcu_5LM_1TM_9K_9t_sc.lef"),
                "extra_lefs": [],
                "liberty": "",
                "verilog_models": [],
            }
            with patch.object(SSAForge, "get_pdk_paths", return_value=mock_paths), \
                 patch.object(_ModSSAForge, "get_pdk_paths", return_value=mock_paths):
                eng = GLSEngine(str(proj), top_module="counter8", pdk="gf180mcuD")

            self.assertEqual(eng.pdk_paths["verilog_models"], [str(prim_v), str(sc_v)])


if __name__ == "__main__":
    unittest.main()
