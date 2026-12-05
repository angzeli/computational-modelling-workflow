# Process health boundary

`cmw.core.process_health` follows one explicitly owned root PID and its
descendants. It aggregates sampled CPU use and resident memory, tolerates
descendant turnover, and can compare the size and modification time of
explicitly selected files. Small comparison state is written atomically to a
caller-selected path.

The default backend reads the process tree through psutil. Per-process CPU is
the lifetime average (CPU time over elapsed time, as Linux `ps` reports it); a
field the operating system withholds stays unknown, and zombies count as
exited. The sampler and clock are injectable so the classification remains
deterministic in tests and another platform backend can be added later.

Health is advisory operational evidence only. `ACTIVE`, `WAITING`,
`POSSIBLY_STALLED`, and `UNKNOWN` do not mean that a calculation terminated
normally, converged, or produced a scientifically valid result. The monitor
never terminates a process; that policy remains with its owning workflow.

## Shared process identity

`cmw.core.process_identity` is the one local process identity used by Jobs
ownership, stage locks, attempt cleanup and the release gate. `capture(pid)`
records the host, kernel boot session, PID and kernel start token; `observe`
compares such a record with this host and returns `VERIFIED`, `GONE` or
`UNVERIFIABLE`. `GONE` needs positive evidence: a different boot session, a
different start token at the same PID, or kernel-confirmed absence. Any other
failure, another host or an exited-but-unreaped process is `UNVERIFIABLE`, and
callers treat it as possibly active.

Stage locks written now use owner schema 2, which stores the captured identity:
`GONE` is `STALE_LOCAL`, `VERIFIED` is `ACTIVE_LOCAL` and `UNVERIFIABLE` is
`UNCERTAIN`. A lock is refused when its owner cannot be identified. Schema 1
lock files (PID and host only) remain readable and keep the bare PID probe;
other schema versions are `UNCERTAIN`.

## Startup workload release gate

`cmw.core.process_gate` is a separate read-only release predicate, not a health
classification or scientific validator. It snapshots caller-selected processes
for one UID, tracks PID/start-token identities and observed descendants across
reparenting, and ignores later independent matching workloads. Process groups
are followed only while their leader is an admitted live member, never merely
because a terminal or ancestor shares a group. Empty startup selection fails
closed unless the caller explicitly permits it; sampling errors also fail closed.

The backend enumerates processes with psutil and keys each one by the kernel
start token of `cmw.core.process_identity` (microseconds on macOS, clock ticks
on Linux), so PID reuse is detected at that resolution. A process whose token
changes while it is read is omitted from that sample; any other unreadable
process fails closed. It has been smoke-tested on macOS; Linux runtime
compatibility remains unverified. The macOS token follows the wall clock, so a
backward clock step between a parent's and a child's start could leave that
child unattached. Polling cannot observe a child born and orphaned entirely
between samples. A zombie is treated as exited. The injected sampler, sleep and
clock support deterministic tests and caller-owned cancellation without
signalling watched processes.
Executable-name selection, job paths, launch commands, settling periods and
campaign failure policies belong to callers, not this primitive.
