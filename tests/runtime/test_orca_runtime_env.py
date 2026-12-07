"""Python-composed ORCA launch environment equals the former shell composition."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import unittest


ROOT = Path(__file__).resolve().parents[2]
RUNTIME_PYTHON = ROOT / "scripts" / "runtime_python.sh"
SHELLS = tuple(dict.fromkeys(
    str(Path(shell).resolve()) for shell in ("/bin/bash", shutil.which("bash")) if shell
))

# The composition run_orca.sh performed in shell before Python owned it, kept
# verbatim as the reference oracle.
LEGACY = r"""
  runtime_path_prefix=$(printf '%s' "$runtime_json" | "$PYTHON_BIN" -c \
    'import json,sys; print(":".join(json.load(sys.stdin)["environment"]["path_prepend"]))')
  runtime_library_variable=$(printf '%s' "$runtime_json" | "$PYTHON_BIN" -c \
    'import json,sys; print(json.load(sys.stdin)["environment"]["library_path_variable"])')
  runtime_library_prefix=$(printf '%s' "$runtime_json" | "$PYTHON_BIN" -c \
    'import json,sys; print(":".join(json.load(sys.stdin)["environment"]["library_path_prepend"]))')
  runtime_assignments=$(printf '%s' "$runtime_json" | "$PYTHON_BIN" -c \
    'import json,sys; value=json.load(sys.stdin)["environment"].get("variables", {}); [print(f"{name}={value[name]}") for name in sorted(value)]')
  while IFS= read -r runtime_assignment; do
    [[ -z "$runtime_assignment" ]] || export "$runtime_assignment"
  done <<<"$runtime_assignments"
  export PATH="$runtime_path_prefix${PATH:+:$PATH}"
  case "$runtime_library_variable" in
    DYLD_LIBRARY_PATH)
      export DYLD_LIBRARY_PATH="$runtime_library_prefix${DYLD_LIBRARY_PATH:+:$DYLD_LIBRARY_PATH}"
      ;;
    LD_LIBRARY_PATH)
      export LD_LIBRARY_PATH="$runtime_library_prefix${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
      ;;
    *)
      printf 'Unsupported runtime library-path variable: %s\n' "$runtime_library_variable" >&2
      exit 69
      ;;
  esac
"""

# The block run_orca.sh now runs, cut from the script between its markers.
_SCRIPT = (ROOT / "scripts" / "orca" / "run_orca.sh").read_text(encoding="utf-8")
CURRENT = _SCRIPT.split("# BEGIN runtime environment", 1)[1].split("\n", 1)[1].split(
    "  # END runtime environment\n", 1)[0]

DUMP = ('"$PYTHON_BIN" -c \'import json, os; '
        'print(json.dumps({k: v for k, v in os.environ.items() if k != "_"}, sort_keys=True))\'')


def runtime(path, library, variable="LD_LIBRARY_PATH", variables=None):
    environment = {"path_prepend": path, "library_path_variable": variable,
                   "library_path_prepend": library}
    if variables is not None:
        environment["variables"] = variables
    return {"runtime_id": "synthetic", "environment": environment,
            "validation": {"status": "PASSED"}}


CASES = {
    "linux_unset_library": ({"PATH": "/usr/bin:/bin"}, runtime(
        ["/mpi one/bin"], ["/mpi one/lib"], variables={"PMIX_MCA_gds": "hash",
                                                       "OMPI_MCA_x": "a=b c "})),
    "linux_inherited_library": ({"PATH": "/usr/bin:/bin", "LD_LIBRARY_PATH": "/old/lib"},
                                runtime(["/m/bin", "/m/bin2"], ["/m/lib", "/m/lib64"], variables={})),
    "linux_empty_library_and_lists": ({"PATH": "/usr/bin", "LD_LIBRARY_PATH": ""},
                                      runtime([], [])),
    "darwin_inherited_library": ({"PATH": "/usr/bin", "DYLD_LIBRARY_PATH": "/old:/older",
                                  "LD_LIBRARY_PATH": "/untouched"},
                                 runtime(["/m/bin"], ["/m/lib"], "DYLD_LIBRARY_PATH",
                                         {"PMIX_MCA_gds": "hash"})),
    "variables_feed_composition": ({"PATH": "/usr/bin"}, runtime(
        ["/m/bin"], ["/m/lib"], variables={"PATH": "/contract/path",
                                           "LD_LIBRARY_PATH": "/contract/lib"})),
    "empty_inherited_path": ({"PATH": ""}, runtime(["/m/bin"], ["/m/lib"])),
}


class OrcaRuntimeEnvironmentTests(unittest.TestCase):
    def exported(self, shell: str, block: str, inherited: dict[str, str],
                 value: dict[str, object]) -> subprocess.CompletedProcess[str]:
        # /bin/bash may drop DYLD_* at exec, so the inherited values are set in-shell.
        assignments = "".join(f"export {name}={shlex.quote(item)}\n"
                              for name, item in inherited.items())
        script = (f". {shlex.quote(str(RUNTIME_PYTHON))}\nset -euo pipefail\n"
                  "unset DYLD_LIBRARY_PATH LD_LIBRARY_PATH\n" + assignments
                  + "runtime_json=$CMW_TEST_RUNTIME\n" + block + "\n" + DUMP + "\n")
        environment = {name: item for name, item in os.environ.items()
                       if not name.startswith(("DYLD_", "LD_LIBRARY"))}
        return subprocess.run(
            (shell, "-c", script),
            env={**environment, "PYTHON_BIN": sys.executable,
                 "CMW_TEST_RUNTIME": json.dumps(value)},
            capture_output=True, text=True, timeout=60,
        )

    def test_current_block_exports_the_legacy_environment_exactly(self) -> None:
        self.assertIn("runtime-env", CURRENT)
        for shell in SHELLS:
            for name, (inherited, value) in CASES.items():
                with self.subTest(shell=shell, case=name):
                    legacy = self.exported(shell, LEGACY, inherited, value)
                    current = self.exported(shell, CURRENT, inherited, value)
                    self.assertEqual(legacy.returncode, 0, legacy.stderr)
                    self.assertEqual(current.returncode, 0, current.stderr)
                    self.assertEqual(json.loads(current.stdout), json.loads(legacy.stdout))

    def test_malformed_environment_stops_with_the_runtime_status(self) -> None:
        for shell in SHELLS:
            for value in (runtime(["/m/bin"], ["/m/lib"], "PATH"),
                          runtime(["/m/bin"], ["/m/lib"], variables={"bad name": "x"}),
                          runtime(["/m/bin"], ["/m/lib"], variables={"X": "a\nb"})):
                with self.subTest(shell=shell, value=value):
                    current = self.exported(shell, CURRENT, {"PATH": "/usr/bin"}, value)
                    self.assertEqual(current.returncode, 69)
                    self.assertEqual(current.stdout, "")
                    self.assertIn("ORCA runtime environment", current.stderr)


if __name__ == "__main__":
    unittest.main()
