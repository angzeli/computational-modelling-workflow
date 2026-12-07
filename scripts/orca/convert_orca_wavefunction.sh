#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)
REPO_ROOT=$(cd "$SCRIPT_DIR/../.." && pwd -P)
source "$REPO_ROOT/scripts/runtime_python.sh"

source_result=""
output_root=""
converter=""
spin_mode=""

usage() {
  printf '%s\n' \
    "Usage: $0 --source RESULT.json --output DIRECTORY" \
    "          --converter ORCA_2MKL --spin-mode restricted|unrestricted"
}

while (($#)); do
  case "$1" in
    --source) source_result=${2:?}; shift 2 ;;
    --output) output_root=${2:?}; shift 2 ;;
    --converter) converter=${2:?}; shift 2 ;;
    --spin-mode) spin_mode=${2:?}; shift 2 ;;
    --help|-h) usage; exit 0 ;;
    *) printf 'Unknown argument: %s\n' "$1" >&2; usage >&2; exit 64 ;;
  esac
done

if [[ -z "$source_result" || -z "$output_root" || -z "$converter" || -z "$spin_mode" ]]; then
  usage >&2
  exit 64
fi

set +e
plan_json=$("$PYTHON_BIN" -m cmw.molecular.orca.conversion_cli plan \
  --source "$source_result" --output "$output_root" \
  --converter "$converter" --spin-mode "$spin_mode")
plan_status=$?
set -e
# A reused plan prints its result path; a missing one prints empty, as before.
if ((plan_status == 10)); then
  cmw_json_assign - 'reused_path=result_path?' <<<"$plan_json"
  printf '[REUSED] %s\n' "$reused_path"
  exit 0
fi
if ((plan_status != 0)); then
  printf '%s\n' "$plan_json" >&2
  exit "$plan_status"
fi
cmw_json_assign - target_path=target_path <<<"$plan_json"
mkdir -p "$(dirname "$target_path")"
lock_path=${target_path}.lock
lock_output=""
lock_token=""

cleanup() {
  local status=$?
  trap - EXIT INT TERM
  if [[ -n "$lock_token" ]]; then
    cmw_lock_release cmw.molecular.orca.cli "$lock_path" "$lock_token" 2>/dev/null || true
  fi
  exit "$status"
}
trap cleanup EXIT

# A held lock ends the script with the lock command's status (5).
lock_output=$(cmw_lock_acquire cmw.molecular.orca.cli \
  --lock "$lock_path" --job-id "$target_path" --owner-pid "$$")
lock_token=$lock_output

set +e
prepare_json=$("$PYTHON_BIN" -m cmw.molecular.orca.conversion_cli prepare \
  --source "$source_result" --output "$output_root" \
  --converter "$converter" --spin-mode "$spin_mode")
prepare_status=$?
set -e
if ((prepare_status == 10)); then
  cmw_json_assign - 'reused_path=result_path?' <<<"$prepare_json"
  printf '[REUSED] %s\n' "$reused_path"
  exit 0
fi
if ((prepare_status != 0)); then
  printf '%s\n' "$prepare_json" >&2
  exit "$prepare_status"
fi

cmw_json_assign - plan_path=plan_path working_directory=command.working_directory \
  stdout_path=stdout stderr_path=stderr <<<"$prepare_json"

set +e
(
  cd "$working_directory"
  "$converter" wavefunction -molden
) </dev/null >"$stdout_path" 2>"$stderr_path"
process_status=$?
set -e

final_json=$("$PYTHON_BIN" -m cmw.molecular.orca.conversion_cli finalize \
  --plan "$plan_path" --process-exit-code "$process_status") || {
    printf '%s\n' "$final_json" >&2
    exit 70
  }
cmw_lock_release cmw.molecular.orca.cli "$lock_path" "$lock_token"
lock_token=""
trap - EXIT
cmw_json_assign - 'plan_sha256=provenance.conversion_plan_sha256?' <<<"$final_json"
printf '[COMPLETE] %s\n' "$plan_sha256"
