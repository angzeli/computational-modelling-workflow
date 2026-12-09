"""Per-ion OUTCAR magnetization, exactly as VASP 6.6.1 printed it."""
from __future__ import annotations

from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest

from cmw.cli import main
from cmw.periodic.vasp.electronic_levels import get_site_magnetization
from cmw.periodic.vasp.scf_analysis import get_scf_history
from .result_fixtures import native_texts


# Verbatim table from a real spin-polarised VASP 6.6.1 OUTCAR (see provenance.json).
TABLE = (Path(__file__).parents[2] / "fixtures" / "vasp" / "magnetization"
         / "vasp_6_6_1_ispin2_site_magnetization.txt").read_text(encoding="utf-8")


class SiteMagnetizationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()

    def run_with(self, *tables, ispin="2", relaxation=False, evaluations=1):
        texts = native_texts(settings={"ISPIN": ispin}, relaxation=relaxation, evaluations=evaluations)
        outcar = texts["OUTCAR"]
        anchors = (" POSITION", " General timing")  # VASP prints after the SCF loop and again at the end.
        for anchor, table in zip(anchors, tables):
            self.assertIn(anchor, outcar)
            outcar = outcar.replace(anchor, "\n" + table + "\n" + anchor, 1)
        (self.root / "OUTCAR").write_text(outcar)
        (self.root / "OSZICAR").write_text(texts["OSZICAR"])
        return get_site_magnetization(self.root)

    def test_real_table_is_reported_as_printed(self):
        result = self.run_with(TABLE, TABLE)
        self.assertEqual(result["assessment"], "PASS", result["findings"])
        self.assertEqual(result["units"], "mu_B")
        value = result["value"]
        self.assertEqual((value["axis"], value["columns"]), ("x", ["s", "p", "d", "tot"]))
        self.assertEqual(len(value["ions"]), 14)
        self.assertEqual(value["ions"][4], {"ion": 5, "values": ["0.020", "0.066", "2.454", "2.540"]})
        self.assertEqual(value["ions"][5]["values"][-1], "-2.540")
        self.assertEqual(value["total"], ["-0.000", "0.000", "0.000", "0.000"])
        self.assertEqual(result["details"]["printed_copies"], 2)

    def test_unsupported_unknown_and_not_applicable_cases(self):
        self.assertEqual(self.run_with(TABLE, ispin="1")["assessment"], "NOT_APPLICABLE")
        noncollinear = self.run_with(TABLE, TABLE.replace("magnetization (x)", "magnetization (z)"))
        self.assertEqual((noncollinear["assessment"], noncollinear["findings"][0]["code"]),
                         ("UNSUPPORTED", "noncollinear_magnetization"))
        differ = self.run_with(TABLE, TABLE.replace("2.540", "2.541", 1))
        self.assertEqual((differ["assessment"], differ["value"]), ("UNKNOWN", None))
        self.assertEqual(differ["findings"][0]["code"], "magnetization_tables_differ")
        absent = self.run_with()
        self.assertEqual(absent["findings"][0]["code"], "magnetization_table_absent")
        truncated = self.run_with(TABLE.split("-" * 50)[0])
        self.assertEqual(truncated["findings"][0]["code"], "magnetization_table_incomplete")
        # A copy cut off before its tot row, immediately followed by a complete copy.
        unfinished = TABLE[:TABLE.rindex("tot")].rstrip("\n -") + "\n"
        replaced = self.run_with(unfinished + TABLE)
        self.assertEqual(replaced["findings"][0]["code"], "magnetization_table_incomplete")

    def test_tables_stay_out_of_history_and_cli_names_the_metric(self):
        self.run_with(TABLE, TABLE)
        history = get_scf_history(self.root)["value"]
        self.assertFalse({"site_magnetization_tables", "_magnetization_table"} & {k for e in history for k in e})
        output = StringIO()
        with redirect_stdout(output):
            code = main(["vasp", "analyze-electronic", str(self.root), "--only", "magnetization", "--json"])
        payload = json.loads(output.getvalue())
        self.assertEqual((code, payload["metrics"]["magnetization"]["assessment"]), (0, "PASS"))


if __name__ == "__main__":
    unittest.main()
