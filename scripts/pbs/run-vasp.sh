#!/usr/bin/env bash
# The cluster VASP runner (#81 Phase 3). The job-side guardian starts it on the
# job's first compute node, with every setting explicit in its arguments and the
# enrolled site values in CMW_VASP_SITE. It never submits, retries or queues
# anything. cmw.periodic.vasp.cluster_run checks and copies the inputs, times the
# stop and closes the record; this script owns the environment, the launch and
# the signals.
#
# Exit status: VASP's own, or 65 for refused inputs or an unexpected version,
# 66 for an unusable cluster environment, 143 when the job was told to end.
set -u
. "$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)/runtime_python.sh"
steps=(-B -P -m cmw.periodic.vasp.cluster_run)
output='' record='' stopped=0

# PBS leaves an unknown, possibly very short, time between TERM and KILL, so the
# last line is written here rather than by another Python process.
terminated() {
  [[ -z $record ]] || printf 'launcher_status: 143\nstate: TERMINATED\n' >>"$record"
  exit 143
}
# The guardian forwards TERM to this whole process group, so every child gets it.
trap 'stopped=1' TERM INT

plan=$("$PYTHON_BIN" "${steps[@]}" stage "$0" "$@")
status=$?
((stopped)) && terminated
((status == 0)) || exit "$status"
cmw_json_assign - output=output binary=binary launcher=launcher ranks=ranks \
  stop_tag=stop_tag stop_at=stop_at abort_at=abort_at \
  module_init=module_init module_names=modules <<<"$plan"
status=$?
[[ -z $output ]] || record=$output/RUN_METADATA.txt
((stopped)) && terminated # The one forwarded TERM has passed; nothing would stop VASP later.
((status == 0)) || exit 65
IFS=' ' read -r -a modules <<<"$module_names" # The stage step refuses names with spaces.

refuse() {
  printf 'cmw-vasp: %s\n' "$1" >&2
  printf 'failure: %s\n' "${1//$'\n'/; }" >>"$record"
  exit 66
}

# Runs in its own subshell, so that no module or variable of VASP's reaches CMW's
# Python, and none of CMW's reaches VASP.
launch() {
  local name path missing version
  unset PYTHONPATH PYTHON_BIN PYTHONDONTWRITEBYTECODE CMW_VASP_SITE CMW_VASP_PARENT
  set +u # Module systems read variables that may be unset.
  . "$module_init" # Its status says little: working init files can end with a failed test.
  command -v module >/dev/null || refuse 'The module system could not be initialized'
  module purge
  module load "${modules[@]}" || refuse 'A module could not be loaded'
  # Some module systems report success for a module they did not load.
  for name in "${modules[@]}"; do
    case ":${LOADEDMODULES-}:" in
      *":$name:"* | *":$name/"*) ;;
      *) refuse "Module $name is not loaded" ;;
    esac
  done
  export OMP_NUM_THREADS=1 MKL_NUM_THREADS=1
  ulimit -s unlimited || refuse 'The stack limit could not be removed'
  path=$(command -v "$launcher") || refuse "The MPI launcher $launcher was not found"
  missing=$(ldd "$binary" 2>&1) || refuse "The libraries of VASP could not be checked: $missing"
  missing=$(grep 'not found' <<<"$missing") && refuse "VASP misses a library: $missing"
  version=$("$path" --version 2>/dev/null | head -n 1)
  printf 'modules: %s\nlauncher_path: %s\nlauncher_version: %s\n' \
    "$LOADEDMODULES" "$path" "$version" >>"$record"
  cd "$output" || refuse 'The run directory is unavailable'
  exec "$path" -np "$ranks" "$binary" </dev/null >stdout.log 2>stderr.log
}

(launch) &
child=$!
timer=''
if [[ $stop_at != 0 || $abort_at != 0 ]]; then
  # A plain command: a function or a list here would put a shell between this
  # script and Python, and killing that shell would leave the timer behind.
  "$PYTHON_BIN" "${steps[@]}" timer "$output" "$stop_tag" "$stop_at" "$abort_at" &
  timer=$!
fi
while :; do
  wait "$child"
  code=$?
  kill -0 "$child" 2>/dev/null || break # A signal can end `wait` before the child ends.
done
# The guardian keeps the nodes until this group is empty, so the timer ends first.
if [[ -n $timer ]]; then
  { kill "$timer"; wait "$timer"; } 2>/dev/null
fi
((stopped)) && terminated
"$PYTHON_BIN" "${steps[@]}" finish "$output" "$code"
status=$?
((stopped && status > 128)) && terminated
exit "$status"
