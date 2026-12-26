#!/bin/bash
# Run one PBS client for a scheduler-backed node (#81, AGENTS §11).
# Shell owns the client's launch, descriptors and output bounds, and refuses any
# call outside the fixed shapes below. Python passes the enrolled absolute client
# path, validates job IDs between calls, and interprets the result.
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
is_id() { [[ $1 =~ ^[A-Za-z0-9][][A-Za-z0-9_.@+-]{0,254}$ ]]; }
case ${client##*/} in
    qselect)  # One user's jobs, history included; optionally only those of one name.
        [[ ($# -eq 3 || ($# -eq 5 && $4 == -N && $5 =~ ^cmw-[0-9a-f]{8}-[1-9][0-9]?$)) \
            && $1 == -x && $2 == -u && $3 =~ ^[A-Za-z0-9_][A-Za-z0-9_.@+-]*$ ]] || refuse 'unexpected qselect arguments' ;;
    qstat)  # Full records of the named jobs, history included.
        [[ $# -ge 5 && $1 == -x && $2 == -f && $3 == -F && $4 == json ]] || refuse 'unexpected qstat arguments'
        for id in "${@:5}"; do is_id "$id" || refuse 'malformed job ID'; done ;;
    qsub)  # One generated script; everything else is in its directives. Without -f, qsub leaves a
        # background process that can keep the pipes below open long after the reply.
        [[ $# -eq 2 && $1 == -f && $2 == /*/pbs-*/job.sh && -f $2 && ! -L $2 && -O $2 ]] || refuse 'unexpected qsub arguments' ;;
    qdel)
        { [[ $# -eq 1 ]] && is_id "$1"; } || refuse 'unexpected qdel arguments' ;;
    *) refuse 'the client is not an allowed PBS client' ;;
esac
# head stops reading one byte past the limit, so the client gets SIGPIPE and
# an oversized reply is refused by length without ever being buffered whole.
"$client" "$@" </dev/null 2> >(head -c 4096 >&2) | head -c "$((limit + 1))"
exit "${PIPESTATUS[0]}"
