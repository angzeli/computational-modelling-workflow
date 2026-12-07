#!/usr/bin/env bash
# The caller pins the interpreter. Preserve a virtual environment's symlink path;
# resolving it to the underlying binary would lose the selected environment.
case ${PYTHON_BIN-} in
  /*) ;;
  *) printf 'PYTHON_BIN must name an explicit absolute Python executable; PATH lookup is not allowed\n' >&2; exit 64;;
esac
if [[ ! -f "$PYTHON_BIN" || ! -x "$PYTHON_BIN" ]]; then
  printf 'PYTHON_BIN is not an executable file: %s\n' "$PYTHON_BIN" >&2
  exit 64
fi
export PYTHON_BIN
export PYTHONDONTWRITEBYTECODE=1
unset PYTHONHOME
# Source checkouts bind only their own package. Inherited import paths may belong
# to another Python minor version; installed assets use their pinned environment.
cmw_python_root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)
if [[ -f "$cmw_python_root/src/cmw/__init__.py" ]]; then
  export PYTHONPATH="$cmw_python_root/src"
else
  unset PYTHONPATH
fi
unset cmw_python_root

# Shared bridges to CMW's machine-readable Python commands. Python owns parsing,
# validation and environment composition; these helpers only move its results
# into shell variables and the environment, one Python process per document.
# Bash 3.2 compatible (no mapfile, namerefs or associative arrays); internal
# names carry a __cmw_ prefix so dynamic scoping never shadows a caller's name.
# A trap that runs `return` leaves the innermost function, so code inside such
# a trap window reads fields with the cmw_json_fields pattern below instead of
# calling a function in its own frame.

# cmw_json_fields SOURCE SPEC...
# Print each SPEC of one JSON document (a file, or - for standard input) from a
# single `python -m cmw.core.json_fields` call, NUL-terminated, then the marker
# cmw:complete; nothing is printed when any SPEC fails. SPEC is a dotted path; a
# trailing ? turns a missing key into an empty value instead of an error
# (grammar in cmw/core/json_fields.py; quote a SPEC holding ? or [ so it is
# never globbed). Read it in the current shell and accept the fields only when
# the marker follows them:
#   fields=(); while IFS= read -r -d '' f; do fields+=("$f"); done \
#     < <(cmw_json_fields - SPEC... <<<"$json")
cmw_json_fields() {
  "$PYTHON_BIN" -m cmw.core.json_fields -- "$@" && printf 'cmw:complete\0'
}

# cmw_json_assign SOURCE NAME=SPEC...
# Assign each SPEC of one JSON document to NAME through cmw_json_fields. Nothing
# is assigned unless every field was read; the status is then 1, like the
# unguarded one-liners it replaced.
cmw_json_assign() {
  local __cmw_source=$1 __cmw_item __cmw_index=0
  local __cmw_names=() __cmw_specs=() __cmw_values=()
  shift
  for __cmw_item in "$@"; do
    __cmw_names+=("${__cmw_item%%=*}")
    __cmw_specs+=("${__cmw_item#*=}")
  done
  while IFS= read -r -d '' __cmw_item; do
    __cmw_values+=("$__cmw_item")
  done < <(cmw_json_fields "$__cmw_source" "${__cmw_specs[@]}")
  if ((${#__cmw_values[@]} != $# + 1)) || [[ ${__cmw_values[$#]} != cmw:complete ]]; then
    return 1
  fi
  while ((__cmw_index < $#)); do
    printf -v "${__cmw_names[__cmw_index]}" '%s' "${__cmw_values[__cmw_index]}"
    __cmw_index=$((__cmw_index + 1))
  done
}

# cmw_export0 COMMAND...
# Run COMMAND, which prints NUL-terminated NAME=value pairs, and export them in
# order. Nothing is exported unless COMMAND exited 0; its unterminated output (a
# failure document) is copied to stderr and the status is then 1.
cmw_export0() {
  local __cmw_item __cmw_index=0 __cmw_pairs=()
  while IFS= read -r -d '' __cmw_item; do
    __cmw_pairs+=("$__cmw_item")
  done < <("$@" && printf 'cmw:complete\0')
  [[ -z $__cmw_item ]] || printf '%s\n' "$__cmw_item" >&2
  if ((${#__cmw_pairs[@]} == 0)) ||
    [[ ${__cmw_pairs[${#__cmw_pairs[@]} - 1]} != cmw:complete ]]; then
    return 1
  fi
  while ((__cmw_index < ${#__cmw_pairs[@]} - 1)); do
    export "${__cmw_pairs[__cmw_index]}" || return 1
    __cmw_index=$((__cmw_index + 1))
  done
}

# cmw_lock_acquire MODULE ACQUIRE-ARGUMENT...
# Acquire a stage lock through MODULE's shared `lock acquire` command. Call it
# in a command substitution, so the caller's signal traps keep acting on the
# caller exactly as for the inline command it replaced:
#   lock_output=$(cmw_lock_acquire MODULE --lock ...) || <refused>
#   lock_token=$lock_output
# It prints the owner token, or prints the command's JSON and returns its
# status (5 when the lock is held). A token that cannot be read prints nothing
# and returns 1.
cmw_lock_acquire() {
  local __cmw_module=$1 __cmw_json __cmw_token __cmw_status=0
  shift
  __cmw_json=$("$PYTHON_BIN" -m "$__cmw_module" lock acquire "$@") || __cmw_status=$?
  if ((__cmw_status != 0)); then
    printf '%s\n' "$__cmw_json"
    return "$__cmw_status"
  fi
  cmw_json_assign - __cmw_token=owner.token <<<"$__cmw_json" || return
  printf '%s\n' "$__cmw_token"
}

# cmw_lock_release MODULE LOCK TOKEN
# Release an owned stage lock, discarding the command's JSON. The status is the
# command's: 5 when TOKEN no longer owns LOCK.
cmw_lock_release() {
  "$PYTHON_BIN" -m "$1" lock release --lock "$2" --token "$3" >/dev/null
}
