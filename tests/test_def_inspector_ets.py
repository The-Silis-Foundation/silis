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
                timeout=30,
            )
            self.assertNotEqual(res.returncode, 0, msg=f"Expected non-zero exit for disconnected VSS pad, got 0:\n{res.stdout}")
            self.assertIn("Total Trace Violations / Starvations:", res.stdout)
            self.assertIn("pad_vss_0", res.stdout)


if __name__ == "__main__":
    unittest.main()
