#!/usr/bin/env bash
set -euo pipefail

# Shared operational runner for public FMO/ESP entrypoints. This script owns
# locks, process launch, descriptors, signals, and runtime environment only.

CMW_WORKFLOW_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)
CMW_ROOT=$(cd "$CMW_WORKFLOW_DIR/../.." && pwd -P)
source "$CMW_ROOT/scripts/runtime_python.sh"

# shellcheck source=scripts/multiwfn/multiwfn_runtime.sh
source "$CMW_ROOT/scripts/multiwfn/multiwfn_runtime.sh"

multiwfn_cube_usage() {
  printf '%s\n' \
    "Usage: $0 --source RESULT.json --output DIRECTORY" \
    "          (--grid-spacing-bohr VALUE | --fragments FILE --config FILE)" \
    "          [--grid-origin-bohr X Y Z --grid-dimensions NX NY NZ]   (ESP only)" \
    "          [--diagnostic-isovalue V] [--max-boundary-density V]" \
    "          [--max-electron-discrepancy V]                         (ESP only)" \
    "          [--multiwfn-exe FILE]" \
    "          [--settings-source FILE] [--threads N] [--plan]" >&2
}

multiwfn_cube_main() {
  local operation=$1
  shift
  local source_result="" output_root="" grid_spacing="" settings_source=""
  local fragment_path="" igmh_config="" grid_args=() diagnostic_args=()
  local cli_threads="" plan_only=0 plan_json prepare_json prepared_plan="" prepared_json=""
  local prepared_profile=""
  while (($#)); do
    case "$1" in
      --prepared-plan) prepared_plan=${2:?}; shift 2 ;;
      --source) source_result=${2:?}; shift 2 ;;
      --output) output_root=${2:?}; shift 2 ;;
      --grid-spacing-bohr) grid_spacing=${2:?}; shift 2 ;;
      --grid-origin-bohr) grid_args+=("$1" "${2:?}" "${3:?}" "${4:?}"); shift 4 ;;
      --grid-dimensions) grid_args+=("$1" "${2:?}" "${3:?}" "${4:?}"); shift 4 ;;
      --diagnostic-isovalue) diagnostic_args+=(--isovalue "${2:?}"); shift 2 ;;
      --max-boundary-density|--max-electron-discrepancy) diagnostic_args+=("$1" "${2:?}"); shift 2 ;;
      --fragments) fragment_path=${2:?}; shift 2 ;;
      --config) igmh_config=${2:?}; shift 2 ;;
      --multiwfn-exe) MULTIWFN_EXE=${2:?}; shift 2 ;;
      --settings-source) settings_source=${2:?}; shift 2 ;;
      --threads) cli_threads=${2:?}; shift 2 ;;
      --plan) plan_only=1; shift ;;
      --json) shift ;;
      --help|-h) multiwfn_cube_usage; return 0 ;;
      *) printf 'Unknown argument: %s\n' "$1" >&2; multiwfn_cube_usage; return 64 ;;
    esac
  done
  if [[ "$operation" != ESP ]] && (( ${#grid_args[@]} + ${#diagnostic_args[@]} )); then
    printf 'Explicit grid and density-diagnostic options are supported only for ESP\n' >&2
    multiwfn_cube_usage
    return 64
  fi
  if [[ -n "$prepared_plan" ]]; then
    prepared_json=$("$PYTHON_BIN" -m cmw.molecular.multiwfn.jobs verify-prepared "$prepared_plan") || return 64
    # A missing profile is a mismatch (64); the other fields are required.
    cmw_json_assign - source_result=source_result output_root=scientific_plan.output_root \
      'prepared_profile=profile?' plan_json=json:scientific_plan <<<"$prepared_json"
    [[ $prepared_profile == "$operation" ]] || return 64
  fi
  if [[ -z "$source_result" || -z "$output_root" ]]; then
    multiwfn_cube_usage
    return 64
  fi
  if [[ -n "$prepared_plan" ]]; then
    : # The versioned prepared plan already checked its operation-specific inputs.
  elif [[ "$operation" == IGMH ]]; then
    if [[ -z "$fragment_path" || -z "$igmh_config" ]]; then
      multiwfn_cube_usage
      return 64
    fi
  elif [[ -z "$grid_spacing" ]]; then
    multiwfn_cube_usage
    return 64
  fi

  local plan_command=(
    "$PYTHON_BIN" -m cmw.molecular.workflows.downstream_cli plan
    --operation "$operation" --source "$source_result" --output "$output_root"
  )
  if [[ "$operation" == IGMH ]]; then
    plan_command+=(--fragments "$fragment_path" --config "$igmh_config")
  else
    plan_command+=(--grid-spacing-bohr "$grid_spacing" ${grid_args[@]+"${grid_args[@]}"})
  fi
  [[ -z "$cli_threads" ]] || plan_command+=(--threads "$cli_threads")
  # A prepared plan already supplied plan_json, its compact scientific plan.
  if [[ -z "$prepared_plan" ]] && ! plan_json=$("${plan_command[@]}"); then
    printf '%s\n' "$plan_json"
    return 64
  fi
  if ((plan_only)); then
    printf '%s\n' "$plan_json"
    return 0
  fi

  local target_path result_path plan_reuse reused_result lock_output
  # Global, not local: the EXIT trap runs after this function returns and must
  # still see them to stop the child/monitor and release the target lock.
  lock_path="" lock_token="" child_pid="" monitor_pid=""
  # A plan without a reuse decision is not reused, as before.
  cmw_json_assign - target_path=target_path result_path=result_path \
    'plan_reuse=reuse.reuse?' <<<"$plan_json"
  # Advisory density diagnostics beside an ESP result; exit 3 only for a failed explicit gate.
  multiwfn_density_diagnostics() {
    [[ "$operation" == ESP ]] || return 0
    local diagnostics status=0
    diagnostics=$("$PYTHON_BIN" -m cmw.molecular.workflows.downstream_cli diagnose \
      --result "$result_path" --stderr-summary \
      ${diagnostic_args[@]+"${diagnostic_args[@]}"}) || status=$?
    if ((status != 0 && status != 3)); then
      printf 'Density diagnostics failed: %s\n' "$diagnostics" >&2
      return 70
    fi
    return "$status"
  }
  if [[ $plan_reuse == True ]]; then
    printf '[REUSED] %s\n' "$result_path" >&2
    cmw_json_assign "$result_path" reused_result=pretty:
    printf '%s\n' "$reused_result"
    multiwfn_density_diagnostics
    return
  fi

  lock_path=${target_path}.lock
  cleanup_multiwfn_workflow() {
    local status=$?
    trap - EXIT INT TERM
    if [[ -n "${child_pid:-}" ]] && kill -0 "$child_pid" 2>/dev/null; then
      kill -TERM "$child_pid" 2>/dev/null || true
      wait "$child_pid" 2>/dev/null || true
    fi
    if [[ -n "${monitor_pid:-}" ]] && kill -0 "$monitor_pid" 2>/dev/null; then
      kill -TERM "$monitor_pid" 2>/dev/null || true
      wait "$monitor_pid" 2>/dev/null || true
    fi
    if [[ -n "${lock_token:-}" ]]; then
      cmw_lock_release cmw.molecular.workflows.downstream_cli \
        "$lock_path" "$lock_token" 2>/dev/null || true
    fi
    return "$status"
  }
  trap cleanup_multiwfn_workflow EXIT
  trap 'return 130' INT
  trap 'return 143' TERM

  lock_output=$(cmw_lock_acquire cmw.molecular.workflows.downstream_cli \
    --lock "$lock_path" --job-id "$target_path" --owner-pid "$$") || return 73
  lock_token=$lock_output

  local prepare_command=(
    "$PYTHON_BIN" -m cmw.molecular.workflows.downstream_cli prepare
    --operation "$operation" --source "$source_result" --output "$output_root"
  )
  if [[ "$operation" == IGMH ]]; then
    prepare_command+=(--fragments "$fragment_path" --config "$igmh_config")
  else
    prepare_command+=(--grid-spacing-bohr "$grid_spacing" ${grid_args[@]+"${grid_args[@]}"})
  fi
  [[ -z "$cli_threads" ]] || prepare_command+=(--threads "$cli_threads")
  if [[ -n "$prepared_plan" ]]; then
    prepare_json=$plan_json
  elif ! prepare_json=$("${prepare_command[@]}"); then
    printf '%s\n' "$prepare_json"
    return 64
  fi
  local attempt_directory runtime_path menu_path source_wavefunction source_geometry
  local prepared_field prepared_fields=()
  # Read here, not through cmw_json_assign: the INT/TERM traps `return`, and a
  # helper's frame would absorb that return and let this function continue.
  while IFS= read -r -d '' prepared_field; do
    prepared_fields+=("$prepared_field")
  done < <(cmw_json_fields - attempt_directory source.wavefunction_path \
    source.geometry_path <<<"$prepare_json")
  ((${#prepared_fields[@]} == 4)) && [[ ${prepared_fields[3]} == cmw:complete ]] || exit 1
  attempt_directory=${prepared_fields[0]}
  source_wavefunction=${prepared_fields[1]}
  source_geometry=${prepared_fields[2]}
  runtime_path=$attempt_directory/runtime.json
  menu_path=$attempt_directory/menu.in
  if [[ -n "$cli_threads" ]]; then
    MULTIWFN_NTHREADS=$cli_threads
  fi
  if [[ -n "$prepared_plan" ]]; then
    multiwfn_runtime_load "$runtime_path"
  else
    multiwfn_runtime_prepare "$attempt_directory" "$runtime_path" "$settings_source"
    local menu_json
    menu_json=$("$PYTHON_BIN" -m cmw.molecular.workflows.downstream_cli menu \
      --target "$target_path" --runtime "$runtime_path" --destination "$menu_path") || {
        # e.g. an explicit grid on a Multiwfn version without a qualified menu.
        printf '%s\n' "$menu_json"
        return 64
      }
  fi

  export CMW_MULTIWFN_OPERATION=$operation CMW_SOURCE_GEOMETRY=$source_geometry
  multiwfn_health_monitor() {
    local owned_pid=$1 attempt=$2 interval=${CMW_HEALTH_INTERVAL:-30}
    local sleep_pid=""
    trap '
      if [[ -n "${sleep_pid:-}" ]]; then kill "$sleep_pid" 2>/dev/null || true; fi
      exit 0
    ' INT TERM
    while kill -0 "$owned_pid" 2>/dev/null; do
      "$PYTHON_BIN" -m cmw.molecular.multiwfn.cli health \
        --pid "$owned_pid" --state "$attempt/health-state.json" \
        --activity "$attempt/multiwfn.log" --threads "$MULTIWFN_NTHREADS" \
        --history "$attempt/health-history.jsonl" \
        >"$attempt/health-latest.json" 2>/dev/null || true
      sleep "$interval" &
      sleep_pid=$!
      wait "$sleep_pid" || return 0
      sleep_pid=""
    done
  }
  multiwfn_jobs_event "$attempt_directory" launch_requested
  set +e
  (
    # The parent owns the stage lock; runtime must not restore its cleanup trap.
    trap - EXIT INT TERM
    cd "$attempt_directory"
    multiwfn_runtime_launch "$source_wavefunction" <menu.in >multiwfn.log 2>multiwfn.stderr
  ) &
  child_pid=$!
  multiwfn_health_monitor "$child_pid" "$attempt_directory" &
  monitor_pid=$!
  wait "$child_pid"
  local process_status=$?
  printf '%s\n' "$process_status" > "$attempt_directory/process.exitcode"
  multiwfn_jobs_event "$attempt_directory" process_exited "$process_status"
  child_pid=""
  kill -TERM "$monitor_pid" 2>/dev/null || true
  wait "$monitor_pid" 2>/dev/null || true
  monitor_pid=""
  set -e
  multiwfn_jobs_event "$attempt_directory" validation_started
  if [[ -n "$prepared_plan" ]]; then
    "$PYTHON_BIN" -m cmw.molecular.multiwfn.jobs verify-finalize "$prepared_plan" >/dev/null || {
      multiwfn_jobs_event "$attempt_directory" validation_failed
      return 70
    }
  fi
  if ((process_status != 0)); then
    local failure_json
    failure_json=$("$PYTHON_BIN" -m cmw.molecular.workflows.downstream_cli finalize \
      --target "$target_path" --runtime "$runtime_path" --menu "$menu_path" \
      --attempt-directory "$attempt_directory" --process-exit-code "$process_status" \
      --repository "$CMW_ROOT" 2>/dev/null || true)
    printf 'Multiwfn %s attempt failed with status %d; diagnostics retained in %s\n' \
      "$operation" "$process_status" "$attempt_directory" >&2
    [[ -z "$failure_json" ]] || printf '%s\n' "$failure_json" >&2
    multiwfn_jobs_event "$attempt_directory" validation_failed
    return "$process_status"
  fi
  "$PYTHON_BIN" -m cmw.molecular.workflows.downstream_cli normalize \
    --target "$target_path" --attempt-directory "$attempt_directory" >/dev/null || {
      multiwfn_jobs_event "$attempt_directory" validation_failed
      return 70
    }
  local final_json
  final_json=$("$PYTHON_BIN" -m cmw.molecular.workflows.downstream_cli finalize \
    --target "$target_path" --runtime "$runtime_path" --menu "$menu_path" \
    --attempt-directory "$attempt_directory" --process-exit-code "$process_status" \
    --repository "$CMW_ROOT") || {
      printf '%s\n' "$final_json"
      multiwfn_jobs_event "$attempt_directory" validation_failed
      return 70
    }
  multiwfn_jobs_event "$attempt_directory" validation_passed
  cmw_lock_release cmw.molecular.workflows.downstream_cli "$lock_path" "$lock_token"
  lock_token=""
  trap - EXIT INT TERM
  printf '%s\n' "$final_json"
  multiwfn_density_diagnostics
}
