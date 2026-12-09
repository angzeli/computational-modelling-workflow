"""ORCA thermochemistry as printed, and the read-only ``orca summarize`` table."""
from __future__ import annotations

import contextlib
import csv
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from cmw.cli import main
from cmw.core.execution_layout import ExecutionLayout
from cmw.core.provenance import file_hash
from cmw.molecular.orca.summary import COLUMNS, summarize, write_csv
from cmw.molecular.orca.thermochemistry import parse_thermochemistry, read_thermochemistry
from cmw.molecular.parsing import printed_number
from tests.molecular.orca.test_properties import OUTPUT as FRONTIER_OUTPUT


FIXTURE = Path(__file__).parents[2] / "fixtures" / "orca" / "thermochemistry" / "orca_6_1_1_freq_thermochemistry.out"
THERMO = FIXTURE.read_text(encoding="utf-8")


class ThermochemistryTests(unittest.TestCase):
    def test_real_orca_6_1_1_block_is_reported_exactly_as_printed(self):
        [block] = read_thermochemistry(FIXTURE)
        self.assertTrue(block["complete"])
        self.assertEqual((block["missing"], block["conflicts"]), ([], []))
        printed = {name: (value["printed"], value["unit"]) for name, value in block["values"].items()}
        self.assertEqual(printed, {
            "temperature": ("298.15", "K"), "pressure": ("1.00", "atm"),
            "electronic_energy": ("-307.41544546", "Eh"), "zero_point_energy": ("0.10418456", "Eh"),
            "total_thermal_energy": ("-307.30577256", "Eh"), "total_thermal_correction": ("0.00548834", "Eh"),
            "thermal_enthalpy_correction": ("0.00094421", "Eh"), "total_enthalpy": ("-307.30482835", "Eh"),
            "final_entropy_term": ("0.03539801", "Eh"), "total_entropy_correction": ("-0.03539801", "Eh"),
            "final_gibbs_free_energy": ("-307.34022636", "Eh"),
            "gibbs_minus_electronic_energy": ("0.07521910", "Eh")})
        self.assertEqual(block["values"]["final_gibbs_free_energy"]["value"], -307.34022636)
        self.assertEqual(block["settings"], {"quasi_rrho": "True", "cutoff_frequency_cm1": "1.00",
                                             "symmetry_number": "1"})

    def test_missing_conflicting_and_repeated_blocks_are_reported_not_resolved(self):
        missing = parse_thermochemistry(THERMO.replace("Final Gibbs free energy", "Final Gibbs (removed)").splitlines())
        self.assertEqual((missing[0]["complete"], missing[0]["missing"]), (False, ["final_gibbs_free_energy"]))
        conflict = parse_thermochemistry(
            THERMO.replace("Total enthalpy                    ...   -307.30482835",
                           "Total enthalpy                    ...   -307.30482836").splitlines())
        self.assertEqual((conflict[0]["complete"], conflict[0]["conflicts"]), (False, ["total_enthalpy"]))
        header = parse_thermochemistry(THERMO.replace("THERMOCHEMISTRY AT 298.15K", "THERMOCHEMISTRY AT 310.00K").splitlines())
        self.assertEqual(header[0]["conflicts"], ["temperature"])
        self.assertEqual(len(parse_thermochemistry((THERMO + THERMO).splitlines())), 2)
        self.assertEqual(parse_thermochemistry(FRONTIER_OUTPUT.splitlines()), [])

    def test_printed_number_rejects_partial_or_non_finite_tokens(self):
        self.assertEqual(printed_number("-1.50D-03"), {"printed": "-1.50D-03", "value": -1.5e-3})
        for token in ("1.0 Eh", "nan", "inf", "", "1e999"):
            with self.subTest(token=token), self.assertRaises(ValueError):
                printed_number(token)


class SummarizeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="cmw-orca-summary-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()

    def record(self, name, text, *, stage="freq", imaginary=(), layout=False):
        if layout:  # A real recorded attempt layout, located as reuse checking does.
            attempt = ExecutionLayout(self.root / name, "system-a", "freq", "target-" + name, "attempt_001")
            work, record_path = attempt.working_directory, attempt.metadata_path("job.json")
        else:
            attempt, work = None, self.root / name
            record_path = work / "job.json"
        work.mkdir(parents=True)
        record_path.parent.mkdir(parents=True, exist_ok=True)
        output = work / "stage.out"
        output.write_text(text, encoding="utf-8")
        document = {
            "schema_version": 1, "execution_intent": {}, "target": {"target_id": "target-" + name},
            "attempt": {"attempt_id": "attempt-" + name}, "execution": {"status": "SUCCESS"},
            "scientific": {"status": "VALID", "stage_type": stage}, "reusable": True,
            "execution_layout": attempt.to_dict() if attempt else None,
            "evidence": {"final_energy_hartree": -100.25, "imaginary_frequencies_cm1": list(imaginary)},
            "artifacts": {"output": {"role": "output", "path": "stage.out",
                                     "size_bytes": output.stat().st_size, "sha256": file_hash(output)}}}
        record_path.write_text(json.dumps(document), encoding="utf-8")
        self.paths = getattr(self, "paths", {}) | {name: record_path}
        return output

    def rows(self):
        return {row["record"]: row for row in summarize(self.root)["rows"]}

    def test_verified_outputs_give_printed_thermochemistry_and_restricted_gap(self):
        self.record("freq", FRONTIER_OUTPUT + THERMO, imaginary=(-12.5,))
        self.record("layout", FRONTIER_OUTPUT + THERMO, layout=True)
        rows = self.rows()
        layout_record = str(self.paths["layout"].relative_to(self.root))
        self.assertEqual(set(rows), {"freq/job.json", layout_record})
        row = rows["freq/job.json"]
        self.assertEqual((row["output_status"], row["thermochemistry_status"], row["gap_status"]),
                         ("VERIFIED", "COMPLETE", "RESTRICTED_FRONTIER"))
        self.assertEqual((row["final_gibbs_free_energy"], row["zero_point_energy"], row["temperature"]),
                         ("-307.34022636", "0.10418456", "298.15"))
        self.assertEqual((row["imaginary_frequency_count"], row["quasi_rrho"]), (1, "True"))
        self.assertAlmostEqual(row["homo_lumo_gap_ev"], 5.4422, places=3)
        self.assertEqual((rows[layout_record]["output_status"], rows[layout_record]["thermochemistry_status"]),
                         ("VERIFIED", "COMPLETE"))
        self.assertEqual(list(row), list(COLUMNS))

    def test_changed_repeated_and_foreign_records_are_never_reinterpreted(self):
        changed = self.record("changed", FRONTIER_OUTPUT + THERMO)
        changed.write_text(FRONTIER_OUTPUT + THERMO.replace("-307.34022636", "-307.34022637"), encoding="utf-8")
        self.record("twice", FRONTIER_OUTPUT + THERMO + THERMO)
        self.record("no-thermo", FRONTIER_OUTPUT, stage="sp")
        (self.root / "manifest").mkdir()
        (self.root / "manifest" / "job.json").write_text(json.dumps({"schema_version": 1, "id": "J1"}))
        (self.root / "broken").mkdir()
        (self.root / "broken" / "job.json").write_text("{not json")
        self.record("bad-layout", FRONTIER_OUTPUT)
        bad = json.loads(self.paths["bad-layout"].read_text())
        bad["execution_layout"] = {"working_directory": "/not/a/layout"}
        self.paths["bad-layout"].write_text(json.dumps(bad))
        result = summarize(self.root)
        rows = {row["record"]: row for row in result["rows"]}
        self.assertEqual(result["skipped_records"], 2)
        self.assertEqual(rows["bad-layout/job.json"]["output_status"], "UNRESOLVED")
        self.assertEqual((rows["changed/job.json"]["output_status"], rows["changed/job.json"]["thermochemistry_status"],
                          rows["changed/job.json"]["final_gibbs_free_energy"]), ("CHANGED", "NOT_READ", None))
        self.assertEqual((rows["twice/job.json"]["thermochemistry_status"],
                          rows["twice/job.json"]["final_gibbs_free_energy"]), ("MULTIPLE", None))
        self.assertEqual(rows["no-thermo/job.json"]["thermochemistry_status"], "NONE")
        self.record("partial", FRONTIER_OUTPUT.replace("ORCA TERMINATED NORMALLY", "") + THERMO)
        self.assertTrue(self.rows()["partial/job.json"]["gap_status"].startswith("UNAVAILABLE"))
        with patch("cmw.molecular.orca.summary.Path.read_text", side_effect=PermissionError("denied")):
            unreadable = summarize(self.root)  # One unreadable record never aborts the table.
        self.assertEqual((unreadable["rows"], unreadable["skipped_records"]), ([], 7))

    def test_csv_is_new_exact_and_keeps_printed_numbers(self):
        self.record("freq", FRONTIER_OUTPUT + THERMO)
        destination = self.root / "summary.csv"
        write_csv(summarize(self.root), destination)
        with destination.open(newline="", encoding="utf-8") as handle:
            rows = list(csv.DictReader(handle))
        self.assertEqual(list(rows[0]), list(COLUMNS))
        self.assertEqual((rows[0]["final_gibbs_free_energy"], rows[0]["total_entropy_correction"]),
                         ("-307.34022636", "-0.03539801"))
        with self.assertRaises(FileExistsError):
            write_csv(summarize(self.root), destination)
        with self.assertRaises(ValueError):
            write_csv(summarize(self.root), "relative.csv")

    def test_cli_prints_json_and_refuses_relative_roots(self):
        self.record("freq", FRONTIER_OUTPUT + THERMO)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = main(["orca", "summarize", str(self.root), "--csv", str(self.root / "out.csv")])
        payload = json.loads(output.getvalue())
        self.assertEqual((code, len(payload["rows"]), payload["csv"]), (0, 1, str(self.root / "out.csv")))
        refused = io.StringIO()
        with contextlib.redirect_stdout(refused):
            code = main(["orca", "summarize", "relative/root"])
        self.assertEqual((code, json.loads(refused.getvalue())["status"]), (64, "FAILED"))


if __name__ == "__main__":
    unittest.main()
