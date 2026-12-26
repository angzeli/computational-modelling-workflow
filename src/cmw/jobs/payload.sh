#!/bin/bash
# Own the payload's descriptors, foreground wait, signals and pinned group leader.
# The guardian gives GO only after persisting group ownership, and RELEASE only
# after all payload members have ended. Never exec away this group leader.
set -u
python_bin=$1
cmw_import_path=$2
receipt=$3
stdout_path=$4
stderr_path=$5
shift 5
trap '' HUP
trap ':' TERM INT
IFS= read -r instruction || exit 125
[[ "$instruction" == GO ]] || exit 125
# Restrict only CMW's log creation; preserve the payload's inherited umask.
(umask 077; : >>"$stdout_path" && : >>"$stderr_path") || exit 125
"$@" </dev/null >>"$stdout_path" 2>>"$stderr_path" &
payload_pid=$!
# A trapped signal interrupts wait and can lose the payload's exit code for good.
# Ignore both only after the fork, so that the payload still receives TERM.
trap '' TERM INT
wait "$payload_pid"
code=$?
# The payload has exited. Ignore TERM/INT through receipt publication and
# RELEASE so the receipt child inherits protection and its wait is uninterrupted.
trap '' TERM INT
/usr/bin/env -u PYTHONHOME PYTHONPATH="$cmw_import_path" "$python_bin" -B -m cmw.jobs.runtime receipt "$receipt" "$code" || exit 125
# Remain the live group leader until the guardian has drained descendants.
while ! IFS= read -r instruction; do
    # A dead guardian is not permission to release this ownership anchor.
    /bin/sleep 1
done
[[ "$instruction" == RELEASE ]] || exit 125
exit 0
