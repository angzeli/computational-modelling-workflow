#!/usr/bin/env bash
# Build/install orchestration; Python performs installed behavior validation.
set -euo pipefail
source_root=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd -P)
check_root=${1:?usage: check_artifacts.sh NEW_EXTERNAL_DIRECTORY}
python_exe=${PYTHON_BIN:-python3}
mkdir -m 700 "$check_root"
check_root=$(cd "$check_root" && pwd -P)
case "$check_root/" in "$source_root/"*) printf 'Artifact checks require a directory outside the checkout\n' >&2; exit 64;; esac
mkdir -p "$check_root/dist" "$check_root/driver/tests/jobs" "$check_root/driver/tests/nodes" "$check_root/driver/tests/periodic/vasp" "$check_root/driver/tests/progress" "$check_root/tmp"
export TMPDIR="$check_root/tmp" PYTHONDONTWRITEBYTECODE=1
unset PYTHONPATH
if [[ ${CMW_ARTIFACT_OFFLINE:-0} == 1 ]]; then
  # Explicit local mode uses the installed backend and uv's existing cache only.
  (cd "$source_root" && "$python_exe" -m hatchling build -t wheel -t sdist -d "$check_root/dist")
else
  "$python_exe" -m build --outdir "$check_root/dist" "$source_root"
fi
"$python_exe" "$source_root/tests/distribution_hygiene.py" --source-root "$source_root" \
  --artifact "$check_root"/dist/*.whl --artifact "$check_root"/dist/*.tar.gz
cp "$source_root/tests/installed_smoke.py" "$check_root/driver/smoke.py"
cp "$source_root/tests/fixture_processes.py" "$check_root/driver/tests/"
cp "$source_root/tests/python_fixture.py" "$check_root/driver/tests/"
: > "$check_root/driver/tests/__init__.py"
: > "$check_root/driver/tests/jobs/__init__.py"
: > "$check_root/driver/tests/nodes/__init__.py"
cp "$source_root/tests/nodes/"{acceptance,bytecode_acceptance,stock_bytecode_acceptance}.py "$check_root/driver/tests/nodes/"
cp "$source_root/tests/jobs/"{isolated_runtime,lifecycle_evidence,progress_acceptance,progress_extension_fixture,suspension_acceptance}.py "$check_root/driver/tests/jobs/"
: > "$check_root/driver/tests/periodic/__init__.py"
: > "$check_root/driver/tests/periodic/vasp/__init__.py"
cp "$source_root/tests/periodic/vasp/"{result_fixtures,result_case,runner_case,handoff_case,fake_handoff_runner}.py "$check_root/driver/tests/periodic/vasp/"
: > "$check_root/driver/tests/progress/__init__.py"
cp "$source_root/tests/progress/orca_fixtures.py" "$check_root/driver/tests/progress/"
case "${CMW_ARTIFACT_MODES:-all}" in
  all) artifact_modes=(core jobs sdist editable);;
  readiness) artifact_modes=(core jobs);;
  core) artifact_modes=(core);;
  *) printf 'CMW_ARTIFACT_MODES must be all, readiness or core\n' >&2; exit 64;;
esac
for kind in "${artifact_modes[@]}"; do
  env_root="$check_root/env-$kind"
  "$python_exe" -m venv "$env_root"
  wheel=("$check_root"/dist/*.whl)
  sdist=("$check_root"/dist/*.tar.gz)
  case "$kind" in
    core) install_args=("${wheel[0]}");;
    jobs) install_args=("${wheel[0]}[jobs,structure]");;
    sdist) install_args=("${sdist[0]}[jobs,structure]");;
    editable) install_args=(-e "$source_root[jobs,structure]");;
  esac
  if [[ ${CMW_ARTIFACT_OFFLINE:-0} == 1 ]]; then
    "${UV_BIN:-uv}" pip install --offline --python "$env_root/bin/python" "${install_args[@]}"
    "${UV_BIN:-uv}" pip check --python "$env_root/bin/python"
  else
    "$env_root/bin/python" -m pip install "${install_args[@]}"
    "$env_root/bin/python" -m pip check
  fi
  (
    cd "$check_root/driver"
    "$env_root/bin/python" smoke.py --kind "$kind" --output "$check_root/result-$kind" --source-root "$source_root"
  )
done
