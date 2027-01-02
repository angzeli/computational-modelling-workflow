# Scheduler-backed nodes: PBS Pro design

Status: **Phases 0 to 2 implemented, and Phases 1 and 2 checked live in a
sandbox; no production deployment.** Phase 1a (enrollment and the read-only endpoint) and
Phase 1b (session transport and the read-only lane,
[§8](#8-phase-1b-session-transport-and-lane)) are implemented. The read-only fact
probe ran on 2026-11-20 against one login node and is summarized in
[§6](#6-probe-results). The Phase 1 live check ran on 2026-12-10
([§9](#9-phase-1-live-check)) and completed F06 and F09. One defect it found,
[#191](https://github.com/angzeli/computational-modelling-workflow/issues/191),
was fixed and passed a live re-check the same day. The Phase 2 live probe ran on
2026-12-26 ([§11](#11-phase-2-live-probe)) and completed F04 and F14. F11
(reconnect) is still open. This
document began as the Phase 0 deliverable of
[issue #81](https://github.com/angzeli/computational-modelling-workflow/issues/81).
It extends the [multi-host nodes delta specification](multi-host-nodes.md)
(decisions D01–D34) with decisions S01–S16 for one new node kind, `pbs`. It
introduces no second jobs protocol, manifest, provenance format, portal or
scheduler of CMW's own. The [nodes contract](../cmw-dual-node.md) and
[Jobs contract](../cmw-jobs.md) remain the description of supported behaviour.

The target is a PBS Pro cluster reached through shared login nodes. Its facts
in §1 come from the site's user documentation, and the
[fact probe](#5-fact-probe-checklist) confirms them in a separately authorized
window. Phase 1 must not start from an unconfirmed fact that a decision depends
on. Details that identify the site, such as host, server and queue names,
module versions and filesystem paths, are kept in the owner's local notes and
are not recorded in this repository.

## 1. Baseline on `main`

The current node model assumes each node runs its own Jobs runtime on a
directly attached disk. The target cluster breaks that assumption in these
places:

| Area | Implementation on `main` | Target cluster |
| --- | --- | --- |
| SSH transport | [`transport.py`](../../src/cmw/nodes/transport.py) builds one fixed argv with `BatchMode=yes`, `StrictHostKeyChecking=yes`, `ControlMaster=no` and `ControlPath=none`. Connections use key authentication with a pinned host key. | Key authentication is disabled on the login nodes. Login needs the site password, from the site network or its VPN. |
| Host identity | [`identity.host_evidence`](../../src/cmw/nodes/identity.py) uses the platform UUID on macOS and `/etc/machine-id` on Linux, never a hostname. | The login name resolves to several login nodes. The payload runs on a compute node, which is a different host again. |
| Dispatch | A detached controller on the node dispatches from the queue. The [Jobs limits](../cmw-jobs.md) exclude detached scheduler workers and remote launches. | Login nodes are not for long-running work. PBS decides when and where a job starts. |
| Process ownership | D34 binds ownership to host, boot session, PID and kernel start token. [`runtime.worker`](../../src/cmw/jobs/runtime.py) is the guardian: [`payload.sh`](../../src/cmw/jobs/payload.sh) waits for its `GO` and `RELEASE`. | An endpoint on a login node cannot observe a compute-node process. |
| Storage | [`storage.platform_volume`](../../src/cmw/nodes/storage.py) fails closed on network filesystems. On Linux, `local` requires a `findmnt` source under `/dev/`. | The home filesystem, and a scratch filesystem that deletes files after a fixed period, are network filesystems. |
| Databases | The queue [`Store`](../../src/cmw/jobs/store.py) requires the rollback (`delete`) journal. The #41 project ID ledger opens in WAL mode ([`manifests.py`](../../src/cmw/jobs/manifests.py)). | The SQLite documentation states that WAL does not work over a network filesystem. Rollback-journal locking on that filesystem is unknown. |
| Admission and telemetry | Admission, Bounded Sharing, the external-activity guard ([`activity.project`](../../src/cmw/jobs/activity.py)) and CPU/RAM telemetry are host-local. | PBS owns admission and placement. Jobs are routed by resources, and a queue must not be named. Walltime has a site maximum. |
| Engines | VASP runs through the D31 port runner (`run-vasp.sh`). | Engines come from environment modules. No runner profile exists for the cluster. |
| Reachability | [`contracts.NodeState`](../../src/cmw/nodes/contracts.py) has `REACHABLE`, `UNREACHABLE`, `AUTH_FAILED` and `INCOMPATIBLE`. Polling is every 5 s with a 15 s staleness threshold (D11). | Every new connection would need a password unless a session is reused. |

The existing frontend, protocol 1, JSON-lines endpoint
([`endpoint.serve`](../../src/cmw/nodes/endpoint.py)), held submission, transfer,
request receipts, fetch, review and portal do not depend on these assumptions.
They are reused unchanged.

## 2. Decisions

| ID | Decision |
| --- | --- |
| S01 | Add node kind `pbs` to `cmw nodes`. Its queue is backed by PBS, which replaces the CMW controller and dispatcher on that node only. The node is always an explicit target, with no pooled scheduling or automatic node choice across the Macs and the cluster. Existing node kinds and local Jobs behaviour are unchanged. |
| S02 | Add connection auth mode `session`. The user opens an OpenSSH master themselves and types the password there. CMW attaches with `ControlPath=<enrolled socket>`, `ControlMaster=no` and `BatchMode=yes`. It never creates a master, never prompts, and never reads, stores or forwards a credential. The enrolled socket must be an absolute path in a directory owned by the user with mode 0700. Key-authenticated connections keep their current argv. |
| S03 | A missing or expired master is a new immediate portal state, `AUTH_REQUIRED`, distinct from `AUTH_FAILED`. Before each connection attempt, the frontend checks the master with `ssh -O check` on the enrolled socket. If the check fails, the frontend makes no connection attempt and shows the one command the user runs. If the master disappears between the check and the attempt, `BatchMode` makes the attempt fail without a prompt. That failure is reported as `AUTH_REQUIRED` when a repeated check also fails, and as an ordinary transport failure otherwise (refined in Phase 1b, §8: through a master CMW never authenticates, so there is no authentication failure to report). `AUTH_REQUIRED` resets the transport-failure count and never counts toward the D10 three-failure rule. It is a frontend state, not a protocol-1 error code. |
| S04 | A connection pins one login node by its `/etc/machine-id`, checked on every reply as for any Linux node. CMW cannot check the SSH host key itself, because ssh does no key exchange when it attaches to a master (F11). The owner accepted on 2026-11-20 that the host key is verified only by the user's own ssh, against their `known_hosts`, when they open the master. With an explicit control socket the master, not the host name CMW passes, decides which node is reached. An endpoint reached on another login node refuses, because its machine-id differs from the enrolled host; moving to another login node is a reviewed re-enrollment. Machine-id uniqueness across login nodes is still unconfirmed (F06). |
| S05 | The endpoint stays a foreground process on the SSH stream and exits when the frontend disconnects. Nothing CMW-owned persists on a login node: no daemon, cron job, controller, `nohup` process or pilot job. A `pbs` lane polls no faster than every 30 s. Its staleness threshold is three poll intervals, keeping the D11 ratio. Each status makes two bounded calls: `qselect -x -u` for the user's job IDs, then `qstat -x -f -F json` for those IDs, because `qstat` ignored `-f -F json` when `-u` was given on the probed server (F02). Phase 1 fixes the exact interval after fact F16 has measured what a `qstat` call costs. Phase 1b enrolls it per node, 30 s by default within 30–600 s, and the frontend connection pins the same value (§8). |
| S06 | The CMW runtime is deployed as an immutable snapshot under the user's home directory, with a source-commit record and a SHA-256 manifest, following the D31 pattern. Its interpreter is pinned (D30) to a module or Miniforge Python of at least 3.11 (fact F10). The registered endpoint executable is an `-I -B` wrapper. Compute nodes run the same snapshot through the shared filesystem. |
| S07 | A `SchedulerBackend` sits beside [`LocalBackend`](../../src/cmw/nodes/backend.py), with the same `call(operation, params, target)` surface and schema-1 observations. Its status carries a scheduler-neutral report that one adapter per scheduler kind fills (§8); transport, lane, portal and the report schema do not depend on the scheduler. `capabilities` advertises the operations the node cannot perform. Suspend, continue, dispatch, move, sharing and controller start, stop, pause and resume are refused with the existing `UNSUPPORTED_OPERATION` code, and the portal hides those controls for the lane. Python owns state mapping, PBS script values, receipts and reconciliation. A small shell helper owns launching the PBS clients, their descriptors and output bounds (AGENTS §11), from Phase 1: Python passes the enrolled absolute path and fixed arguments, validates job IDs between calls and parses the result. Absolute paths are required because a non-login shell on the probed cluster did not have the PBS clients on its PATH (F02). From Phase 2 the helper also owns module loading and `qsub`/`qdel`, with stable exit codes. |
| S08 | CMW keeps Hold records, request receipts, attempt bindings and PBS job IDs in a private state root under the user's home directory with mode 0700. Only the endpoint on the pinned login node opens it. Compute nodes never open it. The store is the existing SQLite `Store` in rollback-journal mode only if fact F09 shows that POSIX locks, `fsync` and atomic rename behave correctly on that filesystem. Otherwise it is one atomically renamed JSON record per attempt, like the #41 manifest sidecars. **Chosen in Phase 2:** the existing SQLite `Store` in rollback-journal mode, on F09's evidence. Its queue identity names PBS as the owner, so local `cmw jobs` commands, controllers and dispatch refuse the queue, even to read it, and its root may not be the default local queue root. |
| S09 | Storage for this node kind uses network-filesystem identity: filesystem type, source, mount point, and the stable identifier the filesystem supplies. On the probed cluster `findmnt` reported no UUID for its GPFS filesystem, so that identifier is the `statfs` filesystem ID (F08). The local-disk rule in `storage.platform_volume` is unchanged for existing nodes. Storage on an auto-deleting scratch filesystem is opt-in per enrollment, and its deletion period is shown as a warning wherever that storage is selected. **Phase 2:** a `pbs` node's storage record (schema 2) holds the type, source and mount, and the root's `statfs` filesystem ID and inode. The same versioned `statfs-v1` pin covers its queue database and profile files, and a runtime that does not know the version refuses the record. Only `gpfs` is accepted until another filesystem is probed. The Phase 2 live probe measures the identifier on two login nodes and a compute node before any production enrollment. |
| S10 | Release is submission. `submit` is unchanged: preview, transfer, verify, then register on Hold. A held job consumes nothing on the cluster. `release` keeps its preview and confirmation. It renders a fixed, versioned job-script template from the typed resources as `select=N:ncpus=…:mpiprocs=…:ompthreads=…:mem=…` and `walltime=…`, names no queue, and calls `qsub`. `N` is the optional typed resource `nodes`, one when absent and limited by the profile; the other resources are totals of the whole job and must divide evenly over the nodes, which `place=scatter` keeps on separate hosts. A VASP profile may add fixed chunk values that its site needs, such as a CPU type; they come only from the enrollment and appear in both previews. Walltime is a required typed resource for `pbs` nodes, with no default (as D16 does for cancel mode), and values over the confirmed maximum (fact F05) are refused at preview. CMW always sends `ncpus`, `mpiprocs`, `ompthreads`, `mem` and `walltime` explicitly, because the server fills missing values with its own defaults (F05). Jobs are submitted not rerunnable (`-r n`), because the server default is rerunnable; a `run_count` above 1 is a contradiction that leaves the attempt `Unknown`. No user-supplied text is interpolated into shell. |
| S11 | Each PBS submission is made at most once automatically. The release intent is committed before `qsub` is called. The PBS job name is derived from the attempt UUID, and the job's output and error paths are set inside that attempt's directory. A lost reply is resolved by looking the job up by name and then checking that its `Output_Path` names the attempt directory, never by submitting again. The probed server did not show `Variable_List` in `qstat` output (F02), so it cannot carry the identity. If neither current nor historical PBS records match, the attempt becomes `Unknown` and needs explicit review. CMW never resubmits it. |
| S12 | The job script runs the existing `payload.sh` on the compute node under a job-side guardian from the same snapshot. The guardian holds the D34 ownership evidence locally: compute host, boot session, PID, start token and `PBS_JOBID`. It writes that evidence and the payload exit receipt atomically into the attempt directory on the shared filesystem. It never opens the queue store. Phase 2 factors the GO/RELEASE/drain part of `runtime.worker` so that the local worker and the job-side guardian share one implementation, rather than adding a second supervisor. |
| S13 | The endpoint maps states as in [§3](#3-state-mapping), from PBS records and receipts. It reconciles every non-terminal attempt at each handshake, because nothing observes PBS while no frontend is connected. Ingesting a receipt is an ordinary store transition, so the store then publishes `state.json` as it already does ([`manifest_state.py`](../../src/cmw/jobs/manifest_state.py)). The job script never writes `state.json`. |
| S14 | Cancel is `qdel`, with the existing preview, confirmation and request receipt. It is the D13 `hard` mode only. STOPCAR `graceful` and `soft` modes come later. Cancelling a job still on Hold stays a store-only change. The cancel request is committed before `qdel`. A cancelled attempt never becomes `Done` (D13), even if a receipt with exit code 0 appears later. PBS's own grace between signals (fact F05) replaces the D14 10 s grace on this node, and its value is shown. |
| S15 | Progress, file listings, log tails and review reuse the existing owner-side readers on the login node against the shared filesystem. Resource use is PBS `resources_used`, labelled as scheduler-reported. Host CPU/RAM, thermal, admission and sharing lanes do not apply; the lane shows PBS queued and running counts instead. The lane lists only the user's own jobs (`qstat -u`). The probed server let users query other users' jobs (F05), and CMW never shows them. PBS jobs not submitted by CMW appear as read-only external rows, like the existing `E…` observations. They are never adopted, signalled or cancelled. |
| S16 | Remote submissions to a `pbs` node accept typed profiles only (D23). Password-only login leaves no `authorized_keys` entry for the D05 forced-command gate, so the endpoint enforces this itself. The first real profile is a cluster VASP profile. It pins the module and binary, verifies NCORE/KPAR against the INCAR without rewriting it (D17–D19), and keeps `potcar_authorized` (D07, D21). Restart artifacts stay on the cluster: a job can continue a finished one of the same queue, and the copies are made there ([§17](#17-continuing-a-finished-job)). |

### Relation to D01–D34 for `pbs` nodes

| Decisions | For a `pbs` node |
| --- | --- |
| D01, D04, D07, D08, D09, D15–D17, D21–D23, D25, D26, D30, D32 | Apply unchanged. D32 means Phase 2's probe job uses a sandbox namespace, not the production queue. |
| D19 | The NPAR, KPAR and NCORE rules apply unchanged. The ranks × threads bound is the requested `ncpus`, not the login node's physical cores. |
| D02 | One node enrollment and one queue (`main`), as for the Macs, and one storage enrollment, on the home filesystem (open question 2). |
| D05 | Not applicable: there is no key authentication on which to place a forced command. S16 moves D23 enforcement into the endpoint. |
| D06 | Applies when P3b lands. Until then, transfer uses SFTP through the same master (S02). |
| D10, D11 | Extended by S03 (`AUTH_REQUIRED`) and S05 (per-lane interval and threshold). |
| D12 | Applies to identity and runtime checks. The `qstat` call is bounded separately (S05). |
| D13, D14 | `hard` only (S14). The PBS grace replaces D14. |
| D18, D31 | Runner-specific to the Mac port. The cluster VASP profile (S16) meets the same verify-only rule. |
| D20 | Applies to the login node. Compute-node hardware is PBS-reported, not node policy. |
| D29, D33 | Not applicable. |
| D34 | Enforced by the job-side guardian on the compute node (S12). The endpoint relies on PBS records and receipts. |

### Refinements to the issue design

Checking the issue against the code on `main` changed four points:

1. **`state.json` is published by the queue owner, not by the job script.**
   It is a projection of the committed queue record
   ([`manifest_state.py`](../../src/cmw/jobs/manifest_state.py)), so it is
   published when the endpoint ingests the receipt (S13).
2. **`payload.sh` needs a guardian.** It waits for `GO` after ownership is
   persisted and for `RELEASE` after drainage. The compute node therefore runs a
   job-side guardian built from the existing worker code (S12).
3. **The D05 forced-command gate cannot be installed on the cluster**, because
   it relies on key authentication. D23 enforcement moves into the endpoint
   (S16).
4. **The #41 ID ledger must stay on a local disk.** It opens in WAL mode, which
   SQLite does not support on network filesystems. The owner frontend keeps
   allocating IDs from its own local ledger. The cluster never hosts a project
   ledger (open question 5).

## 3. State mapping

| CMW state | Evidence |
| --- | --- |
| `Hold` | Registered, not submitted. |
| `Queue` | PBS reports the job queued, held or waiting. |
| `Run` | PBS reports it running, or reports it running after a receipt has appeared (still draining). |
| `Done` | Payload exit receipt with exit code 0 and no cancel request. |
| `Fail` | Payload exit receipt with a nonzero exit code. Or PBS reports the job finished without a receipt (walltime, node failure), with the PBS exit status and comment recorded verbatim. |
| `Cancelled` | A committed cancel request, and PBS reports the job finished. The receipt, if any, is retained but does not make the job `Done`. |
| `Unknown` | Neither a matching PBS record nor a receipt, for example after PBS history has expired, or a lost `qsub` reply that matched nothing (S11). Also a job PBS ran more than once (S10). |

`Done` remains operational completion, not scientific success; `scf_result`
still comes from the classifier. `Unknown` is never forced to `Done`, and it
blocks nothing else on the node. PBS keeps finished jobs only for the server's
`job_history_duration` (F03), so a job that finishes while no frontend connects
for that long can only be classified from its receipt. A job that PBS ended
before it ever started has no `Exit_status`, only a comment (F15), and maps to
`Fail`. A receipt on an auto-deleting scratch filesystem can be deleted before
the next connection, so such an attempt can end as `Unknown`.

## 4. Phases

Each phase is one PR, separately authorized, and updates
[`CAPABILITY_MAP.md`](../../CAPABILITY_MAP.md).

| Phase | Content | Contacts the cluster |
| --- | --- | --- |
| 0 | This design and the fact probe checklist. No code. | No. The probe runs in its own authorized window. |
| 1 | In two PRs, both implemented. 1a: `pbs` enrollment without storage and the read-only endpoint backend. 1b: S02–S05 session transport and the read-only lane: `cmw nodes connect/check`, `jobs --node ALIAS status`, and the cluster's lane in `watch --all-nodes` listing the user's PBS jobs (§8). Tests use synthetic `ssh`, `qselect` and `qstat` fixtures on both CI platforms. | Only for qualification, in an authorized window. |
| 2 | In six PRs. 2a, implemented: the S08/S09 store, storage on the home filesystem (F09, open question 2) and typed profiles, and the runtime switch ([`runtime_switch.py`](../../src/cmw/nodes/runtime_switch.py)) extended to `pbs` nodes, so that a runtime upgrade keeps the node's job records instead of needing a new enrollment. 2b, implemented: the lane and `cmw jobs --node` status list CMW's own jobs beside the scheduler report, each once, with scheduler facts, and offer only release (H) and cancel (X) on them (S15). 2c, implemented: held submission (S10, S16) with a required walltime, SFTP through the user's master (S02) and staging pinned as in S09. 2d, implemented: the payload-anchor primitives the local worker and the guardian share ([`anchor.py`](../../src/cmw/jobs/anchor.py), S12). 2e, implemented: S10–S14, that is release through `qsub`, the job-side guardian, receipts, lost-reply recovery, `qdel` cancel and walltime classification ([§10](#10-phase-2e-release-reconciliation-and-cancel)). The live probe ran on 2026-12-26 with two authorized one-core, two-minute jobs in a sandbox namespace, one run to Done and one cancelled while it ran ([§11](#11-phase-2-live-probe)). | Two authorized jobs. |
| 3 | S16 cluster VASP profile, manifests with `state.json` and `scf_result`, progress, review and fetch. In several PRs. Implemented so far: the VASP 6.4.3 readers, jobs over several nodes (S10), the cluster runner with its timed stop ([§12](#12-cluster-vasp-runner)), which moved here from Phase 4 because continuing a run needs a complete WAVECAR, the S16 profile that submits VASP jobs to it, progress, history and file locations of these jobs ([§13](#13-progress-on-the-login-node)), their manifests with `state.json` and `scf_result` ([§14](#14-manifests-of-cluster-jobs)), fetch ([§15](#15-fetch-from-the-cluster)), review ([§16](#16-review-on-the-cluster)), and continuing a finished job ([§17](#17-continuing-a-finished-job)). Nothing of this phase has run on the cluster yet. | One authorized small fixture calculation. |
| 4 | Later: on-cluster successor chains, STOPCAR cancel modes, an ORCA profile, a second scheduler to test the adapter boundary. | — |

## 5. Fact probe checklist

The probe runs only inside an explicitly authorized window. The user opens the
SSH session themselves (S02). No password, private key, licence file or licensed
content is recorded, and nothing is submitted to PBS. Items F01–F08, F10 and
F12–F16 only read. F09 and F11 write, and only into one disposable directory
under the home directory that is removed afterwards; they need their own
approval within the window. F14 needs a compute node and is deferred to Phase 2.

| ID | Fact | Read-only method | Decides |
| --- | --- | --- | --- |
| F01 | PBS Pro version | `qstat --version` | S07, S11 |
| F02 | JSON output | `qstat -f -F json -u "$USER"`: whether it is accepted, schema keys, output size | S07, S13 |
| F03 | Job history | `qstat -x -u "$USER"`; `qstat -B -f` for `job_history_enable` and `job_history_duration` | S11, S13, §3 `Unknown` |
| F04 | Job-name limits | `man qsub` (`-N`): maximum length and allowed characters | S11 |
| F05 | Limits and routing | `qstat -Q -f`: `resources_max.walltime`, routing, `kill_delay`; required resource keys | S10, S14 |
| F06 | Login nodes | On each reachable login node: `hostname -f` and `cat /etc/machine-id`; the host-key fingerprint from the local `known_hosts`. Confirm machine-ids differ. | S04 |
| F07 | Login-node policy | `ulimit -a`; `cat /proc/self/cgroup`; the site policy on long-running login processes | S05 |
| F08 | Filesystems | `command -v findmnt`; `findmnt --json --target "$HOME" --output TARGET,SOURCE,FSTYPE,UUID,OPTIONS` and the same for the scratch filesystem; `stat -f -c '%T %i' "$HOME"` | S08, S09 |
| F09 | Locking and rename (writes) | In the disposable directory: whether an `fcntl` lock held on one login node is visible from another; whether a rename is visible atomically from another node; whether SQLite can create and reopen a rollback-journal database | S04, S08 |
| F10 | Python | `module avail python`; `module avail miniforge`; for a candidate interpreter, `python3 -c 'import sys, sqlite3; print(sys.version, sqlite3.sqlite_version)'` | S06 |
| F11 | SSH session (writes the socket) | The user runs `ssh -M -S ~/.ssh/cmw-pbs.sock -fN <login node>`. Then: `ssh -S ~/.ssh/cmw-pbs.sock -O check <login node>`; a second command through the master; `sftp -o ControlPath=~/.ssh/cmw-pbs.sock`; how long the master survives idle and across a VPN reconnect | S02, S03, open question 1 |
| F12 | Clock | `date -u +%s` on the login node against the frontend (display only, D25) | D25 |
| F13 | VASP | `module avail vasp`; `module show` for candidate versions; `id -Gn` for the licence group. VASP is not run. | S16, open question 4 |
| F14 | Compute-node view (Phase 2) | From the authorized probe job: the same home path, compute `/etc/machine-id`, boot-session evidence, `PBS_JOBID` | S12 |
| F15 | Exit-status conventions | `qstat -x -f -F json <id>` for one of the user's own finished jobs still in history: `Exit_status`, `comment`, `resources_used` | §3, S15 |
| F16 | `qstat` cost | Wall time of `qstat -f -F json -u "$USER"`, measured three times | S05 |

## 6. Probe results

Run on 2026-11-20 against one login node through a user-opened master. The
checks only read, except that the `qstat` timing wrote two temporary files to
the login node's `/tmp` and removed them at once. Each timing is a single
sample. The site-specific values (host, server and queue names, versions,
module names, paths and per-user limits) are kept in the owner's local notes.
This table records only what bears on the decisions.

| ID | Finding | Effect |
| --- | --- | --- |
| F01 | PBS Pro 2026.1, with two servers. Job IDs carry the server name as a suffix. | S07, S11: job IDs are opaque strings including the suffix. |
| F02 | `-F json` is accepted. Job records include `job_state`, `substate`, `comment`, `Exit_status` (finished), `Job_Name`, `Output_Path`, `Error_Path`, `Submit_arguments`, `Resource_List`, `resources_used`, `run_count`, `Rerunable`, `queue`, `exec_host`, `stime` and `obittime`. `Variable_List` is absent from JSON and text output. `qstat -f -F json -u` prints the text table instead; `qselect -x -u` lists the user's current and history-retained IDs, which `qstat -x -f -F json <ids>` accepts. A non-login shell's PATH lacks the PBS clients. | Changes S11 (identity via `Output_Path`), S05 (two calls) and S07 (absolute paths). |
| F03 | Job history is enabled, with a `job_history_duration` of 48 h. `qstat -x -u` lists finished jobs. | S13, §3. |
| F04 | `man qsub` gives the `-N` format only as "Job Name", with no length. 2026-12-26: PBS kept the probe jobs' 14-character names unchanged. | S11: confirmed for CMW's names. |
| F05 | The default queue is a routing queue; maximum walltime depends on the destination queue. The server supplies default CPUs, memory and walltime for missing values. Per-user limits on queued jobs and running CPUs exist. Users may query other users' jobs. `kill_delay` was not visible. 2026-12-26: still not visible on the destination queue. Two cancelled probe jobs ended about 10 s and 14 s after the cancel was recorded, by KILL (§11). | S10, S15; open question 3. S14: the server's setting is still unconfirmed. |
| F06 | Linux, with a valid 32-hex `/etc/machine-id`. Only one login node was reached. 2026-12-10: the round-robin login name resolves to four login nodes, and each has a distinct machine-id. | S04: confirmed. A master opened to the round-robin name may land on any of them, so the master and the enrolled `ssh_alias` name the pinned login node (§9). |
| F07 | Shell CPU, memory and process limits are unlimited. The session runs in a systemd user slice with CPU and memory cgroups; their limits were not read. The site policy on long-running login processes was not read in full. | S05. |
| F08 | The home and scratch filesystems are on the same GPFS mount. `findmnt` reports no UUID; `statfs` reports type `gpfs` and a nonzero filesystem ID. | S09 (identifier), S08. |
| F09 | 2026-12-10, between two login nodes, in one disposable directory removed afterwards. POSIX `fcntl` record locks are coherent across nodes. BSD `flock` locks are not: the other node acquires a lock that one node holds, while a second process on the holding node is blocked. A reader on the other node saw every `rename` replace the file atomically (1,376 reads, none torn or missing). A rollback-journal SQLite database created on one node reopened intact on the other, and a write transaction on one node locked out writers on the other. | S08: SQLite in rollback mode and atomic renames work on the home filesystem. CMW's own locks use `flock` ([`locks.py`](../../src/cmw/core/locks.py) and the Jobs modules), so they protect only within one host. S08's single writer, the endpoint on the pinned login node, must hold, and no Phase 2 coordination between a login node and a compute node (S12) may rely on an `flock`. |
| F10 | The system Python is below the 3.11 minimum. Module and Miniforge interpreters of 3.11 and later are available. 2026-12-10: the endpoint starts in a bare SSH environment with no module loaded. There, a 3.11 module interpreter failed to import `sqlite3` because it resolved an older system library; a 3.14 module interpreter ran unchanged. | S06: pin a module or Miniforge interpreter, never the system Python, and check that it runs under `env -i`. Linux with Python 3.14 is outside the CI qualification matrix (README "Tested support"). |
| F11 | Partial. The user-opened master worked, and several commands ran through it with `ControlMaster=no` and `BatchMode=yes`. Through the master, `ssh -v` shows `mux_client_request_session` and no server host key. SFTP, idle lifetime and reconnect were not tested. 2026-12-10: SFTP through the master works, and the master stayed up through more than an hour of use. Closing the master and reopening it with the command CMW shows worked (§9). Reconnect after a network change was not tested. | S02, S03, S04. |
| F12 | Remote and local UTC epochs agreed to within the 1 s resolution of the command round trip. | D25. |
| F13 | Several VASP modules are available. No group name contains `vasp`, so how the licence is enforced is unknown. VASP was not run. | S16; open question 4. |
| F14 | 2026-12-26, from two probe jobs on two compute nodes. The home path is the same there, with the `statfs` filesystem ID the login nodes report. `/etc/machine-id` and the kernel boot ID are readable and differ per node. `PBS_JOBID` is the ID `qsub` assigned. The payload has its own process group inside the PBS job's session, and its CPU, memory and cpuset cgroups are the job's. | S12, S09: confirmed. |
| F15 | Finished jobs that ran have `Exit_status` 0, `substate` 92 and a comment ending "and finished". A job ended before starting had no `Exit_status`, `substate` 91, and a comment beginning "Not Running: … and terminated". `resources_used` keys are `cpupercent`, `cput`, `mem`, `ncpus`, `ngpus`, `vmem` and `walltime`. | §3, S15. |
| F16 | `qstat -u` took 0.09 s, `qstat -B -f -F json` 0.30 s, `qstat -f -F json` for three jobs 0.49 s, and both `qselect -u` calls together 0.10 s. | S05: a 30 s poll is ample. |

## 7. Open questions for the owner

These need an owner decision before the phase named. Phase 0 does not decide
them.

1. **Long-lived SSH master.** Accepted by the owner on 2026-11-20. Whether the
   site permits a long-lived master is still observed through F11.
2. **Job directory location (Phase 2).** The home filesystem, a group project
   allocation, or the auto-deleting scratch filesystem? Deferred by the owner on
   2026-11-20 to Phase 2, before the first submission; Phase 1 enrolls no
   storage. This sets the storage enrollments (S09, D02). **Decided by the
   owner on 2026-12-10: the home filesystem**, so Phase 2 enrolls one storage
   there. The choice is revisited before Phase 3, when VASP jobs need more
   space.
3. **Submission cap (Phase 2).** Should CMW cap how many jobs it has submitted
   to PBS at once, or leave ordering entirely to PBS? **Decided by the owner on
   2026-12-10: no cap.** Release submits at once (S10), and PBS orders the jobs
   within the site's per-user limits (F05). A submission that `qsub` refuses is
   not retried automatically (S11).
4. **First engine (Phase 3).** VASP or ORCA? Is VASP available on the cluster
   under the group's licence? Fact F13 informs the answer.
5. **Frontends (Phase 2).** May only the MacBook submit to the cluster, or the
   Mini as well? This interacts with the #41 rule that the owner frontend
   allocates job IDs from its local ledger. **Decided by the owner on
   2026-12-10: the MacBook only.** The #41 rule applies unchanged, and any
   other frontend's connection to the node stays `read_only`.

## 8. Phase 1b: session transport and lane

Phase 1b implements S02–S05 and the frontend side of S07. The supported
behaviour is described in the [nodes contract](../cmw-dual-node.md#session-connections).
It contacts no cluster: tests use a fake `ssh`, fake `qselect` and `qstat`
executables, and a real local control socket.

- **Session transport (S02, S03).** Connection auth mode `session` names an
  absolute control socket in a 0700 directory owned by the user, and no host key.
  Each attempt is preceded by `ssh -O check`, launched by the shell helper
  `session_check.sh` (AGENTS §3); Python decides only whether the socket is
  eligible and what the exit status means. Channels run with `BatchMode=yes`,
  `ControlMaster=no`, the enrolled `ControlPath` and `ProxyCommand=/usr/bin/false`.
  The last option is a Phase 1b refinement: OpenSSH falls back to a direct
  connection when it cannot reach the master, and this makes that fallback fail
  locally, so CMW never connects to a login node outside the user's session. The
  command CMW shows for `AUTH_REQUIRED` opens the master with
  `ServerAliveInterval=30` and `ServerAliveCountMax=3`; a mux client has no
  transport of its own, so only the master's keepalive detects a dead network.
- **Cadence (S05).** The poll interval is part of the node's enrollment
  (`scheduler.poll_interval_seconds`, 30 s by default, 30–600 s) and is advertised
  in the `scheduler` capability. The frontend connection pins the same value, so
  a lane keeps the bound from its first attempt; a mismatch is
  `INCOMPATIBLE_CAPABILITIES`. A lane's receipt stays fresh for three intervals,
  the D11 ratio. Refusals retry after the longer of 30 s and the interval.
- **Endpoint lifetime (#81 comment of 2026-11-20).** A `pbs` endpoint exits when
  no complete request arrives for four intervals, one interval past the lane's
  staleness threshold. An observing node's endpoint writes nothing. From Phase 2c
  a submitting node's endpoint writes its queue and storage, but only inside a
  request, and it keeps no lock or transaction between requests. A reconnect that
  lands beside a stale endpoint therefore works, and the stale endpoint leaves by
  itself.
  Each PBS client call stays bounded by its own timeout: 30 s, or 60 s for `qsub`
  and 10 s for a call that reconciliation makes (Phase 2e).
- **Adapter boundary (S07).** `state.scheduler_report` replaces Phase 1a's
  `state.pbs`: row `id` replaces `pbs_id`, report `version` replaces
  `pbs_version`, and each row gains `phase` and `elapsed`. The enrolled
  `scheduler.kind` selects the adapter (`ADAPTERS` in
  [`scheduler.py`](../../src/cmw/nodes/scheduler.py)); PBS Pro is the only one.
  Transport, lane, portal and the report validator read only the neutral report.
- **Site facts.** Host and server names, client paths, the poll interval, the
  number of servers and the queue layout come from the enrollment or from
  scheduler output, never from constants. Job IDs are opaque tokens kept in
  `qselect` order; Phase 1a had parsed a numeric sequence and required a server
  suffix. Optional fields may be absent, integers printed as strings are read as
  integers, and text is flattened to one line. Test fixtures cover a one-server
  site with full records and a two-server site with suffixed IDs that share
  sequence numbers and sparse records.

PBS specifics that remain in the adapter, outside this phase: the client
allowlist is the basenames `qselect` and `qstat`, joined in Phase 2e by `qsub` and
`qdel`, each in fixed call shapes; ownership compares the user
part of `Job_Owner` with the endpoint's Unix user, so a site that maps names
would hide jobs rather than show another user's; the requested and used resource
keys are a fixed allowlist of PBS Pro names, so other resources are omitted from
rows; and host identity needs a distinct `/etc/machine-id` per login node (F06).

## 9. Phase 1 live check

The check ran on 2026-12-10 at commit `dd9cfa6`, whose main run passed. It ran
in a window the owner authorized, through a master the owner opened. Both the
frontend and the cluster used a sandbox namespace (D32): their own runtime
snapshots, node enrollments and frontend registry. No production configuration
or registry changed, nothing was submitted to PBS, and no job was signalled.
Site details and raw evidence are in the owner's local notes.

**Deployment (S06).** The cluster snapshot was built from the commit's wheel and
requirements exported with hashes from `uv.lock`. It was frozen read-only and
given a SHA-256 manifest, and its endpoint executable is the `-I -B` wrapper. A
first snapshot, installed with pip's default precompiled bytecode, could not
serve `status` (finding 1). A second snapshot, installed with
`pip install --no-compile`, was enrolled instead; the first is kept only as
evidence.

| Check | Result |
| --- | --- |
| `cmw nodes enroll` with the `pbs` specification | Enrolled. One attempt on a cold cache was refused by the runtime-check deadline (finding 1); the retry passed. |
| `cmw nodes connect`, `cmw nodes check` | Passed, 15–22 s end to end. |
| `cmw jobs --node ALIAS status` | Passed 5 of 5, 13–15 s each. The report listed the same 132 jobs as `qselect -x -u`. |
| `cmw jobs watch --all-nodes` | The cluster lane showed the scheduler rows read-only, with no CMW controls. It was Online about 20 s after start; once it took about 3 min, when the first connection attempt failed and the automatic retry succeeded. |
| Endpoint ended under a running portal | The lane showed Last reported and Disconnected (1/3), then returned Online on a new endpoint session within a minute. |
| Silent channel (portal paused, channel left open) | The endpoint exited by itself 120–160 s after its last request, as the four-interval idle exit specifies. |
| Master closed, then reopened | With the master closed, the lane showed Session required, its last report and the command to reopen the session, and prompted for nothing. After the master was reopened with that command, the lane returned Online at its next 30 s retry. |
| Processes left on the login node | None, after each CLI call and after each portal exit. |

**Findings.**

1. **Runtime-check deadline
   ([#191](https://github.com/angzeli/computational-modelling-workflow/issues/191)).**
   The endpoint's runtime check has a fixed 10 s bound. On the network home
   filesystem the status scan took 11.2–12.4 s with 262 precompiled `.pyc`
   files, and every `status` was refused. Without them it took 4.7–5.7 s, but a
   cold full scan took 9.5 s.
   [#193](https://github.com/angzeli/computational-modelling-workflow/pull/193)
   lets a `pbs` enrollment raise the bound to at most 60 s
   (`runtime_observation_seconds`). With it set to 30 s, a snapshot installed
   with precompiled bytecode passed every check (re-check below), so `pbs`
   snapshots no longer need `--no-compile`.
2. **Request timeout.** A handshake or status takes 13–17 s end to end, so the
   default 10 s connection `timeout` fails. The connection specification's
   existing `timeout` field, set to the 30 s poll interval, works. With
   precompiled bytecode and the raised bound, a status took 20–22 s, and the
   re-check set `timeout` to 60 s.
3. **Pinned login node.** The enrolled `ssh_alias` names the pinned login node,
   not the round-robin name (F06), and the `AUTH_REQUIRED` command names that
   alias. When the cluster account name differs from the local one, the
   frontend's SSH configuration needs a `User` for that host, or the command
   asks for the wrong account. Opening the master to the pinned node's own name
   for the first time also asks the user to confirm its host key under that
   name.
4. **Locks.** CMW's `flock` locks protect only within one host (F09).

**Re-check after the fix.** Later the same day, in the same window and sandbox
namespace, a snapshot of commit `9c50457`, which includes
[#193](https://github.com/angzeli/computational-modelling-workflow/pull/193) and
whose main run passed, was installed with pip's default precompiled bytecode
(262 `.pyc` files), the layout that had failed. It was enrolled with
`runtime_observation_seconds: 30`, and the frontend used a snapshot of the same
commit with a connection `timeout` of 60 s.

| Check | Result |
| --- | --- |
| `cmw nodes enroll` with `runtime_observation_seconds: 30` | Enrolled in 7.8 s. |
| `cmw nodes connect`, `cmw nodes check` | Passed, 10–11 s end to end. |
| `cmw jobs --node ALIAS status` | Passed 5 of 5, 20–22 s each. The report listed the same 132 jobs as `qselect -x -u`. |
| `cmw jobs watch --all-nodes` | The cluster lane came up Online and read-only on its first connection, about 90 s after the endpoint started. |
| Processes left | None on either host after the portal closed. |

The recovery, idle-exit and session rows of the first table were not repeated.

**Not covered.** Reconnect after a network change, and the cluster lane beside
the Mac lanes, because the sandbox
registry lists only the cluster and a sandbox may not target production queues
(D32). Production enrollment of the cluster and its registry entry are a
separate step.

## 10. Phase 2e: release, reconciliation and cancel

Phase 2e implements S10–S14. The supported behaviour is described in the
[nodes contract](../cmw-dual-node.md#releasing-and-cancelling-pbs-jobs). It
contacts no cluster: tests run the generated job script, the guardian and the
payload as real processes under a fake PBS
([`fake_pbs.py`](../../tests/nodes/fake_pbs.py)). F04, F14 and PBS's own
handling of the payload's process group were left to the live probe (§11).

- **Submission identity (S11).** Release `n` of an attempt has its own directory
  `pbs-<n>` on the storage and the PBS job name `cmw-<8 hex digits>-<n>`, at most
  15 characters. Numbers are never reused. A PBS job is this submission only if
  its name and the path in its `Output_Path` both match.
- **Release (S10, S11).** [`pbs_jobs.py`](../../src/cmw/nodes/pbs_jobs.py) writes
  the specification and script, commits the intent with the releasing process's
  D34 identity, and then calls `qsub -f` without holding the queue. Without `-f`,
  `qsub` leaves a background process that can keep the helper's output open, and
  the reply is then lost to the timeout (§11). Only a failed
  `qsub` followed by a responsive server that lists no job of that name returns
  the job to Hold. Every other outcome without a job ID stays unconfirmed.
- **An unconfirmed submission** is left alone while its releasing process may
  still be inside `qsub`. Afterwards one matching PBS job is bound. More than one,
  or still none 120 s after the submission, makes the attempt `Unknown`; a job
  that turns up later is recorded as evidence and never adopted.
- **Reconciliation (S13)** runs before `capabilities`, `status`, `lookup` and
  `show` answer, at a session's first such request and then at most once per
  poll interval. It asks for the known job IDs, not for the user's whole list. A
  job counts as gone only when a responsive server answers `Unknown Job Id` for
  it. A read-only connection can therefore advance stored states: the endpoint is
  recording what PBS reports, not changing a job.
- **Guardian (S12).** [`guardian.py`](../../src/cmw/jobs/guardian.py) keeps the
  payload in its own process group inside the PBS job's session, and forwards
  TERM to that group once. It creates its evidence file exclusively before GO, so
  a job that PBS runs twice starts its payload once. It passes the payload the
  time at which its session's first process began, `CMW_PBS_JOB_STARTED_AT`, from
  which a payload can count its walltime.
- **Contradictions become `Unknown` (§3):** a `run_count` above 1, evidence from
  another `PBS_JOBID`, a payload receipt without guardian evidence, or files that
  someone else could have written. Unreadable storage changes nothing. No
  timestamp is compared across hosts.
- **Times** come from the guardian's evidence and the payload's receipt, both written on
  the compute node. While the job runs, its start is kept in the job's `pbs` record,
  because setting it on the job would change the revision that an open cancel
  confirmation names. Both are set on the job when it ends. An unusable time is left out
  and never changes the verdict.
- **Cancel (S14)** commits `Cancelling` and then sends `qdel`. Each later
  reconciliation repeats it while PBS still has a current record, which covers a
  refused `qdel` and a cancel requested before the job ID was known. PBS's grace
  between TERM and KILL is shown as unconfirmed, because the server does not show
  its setting (F05).
- **Runtime switch.** A held job still blocks it, because the job is pinned to the
  runtime it was registered under. An `Unknown` attempt blocks it only while PBS
  still has a current record of the job, or cannot be asked.

## 11. Phase 2 live probe

The probe ran on 2026-12-26 at commit `d4dfb56`, whose main run passed, in a
window the owner authorized and through a master the owner opened to the pinned
login node. Both sides used a new sandbox namespace (D32). The cluster snapshot
was installed with `pip install --no-compile` and enrolled with
`runtime_observation_seconds: 30` and `max_walltime_seconds: 600`; the connection
had a `timeout` of 90 s. The two submitted jobs were the authorized ones: the
packaged probe on one core with 1 GiB and a walltime of four minutes. Site details
and raw evidence are in the owner's local notes.

| Check | Result |
| --- | --- |
| Home filesystem on two login nodes | The `statfs` filesystem ID and the inode were the same. The device number, which other node kinds pin, differed between them. |
| No-replace rename on the storage | The kernel flag is refused with `EINVAL` for a new name, so publication uses its documented fallback. |
| Schema 4 enrollment, `nodes connect`, `nodes check`, `status` | Passed, 13 s together. |
| `submit` of both jobs, `release --preview` | Registered on Hold in 12 s each. PBS was not contacted. |
| `release` of job A | PBS accepted it at once and started it 20 s later, but `qsub` did not return within 60 s (finding 1). The next read bound the job by name and output path. |
| Job A | `Done`, exit code 0, from the payload's receipt and a finished PBS record. |
| `release` of job B, then `cancel` while it ran | Bound in the same way. `cancel` took 17 s, and the job ended `Cancelled` with exit status 137 (finding 2). |
| Left behind | No CMW or `qsub` process on the login node, and no CMW job queued or running. |

**Findings.**

1. **`qsub` did not return.** Both submissions were recorded as unconfirmed after
   60 s, although PBS had created the first job in the second its release was
   recorded. Each was found by S11's lookup, and nothing was submitted twice.
   `man qsub` says that `qsub` leaves a background process by default, which fits
   a reply whose output never closes. The helper now passes `-f`, which prevents
   that process. The fake PBS reproduces the hang without `-f`, and `-f` was
   confirmed on the cluster the same day (extra job below).
2. **The cancelled payload left no receipt.** The job ended about 10 s after the
   cancel was recorded, by KILL. Under the fake PBS the same payload stops on
   TERM, and its receipt says 143. The extra job below did the same, and why is
   open. `Cancelled` does not depend on the receipt (S14). A later cancel mode
   that needs time to stop (Phase 4) does depend on the answer.

**Extra job after the fix.** Later the same day the owner authorized one more
probe job, at commit `e4bdb66`, whose main run passed. It ran in another new
sandbox namespace with the same enrollment settings, and a read-only watcher on
the login node followed it.

| Check | Result |
| --- | --- |
| `release` with `qsub -f` | The job ID was recorded 0.12 s after the intent, and the whole command took 8 s. The two releases without `-f` took about 70 s. |
| `cancel` while it ran | `Cancelled`, exit status 137, no receipt. `qdel` took about 10 s to return, and the job ended about 14 s after the cancel was recorded (estimated from file times). |
| Left behind | No CMW or PBS client process on the login node, and no CMW job queued or running. |

Job A's receipt was written within 2.2 s of its payload's end, so 14 s would have
been enough if TERM had reached the payload when the cancel was recorded. Either
TERM came shortly before KILL or it did not reach the payload. The probe did not
log signals then, so these runs cannot tell which.

**Likely cause, not confirmed on the cluster.** In the public OpenPBS source
(`req_signaljob` and `terminate_job` in `src/resmom/requests.c`), a delete first
runs the site's `execjob_preterm` hooks and only then sends TERM. The time of KILL
is counted from a clock read before those hooks. A hook that takes as long as the
kill delay therefore leaves almost no time between TERM and KILL. That fits `qdel`
returning after 10 s and both jobs ending soon after. Locally, KILL sent together
with TERM gives the same result, exit status 137 without a receipt, while a gap of
0.1 s already leaves one. Whether this site has such a hook is unknown. The probe
now prints `term_received_at`, so the next authorized cancel can settle it.

On all three compute nodes the guardian took about 10 s to start the payload.
That time counts against the job's walltime.

**Not covered.** A job that reaches its walltime, the portal lane of a submitting
node, and a runtime switch. Production enrollment of the cluster is a
separate step that needs the owner's authorization.

## 12. Cluster VASP runner

[`run-vasp.sh`](../../scripts/pbs/run-vasp.sh) is the packaged payload of the S16
profile. The guardian starts it on the job's first compute node. Its Python steps are in
[`cluster_run.py`](../../src/cmw/periodic/vasp/cluster_run.py). The profile
([`pbs_vasp.py`](../../src/cmw/nodes/pbs_vasp.py)) applies the runner's own rules earlier:
to the site values at enrollment, and to the four input files on the frontend before the
upload and on the node before registration. It also applies D17–D19, with the requested
CPUs as the core limit. Enrolling and submitting are described in
[Submitting to a PBS node](../cmw-dual-node.md#submitting-to-a-pbs-node).

- **Command.** The Mac runner's options, all explicit, with `--mpi-mode pbs`.
  `--binary` is `std` or `gam`. `--timeout` is the job's whole walltime.
  `--stop-before` and `--abort-before` are whole seconds before its end, and zero
  disables either. `--restart` is `none`, `wavecar`, `chgcar` or `both`; all but the
  first need `--restart-from`, the folder of the job this one continues
  ([§17](#17-continuing-a-finished-job)).
- **Site values** (module init file, modules, launcher, VASP version and the
  binaries' paths, sizes and SHA-256) arrive in the job's environment as one JSON
  document, `CMW_VASP_SITE`, written from the enrolled profile when the job is
  registered. None is in this repository.
- **Before any module is loaded** (F10), CMW's Python checks the command, the site
  values, the binary, that the PBS node file lists exactly the requested ranks,
  that NCORE and KPAR equal the INCAR's (one when absent), and that `gam` has a
  Γ-only KPOINTS. NPAR is refused. A failed check exits with status 65 and leaves no
  run directory. It then copies the four inputs, unchanged, to a new one, and
  refuses an INCAR or KPOINTS that was replaced after its check. WAVECAR and CHGCAR of
  an earlier job follow, each checked against its recorded hash while it is copied.
- **The launch** runs in a subshell that alone sees the modules: `module purge`,
  the modules, one thread, no stack limit, none of CMW's Python settings. A module
  that did not load, a missing library or an absent launcher exits with status 66
  before VASP starts. The library check covers the first node only.
- **The timed stop** writes `LSTOP` for a relaxation (`NSW` above 0) and `LABORT`
  for a single point. For a relaxation, `--abort-before` replaces an `LSTOP` that
  VASP has not yet obeyed with `LABORT`. A STOPCAR that the runner did not write is
  never replaced. The runner ends the timer as soon as VASP ends, because the
  guardian keeps the nodes until the payload's group is empty.
- **Afterwards** CMW's Python records the times and the observed version, and
  hashes CONTCAR, CHGCAR and WAVECAR on the compute node. Hashing is skipped, with
  a note, when it could run into the walltime. The exit status is VASP's own, or 65
  if VASP succeeded but OUTCAR names another version than the enrolled one.
- **At the walltime** PBS sends TERM. Once VASP has ended, the runner adds
  `state: TERMINATED` and exits with status 143, unless PBS's KILL comes first. A
  run that ends this way has no output hashes.

The record is `RUN_METADATA.txt` in the Mac runner's form with more keys, under the
dialect `vasp-run-metadata-cluster-v1`
([`result_runner.py`](../../src/cmw/periodic/vasp/result_runner.py)). Its
`source_stat` holds the `statfs` filesystem ID where the Mac's holds the device
number, and so does the POSCAR identity recorded when the job is registered.
[`input_sources.py`](../../src/cmw/jobs/input_sources.py) accepts the staged POSCAR as
the registered one only if the record names this dialect, the enrolled VASP version and
the attempt's own PBS job, and was opened between the start and end that the same
compute node recorded.

## 13. Progress on the login node

A submitting endpoint offers `progress`, `history`, `history.release` and `locations`
(S15). They share their code with the local backend
([`job_reads.py`](../../src/cmw/nodes/job_reads.py)) and read only the job's own files on
the shared filesystem. No request to PBS is made for them.

- **One reply covers a whole output.** The reader takes at most 64 KiB per file in one
  look, which suits a local node that is asked every 4 s. At a lane's interval of 30 s or
  more, a 5 MB OUTCAR would need most of an hour. The endpoint therefore repeats the look
  until nothing is left or 5 s have passed, and then adds `more: true` to the result.
  Reading and parsing finished local OUTCARs of 5 to 9 MB took 2 to 4 s on the
  development Mac; the login node's time is not known yet.
- **The portal asks at the lane's own interval** (S05), once more when a job without
  evidence is selected, and only if the endpoint lists `progress`. It asks nothing about
  a job without a recorded start, and nothing more about a finished job that was read to
  its end without a read error. It never asks for `observe`, because no CMW worker exists.
- **Readers stay open** for the last few jobs of a session, so that going back to one
  reads only what is new. They end with the endpoint.
- **Storage** is checked by its `statfs` identity, as everywhere on these nodes. A
  released job that waits in PBS has files that are "not created yet", not missing.

## 14. Manifests of cluster jobs

A submitting endpoint advertises `native_manifests` for the typed engines it has enrolled
that can carry one, which is `VASP`. Reservation, `job.json` and its receipts are those of
every remote node ([Native job manifests](../cmw-jobs.md#native-job-manifests)); the ID
ledger stays on the owner's Mac (§2). The site's modules and paths are not copied into
`job.json`. They stay in the job's queue record and in the runner's own record.

- **Who writes `state.json`.** The Store publishes it after a commit, as on other nodes,
  except when the job has just finished. That projection needs OUTCAR, and one pass can
  finish many jobs. Reconciliation
  ([`pbs_jobs.py`](../../src/cmw/nodes/pbs_jobs.py)) therefore looks, for at most 2 s and
  after PBS has answered, for manifest jobs whose file is missing or names another status
  than the queue, and publishes one. It remembers what it found current for the rest of
  the session. An endpoint that ends between commit and publication loses nothing: the
  next handshake finds the job again.
- **What is read.** OUTCAR and `stdout.log`, each up to 32 MiB. The classifier took about
  0.1 s per MB on the development Mac, and the largest local OUTCAR had 21 MB; the login
  node's time is not known yet. It adds to the reply that triggers it, which the connection
  `timeout` must cover (§9 used 60 s).
- **Whose output it is.** The runner's record must pass the same check as the staged
  structure (§12): dialect, version, PBS job ID, and times within the job. Otherwise
  `scf_result` is `unknown` and no output file is listed.
- **Digests.** Only the runner's, from the compute node. The login node compares the file's
  size with the recorded one and hashes nothing (S05).

## 15. Fetch from the cluster

A submitting endpoint offers `fetch.prepare` and `fetch.complete`
([`fetch.py`](../../src/cmw/nodes/fetch.py)). The selection document, capture, receipt and
local publication are those of every node
([Files and fetch](../cmw-dual-node.md#files-and-fetch)). These points differ:

- **What never leaves.** Files whose names begin with POTCAR or WAVECAR are refused, whatever
  the selection says. POTCAR is licensed, and WAVECAR is only needed where the next job
  runs (S16).
- **Work on the login node (S05).** One capture takes at most 2 GiB and copies for at most
  120 s, the longest that any connection waits for a reply. The limits are checked on the
  node, before and while it copies. The login node's copying speed is not known yet.
- **The copy does not stay.** Elsewhere the export is kept as evidence. Here it would use
  up the user's quota. `fetch.complete` arrives only after the frontend has verified and
  published its own files; the record then becomes `ACKNOWLEDGED` and the copy is removed,
  without being read again. A failed capture removes its own copy. The same request
  repeats a capture that an earlier endpoint left unfinished, and finishes an interrupted
  removal. Only the recorded directory is removed, and only if it holds nothing but the
  copied files. The small record stays in the private node directory.
- **What CMW does not remove.** A copy whose download never succeeded and was never
  repeated. The failure names the fetch ID, which is also the directory's name under
  `exports`.
- **Paths kept between sessions** are pinned by `statfs` identity (S09).
- **A long download outlives the endpoint,** which exits when it is idle (S05). If the
  handshake before the acknowledgment finds it gone, the frontend opens a new one, once.

## 16. Review on the cluster

A submitting endpoint offers the four `review` operations and advertises `result_review`.
The service, the review process and the domains are those of every node
([result review](../cmw-jobs-result-review.md)). These points differ:

- **The queue** is opened read-only by the review process, as the owner that the queue
  itself records. A plain local reader still refuses it (S01).
- **Receipt and logs** are looked for in the folder of the job's PBS submission, `pbs-<number>`
  below the attempt's directory. The queue record names that folder too, and both must agree.
- **Times.** Start, receipt and finish were written on the compute node and are compared
  with each other. The login node's own clock decides nothing.
- **Which run it is.** The runner's record ties the output folder to the job (§12). The
  same rule now serves jobs on a Mac node, whose folders are laid out the same way. Before,
  no such job could pass a review without a binding specification.
- **Finalization is not offered.** Its rules for a runner record are unchanged and do not
  accept the cluster runner's.
- **Work on the login node (S05).** One process per review, one review at a time, at most
  120 s. Its input pipe stays open for as long as the endpoint lives, so it ends when the
  endpoint does, even if that was killed. A frontend spends at most half its time on polls,
  since every reply repeats the runtime checks.
- **Not known yet:** how long a review takes on a real login node, and whether the cluster
  runtime has `ase`. The live check (Phase 3) answers both.

## 17. Continuing a finished job

`submit --continue-from J12` starts a VASP job from a finished one of the same queue
([use](../cmw-dual-node.md#continuing-a-finished-vasp-job),
[`continuation.py`](../../src/cmw/nodes/continuation.py)). A submitting endpoint advertises
`continuation`; a frontend does not ask an endpoint that does not.

- **One description, built on the node.** The read-only `submit.parent` takes the parent's
  exact attempt and reports its status, manifest ID, binary, the species and counts of its
  last structure, and the recorded size and hash of CONTCAR, WAVECAR and CHGCAR, or why one
  is not usable. The hashes are the ones its runner took on the compute node (§12). Only
  CONTCAR is read; the two large files are looked up, never read, on the login node (S05).
- **The request names the parent.** `continue_from` holds the attempt, the binary and the hash
  of every file that is carried over, and is part of the request's digest. A request without a
  parent has no such field and keeps the digest it had. The node describes the parent again at
  preview and at registration and refuses a request that no longer matches.
- **The structure** is an entry of the transfer manifest with the role `parent`. The frontend
  uploads nothing for it. When the upload is published, the node copies CONTCAR to
  `inputs/POSCAR`, and a copy with another hash is not published. From then on it is an input
  like the others. The frontend checks INCAR and POTCAR against the species the node reported.
- **WAVECAR and CHGCAR** are copied by the new job's runner on its compute node. Their
  recorded sizes and hashes reach it in the job's environment as `CMW_VASP_PARENT`. Their file
  identities are recorded at registration, compared before release, and again by everything
  that later reads the runner's record. The record names the folder as `donor`.
- **Only a `Done` parent qualifies.** A run that was killed can leave a WAVECAR that is cut off.
- **Not done here:** chains of jobs, a parent in another queue or outside CMW, and removing
  files of earlier jobs.
