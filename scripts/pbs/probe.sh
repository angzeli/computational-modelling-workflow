#!/usr/bin/env bash
# The PBS node probe (#81 Phase 2). It prints the compute-node facts that fact
# F14 needs as KEY=VALUE lines on standard output, then stays alive for about
# two minutes: over SSH to a network filesystem a cancel needs about a minute to
# reach PBS, and it must find the job still running. It only reads, takes no
# arguments and writes nothing but its own output. Facts a host does not
# provide are printed empty.
set -u
if (($#)); then
  printf 'The PBS probe takes no arguments\n' >&2
  exit 64
fi
# One line per fact: a value that spans lines is joined with semicolons.
fact() { printf '%s=%s\n' "$1" "${2//$'\n'/;}"; }
quiet() { { "$@"; } 2>/dev/null; }
# How long PBS leaves between TERM and KILL is open (F05), so a stop is recorded
# with its time before the probe ends by that same signal.
stopped() {
  trap '' TERM
  fact term_received_at "$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
  trap - TERM
  kill -TERM "$$"
}
trap stopped TERM
# Fields after the command name in /proc/PID/stat: state, ppid, pgrp, session.
read -r -a process <<<"$(quiet cat "/proc/$$/stat" | sed 's/.*) //')"
fact machine_id "$(quiet cat /etc/machine-id)"
fact boot_id "$(quiet cat /proc/sys/kernel/random/boot_id)"
fact pbs_jobid "${PBS_JOBID-}"
fact attempt_id "${CMW_JOBS_ATTEMPT_ID-}"
fact pid "$$"
fact process_group "${process[2]-}"
fact session "${process[3]-}"
fact working_directory "$PWD"
fact directory_device_inode "$(quiet stat -c '%d %i' .)"
fact filesystem_id_type "$(quiet stat -f -c '%i %T' .)"
fact cgroup "$(quiet cat "/proc/$$/cgroup")"
sleep 120
exit 0
