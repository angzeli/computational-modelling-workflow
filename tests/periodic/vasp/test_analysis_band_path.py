"""Line-mode KPOINTS band paths checked against the printed EIGENVAL k points."""
from __future__ import annotations

from contextlib import redirect_stdout
from io import StringIO
import json
import math
from pathlib import Path
import tempfile
import unittest

from cmw.cli import main
from cmw.periodic.vasp.electronic_levels import get_band_path
from cmw.periodic.vasp.inputs import parse_kpoints, parse_kpoints_path
from .result_fixtures import native_texts


KPOINTS = """Band path for a synthetic orthorhombic cell
3
Line-mode
Reciprocal
  0.0 0.0 0.0 ! \\Gamma
  0.5 0.0 0.0 ! X

  0.5 0.0 0.0 ! X
  0.5 0.5 0.0 ! S
"""


def eigenval(kpoints):
    lines = ["2 2 1 1", "0 0 0 0 0", "0", "CAR", "Synthetic", f"2 {len(kpoints)} 2", ""]
    for point in kpoints:
        lines += [" ".join(f"{value:.7f}" for value in point) + " 1.0000000", "1 -5.00000000 1.00000000",
                  "2 1.00000000 0.00000000", ""]
    return "\n".join(lines) + "\n"


def sampled(segments, count=3):
    return [[a + (b - a) * index / (count - 1) for a, b in zip(start, end)]
            for start, end in segments for index in range(count)]


class BandPathTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        texts = native_texts()
        (self.root / "OUTCAR").write_text(texts["OUTCAR"])
        (self.root / "OSZICAR").write_text(texts["OSZICAR"])

    def run_with(self, kpoints_text, points):
        (self.root / "KPOINTS").write_text(kpoints_text)
        (self.root / "EIGENVAL").write_text(eigenval(points))
        return get_band_path(self.root)

    def test_connected_path_reports_distances_labels_and_slices(self):
        result = self.run_with(KPOINTS, sampled([((0, 0, 0), (0.5, 0, 0)), ((0.5, 0, 0), (0.5, 0.5, 0))]))
        self.assertEqual(result["assessment"], "PASS", result["findings"])
        value = result["value"]
        expected = [0, math.pi / 8, math.pi / 4, math.pi / 4, math.pi / 4 + math.pi / 10, math.pi / 4 + math.pi / 5]
        for actual, wanted in zip(value["distances"], expected, strict=True):
            self.assertAlmostEqual(actual, wanted, places=6)
        self.assertEqual([(s["start"]["label"], s["end"]["label"], s["kpoints"]) for s in value["segments"]],
                         [("\\Gamma", "X", [0, 3]), ("X", "S", [3, 6])])
        self.assertEqual((value["disconnected_before"], value["kpoint_count"], result["units"]), ([], 6, "1/Angstrom"))
        self.assertEqual(value["segments"][0]["end"]["fractional"], ["0.5", "0.0", "0.0"])

    def test_disconnected_path_is_marked_and_mismatches_fail(self):
        broken = KPOINTS.replace("  0.5 0.0 0.0 ! X\n  0.5 0.5 0.0 ! S", "  0.0 0.5 0.0 ! Y\n  0.0 0.0 0.0 ! G")
        result = self.run_with(broken, sampled([((0, 0, 0), (0.5, 0, 0)), ((0, 0.5, 0), (0, 0, 0))]))
        self.assertEqual((result["assessment"], result["value"]["disconnected_before"]), ("PASS", [1]))
        wrong = self.run_with(KPOINTS, sampled([((0, 0, 0), (0.5, 0, 0)), ((0.5, 0, 0), (0.5, 0.25, 0))]))
        self.assertEqual((wrong["assessment"], wrong["findings"][0]["code"]), ("FAIL", "path_mismatch"))
        short = self.run_with(KPOINTS, sampled([((0, 0, 0), (0.5, 0, 0))]))
        self.assertEqual(short["assessment"], "FAIL")

    def test_unreadable_or_missing_paths_are_never_inferred(self):
        cartesian = self.run_with(KPOINTS.replace("Reciprocal", "Cartesian"), sampled([((0, 0, 0), (0.5, 0, 0))]))
        self.assertEqual(cartesian["assessment"], "FAIL")
        (self.root / "KPOINTS").unlink()
        self.assertEqual(get_band_path(self.root)["assessment"], "UNKNOWN")
        for text, message in ((KPOINTS.replace("  0.5 0.5 0.0 ! S\n", ""), "pairs"),
                              (KPOINTS.replace("\n3\n", "\n1\n", 1), "two points"),
                              (KPOINTS.replace("Line-mode", "Gamma"), "line-mode")):
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                parse_kpoints_path(text)
        self.assertEqual(parse_kpoints(KPOINTS)["findings"][0]["code"], "kpoints.mode")  # Preparation is unchanged.

    def test_cli_names_the_metric(self):
        self.run_with(KPOINTS, sampled([((0, 0, 0), (0.5, 0, 0)), ((0.5, 0, 0), (0.5, 0.5, 0))]))
        output = StringIO()
        with redirect_stdout(output):
            code = main(["vasp", "analyze-electronic", str(self.root), "--only", "band-path", "--json"])
        self.assertEqual((code, json.loads(output.getvalue())["metrics"]["band-path"]["assessment"]), (0, "PASS"))


if __name__ == "__main__":
    unittest.main()
