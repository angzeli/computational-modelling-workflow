#!/usr/bin/env bash
# The PBS node probe (#81 Phase 2). It prints the compute-node facts that fact
# F14 needs as KEY=VALUE lines on standard output, then stays alive for about
# 30 s so the job can be seen running and cancelled. It only reads, takes no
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
sleep 30
exit 0
