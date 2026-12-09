"""Total and projected DOS from vasprun.xml, shaped for the electronic array API."""
from __future__ import annotations

from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

from cmw.analysis.electronic import aggregate_projections, prepare_dos
from cmw.cli import main
from cmw.periodic.vasp.analysis_spectra import read_xml
from cmw.periodic.vasp.electronic_levels import get_dos
from .test_analysis_api import electronic_run


# Verbatim selected lines of a real VASP 6.6.1 <dos> block (see provenance.json).
DOS = (Path(__file__).parents[2] / "fixtures" / "vasp" / "dos" / "vasp_6_6_1_dos_excerpt.xml").read_text(encoding="utf-8")


class DosTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        electronic_run(self.root)
        self.xml = self.root / "vasprun.xml"
        self.synthetic = self.xml.read_text()

    def with_dos(self, block):
        self.xml.write_text(re.sub(r"<dos>.*?</dos>", lambda _: block.strip(), self.synthetic, flags=re.S))
        return get_dos(self.root)

    def test_real_dos_block_feeds_the_array_api(self):
        result = self.with_dos(DOS)
        self.assertEqual(result["assessment"], "PASS", result["findings"])
        value = result["value"]
        self.assertEqual(value["energies_ev"], [-1.374, -1.293, -1.212, -1.131, -1.05, -0.969])
        self.assertEqual(value["fermi_level_ev"], "-1.01943102")
        self.assertEqual(value["total"]["fields"], ["total", "integrated"])
        self.assertEqual(value["total"]["spins"]["spin 1"]["total"][0], 6.1813)
        self.assertEqual(value["partial"]["fields"], ["s", "py", "pz", "px", "dxy", "dyz", "dz2", "dxz", "x2-y2"])
        sites = value["partial"]["sites"]
        self.assertEqual([(site["ion"], site["element"]) for site in sites], [(1, "H"), (2, "He")])
        energy, curves = prepare_dos(value["energies_ev"], value["total"]["spins"]["spin 1"],
                                     reference_ev=float(value["fermi_level_ev"]))
        self.assertAlmostEqual(energy[0], -1.374 + 1.01943102, places=8)
        grouped = aggregate_projections([s["element"] for s in sites], [s["spins"]["spin 1"] for s in sites],
                                        {"p": ["px", "py", "pz"]})
        self.assertAlmostEqual(grouped["H-p"][0], 0.0048 + 0.0038 + 0.0048, places=10)

    def test_total_only_mismatched_absent_and_oversized_blocks(self):
        total_only = re.sub(r"<partial>.*?</partial>", "", DOS, flags=re.S)
        self.assertEqual((self.with_dos(total_only)["assessment"], self.with_dos(total_only)["value"]["partial"]),
                         ("PASS", None))
        shifted = DOS.replace("-0.9690     0.0005", "-0.9680     0.0005")
        self.assertEqual(self.with_dos(shifted)["findings"][0]["code"], "dos_energy_grids_differ")
        self.xml.write_text(self.synthetic)
        self.assertEqual(get_dos(self.root)["findings"][0]["code"], "xml.dos_absent")
        with patch("cmw.periodic.vasp.analysis_spectra.MAX_DOS_VALUES", 20):
            self.assertEqual(self.with_dos(DOS)["findings"][0]["code"], "xml.dos_exceeds_bound")

    def test_dos_from_another_calculation_is_not_attributed(self):
        # A stale vasprun.xml whose evaluated energy differs from the selected OUTCAR evaluation.
        self.synthetic = self.synthetic.replace('<i name="e_fr_energy">-3.00000000</i>',
                                                '<i name="e_fr_energy">-3.10000000</i>', 1)
        result = self.with_dos(DOS)
        self.assertEqual((result["assessment"], result["value"]), ("FAIL", None))
        self.assertIn("xml_evaluated_energy_conflict", [finding["code"] for finding in result["findings"]])

    def test_default_reader_still_discards_dos_and_cli_names_the_metric(self):
        self.with_dos(DOS)
        self.assertNotIn("dos", read_xml(self.xml))
        output = StringIO()
        with redirect_stdout(output):
            code = main(["vasp", "analyze-electronic", str(self.root), "--only", "dos", "--json"])
        self.assertEqual((code, json.loads(output.getvalue())["metrics"]["dos"]["assessment"]), (0, "PASS"))


if __name__ == "__main__":
    unittest.main()
