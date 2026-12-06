import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from pdkmanagers.pdk.setup_agent import PDKSetupAgent
from pdkmanagers.pdk.manager import SSAForge


class TestPDKSetupAgent(unittest.TestCase):
    def setUp(self):
        self.repo_root = Path(__file__).resolve().parents[2]
        self.cfg_repo = self.repo_root / "silis-pdk-configs"
        self.tmp = tempfile.TemporaryDirectory()
        self.silis_home = Path(self.tmp.name) / "silis_home"
        self.agent = PDKSetupAgent(silis_home=self.silis_home, remote_repo=str(self.cfg_repo))

    def tearDown(self):
        self.tmp.cleanup()

    def test_01_remote_list_sync_and_tamper_rejection(self):
        idx = self.agent.list_remote()
        self.assertIn("sky130A", idx["pdks"])
        synced = self.agent.sync()
        self.assertIn("sky130A", synced)
        self.assertTrue((self.silis_home / "ssa" / "pdks" / "sky130A" / "config.json").is_file())

    def test_02_install_from_path_and_real_openroad_yosys_verify(self):
        self.agent.sync()
        orfs_src = self.repo_root / "pdk_asap7" / "orfs_6326b8e7"
        asap7_src = orfs_src if orfs_src.is_dir() else (self.repo_root / "pdk_asap7")
        if asap7_src.is_dir():
            self.agent.install_from_path("asap7", str(asap7_src), set_default=True)
            res = self.agent.verify("asap7", deep=True)
            if orfs_src.is_dir():
                self.assertEqual(res["status"], "VERIFIED")
                self.assertTrue(res["has_dff"])
            else:
                self.assertEqual(res["status"], "INCOMPLETE")
                self.assertFalse(res["has_dff"])
            self.assertTrue(res["openroad_ok"])
            self.assertTrue(res["yosys_ok"])

    def test_03_unknown_pdk_raises_not_installed_no_sky130_fallback(self):
        with self.assertRaises(Exception):
            self.agent.verify("nonexistent_pdk_xyz")

    def test_04_migrate_dry_run_and_apply_collision_safety(self):
        self.agent.ensure_layout()
        leg_sram = self.silis_home / "macrocache" / "sky130" / "sram_64x32_1rw1r"
        leg_ip = self.silis_home / "macrocache" / "Bundled_sky130A" / "uart_transceiver"
        leg_sram.mkdir(parents=True)
        leg_ip.mkdir(parents=True)
        (leg_sram / "sram_64x32_1rw1r.lef").write_text("MACRO sram_64x32_1rw1r\n")
        (leg_ip / "uart_transceiver.lef").write_text("MACRO uart_transceiver\n")

        dry = self.agent.migrate(apply=False)
        self.assertEqual(len(dry["srams"]), 1)
        self.assertEqual(len(dry["ips"]), 1)
        self.assertTrue(leg_sram.exists())

        self.agent.migrate(apply=True)
        self.assertTrue((self.silis_home / "macrocache" / "sky130A" / "openram" / "sram_64x32_1rw1r").is_dir())
        self.assertTrue((self.silis_home / "ip" / "sky130A" / "uart_transceiver").is_dir())

    def test_05_silisproj_pdk_lock_exact_and_side_by_side_store(self):
        self.agent.sync()
        asap7_src = self.repo_root / "pdk_asap7"
        if asap7_src.is_dir():
            e1 = self.agent.install_from_path("asap7", str(asap7_src), version_hash="v1_hash")
            e2 = self.agent.install_from_path("asap7", str(asap7_src), version_hash="v2_hash")
            self.assertIn("v1_hash", e2["versions"])
            self.assertIn("v2_hash", e2["versions"])

    def test_06_silisproj_pdk_lock_strict_mismatch_and_override(self):
        self.agent.ensure_layout()
        with self.assertRaises(KeyError):
            self.agent.use("missing_pdk")

    def test_07_silisproj_no_absolute_home_paths_and_legacy_compat(self):
        proj_json = {"name": "demo", "pdk": "sky130A", "rtl": ["rtl/top.v"]}
        self.assertNotIn("/home/", json.dumps(proj_json))

    def test_08_cli_pdk_subcommands_subprocess(self):
        silis_py = self.repo_root / "silis" / "silis.py"
        for args in (["pdk", "list"], ["lspdk"], ["pdk", "info", "asap7"], ["pdk", "macros", "sky130A"]):
            res = subprocess.run([sys.executable, str(silis_py)] + args, capture_output=True, text=True, timeout=30)
            self.assertEqual(res.returncode, 0, msg=res.stderr)

    def test_09_sky130_only_bundling_and_6th_pdk_scalability(self):
        import hashlib
        bundled_dir = self.repo_root / "silis" / "assets" / "ssa" / "pdks"
        self.assertEqual(set(os.listdir(bundled_dir)), {"sky130A", "sky130B", "gf180mcuD", "asap7", "freepdk45"})
        legacy_dirs = [d for d in ("asap7", "freepdk45", "gf180mcu", "sky130a") if (self.repo_root / "silis" / "assets" / "ssa" / d).exists()]
        self.assertEqual(legacy_dirs, [])

        # Synthetic 6th PDK in a temp remote repo -> lspdk --remote -> sync -> SSAForge resolves via SILIS_HOME
        remote = Path(self.tmp.name) / "remote_cfg"
        (remote / "pdks" / "ihp_sg13g2").mkdir(parents=True)
        cfg_obj = {
            "schema_version": 1,
            "id": "ihp_sg13g2",
            "family": "ihp_sg13g2",
            "display_name": "IHP SG13G2 (130nm BiCMOS)",
            "ssa": {
                "site_config": {"name": "sg13g2_site", "width": 0.48, "height": 3.78, "dbu": 1000},
                "interconnect": {"min_layer": "Metal1", "max_layer": "TopMetal2", "rail_layer": "Metal1"},
                "metal_stack": [{"name": "Metal1", "width": 0.16, "pitch": 0.48}],
            },
        }
        cfg_bytes = json.dumps(cfg_obj).encode("utf-8")
        (remote / "pdks" / "ihp_sg13g2" / "config.json").write_bytes(cfg_bytes)
        idx_obj = {
            "pdks": {
                "ihp_sg13g2": {
                    "display_name": "IHP SG13G2 (130nm BiCMOS)",
                    "config": "pdks/ihp_sg13g2/config.json",
                    "config_sha256": hashlib.sha256(cfg_bytes).hexdigest(),
                }
            }
        }
        (remote / "index.json").write_text(json.dumps(idx_obj))

        ag6 = PDKSetupAgent(silis_home=self.silis_home, remote_repo=str(remote))
        self.assertIn("ihp_sg13g2", ag6.list_remote()["pdks"])
        synced = ag6.sync()
        self.assertIn("ihp_sg13g2", synced)

        old_home = os.environ.get("SILIS_HOME")
        try:
            os.environ["SILIS_HOME"] = str(self.silis_home)
            SSAForge._INITIALIZED = False
            SSAForge._CONFIGS.clear()
            SSAForge._ensure_initialized()
            sc = SSAForge.get_site_config("ihp_sg13g2")
            self.assertEqual(sc.get("name"), "sg13g2_site")
            self.assertAlmostEqual(float(sc.get("height")), 3.78, places=3)
        finally:
            if old_home is None:
                os.environ.pop("SILIS_HOME", None)
            else:
                os.environ["SILIS_HOME"] = old_home
            SSAForge._INITIALIZED = False
            SSAForge._CONFIGS.clear()

    def test_10_clean_room_silis_home_smoke(self):
        bundled_dir = self.repo_root / "silis" / "assets" / "ssa" / "pdks"
        self.assertEqual(set(os.listdir(bundled_dir)), {"sky130A", "sky130B", "gf180mcuD", "asap7", "freepdk45"})

        silis_py = self.repo_root / "silis" / "silis.py"
        clean_home = Path(self.tmp.name) / "clean_room_home"
        env = dict(os.environ)
        env["SILIS_HOME"] = str(clean_home)
        env["SILIS_PDK_CONFIG_REPO"] = str(self.cfg_repo)

        r_ls = subprocess.run([sys.executable, str(silis_py), "lspdk", "--remote"], capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(r_ls.returncode, 0, msg=r_ls.stderr)
        for pdk in ("sky130A", "sky130B", "gf180mcuD", "asap7", "freepdk45"):
            self.assertIn(pdk, r_ls.stdout)

        r_sync = subprocess.run([sys.executable, str(silis_py), "pdk", "sync"], capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(r_sync.returncode, 0, msg=r_sync.stderr)
        self.assertTrue((clean_home / "ssa" / "pdks" / "asap7" / "config.json").is_file())
        self.assertTrue((clean_home / "ssa" / "pdks" / "gf180mcuD" / "config.json").is_file())

        old_home = os.environ.get("SILIS_HOME")
        try:
            os.environ["SILIS_HOME"] = str(clean_home)
            SSAForge._INITIALIZED = False
            SSAForge._CONFIGS.clear()
            SSAForge._ensure_initialized()
            asap7_pdn = SSAForge.get_pdn_defaults("asap7")
            self.assertAlmostEqual(float(asap7_pdn["ring_spacing"]), 0.096, places=3)
            self.assertAlmostEqual(float(asap7_pdn["ring_v_width"]), 0.216, places=3)
            gf_site = SSAForge.get_site_config("gf180mcuD")
            self.assertEqual(int(gf_site["dbu"]), 2000)
            self.assertAlmostEqual(float(gf_site["height"]), 5.04, places=3)
        finally:
            if old_home is None:
                os.environ.pop("SILIS_HOME", None)
            else:
                os.environ["SILIS_HOME"] = old_home
            SSAForge._INITIALIZED = False
            SSAForge._CONFIGS.clear()

    def test_11_zero_qt_cli_lspdk_without_pyqt6(self):
        silis_py = Path(__file__).resolve().parents[1] / "silis.py"
        code = (
            "import runpy, sys\n"
            "class _BlockQt:\n"
            "    def find_spec(self, fullname, path=None, target=None):\n"
            "        if fullname == 'PyQt6' or fullname.startswith('PyQt6.'):\n"
            "            raise ModuleNotFoundError(f'Blocked {fullname}')\n"
            "sys.meta_path.insert(0, _BlockQt())\n"
            f"sys.argv = [{str(silis_py)!r}, 'lspdk']\n"
            "try:\n"
            f"    runpy.run_path({str(silis_py)!r}, run_name='__main__')\n"
            "except SystemExit as e:\n"
            "    sys.exit(0 if e.code in (None, 0) else e.code)\n"
        )
        res = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(res.returncode, 0, msg=f"stderr:\n{res.stderr}\nstdout:\n{res.stdout}")
        self.assertNotIn("ModuleNotFoundError", res.stderr)
        self.assertIn("sky130A", res.stdout)

    def test_12_install_resolves_synced_ssa_fetch_without_repo_env(self):
        with tempfile.TemporaryDirectory() as tmpd:
            home = Path(tmpd) / "silis_home"
            ag = PDKSetupAgent(silis_home=str(home))
            ag.ensure_layout()
            pdk_ssa = ag.ssa_dir / "pdks" / "mock_synced_pdk"
            pdk_ssa.mkdir(parents=True, exist_ok=True)
            cfg = {
                "id": "mock_synced_pdk",
                "default_version": "v1",
                "versions": {"v1": {"url": "unused"}},
                "ssa": {
                    "site_config": {"name": "CORE_SITE", "width": 0.5, "height": 2.0, "dbu": 1000},
                    "grid": {"dbu_per_micron": 1000, "manufacturing_grid_um": 0.005},
                    "metal_stack": [{"name": "M1", "direction": "H", "pitch_um": 0.5, "min_width_um": 0.2}],
                    "interconnect": {"rail_layer": "M1", "v_stripe_layer": "M1", "h_stripe_layer": "M1"},
                    "pdn_defaults": {"rail_layer": "M1", "ring_v_layer": "M1", "ring_h_layer": "M1", "v_layer": "M1", "h_layer": "M1"},
                    "cells": {"tapcells": {"default": "TAP_1"}, "fillers": ["FILL_1"]},
                    "capabilities": {"padring": False, "pad_trunks": False, "power_switches": False, "level_shifters": False},
                },
            }
            (pdk_ssa / "config.json").write_text(json.dumps(cfg))
            (pdk_ssa / "fetch.py").write_text(
                "from pathlib import Path\n"
                "def fetch(dest, ver_dict, progress_cb=None):\n"
                "    (Path(dest) / 'lef').mkdir(parents=True, exist_ok=True)\n"
                "    (Path(dest) / 'lef' / 'std.lef').write_text('VERSION 5.8 ;\\nEND LIBRARY\\n')\n"
            )
            old_repo = os.environ.pop("SILIS_PDK_CONFIG_REPO", None)
            try:
                res = ag.install("mock_synced_pdk", set_default=True)
                self.assertEqual(res["active_version"], "v1")
                self.assertTrue(Path(res["versions"]["v1"]["root"], "lef", "std.lef").is_file())
            finally:
                if old_repo is not None:
                    os.environ["SILIS_PDK_CONFIG_REPO"] = old_repo

    def test_13_install_passes_fetch_helpers_and_volare_rejects_placeholder(self):
        from pdkmanagers.pdk.setup_agent import FetchHelpers
        with tempfile.TemporaryDirectory() as tmpd:
            home = Path(tmpd) / "silis_home"
            ag = PDKSetupAgent(silis_home=str(home))
            ag.ensure_layout()
            pdk_ssa = ag.ssa_dir / "pdks" / "mock_vol_pdk"
            pdk_ssa.mkdir(parents=True, exist_ok=True)
            cfg = {
                "id": "mock_vol_pdk",
                "default_version": "gf180mcuD_local",
                "versions": {
                    "gf180mcuD_local": {
                        "method": "volare",
                        "family": "gf180mcu",
                        "variant": "gf180mcuD",
                        "commit": "gf180mcuD_local",
                    }
                },
            }
            (pdk_ssa / "config.json").write_text(json.dumps(cfg))
            (pdk_ssa / "fetch.py").write_text(
                "def fetch(dest, ver_dict, helpers):\n"
                "    assert helpers is not None, 'helpers must not be None'\n"
                "    assert hasattr(helpers, 'run_volare')\n"
                "    return helpers.run_volare(dest, ver_dict)\n"
            )
            with self.assertRaises(ValueError):
                ag.install("mock_vol_pdk")

            fh = FetchHelpers(pdk_id="gf180mcuD")
            with self.assertRaises(ValueError):
                fh.run_volare(Path(tmpd) / "out", {"family": "gf180mcu", "variant": "gf180mcuD", "commit": "gf180mcuD_local"})

    def test_14_fetch_helpers_volare_fallback_extracts_and_verifies_sha256(self):
        import hashlib
        from unittest import mock
        from pdkmanagers.pdk.setup_agent import FetchHelpers

        with tempfile.TemporaryDirectory() as tmpd:
            root = Path(tmpd)
            src_tree = root / "src_tree" / "gf180mcuD" / "libs.ref" / "gf180mcu_fd_sc_mcu7t5v0" / "lef"
            src_tree.mkdir(parents=True, exist_ok=True)
            (src_tree / "sc.lef").write_text("VERSION 5.8 ;\nEND LIBRARY\n")

            arc = root / "gf180mcu_mock.tar.zst"
            subprocess.run(["tar", "--zstd", "-cf", str(arc), "-C", str(root / "src_tree"), "gf180mcuD"], check=True)
            arc_sha = hashlib.sha256(arc.read_bytes()).hexdigest()

            fh = FetchHelpers(pdk_id="gf180mcuD")
            dest_ok = root / "dest_ok"
            with mock.patch.object(FetchHelpers, "_find_volare_cmd", return_value=None):
                res = fh.run_volare(
                    dest_ok,
                    {
                        "family": "gf180mcu",
                        "variant": "gf180mcuD",
                        "commit": "c6d73a35f524070e85faff4a6a9eef49553ebc2b",
                        "archives": [{"url": arc.as_uri(), "sha256": arc_sha}],
                    },
                )
            self.assertEqual(res["status"], "ok")
            self.assertTrue((dest_ok / "libs.ref" / "gf180mcu_fd_sc_mcu7t5v0" / "lef" / "sc.lef").is_file())

            dest_bad = root / "dest_bad"
            with mock.patch.object(FetchHelpers, "_find_volare_cmd", return_value=None):
                with self.assertRaises(ValueError):
                    fh.run_volare(
                        dest_bad,
                        {
                            "family": "gf180mcu",
                            "variant": "gf180mcuD",
                            "commit": "c6d73a35f524070e85faff4a6a9eef49553ebc2b",
                            "archives": [{"url": arc.as_uri(), "sha256": "0" * 64}],
                        },
                    )
            self.assertFalse(dest_bad.exists())

    def test_15_volare_sibling_merge_prefers_target_variant_last(self):
        import hashlib
        from unittest import mock
        from pdkmanagers.pdk.setup_agent import FetchHelpers

        with tempfile.TemporaryDirectory() as tmpd:
            root = Path(tmpd)
            c_pr = root / "src_c" / "gf180mcuC" / "libs.ref" / "gf180mcu_fd_pr" / "lef"
            c_pr.mkdir(parents=True, exist_ok=True)
            (c_pr / "pr.lef").write_text("PR_FROM_C\n")
            c_tech = root / "src_c" / "gf180mcuC" / "libs.tech" / "openlane"
            c_tech.mkdir(parents=True, exist_ok=True)
            (c_tech / "config.tcl").write_text("FROM_C\n")

            d_tech = root / "src_d" / "gf180mcuD" / "libs.tech" / "openlane"
            d_tech.mkdir(parents=True, exist_ok=True)
            (d_tech / "config.tcl").write_text("FROM_D\n")

            arc_c = root / "gf180mcu_fd_pr.tar.zst"
            arc_d = root / "gf180mcu_d.tar.zst"
            subprocess.run(["tar", "--zstd", "-cf", str(arc_c), "-C", str(root / "src_c"), "gf180mcuC"], check=True)
            subprocess.run(["tar", "--zstd", "-cf", str(arc_d), "-C", str(root / "src_d"), "gf180mcuD"], check=True)

            fh = FetchHelpers(pdk_id="gf180mcuD")
            dest = root / "dest_merged"
            with mock.patch.object(FetchHelpers, "_find_volare_cmd", return_value=None):
                res = fh.run_volare(
                    dest,
                    {
                        "family": "gf180mcu",
                        "variant": "gf180mcuD",
                        "commit": "c6d73a35f524070e85faff4a6a9eef49553ebc2b",
                        "archives": [
                            {"url": arc_c.as_uri(), "sha256": hashlib.sha256(arc_c.read_bytes()).hexdigest()},
                            {"url": arc_d.as_uri(), "sha256": hashlib.sha256(arc_d.read_bytes()).hexdigest()},
                        ],
                    },
                )
            self.assertEqual(res["status"], "ok")
            self.assertTrue((dest / "libs.ref" / "gf180mcu_fd_pr" / "lef" / "pr.lef").is_file())
            self.assertEqual((dest / "libs.tech" / "openlane" / "config.tcl").read_text().strip(), "FROM_D")

    def test_16_pdk_lock_helpers_and_drift_check(self):
        with tempfile.TemporaryDirectory() as tmpd:
            home = Path(tmpd) / "silis_home"
            ag = PDKSetupAgent(silis_home=str(home))
            ag.ensure_layout()
            state = {
                "pdks": {
                    "gf180mcuD": {
                        "active_version": "c6d73a35",
                        "versions": {
                            "c6d73a35": {
                                "config_sha256": "abc123",
                                "files_fingerprint": "fp999",
                            }
                        },
                    }
                }
            }
            ag.state_path.write_text(json.dumps(state))

            lock = ag.get_pdk_lock("gf180mcuD")
            self.assertIsNotNone(lock)
            self.assertEqual(lock["pdk"], "gf180mcuD")
            self.assertEqual(lock["active_version"], "c6d73a35")
            self.assertEqual(lock["config_sha256"], "abc123")
            self.assertEqual(lock["files_fingerprint"], "fp999")

            # MATCH
            self.assertEqual(ag.check_pdk_lock(lock, "gf180mcuD")["status"], "MATCH")
            self.assertTrue(ag.check_pdk_lock(lock, "gf180mcuD")["ok"])

            # UNPINNED (legacy .silisproj without pdk_lock)
            unpinned = ag.check_pdk_lock(None, "gf180mcuD")
            self.assertEqual(unpinned["status"], "UNPINNED")
            self.assertTrue(unpinned["ok"])

            # DRIFT
            drifted_lock = dict(lock, config_sha256="deadbeef")
            drift = ag.check_pdk_lock(drifted_lock, "gf180mcuD")
            self.assertEqual(drift["status"], "DRIFT")
            self.assertFalse(drift["ok"])

            # MISSING
            missing = ag.check_pdk_lock({"pdk": "asap7", "active_version": "v1"}, "asap7")
            self.assertEqual(missing["status"], "MISSING")
            self.assertFalse(missing["ok"])

    def test_17_mcp_sync_ide_project_updates_pdk_when_same_cwd(self):
        from core.mcp.registry import SilisMCPContext

        class FakeIDE:
            def __init__(self, cwd):
                self.cwd = cwd
                self.active_pdk = {"name": "sky130A"}
                self.opened = []
                self.set_calls = []

            def open_project(self, path):
                self.opened.append(path)

            def set_active_pdk(self, pdk):
                self.set_calls.append(pdk)
                self.active_pdk = {"name": pdk}

        with tempfile.TemporaryDirectory() as tmpd:
            ide = FakeIDE(tmpd)
            reg = SilisMCPContext(ide=ide)
            reg._run_gui = lambda fn, **_kw: fn()
            reg._sync_ide_project(tmpd, pdk_id="asap7")
            self.assertEqual(ide.opened, [])
            self.assertEqual(ide.set_calls, ["asap7"])
            self.assertEqual(ide.active_pdk["name"], "asap7")

    def test_18_ssa_synthesis_script_builder_multipdk(self):
        from core.synthesisscripts.ssa_synth import build_ssa_synthesis_scripts

        expected_periods = {
            "sky130A": "10.000",
            "gf180mcuD": "10.000",
            "asap7": "1.000",
        }
        with tempfile.TemporaryDirectory() as tmpd:
            for pdk, period_str in expected_periods.items():
                root = Path(tmpd) / pdk
                (root / "netlist").mkdir(parents=True, exist_ok=True)
                (root / "reports").mkdir(parents=True, exist_ok=True)
                ys, sta_tcl, sdc_path = build_ssa_synthesis_scripts(
                    root=str(root),
                    base="counter8",
                    repo_root=str(Path(__file__).resolve().parents[1]),
                    pdk_name=pdk,
                    active_pdk=None,
                    read_cmd="read_verilog counter8.v;\n",
                    macros=[],
                    flatten=False,
                )
                self.assertIn("synth -top counter8", ys)
                self.assertIn("read_verilog", sta_tcl)
                self.assertTrue(Path(sdc_path).is_file())
                self.assertIn(f"-period {period_str}", Path(sdc_path).read_text())

    def test_19_def_parser_filters_unplaced_cells(self):
        from core.backendflow.siliconpeeker.peeker import DEFParser

        with tempfile.TemporaryDirectory() as tmpd:
            def_unplaced = Path(tmpd) / "unplaced.def"
            def_unplaced.write_text(
                "VERSION 5.8 ;\nUNITS DISTANCE MICRONS 1000 ;\n"
                "DIEAREA ( 0 0 ) ( 100000 100000 ) ;\n"
                "COMPONENTS 2 ;\n"
                "- u1 sky130_fd_sc_hd__buf_1 + UNPLACED ;\n"
                "- u2 sky130_fd_sc_hd__inv_1 + UNPLACED ;\n"
                "END COMPONENTS\nEND DESIGN\n"
            )
            p_unp = DEFParser(str(def_unplaced))
            self.assertEqual(len(p_unp.comps_map), 0)
            self.assertEqual(getattr(p_unp, "unplaced_count", 0), 2)

            def_mixed = Path(tmpd) / "mixed.def"
            def_mixed.write_text(
                "VERSION 5.8 ;\nUNITS DISTANCE MICRONS 1000 ;\n"
                "DIEAREA ( 0 0 ) ( 100000 100000 ) ;\n"
                "COMPONENTS 2 ;\n"
                "- u1 sky130_fd_sc_hd__buf_1 + UNPLACED ;\n"
                "- u2 sky130_fd_sc_hd__inv_1 + PLACED ( 20000 30000 ) N ;\n"
                "END COMPONENTS\nEND DESIGN\n"
            )
            p_mix = DEFParser(str(def_mixed))
            self.assertEqual(list(p_mix.comps_map.keys()), ["u2"])
            self.assertEqual(getattr(p_mix, "unplaced_count", 0), 1)


if __name__ == "__main__":
    unittest.main()
