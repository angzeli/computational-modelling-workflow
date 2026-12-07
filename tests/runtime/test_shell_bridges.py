"""Shared shell bridges in runtime_python.sh, under Bash 3.2 and the PATH Bash."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest

from tests.python_fixture import write_python_script


ROOT = Path(__file__).resolve().parents[2]
RUNTIME_PYTHON = ROOT / "scripts" / "runtime_python.sh"
SHELLS = tuple(dict.fromkeys(
    str(Path(shell).resolve()) for shell in ("/bin/bash", shutil.which("bash")) if shell
))
DOCUMENT = {
    "path": "/a b/雪 \"quote\" \\slash\nline $(touch MARKER) ",
    "count": 4,
    "owner": {"token": "t-1"},
    "inputs": [{"role": "primary", "execution_path": "/p q"}],
}


class ShellBridgeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="cmw shell bridge ")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.marker = self.root / "must-not-exist"
        self.document = json.dumps(
            {**DOCUMENT, "path": DOCUMENT["path"].replace("MARKER", str(self.marker))}
        )

    def run_bash(self, shell: str, script: str, **environment: str):
        prelude = f". {shlex.quote(str(RUNTIME_PYTHON))}\nset -euo pipefail\n"
        result = subprocess.run(
            (shell, "-c", prelude + script),
            env={**os.environ, "PYTHON_BIN": sys.executable,
                 "CMW_TEST_DOCUMENT": self.document, "TMPDIR": str(self.root), **environment},
            capture_output=True,
            timeout=60,
        )
        self.assertFalse(self.marker.exists())
        return result

    @staticmethod
    def fields(result) -> list[str]:
        return result.stdout.decode().split("\0")[:-1]

    def test_json_assign_reads_literal_fields_in_one_call(self) -> None:
        document_file = self.root / "document one.json"
        document_file.write_text(self.document, encoding="utf-8")
        for shell in SHELLS:
            with self.subTest(shell=shell):
                result = self.run_bash(shell, """
reader() {
  local field="" source=""
  cmw_json_assign - field=path source=owner.token count=count \\
    primary='inputs[role=primary].execution_path' absent=absent? <<<"$CMW_TEST_DOCUMENT"
  printf '%s\\0' "$field" "$source"
}
reader
printf '%s\\0' "$count" "$primary" "$absent" "${field-unset}" "${source-unset}"
cmw_json_assign "$CMW_TEST_FILE" token=owner.token
printf '%s\\0' "$token"
""", CMW_TEST_FILE=str(document_file))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.fields(result), [
                    json.loads(self.document)["path"], "t-1", "4", "/p q", "",
                    "unset", "unset", "t-1"])

    def test_json_assign_is_all_or_nothing_and_fails_with_status_one(self) -> None:
        for shell in SHELLS:
            with self.subTest(shell=shell):
                result = self.run_bash(shell, """
first=kept second=kept status=0
cmw_json_assign - first=count second=missing <<<"$CMW_TEST_DOCUMENT" || status=$?
printf '%s\\0' "$status" "$first" "$second"
cmw_json_assign - first=count <<<'{' || status=$?
printf '%s\\0' "$status" "$first"
cmw_json_assign - first=count <<<"$CMW_TEST_DOCUMENT"
printf '%s\\0' "$first"
cmw_json_assign - first=missing <<<"$CMW_TEST_DOCUMENT"
printf 'not reached\\0'
""")
                self.assertEqual(result.returncode, 1)
                self.assertEqual(self.fields(result), ["1", "kept", "kept", "1", "kept", "4"])
                self.assertIn(b"key is missing", result.stderr)

    def test_export0_exports_in_order_only_after_complete_output(self) -> None:
        for shell in SHELLS:
            with self.subTest(shell=shell):
                result = self.run_bash(shell, """
cmw_export0 printf 'CMW_A=one\\0CMW_B=two words=x\\0CMW_A=last\\0'
status=0
cmw_export0 sh -c 'printf "CMW_C=partial\\0{\\"status\\": \\"FAILED\\"}"; exit 3' || status=$?
printf '%s\\0' "$status"
"$PYTHON_BIN" -c 'import os, sys; sys.stdout.write("\\0".join(os.environ.get(n, "unset") for n in ("CMW_A", "CMW_B", "CMW_C")) + "\\0")'
""")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.fields(result), ["1", "last", "two words=x", "unset"])
                self.assertIn(b'{"status": "FAILED"}', result.stderr)

    def test_lock_helpers_keep_token_refusal_and_release_statuses(self) -> None:
        lock = self.root / "target one.json.lock"
        for shell in SHELLS:
            with self.subTest(shell=shell):
                result = self.run_bash(shell, """
module=cmw.molecular.orca.cli
token=$(cmw_lock_acquire "$module" --lock "$CMW_TEST_LOCK" --job-id job --owner-pid "$$")
status=0
refusal=$(cmw_lock_acquire "$module" --lock "$CMW_TEST_LOCK" --job-id job --owner-pid "$$") ||
  status=$?
printf '%s\\0' "$token" "$status" "$refusal"
cmw_lock_release "$module" "$CMW_TEST_LOCK" "$token"
[[ -e "$CMW_TEST_LOCK" ]] || printf 'released\\0'
status=0
cmw_lock_release "$module" "$CMW_TEST_LOCK" "$token" 2>/dev/null || status=$?
printf '%s\\0' "$status"
""", CMW_TEST_LOCK=str(lock))
                self.assertEqual(result.returncode, 0, result.stderr)
                token, status, refusal, released, second = self.fields(result)
                self.assertRegex(token, r"^[0-9a-f]{16,}$")
                self.assertEqual((status, released, second), ("5", "released", "5"))
                self.assertFalse(json.loads(refusal)["acquired"])

    def lock_python(self, name: str, behaviour: str) -> Path:
        return write_python_script(self.root / name, f"""#!/usr/bin/env python3
import os, signal, sys, time
if sys.argv[1:5] == ["-m", "cmw.molecular.orca.cli", "lock", "acquire"]:
{behaviour}
os.execv({sys.executable!r}, [{sys.executable!r}, *sys.argv[1:]])
""")

    def test_acquired_lock_without_token_prints_nothing_and_fails(self) -> None:
        python = self.lock_python("tokenless python", """\
    print('{"acquired": true, "owner": {}}')
    raise SystemExit(0)""")
        for shell in SHELLS:
            with self.subTest(shell=shell):
                result = self.run_bash(shell, """
status=0
output=$(cmw_lock_acquire cmw.molecular.orca.cli --lock "$TMPDIR/l" --job-id j) || status=$?
printf '%s\\0' "$status" "$output"
""", PYTHON_BIN=str(python))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.fields(result), ["1", ""])

    def test_acquisition_keeps_a_returning_signal_trap_on_its_caller(self) -> None:
        # The cube workflow's INT trap runs `return`; a helper frame would absorb it.
        python = self.lock_python("interrupting python", """\
    os.kill(int(os.environ["CMW_TEST_CALLER"]), signal.SIGINT)
    time.sleep(0.5)""")
        for shell in SHELLS:
            with self.subTest(shell=shell):
                result = self.run_bash(shell, """
export CMW_TEST_CALLER=$$
caller() {
  trap 'return 130' INT
  local output
  output=$(cmw_lock_acquire cmw.molecular.orca.cli --lock "$TMPDIR/lock" --job-id j \\
    --owner-pid "$$") || return 73
  printf 'continued\\0'
}
status=0
caller || status=$?
trap - INT
printf '%s\\0' "$status"
""", PYTHON_BIN=str(python))
                self.assertEqual(result.returncode, 0, result.stderr)
                # Bash 3.2 returns the pre-trap status (0) from a trap's `return`.
                self.assertIn(self.fields(result), (["0"], ["130"]))
                self.assertTrue((self.root / "lock").exists())


if __name__ == "__main__":
    unittest.main()
