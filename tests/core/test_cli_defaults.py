"""Environment fallbacks: the option wins, the variable supplies a missing option, errors name both."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from cmw.cli import main
from cmw.core.cli_defaults import option_or_environment

SCRATCH = {"CMW_SCRATCH_ROOT": "/env/scratch", "CMW_SCRATCH_MOUNT": "/env/mount"}


def invoke(*argv):
    out = io.StringIO()
    with redirect_stdout(out), redirect_stderr(out):
        code = main(list(argv))
    return code, out.getvalue()


class ResolverTests(unittest.TestCase):
    def test_precedence_and_diagnostic(self):
        with patch.dict(os.environ, {"CMW_X": "/from/env"}):
            self.assertEqual(option_or_environment(Path("/flag"), "CMW_X", "--x"), Path("/flag"))
            self.assertEqual(option_or_environment(None, "CMW_X", "--x"), Path("/from/env"))
        with patch.dict(os.environ, {"CMW_X": ""}):
            with self.assertRaisesRegex(ValueError, r"Supply --x or set CMW_X"):
                option_or_environment(None, "CMW_X", "--x")
            self.assertIsNone(option_or_environment(None, "CMW_X", "--x", required=False))


class ScratchFallbackTests(unittest.TestCase):
    COMMANDS = {
        "embed": ("cmw.structure.embedding.embed_molecule",
                  ["structure", "embed-molecule", "--input", "in.xyz", "--output", "POSCAR", "--record-directory", "r"]),
        "cif": ("cmw.structure.cif_import.import_cif",
                ["structure", "import-cif", "--input", "in.cif", "--output", "POSCAR", "--record-directory", "r"]),
        "prepare": ("cmw.periodic.vasp.preparation.prepare",
                    ["vasp", "prepare", "--spec", "s.json", "--output", "out", "--record-directory", "r"]),
        "finalize": ("cmw.periodic.vasp.result_finalization.finalize_result",
                     ["vasp", "finalize-result", "run", "--policy", "p.json", "--spec", "s.json",
                      "--record-directory", "r"]),
    }

    def test_environment_fills_missing_options_and_flags_win(self):
        for name, (target, argv) in self.COMMANDS.items():
            with self.subTest(command=name), patch.dict(os.environ, SCRATCH), \
                    patch(target, side_effect=ValueError("stop")) as called:
                invoke(*argv)
                self.assertEqual((called.call_args.kwargs["scratch_root"], called.call_args.kwargs["scratch_mount"]),
                                 (Path("/env/scratch"), Path("/env/mount")))
                invoke(*argv, "--scratch-root", "/flag/scratch")
                self.assertEqual(called.call_args.kwargs["scratch_root"], Path("/flag/scratch"))

    def test_missing_root_names_option_and_variable(self):
        for name, (target, argv) in self.COMMANDS.items():
            with self.subTest(command=name), patch.dict(os.environ, {}, clear=False), \
                    patch(target, side_effect=AssertionError("not reached")) as called:
                os.environ.pop("CMW_SCRATCH_ROOT", None)
                code, output = invoke(*argv)
                self.assertEqual(code, 2, output)
                self.assertIn("--scratch-root or set CMW_SCRATCH_ROOT", output)
                called.assert_not_called()


class ManifestProjectFallbackTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()

    def test_owner_side_reads_use_the_variable(self):
        result = {"project": "p", "root": "r", "integrity": "VERIFIED", "errors": 0, "findings": [],
                  "filters": {}, "matching_count": 0, "total_count": 0, "records": []}
        with patch.dict(os.environ, {"CMW_MANIFEST_PROJECT": "/env/project"}), \
                patch("cmw.jobs.manifest_list.list_jobs", return_value=result) as listing:
            self.assertEqual(invoke("jobs", "--state", str(self.root / "state"), "ls", "--json")[0], 0)
            self.assertEqual(listing.call_args.args[1], Path("/env/project"))
            invoke("jobs", "--state", str(self.root / "state"), "ls", "--manifest-project", "/flag", "--json")
            self.assertEqual(listing.call_args.args[1], Path("/flag"))
        with patch.dict(os.environ, {"CMW_MANIFEST_PROJECT": "/env/project"}), \
                patch("cmw.jobs.manifest_check.check", side_effect=OSError("stop")) as checking:
            invoke("jobs", "--state", str(self.root / "state"), "check")
            self.assertEqual(checking.call_args.args[1], Path("/env/project"))

    def test_spec_check_and_add_ignore_the_variable(self):
        with patch.dict(os.environ, {"CMW_MANIFEST_PROJECT": str(self.root / "absent")}):
            with patch("cmw.jobs.molecular.handle", return_value=0) as molecular:
                self.assertEqual(invoke("jobs", "--state", str(self.root / "state"), "check", "--spec", "s.json")[0], 0)
                self.assertIsNone(molecular.call_args.args[0].manifest_project)
            code, output = invoke("jobs", "--state", str(self.root / "state"), "add", "--name", "plain",
                                  "--cwd", str(self.root), "--hold", "--json", "--", "/bin/true")
            self.assertEqual(code, 0, output)
            self.assertIsNone(json.loads(output).get("manifest"))

    def test_missing_project_names_option_and_variable(self):
        with patch.dict(os.environ, {"CMW_MANIFEST_PROJECT": ""}):
            for operation in (["ls"], ["views"], ["backfill", "--inventory", "i.json"], ["check"]):
                with self.subTest(operation=operation[0]):
                    code, output = invoke("jobs", "--state", str(self.root / "state"), *operation)
                    self.assertEqual(code, 2)
                    self.assertIn("CMW_MANIFEST_PROJECT", output)


if __name__ == "__main__":
    unittest.main()
