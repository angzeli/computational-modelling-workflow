#!/bin/bash
# Run one read-only PBS client for a scheduler-backed node (#81, AGENTS §11).
# Shell owns the client's launch, descriptors and output bounds. Python passes
# the enrolled absolute client path and fixed arguments, validates job IDs
# between calls, and interprets the result.
# Usage: pbs_client.sh LIMIT CLIENT [ARG...]
# Exit: the client's own status. A refusal launches nothing: it exits 125 with
# the marker below on stderr, because a client may also exit 125 by itself.
set -u
refuse() {
    printf 'cmw-pbs-client refused: %s\n' "$1" >&2
    exit 125
}
[[ $# -ge 2 ]] || refuse 'a limit and a client are required'
limit=$1
client=$2
shift 2
[[ $limit =~ ^[1-9][0-9]{0,9}$ ]] || refuse 'the output limit is not a positive integer'
[[ $client == /* && -f $client && -x $client ]] || refuse 'the client is not an absolute executable path'
case ${client##*/} in
    qselect|qstat) ;;
    *) refuse 'the client is not an allowed PBS client' ;;
esac
# head stops reading one byte past the limit, so the client gets SIGPIPE and
# an oversized reply is refused by length without ever being buffered whole.
"$client" "$@" </dev/null 2> >(head -c 4096 >&2) | head -c "$((limit + 1))"
exit "${PIPESTATUS[0]}"
