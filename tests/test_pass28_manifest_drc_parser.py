import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


class TestPass28ManifestDrcParser(unittest.TestCase):
    def _run_manifest_with_drc_rpt(self, drc_text: str):
        from core.tapeout.fill_engine import TapeoutEngine

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "results").mkdir()
            rdir = root / "reports"
            rdir.mkdir()
            (root / "results" / "design.gds").write_bytes(b"GDS" * 100)
            (rdir / "drc.rpt").write_text(drc_text)
            (rdir / "lvs_summary.json").write_text(json.dumps({"is_clean": True}))
            (rdir / "dft_summary.json").write_text(json.dumps({"status": "PASS", "fault_coverage": 98.5}))
            (rdir / "gls_summary.json").write_text(json.dumps({"status": "PASS"}))
            (rdir / "top_pat_report.rpt").write_text("slack (MET)\n")

            eng = TapeoutEngine(str(root), top_module="top", pdk="sky130A")
            with patch("core.backendflow.gds_snapshot.render_gds_snapshot", side_effect=RuntimeError("skip snap")):
                eng.build_tapeout_manifest()

            manifest = json.loads((rdir / "tapeout_manifest.json").read_text())
            return manifest

    def test_drc_rpt_with_cif_warning_and_zero_violations_passes_manifest(self):
        drc_txt = (
            "Magic 8.3 revision 707\n"
            "CIF file read warning: CIF style sky130(): units rescaled by factor of 5 / 1\n"
            "SILIS_DRC_VIOLATIONS: 0\n"
        )
        m = self._run_manifest_with_drc_rpt(drc_txt)
        self.assertEqual(m["signoffs"]["drc"]["status"], "PASS")
        self.assertEqual(m["signoffs"]["drc"]["violations"], 0)
        self.assertTrue(m["tapeout_ready"])

    def test_drc_rpt_with_nonzero_violations_fails_manifest(self):
        drc_txt = (
            "Magic 8.3 revision 707\n"
            "SILIS_DRC_VIOLATIONS: 5\n"
            "DRC_ERR_1 box=... why=met3.4\n"
        )
        m = self._run_manifest_with_drc_rpt(drc_txt)
        self.assertEqual(m["signoffs"]["drc"]["status"], "FAIL")
        self.assertEqual(m["signoffs"]["drc"]["violations"], 5)
        self.assertFalse(m["tapeout_ready"])


if __name__ == "__main__":
    unittest.main()
