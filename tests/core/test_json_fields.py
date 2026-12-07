"""One-process JSON field reads for shell callers."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from cmw.core.json_fields import FieldError, field_values


ROOT = Path(__file__).resolve().parents[2]
DOCUMENT = {
    "path": "/a b/雪 \"q\" $(x)",
    "count": 4,
    "flag": True,
    "nothing": None,
    "owner": {"token": "abc"},
    "plan": {"b": 1, "a": [1, "x"]},
    "inputs": [
        {"role": "geometry", "execution_path": "/g"},
        {"role": "primary", "execution_path": "/p"},
    ],
}


class FieldValueTests(unittest.TestCase):
    def test_text_matches_print_and_paths_nest(self) -> None:
        self.assertEqual(
            field_values(DOCUMENT, ["path", "count", "flag", "nothing", "owner.token"]),
            [DOCUMENT["path"], "4", "True", "None", "abc"],
        )

    def test_required_missing_key_fails_but_optional_is_empty(self) -> None:
        for spec in ("missing", "owner.missing", "absent.token", "inputs[role=none].execution_path"):
            with self.subTest(spec=spec):
                with self.assertRaisesRegex(FieldError, "missing"):
                    field_values(DOCUMENT, [spec])
                self.assertEqual(field_values(DOCUMENT, [spec + "?"]), [""])

    def test_type_errors_fail_even_when_optional(self) -> None:
        for spec in ("path.inner?", "owner[role=x]?", "plan.a[k=v]?"):
            with self.subTest(spec=spec), self.assertRaises(FieldError):
                field_values(DOCUMENT, [spec])
        with self.assertRaises(FieldError):
            field_values([], ["action?"])

    def test_selector_picks_first_matching_list_item(self) -> None:
        self.assertEqual(
            field_values(DOCUMENT, ["inputs[role=primary].execution_path"]), ["/p"]
        )

    def test_json_and_pretty_formats(self) -> None:
        self.assertEqual(
            field_values(DOCUMENT, ["json:plan", "pretty:plan", "pretty:"]),
            [
                json.dumps(DOCUMENT["plan"]),
                json.dumps(DOCUMENT["plan"], indent=2, sort_keys=True),
                json.dumps(DOCUMENT, indent=2, sort_keys=True),
            ],
        )

    def test_nul_in_a_text_value_is_refused(self) -> None:
        with self.assertRaisesRegex(FieldError, "NUL"):
            field_values({"bad": "a\0b"}, ["bad"])
        self.assertEqual(field_values({"bad": "a\0b"}, ["json:bad"]), ['"a\\u0000b"'])


class FieldCommandTests(unittest.TestCase):
    def run_fields(self, *args: str, stdin: str = "") -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            (sys.executable, "-m", "cmw.core.json_fields", *args),
            input=stdin.encode(),
            capture_output=True,
            env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
            timeout=30,
        )

    def test_stdin_and_file_sources_print_nul_terminated_fields(self) -> None:
        text = json.dumps(DOCUMENT)
        result = self.run_fields("-", "path", "missing?", "count", stdin=text)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.decode().split("\0"), [DOCUMENT["path"], "", "4", ""])
        with tempfile.TemporaryDirectory(prefix="cmw json fields ") as temporary:
            path = Path(temporary) / "document one.json"
            path.write_text(text, encoding="utf-8")
            result = self.run_fields(str(path), "owner.token")
        self.assertEqual((result.returncode, result.stdout), (0, b"abc\0"))

    def test_any_failure_exits_one_without_output(self) -> None:
        for stdin, spec in (("{", "path"), (json.dumps(DOCUMENT), "missing"),
                            (json.dumps(DOCUMENT), "owner.token.deeper")):
            with self.subTest(stdin=stdin, spec=spec):
                result = self.run_fields("-", "count", spec, stdin=stdin)
                self.assertEqual((result.returncode, result.stdout), (1, b""))
                self.assertIn(b"cmw.core.json_fields:", result.stderr)
        missing = self.run_fields("/nonexistent/cmw-json-fields.json", "path")
        self.assertEqual((missing.returncode, missing.stdout), (1, b""))


if __name__ == "__main__":
    unittest.main()
