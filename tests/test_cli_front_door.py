"""`cmw GROUP …` and `python -m cmw` reach the existing module bridges unchanged."""

from __future__ import annotations

from contextlib import redirect_stdout
import importlib
import inspect
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from cmw import cli
from cmw.cli_output import fail
from cmw.core.locks import acquire_lock, release_lock

ROOT = Path(__file__).resolve().parents[1]


def _run(arguments: list[str]) -> tuple[int, dict[str, object]]:
    output = io.StringIO()
    with redirect_stdout(output):
        code = cli.main(arguments)
    return code, json.loads(output.getvalue())


class FrontDoorTests(unittest.TestCase):
    def test_every_group_routes_to_a_module_main_with_argv(self) -> None:
        for prefix, module_name in cli.DELEGATED_COMMANDS.items():
            with self.subTest(prefix=prefix):
                main = importlib.import_module(module_name).main
                self.assertLessEqual({"argv", "prog"}, set(inspect.signature(main).parameters))
                self.assertEqual(cli._delegated_command([*prefix, "x"]), (module_name, ["x"]))
        self.assertIsNone(cli._delegated_command(["structure", "embed-molecule"]))
        self.assertIsNone(cli._delegated_command([]))

    def test_delegated_failure_keeps_the_module_exit_code_and_canonical_shape(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            missing = str(Path(temporary) / "missing.xyz")
            code, payload = _run(["structure", "xyz-to-poscar", missing, "--dry-run"])
            self.assertEqual(code, 64)
            self.assertEqual(
                (payload["status"], payload["code"], payload["exit_code"], payload["error"]),
                ("FAILED", "INVALID_ARGUMENT", 64, "FileNotFoundError"),
            )
            code, payload = _run(["storage", "--path", "relative", "--minimum-free-gb", "1"])
            self.assertEqual((code, payload["code"]), (74, "FAILED_STORAGE_CAPACITY"))

    def test_fail_keeps_legacy_keys_but_not_over_canonical_ones(self) -> None:
        output = io.StringIO()
        with redirect_stdout(output):
            code = fail("CODE", "why", exit_code=7, error="ValueError", status="failed")
        self.assertEqual(code, 7)
        self.assertEqual(
            json.loads(output.getvalue()),
            {"status": "FAILED", "code": "CODE", "reason": "why", "exit_code": 7, "error": "ValueError"},
        )

    def test_downstream_lock_matches_the_orca_lock_contract(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "target.json.lock"
            held = acquire_lock(path, job_id="held", owner_pid=os.getpid())
            try:
                for group in (["orca"], ["workflows", "downstream"]):
                    with self.subTest(group=group):
                        code, payload = _run([*group, "lock", "acquire", "--lock", str(path), "--job-id", "x"])
                        self.assertEqual((code, payload["acquired"]), (5, False))
                        code, payload = _run([*group, "lock", "inspect", "--lock", str(path)])
                        self.assertEqual((code, payload["owner"]["job_id"]), (0, "held"))
            finally:
                self.assertTrue(release_lock(path, token=held.token))

    def test_forwarded_help_names_the_front_door_command(self) -> None:
        for arguments, usage in ((["orca", "convert", "--help"], "usage: cmw orca convert "),
                                 (["workflows", "downstream", "lock", "acquire", "--help"],
                                  "usage: cmw workflows downstream lock acquire "),
                                 (["structure", "xyz-to-poscar", "--help"], "usage: cmw structure xyz-to-poscar ")):
            with self.subTest(arguments=arguments):
                output = io.StringIO()
                with redirect_stdout(output), self.assertRaises(SystemExit) as raised:
                    cli.main(arguments)
                self.assertEqual(raised.exception.code, 0)
                self.assertTrue(output.getvalue().startswith(usage), output.getvalue()[:120])

    def test_python_dash_m_cmw_matches_the_launcher(self) -> None:
        environment = {**os.environ, "PYTHONPATH": os.pathsep.join((str(ROOT / "src"), str(ROOT)))}
        for command in ((sys.executable, "-B", "-m", "cmw", "--version"),
                        (sys.executable, "-B", str(ROOT / "scripts" / "cmw"), "--version")):
            with self.subTest(command=command[2:]):
                completed = subprocess.run(command, env=environment, capture_output=True, text=True, timeout=30)
                self.assertEqual(completed.returncode, 0, completed.stderr)
                self.assertTrue(completed.stdout.startswith("CMW distribution "))
        completed = subprocess.run(
            (sys.executable, "-B", "-m", "cmw", "workflows", "downstream", "--help"),
            env=environment, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("diagnose", completed.stdout)


if __name__ == "__main__":
    unittest.main()
