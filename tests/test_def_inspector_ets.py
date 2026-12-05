import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class TestDefInspectorETS(unittest.TestCase):
    def test_disconnected_vss_pad_fails_trace_electrons(self):
        repo_root = Path(__file__).resolve().parents[2]
        inspector_py = repo_root / ".agents" / "skills" / "silis-eda-architect" / "scripts" / "def_inspector.py"
        self.assertTrue(inspector_py.is_file(), f"Missing {inspector_py}")

        def_content = """VERSION 5.8 ;
DIVIDERCHAR "/" ;
BUSBITCHARS "[]" ;
DESIGN test_ets ;
UNITS DISTANCE MICRONS 1000 ;
DIEAREA ( 0 0 ) ( 1000000 1000000 ) ;
COMPONENTS 2 ;
- pad_vdd_0 sky130_ef_io__vccd_hvc_pad + FIXED ( 100000 0 ) N ;
- pad_vss_0 sky130_ef_io__vssd_hvc_pad + FIXED ( 300000 0 ) N ;
END COMPONENTS
SPECIALNETS 2 ;
- VDD ( * VPWR ) + USE POWER
  + ROUTED met4 5000 + SHAPE RING ( 200000 300000 ) ( 800000 300000 )
  + NEW met4 5000 + SHAPE STRIPE ( 100000 0 ) ( 100000 300000 ) ;
- VSS ( * VGND ) + USE GROUND
  + ROUTED met4 5000 + SHAPE RING ( 200000 300000 ) ( 800000 300000 )
  + NEW met4 5000 + SHAPE STRIPE ( 500000 300000 ) ( 500000 800000 ) ;
END SPECIALNETS
END DESIGN
"""
        with tempfile.TemporaryDirectory() as tmpd:
            def_path = Path(tmpd) / "disconnected_vss.def"
            def_path.write_text(def_content)
            res = subprocess.run(
                [sys.executable, str(inspector_py), str(def_path), "trace-electrons"],
                capture_output=True,
                text=True,
                cwd=tmpd,
                timeout=30,
            )
            self.assertNotEqual(res.returncode, 0, msg=f"Expected non-zero exit for disconnected VSS pad, got 0:\n{res.stdout}")
            self.assertIn("Total Trace Violations / Starvations:", res.stdout)
            self.assertIn("pad_vss_0", res.stdout)

    def test_standalone_def_inspector_gf180_and_asap7_zero_drc(self):
        import os
        repo_root = Path(__file__).resolve().parents[2]
        inspector_py = repo_root / ".agents" / "skills" / "silis-eda-architect" / "scripts" / "def_inspector.py"
        self.assertTrue(inspector_py.is_file(), f"Missing {inspector_py}")

        gf180_def = """VERSION 5.8 ;
DIVIDERCHAR "/" ;
BUSBITCHARS "[]" ;
DESIGN counter8_gf180 ;
UNITS DISTANCE MICRONS 2000 ;
DIEAREA ( 0 0 ) ( 200000 200000 ) ;
ROW ROW_0 GF_CORE_SITE 20000 20000 N DO 100 BY 1 STEP 1120 0 ;
COMPONENTS 2 ;
- u_ff0 gf180mcu_fd_sc_mcu7t5v0__dffq_1 + PLACED ( 20000 20000 ) N ;
- u_buf0 gf180mcu_fd_sc_mcu7t5v0__buf_1 + PLACED ( 25600 20000 ) N ;
END COMPONENTS
SPECIALNETS 2 ;
- VDD ( * VDD ) + USE POWER
  + ROUTED Metal4 4000 + SHAPE RING ( 16000 16000 ) ( 184000 16000 ) ;
- VSS ( * VSS ) + USE GROUND
  + ROUTED Metal4 4000 + SHAPE RING ( 16000 184000 ) ( 184000 184000 ) ;
END SPECIALNETS
END DESIGN
"""
        asap7_def = """VERSION 5.8 ;
DIVIDERCHAR "/" ;
BUSBITCHARS "[]" ;
DESIGN counter8_asap7 ;
UNITS DISTANCE MICRONS 4000 ;
DIEAREA ( 0 0 ) ( 40000 40000 ) ;
ROW ROW_0 asap7sc7p5t 4320 4320 N DO 100 BY 1 STEP 216 0 ;
COMPONENTS 2 ;
- u_ff0 DFFHQNx1_ASAP7_75t_R + PLACED ( 4320 4320 ) N ;
- u_buf0 BUFx2_ASAP7_75t_R + PLACED ( 10800 4320 ) N ;
END COMPONENTS
SPECIALNETS 2 ;
- VDD ( * VDD ) + USE POWER
  + ROUTED M9 1000 + SHAPE RING ( 3200 3200 ) ( 36800 3200 ) ;
- VSS ( * VSS ) + USE GROUND
  + ROUTED M9 1000 + SHAPE RING ( 3200 36800 ) ( 36800 36800 ) ;
END SPECIALNETS
END DESIGN
"""
        clean_env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        with tempfile.TemporaryDirectory() as tmpd:
            for pdk, fname, body in (
                ("gf180mcuD", "gf180.def", gf180_def),
                ("asap7", "asap7.def", asap7_def),
            ):
                dp = Path(tmpd) / fname
                dp.write_text(body)
                res = subprocess.run(
                    [sys.executable, str(inspector_py), str(dp), "check"],
                    capture_output=True,
                    text=True,
                    env=clean_env,
                    cwd=tmpd,
                    timeout=30,
                )
                self.assertEqual(res.returncode, 0, msg=f"{pdk} check failed:\n{res.stdout}\n{res.stderr}")
                self.assertRegex(res.stdout, r"Site Misalignments:\s+0", msg=f"{pdk} stdout:\n{res.stdout}")
                self.assertIn("Total DRC Infractions: 0", res.stdout, msg=f"{pdk} stdout:\n{res.stdout}")


if __name__ == "__main__":
    unittest.main()
