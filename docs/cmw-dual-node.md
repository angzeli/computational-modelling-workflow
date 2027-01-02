# Independent CMW execution nodes

CMW nodes expose remote access to separate local Jobs runtimes. Every node owns
its queue, controller, workers, admission decisions, scientific readers and
storage. The frontend receives observations and sends explicit requests. It does
not open remote SQLite, synchronize live state, pool resources or run cross-node
MPI. Closing an observer does not change execution state.

## Enrollment and observation

Ordinary `cmw jobs` commands retain local behavior and do not use the network.
Explicit `cmw nodes enroll --config NODE_CONFIG --spec NODE_SPEC.json` enrolls
local hardware, private queue states, directly attached storage and pinned runner
profiles. Enrollment refuses a live controller or active/unresolved attempt;
existing local states are not migrated by observation. Enrolled queues use Jobs
schema 4 so older runtimes fail closed instead of bypassing new preflight rules.
Retain old immutable runtimes for their existing unenrolled queues.

The node specification contains named `queues` (absolute private state paths),
`storages` (existing canonical directory roots), and `profiles` (engine, runner,
max_cpus, optional max_ranks and explicit dependencies). Node/queue/storage IDs are
independent UUIDs. Hardware identity, volume UUID and current mount evidence are
observed locally. A same-named replacement root is not the enrolled storage.
Neither enrollment nor readiness creates a missing calculation mount point.

`cmw nodes connect ALIAS --config FRONTEND_CONFIG --spec CONNECTION.json` checks
and enrolls an explicit connection. Its transport is `ssh` or local; SSH requires
an existing SSH alias, fixed absolute endpoint executable/configuration paths,
expected SSH SHA256 host-key fingerprint, persistent node/queue IDs, host ID and
actual runtime fingerprint. Hostnames and package version `0.1.0` are insufficient.
Aliases are display labels; all selected targets include node, queue, internal job
and immutable attempt identity.

```console
cmw nodes list --config FRONTEND_CONFIG --json
cmw nodes check mini --config FRONTEND_CONFIG --json
cmw jobs --nodes-config FRONTEND_CONFIG --node mini --queue research status --json
cmw jobs --nodes-config FRONTEND_CONFIG --node mini --queue research progress J1.1 --json
cmw jobs --nodes-config FRONTEND_CONFIG --node mini --queue research files J1.1 --json
```

### Switching an enrolled node's runtime

A node and every frontend pin its runtime fingerprint, so a new CMW snapshot is
deployed by re-pinning, never by re-enrolling (issue #149). Build and freeze the
snapshot as for enrollment ([runbook §3](operations/cutover-runbook.md#3-build-immutable-candidate-snapshots)),
then stop the node's controller. Run the switch through the **new** snapshot's
`-I -B` endpoint wrapper; it refuses any other interpreter:

```console
"$NEW_SNAPSHOT/cmw-endpoint" nodes switch-runtime --config NODE_CONFIG --spec SWITCH.json --json
"$NEW_SNAPSHOT/cmw-endpoint" nodes switch-runtime --config NODE_CONFIG --spec SWITCH.json --apply --json
cmw nodes connect ALIAS --config FRONTEND_CONFIG --spec CONNECTION.json --replace-runtime --json
```

`SWITCH.json` holds `expected_runtime` (the fingerprint the node pins now) and
`profiles`, written as at enrollment but pointing at the new snapshot. Profiles
must keep their aliases and engines, and an interpreter-pinned profile stays
pinned. Node, host, queue and storage identities are kept. Without `--apply`
the command previews: `READY` (exit 0) or `BLOCKED` (exit 2) with its blockers.
It is blocked by a non-terminal job, an ownership hold, a running or
unconfirmed controller, or failed readiness of the new pin. `--apply` holds the
node lock and every queue against writers, archives the previous `node.json`
under `NODE_CONFIG/history/`, and replaces it atomically. Node, study and
successor registrations re-read the pin inside that same queue transaction, so
a submission racing the switch is refused rather than registered against the old
runtime. Runtimes built before this command existed lack that re-read; switch
away from them only while no submission is in flight.

Then re-pin each frontend. `--replace-runtime` changes an existing alias only
when `executable` and `runtime_id` alone differ. It requires a verified
handshake with the new endpoint and archives the previous registry under
`FRONTEND_CONFIG/history/`. Between the two steps the frontend refuses the node
with `RUNTIME_MISMATCH`. Roll back the same way, switching to the retained
previous snapshot. A `pbs` node switches the same way and keeps its enrolled
`runtime_observation_seconds`. An observing `pbs` node's `SWITCH.json` holds only
`expected_runtime`. A submitting one's also holds its `profiles`, and its queue
blocks the switch like any other, except that an `Unknown` job stops blocking once
PBS answers that it has no current record of it.

## Read-only PBS-backed nodes

A cluster login node whose jobs PBS Pro schedules can be enrolled as a read-only
`pbs` node (issue #81 Phase 1). On that node,
`cmw nodes enroll --config NODE_CONFIG --spec PBS_SPEC.json` takes:

```json
{"kind": "pbs", "queue": "main", "runtime_observation_seconds": 30,
 "scheduler": {"qselect": "/opt/sched/bin/qselect", "qstat": "/opt/sched/bin/qstat",
               "poll_interval_seconds": 30}}
```

Enrollment records the node, its Linux machine-id, the pinned CMW runtime, one
queue identity, each PBS client's path and resolved executable, and the lane's
poll interval: an integer from 30 to 600 seconds, 30 when omitted. It creates no
queue database, storage enrollment or runner profile.

`runtime_observation_seconds` bounds each check the endpoint makes of its own
runtime: an integer from 10 to 60 seconds, 10 when omitted, as on every other
node. Enrollment applies it to its own check and records it, and readiness and
every request use the recorded value. Raise it only when the runtime is on a
network filesystem where one check takes longer than 10 s
([#191](https://github.com/angzeli/computational-modelling-workflow/issues/191)).
A check that overruns the bound still refuses the request. A status then takes
longer end to end, so the frontend connection's `timeout` must cover it. Readiness refuses a moved
host, a changed runtime, or a PBS client that now resolves to another executable.
It never reports CMW execution as available on the node.

The endpoint serves the enrolled kind. An observing `pbs` endpoint answers only
`capabilities` and `status`. Every other operation is `UNSUPPORTED_OPERATION`, and
`mutations_supported` is false. Its `scheduler` capability states the kind, the
enrolled poll interval and the idle exit below. `status` runs `qselect -x -u USER`,
then `qstat -x -f -F json` for those IDs. Each call goes through the shell helper
`pbs_client.sh`, which launches only an enrolled PBS client, in a few fixed call
shapes and with no inherited stdin, stops it one byte past a 16 MiB stdout bound and cuts stderr at
4 KiB. A helper refusal, which launches nothing, is reported apart from a client's
own exit status. Python checks that each job ID is a plain token between the calls, parses
the JSON and stops the helper's process group after 30 s. Job IDs are opaque:
neither a sequence number nor a server suffix is parsed, so IDs from several
servers stay distinct, and rows keep the order `qselect` listed them in, latest
first.

An observing node's reply has no managed jobs. `state.scheduler_report` is a scheduler-neutral,
schema-1 report of the endpoint user's current and history-retained jobs: ID,
name, the scheduler's state code with its phase (`queued`, `running`, `finished`
or `other`), substate, queue, server, requested and used resources, elapsed
walltime, exit status, comment, scheduler times and run count. Values are
verbatim, flattened to one line; a field the scheduler omits is empty, and an
integer printed as a string is read as an integer. `counts` covers every listed
job. `offset` and `limit` (at most 1000) select a page, and a page is cut short to
fit one protocol frame; `next_offset` names where the next page starts. Jobs owned
by another user, or with no reported owner, are skipped. A job that leaves the
scheduler's history between the two calls is counted as missing, not inferred.
Malformed scheduler output fails the call with `SCHEDULER_UNAVAILABLE`, and the
frontend refuses a malformed report.

A `pbs` endpoint exits by itself when no complete request arrives for four poll
intervals (120 s at 30 s), so nothing CMW-owned stays on a login node after its
client is gone, even when a dropped network leaves the SSH channel open. It keeps
no state between requests: a reconnect starts a new observer session beside any endpoint that has
not yet exited, and loses nothing. An endpoint whose configuration cannot be read
is bounded in the same way. Other node kinds keep waiting until the frontend
closes the stream.

### Enrolling a PBS node that can submit

Issue #81 Phase 2 adds submission: a job is submitted to Hold, and released to PBS
or cancelled from there. It was checked live in a sandbox with
[two probe jobs](architecture/scheduler-nodes.md#11-phase-2-live-probe). A
production enrollment needs the owner's separate authorization. Adding `state`,
`storages` and `profiles` to the spec, all three together, enrolls a submitting
node (configuration schema 4):

```json
{"kind": "pbs", "queue": "main", "runtime_observation_seconds": 30,
 "state": "/cluster/USER/cmw-pbs/queue",
 "storages": {"home": "/cluster/USER/cmw-pbs-jobs"},
 "profiles": {"probe": {"engine": "Probe", "runner": "RUNNER_ASSETS/scripts/pbs/probe.sh", "max_cpus": 1}},
 "scheduler": {"qselect": "/opt/sched/bin/qselect", "qstat": "/opt/sched/bin/qstat",
               "qsub": "/opt/sched/bin/qsub", "qdel": "/opt/sched/bin/qdel",
               "max_walltime_seconds": 3600, "poll_interval_seconds": 30}}
```

- `state` is the private root of the node's queue database. Enrollment creates
  the database there and marks it as owned by PBS. Local `cmw jobs --state`
  commands, controllers and dispatch refuse such a queue, even to read it. It may
  not be the default local queue root, and it and the storage root may not
  contain each other.
- `storages` names exactly one existing directory on the cluster's shared
  network filesystem, where job directories will live. It is identified by the
  filesystem type, source and mount that `findmnt` reports, and by its `statfs`
  filesystem ID and inode. Only `gpfs` is accepted so far.
- `profiles` takes typed profiles only, and `Command` is refused. Phase 2
  provides `Probe`: the snapshot's packaged `scripts/pbs/probe.sh` (`RUNNER_ASSETS`
  is the snapshot's `cmw/_runner_assets` directory), one CPU, no arguments. It
  prints the compute-node facts the live probe records and exits after about two
  minutes, so its walltime must be longer than that.
  A `VASP` profile runs the owner's own VASP through the packaged runner (below).
- `scheduler` adds the pinned `qsub` and `qdel` clients and
  `max_walltime_seconds`, the longest walltime a job may request. The owner sets
  it from the cluster's queue limits: an integer from 60 to 2,678,400 (31 days).
  It has no default.

Here `/cluster/USER` stands for the user's directory on the cluster's home
filesystem. The state and storage roots appear in PBS directives, so they may use only
letters, digits and `. _ + -` between slashes, in at most 512 characters. A
network filesystem's device number can change when its host reboots, so this
node pins its queue database and root, its storage root and every profile file
by `statfs` filesystem ID and inode instead. Readiness checks the queue on every
request, the storage and profile a submission names, and all of them when the
whole node is checked.

A `VASP` profile names the packaged runner and everything about the site that it
needs. No value has a default except `max_ranks` (`max_cpus`), `max_nodes` (1) and
`chunk` (nothing). The names here are invented:

```json
{"engine": "VASP", "runner": "RUNNER_ASSETS/scripts/pbs/run-vasp.sh",
 "max_cpus": 256, "max_ranks": 256, "max_nodes": 2,
 "version": "6.4.3", "module_init": "/opt/modules/init/bash",
 "modules": ["compiler/1.2", "mpi/3.4"], "launcher": "mpirun",
 "binaries": {"std": "/cluster/USER/vasp/bin/vasp_std", "gam": "/cluster/USER/vasp/bin/vasp_gam"},
 "chunk": {"cpu_kind": "invented"}}
```

- `version` is the version OUTCAR must name, 6.4.3 or 6.6.1. `binaries` holds `std`,
  `gam` or both.
- `module_init` is the file that defines the `module` command. `modules` are loaded
  in this order after `module purge`, and `launcher` must then be on the `PATH`.
- `chunk` holds at most eight fixed values that the site needs in every PBS chunk,
  such as a CPU type. It cannot set anything that CMW sets itself.
- The runner, `module_init` and the binaries are pinned by content and identity. If
  one changes, for example when the site updates its module system, submissions and
  releases are refused until the profile is pinned again. Today only a
  [switch to another runtime](#switching-an-enrolled-nodes-runtime) or a new enrollment
  does that.
- These values stay in the node's private configuration. Each job gets a copy when it
  is registered.

### Submitting to a PBS node

A submitting node's endpoint also answers `lookup`, `show`, `logs`, `progress`,
`history`, `locations`, `request`, `submit.parent`, `submit.check`, `submit.preview`, `submit`, the
`transfer`, `fetch` and `review` operations, and `control.preview` and `control` for
release and cancel. All others stay `UNSUPPORTED_OPERATION`. Submission is the [reviewed held
submission](#reviewed-held-submission) every node uses, with these differences:

```json
{"schema": 1, "request_id": "…", "node_id": "…", "queue_id": "…",
 "storage": "home", "profile": "probe", "engine": "Probe", "name": "probe",
 "resources": {"cpus": 1, "memory_gib": 1, "walltime_seconds": 240},
 "intent": "held", "dependencies_complete": true, "files": []}
```

- `resources.walltime_seconds` is required, has no default, and may not exceed the
  enrolled `max_walltime_seconds`. Every other node kind refuses it.
- `resources.nodes` is optional and also refused by every other node kind. Without
  it the job has one node. `cpus`, `mpi_ranks` and `memory_gib` stay the whole
  job's totals and must divide evenly over the nodes. The profile sets the
  largest number; the probe runs on one node.
- `memory_gib` must be a whole number of MiB, because PBS requests are exact.
- The engine must be the profile's typed engine. `Probe` takes no arguments;
  selected files are staged and verified, but the probe does not read them.
- `submit --manifest-project` gives a `VASP` job a permanent ID and manifest, as on other
  nodes ([Native job manifests](cmw-jobs.md#native-job-manifests)). The probe takes none.

A VASP job takes the four input files and these settings:

```json
{"profile": "vasp", "engine": "VASP", "name": "slab relaxation",
 "resources": {"cpus": 256, "mpi_ranks": 256, "memory_gib": 500, "nodes": 2, "walltime_seconds": 86400},
 "vasp": {"binary": "std", "ncore": 16, "kpar": 2, "stop_before": 3600, "abort_before": 900}}
```

- `binary`, `ncore`, `kpar` and `stop_before` are required. `stop_before` is how many
  seconds before the walltime ends VASP is asked to stop: after the current ionic step
  of a relaxation, after the current electronic step of a single point. Zero disables
  it. `abort_before` is optional and for relaxations only: if that ionic step is still
  running then, VASP is asked to stop after the current electronic step.
- Each rank has one thread. `cpus` may exceed `mpi_ranks`, for more memory per rank.
- `ncore` and `kpar` must equal NCORE and KPAR in the INCAR (1 when absent), and NPAR
  is refused. `gam` needs a KPOINTS file with only the Γ point. CMW never edits the
  INCAR and never switches the binary.
- These rules and the existing [four-file check](#reviewed-held-submission) run on the
  frontend before anything is copied or uploaded, and again on the node before the job
  is registered. The four-file check accepts restarts (`ISTART`, `ICHARG`) only for a job
  that [continues another](#continuing-a-finished-vasp-job), and relaxations with `ISIF` 2 or 3.
- The preview's `scheduler_request` is exactly what release will ask PBS for.

**Free space.** `submit --preview`, `release --preview`, `status` and the portal lane show
what the filesystem reports for the enrolled storage. Below 20 GiB the text starts with
`LOW SPACE`. This is a warning only: nothing is refused or deleted. If the storage
directory's total equals the whole filesystem's, no limit of your own is visible, and CMW
says `quota unknown`; writing can then fail long before the space shown is used up.

**Progress and files.** `progress`, `progress --history` and `files` work as on other
nodes, and so do Files (F) and Progress (G) in the portal. The login node reads the job's
own files on the shared filesystem, without asking PBS. One request reads each output up
to its end or for about five seconds; if more is left, a command asks again, up to nine
times, and the portal goes on at its next interval. The portal reads the selected job
when it is first selected and then once per poll interval of the lane. It reads nothing
before the job has started, and stops once a finished job has been read to its end.

**Fetch.** `fetch` and the portal's Files dialog copy selected files to the Mac as on
[other nodes](#files-and-fetch), through the SSH session you opened. On a cluster:

- POTCAR and WAVECAR files are refused. CHGCAR needs `purpose: restart`,
  `capture: stable` and `large_files: true`, as everywhere.
- One fetch may select 2 GiB in total. The login node copies the files first, for at
  most 120 s. The connection's `timeout` must cover that copy. If it does not, repeat the
  command with the same `--request-id`.
- That copy is on the enrolled storage and counts towards your quota. CMW removes it as
  soon as the Mac has verified its own files, and also when copying fails. If the
  download fails, or the reply says `acknowledgment_pending: true`, the copy stays until
  the same `--request-id`, specification and destination have been repeated successfully.

**Review.** `review` and the portal's R key work as on other nodes, on the login node and
within the same limits: 64 MiB per file and 30 s unless you set others. The review is one
process that ends with your session. See
[cluster jobs](cmw-jobs-result-review.md#cluster-jobs) for what differs.

`logs` shows the runner's own messages. No VASP job has run on a real cluster through this route.

The job is registered on Hold in the PBS-owned queue and PBS is not contacted.
The job's `attempt_directory` and `logs` name paths on the enrolled storage,
because compute nodes cannot read the queue's state root; nothing is created there
until release. The endpoint writes only while it answers a request. If another
session is committing to the queue, a read is refused with `QUEUE_UNAVAILABLE`
and can be retried; after a mutation the same condition is `OUTCOME_UNKNOWN`, to
be resolved with `request`.

`status` lists the node's own jobs beside the scheduler report, open jobs first
and the newest first in each group. `offset` and `limit` page both lists;
`has_more` refers to the node's own jobs. The staging namespace on the storage is
pinned by `statfs` like the rest of the node. If that filesystem does not support
the kernel's no-replace rename, publication checks for the target and renames
under the request's lock instead.

The one frontend that submits registers its connection with `"read_only": false`.
Any other frontend keeps `true`.

### Continuing a finished VASP job

A new job can start from a finished VASP job in the same queue: from its last structure,
and if you want from its WAVECAR and CHGCAR. These files are copied on the cluster and never
pass through the Mac.

```bash
cmw jobs --node ALIAS submit --spec next.json --manifest-project ROOT --continue-from J12
```

`J12` is the queue's number, as `status` lists it, not the manifest ID. CMW answers with the
job's name, its manifest ID, its binary and what would be carried over, and does nothing else.
Repeat the command with `--yes` if that is the right job. `--preview` needs no `--yes`.

The specification is that of any VASP job, with two differences: `files` has no
`inputs/POSCAR`, and `vasp.restart` says what to carry over.

| `vasp.restart` | The new job starts from | `ISTART` in INCAR | `ICHARG` in INCAR |
|---|---|---|---|
| `none` | the last structure | 0, or left out | 2, or left out |
| `wavecar` | structure and WAVECAR | 1 or 2, or left out | 0 or 2, or left out |
| `chgcar` | structure and CHGCAR | 0, or left out | 1 |
| `both` | structure, WAVECAR and CHGCAR | 1 or 2, or left out | 1 |

- CMW never edits the INCAR. Other values are refused before the upload, and the message
  names the line to change.
- The earlier job must be `Done`. That includes a job that its own timer stopped before the
  walltime. A failed or cancelled job does not qualify, because its files may be incomplete.
- Its runner must have recorded a hash of each file that is carried over. The runner skips
  this when too little walltime is left; the refusal then says so.
- WAVECAR needs the binary that wrote it, `std` or `gam`. CHGCAR and the structure do not.
- CONTCAR becomes the new job's POSCAR when the upload is published. WAVECAR and CHGCAR are
  copied by the new job on its compute node, within its walltime. Each copy must have the
  recorded hash; if one does not, the job fails before VASP starts and the copy is removed.
- The copies count towards your quota. The earlier job's files are only read. Keep them until
  the new job has started: release is refused if WAVECAR or CHGCAR has changed or is gone.
- VASP replaces the copies when it writes its own files. With `LWAVE = .FALSE.` or
  `LCHARG = .FALSE.` the copy stays, and is then recorded as the new job's file.
- The new job's queue record always names the earlier one. Its manifest names a `parent`
  only if WAVECAR or CHGCAR was carried over and the earlier job has a manifest.

### Releasing and cancelling PBS jobs

```bash
cmw jobs --node ALIAS release J1.1 --preview
cmw jobs --node ALIAS release J1.1
cmw jobs --node ALIAS cancel J1.1 --yes
cmw jobs --node ALIAS request REQUEST_ID
```

**Release submits the job to PBS at once.** The preview shows the exact request:
one chunk per node with `ncpus`, `mpiprocs`, `ompthreads` and `mem`, the
walltime, no queue, not rerunnable. The endpoint writes a generated job script and a launch
specification to `pbs-1/` in the job's attempt directory (`pbs-2/` for a second
release after a refusal), records the intent, and runs `qsub` once. The script
contains only validated numbers and paths that CMW made. `logs` reads the
payload's output from that directory; `pbs.out` and `pbs.err` there are PBS's own.

The job is then `Starting`, shown as `Queue`, until PBS runs it. If PBS refuses
the submission, the job returns to Hold with PBS's reason. If the reply is lost,
the job is shown as `Queue?`, and the endpoint looks for a PBS job with this
submission's name and output path. **It never submits again by itself.** With no
match after two minutes the job is `Unknown`. `request` returns the recorded
receipt with the job's `current` outcome. `qsub` may take up to 60 s, so a shorter
connection `timeout` reports `OUTCOME_UNKNOWN` for a slow one; look the request up.

PBS reports are read at each new connection and then at most once per poll
interval, so states can lag by that much, also in `wait`. A pass that could not be
completed changes nothing and is explained under `reconciliation` in the
`capabilities` and `status` replies. A finished job is classified as follows:

| Result | Evidence |
| --- | --- |
| `Done` | The payload's receipt says exit code 0, and no cancel was requested. |
| `Fail` | The receipt has another exit code. Or PBS finished the job without a receipt, for example at the walltime; PBS's exit status and comment are shown. |
| `Cancelled` | Cancel was requested, and PBS has ended the job. A receipt never makes it `Done`. |
| `Unknown` | No PBS record and no receipt, a lost submission without a match, a job PBS started more than once, or files that contradict the submission. |

**Times.** `started_at` and `finished_at` are when the payload started and ended by the
compute node's clock, from the files it left there. A job that started and ended between
two reads therefore has both. If the payload left no receipt, for example because PBS
killed it, `finished_at` is when CMW first saw that it had ended, by the login node's
clock. A job whose payload never started has no `started_at`. `elapsed` is the walltime
PBS reports.

**Cancel is permanent.** A held job is cancelled in the queue alone. A released job
becomes `Cancelling` and is deleted with `qdel`, which each later pass repeats
until PBS has ended it. PBS sends TERM and later KILL; the time between them is
the server's setting. A payload killed before it stopped by itself has PBS's exit
status, such as 137, and no receipt. `Unknown` jobs cannot be cancelled or
released, and block nothing else. Hold, move, suspend and the queue controls are
refused, because PBS orders and runs the jobs. Jobs that CMW did not submit are
never touched.

### Session connections

Key authentication is not available on these login nodes, so their frontend
connection uses auth mode `session`. The user opens an OpenSSH master and types
the password there; CMW never opens a master, prompts, or reads, stores or
forwards a credential. The connection specification names the master's socket
and pins the node's poll interval:

```json
{"transport": "ssh", "auth": "session", "ssh_alias": "login1.cluster.example",
 "control_path": "/tmp/cmw-u0001/cluster.sock", "executable": "/scratch/u0001/cmw/bin/cmw-endpoint",
 "config_root": "/scratch/u0001/cmw/node", "node_id": "…", "host_id": "linux:…",
 "runtime_id": "…", "queues": {"main": "…"}, "default_queue": "main",
 "read_only": true, "poll_interval_seconds": 30}
```

`control_path` is an absolute path of at most 100 characters from letters,
digits and `_.@+-/`, in a directory owned by the user with mode 0700, such as
one under the user's own `.ssh` directory. A session
connection carries no `ssh_host_key`: through a master ssh does no key exchange,
so the host key is checked only by the user's own ssh when they open the master.
The endpoint's machine-id is checked on every reply instead. `poll_interval_seconds`
must equal the endpoint's enrolled interval, so the lane keeps it from its first
attempt; a different value is `INCOMPATIBLE_CAPABILITIES`.

Before each connection attempt the frontend runs `ssh -O check` on the socket,
which talks only to the local master. The fixed shell helper `session_check.sh`
launches it with no terminal and reports only an exit status. If the socket is
missing, is not the user's own, sits in a shared directory or has no live master,
nothing is attempted and the result is `AUTH_REQUIRED` with the one command to
run, for example:

```console
ssh -M -S /tmp/cmw-u0001/cluster.sock -o ServerAliveInterval=30 -o ServerAliveCountMax=3 -fN login1.cluster.example
```

The portal prints the command in full on its own lines, broken only between
arguments with a trailing `\`, so the copied lines still run as one command.
The keepalive lets the master notice a dead network and exit, which the next
check then reports. Each channel runs with `BatchMode=yes`, `ControlMaster=no`,
the enrolled `ControlPath` and `ProxyCommand=/usr/bin/false`, so a master that
disappears after the check makes the attempt fail locally, without a prompt and
without a direct connection to the login node. That failure is `AUTH_REQUIRED`
when a repeated check also fails, and an ordinary transport failure otherwise.
Uploads use a separate SFTP channel through the same master with the same options
and the same checks. It has no host key to verify, so the endpoint's identity
check and its digest check of the uploaded bytes stand in for one.

```console
cmw nodes connect cluster --config FRONTEND_CONFIG --spec CONNECTION.json
cmw nodes check cluster --config FRONTEND_CONFIG --json
cmw jobs --nodes-config FRONTEND_CONFIG --node cluster status
cmw jobs --nodes-config FRONTEND_CONFIG watch --all-nodes
```

`connect` saves the registration only after a successful handshake through the
master. `status` prints the scheduler report; `--json` prints the envelope. A
refusal prints `{"code", "message"}` and, for `AUTH_REQUIRED`, `command`. In
`watch`, the node is one more lane: jobs that CMW did not submit are
scheduler-reported and read-only, with no Files, Progress, Logs or controls, and the
lane summary shows the queued, running and finished counts instead of machine usage. CMW never
signals or adopts a PBS job that it did not submit. The
[scheduler-nodes design](architecture/scheduler-nodes.md) records the decisions
and the probed cluster facts they rest on.

A node that can submit also reports CMW's own jobs as managed rows. Such a row may
carry `scheduler`, the scheduler's facts about that submission under a report row's
field names: `id` (null until the job ID is confirmed), `state`, `exit_status`,
`comment` and `used`, the scheduler-reported resource use. The endpoint adds the
submission's `name`, number, directory, `run_count` and the time of the observation.
The frontend refuses malformed facts, facts on a node without a scheduler report,
and two rows that claim one scheduler job. The report lists CMW's jobs again, so
`status` and `watch` show each job once, as its CMW row, and label the scheduler's
counts `all` because they include CMW's jobs. A released job is stored as
`Starting`, because the scheduler launches it, and is shown as `Queue`, or `Queue?`
until its job ID is confirmed. On a CMW row, H releases a held job and X cancels,
each after its preview is confirmed. P, O and U change nothing, because the
scheduler dispatches and orders the jobs. The portal makes no automatic progress or
worker reads for these rows, and scheduler-reported use replaces host usage. Other
jobs stay read-only.

## Protocol and observation boundaries

OpenSSH uses no PTY, batch authentication, strict host-key checking, no agent
forwarding and bounded timeouts. Only fixed, shell-quoted enrollment settings
cross the remote command-string boundary. Job names, paths and argv travel as
JSON data. The foreground `cmw nodes endpoint --config ... --queue ...` serves
protocol-1 JSON-lines with a 2 MiB frame bound, one in-flight request per channel,
strict request IDs/typed data and bounded diagnostic retention. Errors on stdout
are structured; no arbitrary shell/Python callback is exposed.

The endpoint retains bounded scientific observation sessions across requests.
Scientific source selection and validation, history reconstruction and log reads
stay on the owning node. The internal snapshot codec retains electronic notation
and existing bordered Scientific rendering metadata. Files include owning-node
and storage identities, relative path and node-local path; none is a permission
to open a same-spelled local path. Share opening is refused until endpoint/share
identity can be verified; Copy Location and explicit fetch are independent routes.

Snapshots separate endpoint observation sequence/session, node-local evidence
clock and transport receipt age. A reconnect does not adopt an old observer's
cursor or silently retarget a selection. Readiness distinguishes implementation,
configuration and qualification; no real-engine or physical dual-Mac acceptance
is implied by an isolated endpoint test.

## Selected-owner diagnosis

`cmw doctor --node ALIAS --queue QUEUE [--job JOB]` uses the explicit
`doctor.inspect` schema-1 operation. It checks the selected host/runtime/queue
without reading unrelated profile payloads or storage. Older endpoints refuse
this operation. Endpoint reads also scope checks to the selected owner/runtime/queue;
execution retains its required profile, storage and input checks. See
[doctor and private capsule contract](cmw-doctor.md) for runtime distinctions,
cached evidence, selected-job Details access and export limitations.

## Reviewed held submission

Lost-reply recovery requires the original durable request receipt and its exact
immutable attempt binding. A missing receipt for an already bound request, or a
corrupt receipt, refuses explicitly; matching job names never reconstruct it.

Submission uses the same selected backend as observation. `submit --preview`
prepares a private frontend spool and durable request record, then asks the
endpoint for a read-only plan. It does not stage files on the destination or add
jobs. The manifest records each selected regular file, its origin, exact digest,
size, role and allowed mode. The frontend requires an explicit assertion that
supporting dependencies have been reviewed; it does not interpret shell scripts.

A frontend specification replaces the wire manifest with explicit `files`:

```json
{
  "schema": 1,
  "request_id": "11111111111111111111111111111111",
  "node_id": "REPLACE_WITH_ENROLLED_NODE_UUID_HEX",
  "queue_id": "REPLACE_WITH_ENROLLED_QUEUE_UUID_HEX",
  "storage": "scratch",
  "profile": "cat",
  "engine": "Command",
  "name": "Benign selected-file example",
  "resources": {"cpus": 1, "memory_gib": 0.1},
  "intent": "held",
  "dependencies_complete": true,
  "files": [{"source": "/absolute/local/hello.txt", "path": "inputs/hello.txt", "role": "input"}],
  "arguments": [{"bundle": "inputs/hello.txt"}]
}
```

The target's explicitly enrolled `cat` profile must pin `/bin/cat`, engine
`Command`, and `max_cpus: 1`. Generate a fresh request UUID for each distinct
submission; retain the same UUID and document for a retry. Literal arguments
remain literal. File references use `bundle` (selected immutable input), `run`
(destination work directory), or `dependency` (index in the pinned target
profile's dependency list). No frontend environment is copied.

```sh
cmw jobs --nodes-config /private/frontend/config --node mini --queue research submit --spec submission.json --preview
cmw jobs --nodes-config /private/frontend/config --node mini --queue research submit --spec submission.json
cmw jobs --nodes-config /private/frontend/config --node mini --queue research request 11111111111111111111111111111111 --json
```

The SSH route uses installed OpenSSH SFTP in a separate process, with strict
host checking and the enrolled fingerprint verified before batch commands are
sent. A [session connection](#session-connections) uses the user's master instead. It uploads flat, private spool files to an endpoint-generated incoming
path. Publication verifies content and volume identity and promotes without
clobbering on the same filesystem. Interrupted publication is recoverable with
the same manifest and request identity. Current bounds are 128 files, 64 MiB per
file and 256 MiB total. WAVECAR/CHGCAR restart transfer is refused in this MVP.
POTCAR transfer requires the explicit `potcar_authorized: true` declaration;
no engine or potential-library distribution route is provided.

Only a verified published bundle can be registered. Registration uses one SQLite
transaction for both the new held attempt and the permanent request outcome.
Matching retries return the original outcome; changed semantics conflict. This
is duplicate-registration suppression, not distributed exactly-once execution.
A transferred bundle without registration cannot run. A default-held job also
cannot run while its controller is online. Release and dispatch remain separate
explicit operations, and a held queue head retains the existing blocking order.

Managed VASP specifications use engine/profile `VASP`, exactly four `inputs/`
files (INCAR, POSCAR, KPOINTS, POTCAR), and explicit `vasp` fields `ncore`, `kpar`,
`mpi_mode`, `timeout`, `stop_before`. The recognized runner is resolved on the
target, enforces the explicitly enrolled rank limit and receives a new absent native
output directory. Prepared POSCAR provenance is registered only after target
publication; source inode, attempt, staging and finalization records are never
imported. Runtime, queue, storage, profile and destination working-directory
identity are checked again through the existing local admission gate.

### Explicit VASP ranks up to 16

VASP profiles may explicitly enroll `max_cpus: 16` and `max_ranks: 16`;
submission resources may request `cpus: 16`, `mpi_ranks: 16`,
`threads_per_rank: 1`. Omitted VASP `max_ranks` still defaults to min(8, max_cpus).
Existing eight-rank profiles and queue records are unchanged and refuse a
16-rank request. Ranks cannot exceed profile CPUs or the ordinary maximum 16.

Preview checks the actual target runner's shared 16-rank guard in both planner
and MPI launcher. Old eight-rank or unrecognized runner implementations refuse
expanded requests. The current port's exact host-toolchain wrapper is recognized
without execution; helper, defaults and any local override are pinned dependencies.
A newly appearing unpinned override also refuses readiness. No automatic
re-enrollment or schema migration is performed.

Use valid NCORE/KPAR divisibility (for example 4/1 at 16 ranks), verified
runtime/storage/queue identities, available resources and compatible scientific
inputs. The physical M5 Pro qualification covers native Open MPI 5.0.11 / PRRTE
4.1.0, harmless 16-rank cleanup and one retained Si2 PBE VASP 6.6.1 fixture.
CMW preview and held registration were separately checked against that runner
source; no real calculation was dispatched through a research queue.
Controlled VASP suspension remains limited to eight ranks. GPU acceleration is
separate and is not established by this work.

## Explicit controls and outcome lookup

Selected-node `hold`, `release`, `move`, `cancel`, `suspend`, `continue`, `start`,
`stop`, `pause` and `resume` use the existing local services on that node. Append
`--preview` to inspect the consequence and bound identity without changing state.
Cancel and Suspend/Continue require `--yes` for node-selected CLI commands.
Suspension remains limited to attempts already enrolled through an existing
supported suspension contract; node enrollment does not qualify a native runner.

```console
cmw jobs --nodes-config FRONTEND_CONFIG --node mini release J1.1 --preview
cmw jobs --nodes-config FRONTEND_CONFIG --node mini release J1.1
cmw jobs --nodes-config FRONTEND_CONFIG --node mini start
cmw jobs --nodes-config FRONTEND_CONFIG --node mini cancel J1.1 --yes
```

The preview binds the node/queue/attempt, the host's kernel boot session UUID
and monotonic control-relevant job/queue revisions. A wall-clock adjustment
preserves that binding. A reboot invalidates it, and an unreadable boot
session refuses the operation. The frontend records that exact intent
before sending it. Same-ID retries return the original durable receipt; changed
semantics conflict. Relevant state transitions invalidate stale previews even
when the state later returns to its old value. Heartbeats and telemetry do not
consume confirmations. A reconnect never refreshes an old confirmation's clock
or revisions. A supplied `--request-id` remains bound to its original preview;
if a later preview differs, it refuses. Resolve an uncertain control with
`request REQUEST_ID --json` on that same node and queue before issuing new intent.

`ACCEPTED` records intent; it does not prove worker completion. Controller start
records its intent before the detached launch, then reports launch-unconfirmed.
Inspect status to establish that startup occurred. If the process fails between
commit and launch, looking up or retrying that request does not spawn another
controller; inspect the queue and issue a new explicit request with a fresh
preview if appropriate. Stop pauses dispatch and stops the controller while
existing detached workers continue. The endpoint never signals scientific PIDs
from the frontend.

## Portal and selected replicas

```console
cmw jobs --nodes-config FRONTEND_CONFIG watch --all-nodes
cmw jobs --nodes-config FRONTEND_CONFIG status --all-nodes [--json]
cmw jobs --nodes-config FRONTEND_CONFIG --node mini --queue research watch
```

`--all-nodes` observes the default queue of each explicitly enrolled connection.
`status --all-nodes` prints one block per node, as `--node ALIAS status` does,
in registry order. A node that cannot be reached or refuses stays in the output
with its refusal (`code`, `message` and, for `AUTH_REQUIRED`, `command`), and the
exit code is then 2; it is 0 only when every node answered. `--json` prints
`{"schema": 1, "partial", "nodes": [{"alias", "node_id", "queue", "queue_id",
"envelope", "error"}]}`.
Use `--node` and `--queue` for another enrolled named queue. It grants no
cross-node control authority. The compact portal preserves the existing
Scientific formatter and adds node identity to rows and selection. Each node
refreshes independently. Its first connection failure marks retained observations
**Last reported** throughout the portal, including open and covered dialogs.
The timestamp records when the portal received the displayed data. Its age uses
the portal's monotonic clock. Owner commands are disabled while their source
view is stale. Recovery requires a compatible handshake, fresh status and a new
observation for that view. Reopen a frozen report or single-use confirmation
to obtain a new observation. CPU, RAM, guards and external observations remain
per-node. History and Sources use the selected endpoint, while Copy uses the
frontend clipboard. Closing the portal closes observers only.

The smallest supported portal is **77 columns by 24 rows**. A retained
observation shows **Last reported** in the existing frame or status line. A
record without a receipt shows **Last reported · receipt unknown** and cannot
authorize a command. The full caption includes the node alias, UTC receipt time
and monotonic age. At 77 columns ordinary aliases such as `node_a` fit with
all three. With less room, the formatter shortens the descriptive title first,
then drops the timestamp, then the age, and finally shortens the alias. The
full marker fits at the supported minimum. A caption temporarily narrower
than 13 cells uses `~` for last reported. The frame reserves the same number of
job-table rows in all receipt states. In a multi-owner search each affected owner has its own receipt
in the coverage summary.

Optional CPU average temperature uses the same node-local Jobs provider and
`machine_usage.thermal` contract. Each endpoint explicitly reads only
`<enrolled-config-root>/thermal.env` when creating its observer. For example:

```text
CMW_THERMAL_MACMON=/Applications/macmon/0.10.0/macmon
CMW_THERMAL_INTERVAL_SECONDS=20
```

This optional file and its canonical parent directory must be owner-only (0600
and 0700 respectively). It is limited to 4096 bytes, blank/comment lines and the
two unique literal settings above; values are unquoted and never evaluated by a
shell. A missing file disables temperature. Invalid settings produce a thermal
Details/JSON diagnostic without changing node readiness or CPU/RAM availability.
Closing and reopening the endpoint rereads the file and resets only that observer.
CMW never writes the file or enrolls a node through this monitoring route.

Ambient `CMW_THERMAL_*` variables are deliberately ignored by node endpoints,
including local endpoint connections. The frontend's optional user settings file
is not an endpoint configuration. The SSH bootstrap neither forwards these values
nor requires an interactive shell startup file. The future mini must opt in using
its own private file, provider installation and qualification; the MacBook's
provider path cannot authorize it. Enrollment, SSH configuration and
runner-profile dependencies are unchanged. An older peer with no thermal record
or an unsupported provider remains operational under its existing readiness rules.
The additive status record does not relax scientific-model decoding.

CPU/memory sampling belongs to the endpoint, independent of status requests.
The endpoint starts a bounded sampler when status is first requested, then samples
at 2 s intervals. Status returns the latest sample with its age; it still reads
current queue/external activity for admission. Samples older than 5 s are stale;
after 15 s their numeric usage is unavailable. Stopping or failing the sampler
marks evidence stale immediately; reopening starts with cold CPU baselines.
Slow samples do not overlap or create catch-up bursts. Cached samples retain
attempt/owner and external-membership bindings; repeated status polls do not
manufacture sustained sharing evidence. Temperature keeps its own existing policy.

For remote CPU and memory readings, the client uses the node's sample age plus
elapsed time on the receiving machine. It verifies that the sample stamp belongs
to the boot identified by the endpoint. Older records without a comparable
stamp, and readings without a local receipt, remain visible as stale with
unknown age. The client never compares monotonic readings from different hosts.

Each node retains independent CPU/RAM/temperature observations, connection state
and receipt age. At compact widths the portal gives concise node summaries and
the selected node's full shared line:

```text
Machine: CPU 71%; avg 63°C RAM 27.1 / 36.0 GiB
```

Wide views can show both node readings. Details/scheduling and Copy retain host
source, timestamp and freshness separately from scientific evidence. Thermal age
starts with the source age and conservatively includes transport/receipt elapsed
time; receipt never makes an old sample young. A disconnected node says Last
reported, qualifies cached CPU/RAM and temperature, then hides expired temperature.
Reconnection obtains new owning-node telemetry. Node/queue/session identities and
selection generations still prevent delayed replies from changing another target.

The [optional thermal contract](cmw-jobs.md#optional-average-cpu-temperature)
defines the 20-second default (15–30 configurable), 30/60-second freshness limits,
provider failure/cleanup bounds and pending physical hardware qualification.
There is no thermal service, remote monitoring server, database migration or
thermal admission/control policy. Isolated endpoint/loopback SSH acceptance does
not qualify physical dual-Mac sensors.

### Files and fetch

Files displays owning-node declarations, Copy Location and explicit Fetch. An
ordinary local folder opens only through a local connection and revalidated
location identity. A remote path never invokes the frontend folder opener by
spelling alone. Optional share mapping/opening is deliberately unavailable until
its endpoint/share identity can be established; no SMB setup or mount is required.

Fetch selects individual declared artifacts, not a recursive project tree:

```json
{
  "schema": 1,
  "storage": "scratch",
  "purpose": "summaries",
  "capture": "stable",
  "large_files": false,
  "files": [
    {"location_id": "REPLACE_WITH_EXACT_FILES_LOCATION_ID", "relative": "result.txt", "path": "result.txt"}
  ]
}
```

`relative` is an explicit child of a declared directory, or empty for a declared
file. `path` is the new replica-relative destination. Obtain the location ID
from `files --json`. The portal Fetch dialog accepts this local JSON document and
a new local destination; the equivalent CLI is:

```console
cmw jobs --nodes-config FRONTEND_CONFIG --node mini fetch J1.1 --spec fetch.json --destination /absolute/new/replica
```

Presets are semantic labels: `summaries`, `analysis`, `archive` or `restart`.
Normal captures are bounded to 128 files, 64 MiB per file and 256 MiB total.
Explicit large-file permission for archive/restart captures permits at most
2 GiB per file and 4 GiB total.
Stable/archive/restart captures require a completed attempt and stable selected
source versions. Active sources require `capture: observation` and always retain
`INCOMPLETE_OBSERVATIONAL` qualification. A stable capture is a `STABLE_REPLICA`,
not an accepted scientific result or a relocated original.

Origin verification and export capture occur on the execution node. A separate
SFTP channel transfers immutable capture bytes; the frontend verifies their
manifest and publishes into a new destination without overwriting. The
`fetch-manifest.json` records node/queue/attempt, source evidence, digest and
replica qualification. It conveys no source inode, process, staging or
original-location finalization authority. Adoption and finalizer relocation are
outside this MVP. Export evidence is retained for inspection and recovery.

The SFTP download has a whole-transfer deadline: the larger of 120 s and the
capture's total bytes at an 8 MiB/s floor (4 GiB allows 512 s), or at 1 MiB/s through a
user-opened session, which may cross a VPN (2 GiB allows 2048 s). No SFTP transfer
may set a deadline above 3600 s. A dead link is still detected within seconds by
the SSH keep-alive options; through a user-opened session, those of your own SSH
master apply. If a download fails, the frontend removes its own
`.cmw-fetch-*` staging directory beside the destination, but only when that
directory is the one this download created and holds only this user's regular
files and directories. Anything else is left for inspection. The destination
is never removed, and neither is the node-side export, except on a
[PBS node](#submitting-to-a-pbs-node).

The frontend records capture and local promotion identity before publication.
A lost completion acknowledgment reports `FETCHED` with
`acknowledgment_pending: true`; it does not erase the verified local result.
Retry the same `--request-id`, specification and destination to verify the owned
replica and acknowledge it without copying or overwriting. Fetch capture records
are separate from the Jobs registration/control `request` lookup. An existing
unrelated or copied directory is never silently adopted.

## Reviewed ORCA and Multiwfn routes

The molecular submission schema is advertised separately as
`molecular_submission: {schema: 1, engines: [ORCA, Multiwfn],
target_local_artifacts: 1}`. An older endpoint refuses this route explicitly;
changing a generic Command label is not engine support.

Enroll one target-local profile per foreground runner. ORCA profiles select the
packaged `orca/run_orca.sh` or `workflows/run_opt_freq_sp.sh`; Multiwfn profiles
select the matching packaged cube workflow or `multiwfn/run_ifct.sh`. The profile
`runtime` object uses the same recorded/synthetic engine runtime contract as local
Jobs. All executable, settings and runtime-record paths belong to the target;
clients cannot override them in a submission. Runner assets, their shared shell
closure and runtime files are pinned. Multiwfn retains the existing Bash wrapper.
Configured profiles do not establish real-engine qualification or suspension.
Installed executable/dependency identity is streamed with a separate 2 GiB per-file
bound, caching only a matching filesystem epoch. Portable input transfer remains
limited to 64 MiB per file and 256 MiB total. An empty selected-file bundle is
permitted when all scientific inputs are authoritative target-local artifacts.

Use the existing node selection syntax:

```sh
cmw jobs --node mini --queue research check --spec molecular-submit.json --json
cmw jobs --node mini --queue research submit --spec molecular-submit.json --preview --json
cmw jobs --node mini --queue research submit --spec molecular-submit.json --json
cmw jobs --node mini --queue research release J2.1 --preview --json
cmw jobs --node mini --queue research release J2.1 --json
cmw jobs --node mini --queue research start --preview --json
cmw jobs --node mini --queue research start --json
cmw jobs --node mini --queue research progress J2.1 --json
cmw jobs --node mini --queue research progress J2.1 --history --json
cmw jobs --node mini --queue research files J2.1 --json
```

`check` hashes only explicitly selected local inputs and contacts the selected
endpoint without creating a spool or staging inputs. Pretransfer scientific-input
checks are **UNASSESSED** because the endpoint cannot read files that have not been
transferred. Runtime pins and target-local donor authority are checked separately. A route with
only target-local donors and no portable inputs can run the full shared checker
immediately, without staging or writing anything.
`submit --preview` may create the established private client spool but never
stages remote inputs or registers a job. Full shared engine preflight runs on the
published destination bytes before held registration; unknown or unsupported
inputs never become executable through this route. Registration prepares the
exact scientific attempt and source locations. Release and dispatch remain
separate explicit actions. Actual worker launch revalidates pinned dependencies
and target-local donors; advisory dashboard polls do not hash large donors.

Molecular portable specifications use the ordinary node/queue/storage/profile,
request, resources, selected `files`, and `intent: "held"` fields. Replace generic
`arguments` with `scientific`. ORCA inputs use typed references, for example:

```json
"scientific": {"profile": "sp", "input": {"bundle": "inputs/job.inp"}}
```

Relative external XYZ dependencies must be selected in the same input tree.
Workflow `structure` and `config` use the same typed bundle references. The shared
ORCA checker retains the bounded dialect, resources, runtime and stage policies.

Multiwfn `source_result` must reference a validated original result on the chosen
node. It cannot be a transferred manifest. Its donor Jobs record must bind the
original ORCA stage result and scientific target through the molecular plan or
the recognized installed ORCA stage runner's explicit metadata and target
arguments. An arbitrary manifest in a generic Command working directory is not
source authority. A supported existing GBW-to-Molden result must additionally
prove its conversion-plan and original-result lineage. Compound workflow summaries
are not direct wavefunction sources. Select an already declared Files location
of that terminal managed donor attempt, then bind its exact path and digest:

```json
"source_result": {"artifact": {
  "target": {"node_id": "<node UUID hex>", "queue_id": "<queue UUID hex>",
             "job_id": 1, "attempt_id": "<Jobs attempt UUID hex>"},
  "location_id": "<Files location SHA-256>",
  "relative": "result.json", "role": "working-directory",
  "node_path": "/target/local/original/result.json", "sha256": "<file SHA-256>",
  "scientific_target_id": "<original scientific target SHA-256>",
  "scientific_attempt_id": "attempt_001"
}}
```

These are schema placeholders, not a runnable example. The endpoint resolves the
location from its own immutable Jobs identity and compares the supplied path;
the path is never MacBook filesystem authority. It checks enrolled storage,
original result/attempt identity, actual bytes, geometry and wavefunction lineage
using the existing source validator. A terminal Jobs status alone is not scientific
acceptance. IFCT `orca_output` is another exact artifact reference, and its checker
requires the source manifest's output. IGMH fragment/configuration files use
explicit bundle references. The donor's wavefunction remains on the target and is
not downloaded/re-uploaded. Donors on another host require a separately supported
import-lineage contract; this route refuses cross-host adoption and does not
rewrite result manifests.

Native logs and result records are available through the existing Files and
selected `fetch --spec ... --destination ...` path. Fetch replicas retain original
node/attempt provenance and never acquire original-result authority. Live
observation, process completion and scientific validation remain separate. No
physical MacBook-to-mini or real ORCA/Multiwfn qualification is implied by isolated
endpoint or loopback SSH acceptance.

## Runtime metadata and operation authority

New enrollment retains an optional original runtime_observation in its private
configuration. Existing configurations remain readable; missing original
object/security evidence never grants metadata-recovery authority. Semantic
runtime fingerprints and durable request digests are unchanged. Older endpoints
may refuse this new optional configuration field; retain their original enrollment
for rollback or peer checks rather than silently stripping the trust record.

Observation schema 3 separates original implementation content, filesystem
execution authority and raw observation evidence. Independent qualified Darwin
UF_TRACKED transitions on regular package members are verified without restarting
a package scan or spending a global recovery allowance. Unexplained ctime,
unknown/mixed flags, content, member/object/security changes and incomplete evidence
remain refusals. Root, directories and interpreter remain strict. Bounds are 4,096
files, 8,192 entries, 16 MiB/member, 128 MiB/package, two reads/member, 256 MiB read
bytes and a checked ten-second observation deadline.

The [policy decision and safety argument](runtime-observation-policy.md) defines
native ACL evidence, loaded-source assumptions, finite member verification and
legacy compatibility. Isolated coherent source imports remain required for metadata
revalidation; positively verified observation-only changes do not imply a loaded-code
mismatch solely through ctime. A material/uncertain refusal taints that verifier.
Schema 1/2 enrollments retain exact-match behavior only and are never silently
upgraded; metadata revalidation requires separately authorized enrollment. Semantic
content fingerprints and original request digests retain their existing domains.

Status now performs one full runtime verification per request when complete
schema-3 original security evidence is available, then compares every member,
directory, security attribute and interpreter/dependency identity at the response
boundary. It does not reread package contents at that boundary. Missing, changed
or incomplete evidence causes sticky `RUNTIME_MISMATCH`; no cross-request TTL or
hardware cache grants trust. Legacy evidence retains full verification at both
boundaries, as do all mutations. Owner/configuration/queue/boot checks still run
at both boundaries. This is code capability, not an enrollment migration.

Pre-existing compiled bytecode is accepted on an exact enrolled source match,
as before. Both status collectors inventory the same cache files and directories
alongside source members. A full request scan reads cache content into private
evidence; the response compares membership, object epochs and security metadata
without another content read. Any cache change refuses the response. `-B`
prevents endpoint writes but still permits existing bytecode reads. This is a
request-stability guarantee, not a new enrollment pin for bytecode; semantic
fingerprints and the stricter source-only rule for metadata recovery are unchanged.
For a sticky cache-only refusal, preserve the named paths and follow the
[bytecode cache recovery walkthrough](runtime-observation-policy.md#bytecode-cache-recovery).

Owner-side code derives operation dependencies, never a client skip list.
Selected reads check current host/runtime/queue before and after each call. Files
checks implicated storage roots; transfer/fetch retain their exact volume and
publication checks. Submission/final launch check selected profile/storage.
Release/Continue revalidate bound execution inputs outside the SQLite write
transaction, then existing revisions and ownership govern intent. Cancel/Hold/
pause do not depend on unrelated archive health. Legacy unbound controls retain
their behavior. Study/successor services still conservatively check aggregate
configuration readiness as well as exact source/input/owner checks; dependency
narrowing for those routes is not claimed.

Runtime errors preserve the actual object, observed comparison operands, generation,
content-read progress and original enrollment. Eligible raw transitions have explicit
ctime/flags differences and no material difference; completed content and security
verification is still required. Later diagnostics are not failure-time evidence.

Submission/transfer runtime refusals retain original request/node/queue identity,
before/after-dispatch context and explicit same-request lookup guidance in the
existing bounded error code/message. A rejected post-dispatch response is unconfirmed
until an independent fresh verified lookup; it is not a Jobs Unknown status or proof
that nothing was submitted. No automatic replay, trust rewrite or release is added.

### Navigation qualification diagnostics

Navigation return preserves the exact saved selection and viewport when content
and table/card geometry are unchanged. A new input cancels older restoration;
late scientific data, row changes or resize preserve the immutable target and
anchor with only necessary bounds/visibility clamping. A different visible-row
count after a real table-height change is not an exact-geometry comparison.

The focused portal regression gates scientific response and return callbacks in
both orders. `CMW_NAVIGATION_TRACE_DIR` retains full structured event/geometry
traces; failures always retain a counterexample path. Native PTY preflight uses
`tests.campaign.pty_barrier_smoke`, real keys/mouse reports, and resulting-screen
refresh barriers that abandon detached predecessors. The prospective visual
inventory is `tests.campaign.visual_contract_v2.plan()`: 24 core and eight modal
settled views plus transition/failure evidence. Its machine header is explicitly
synthetic; historical missing frames and failed gates remain unchanged.

## Runner interpreter profile records

New enrollment specs may explicitly set a profile's `schema` to `2` and
`runner_interpreter` to an absolute executable path. The stored pin includes
resolved path, file identity, SHA-256 and complete security evidence; a changed
pin refuses that profile's readiness. Such configurations use node schema 2.
Existing schema-1 configurations and unversioned profiles stay valid and report
**unpinned**. There is no automatic migration or rejection for a missing legacy
pin. `nodes check` exposes pin readiness; capabilities retain the old `profiles`
shape and add versioned `runner_profiles` interpreter metadata. A capability's
`pinned` label describes the record; selected-profile readiness verifies it.

This change adds data and observation only. Runner argv, environment and launch
selection remain unchanged. P3a will set `CMW_MANAGED_PYTHON` explicitly from the
profile pin; this Phase 1 record alone does not prove launch use.

The [cutover runbook](operations/cutover-runbook.md) contains the ordered snapshot,
enrollment and qualification procedure, including the MacBook rehearsal evidence.

Until automatic enforcement has a complete operator path ([issue #36](https://github.com/angzeli/computational-modelling-workflow/issues/36),
post-cutover), the cutover runbook must explicitly select the qualified node-local
CMW interpreter in the runner/controller launch environment:

```sh
export CMW_MANAGED_PYTHON="/absolute/qualified/environment/bin/python"
```

The existing VASP port wrapper sources `environment.sh`, then uses
`exec "${CMW_MANAGED_PYTHON:-python3}" -B "$PORT_ROOT/scripts/run_vasp.py" "$@"`.
Verify during snapshot qualification that sourcing that environment preserves
the selected value; cutover must not rely on its `python3` fallback. A local
trusted-argv submission can record the same value using
`cmw jobs add ... --env CMW_MANAGED_PYTHON=/absolute/qualified/environment/bin/python -- ...`.
This is a launch procedure, not a profile update or an arbitrary environment
field in the portable submission schema. Synthetic tests assign the same variable
directly in their generated `environment.sh`, using the same accepted wrapper.
The port's capability guard separately refuses incompatible CMW ownership APIs
before MPI starts; it does not establish deployment qualification. Missing legacy
profile pins alone do not refuse submission or queued attempts.

## Portal reachability and recovery

Status polling is every 5 s. A receipt remains fresh through 15 s inclusive,
measured only by the portal monotonic clock; older or future receipts cannot
authorize controls. A scheduler-backed lane polls at its pinned interval, at
least 30 s, and stays fresh through three intervals. Stale/disconnected rows are
labelled last reported. Unknown Jobs states keep their existing display and
refusal semantics.

Lane expiry, polling, handshake and reconnect continue while the portal is
running, even when a screen or one of its widgets is absent. Each view skips
only its unavailable presentation; restoring it renders the current lane state.
Closing the portal stops scheduling and closes its observation connections.

Each selected node has its own reachability state. Connection loss disables
controls immediately and qualifies retained rows as last reported. The first two
transport failures preserve the prior state; the third marks UNREACHABLE.
Authentication failure and incompatible capabilities are immediate states;
host-key, runtime, identity or readiness refusal immediately disables controls.
`AUTH_REQUIRED` (no session to attach to) is immediate too, resets the failure
count, never counts toward UNREACHABLE and is retried at the lane's interval; the
lane shows the command that opens the session.
An unreachable/changed address is a transport failure; a presented key differing
from the pinned key is a security refusal, never an automatic pin update.

Recovery uses a new compatible capabilities handshake and fresh status. Within
one endpoint session, read-only study, successor, catalogue and review calls check
their contract against that session's last verified handshake. Every mutation
fetches capabilities first, and every reply is still checked against the pinned
host and runtime. Closing or reconnecting drops the reused handshake. A reply
from before a newer refusal cannot restore controls. Unsent requests are abandoned;
mutations never replay. Unknown mutation outcomes are queried by their original
request ID on a separate verified connection. Transport failures retry after 5 s;
explicit refusals retry only a read-only handshake after 30 s. Authentication
classification requires complete local OpenSSH negotiation records, a verified
pin and exit status; arbitrary stderr text or exit 255 alone is insufficient.

The selected node displays signed clock skew and round-trip uncertainty. Absolute
skew of at least 5 s is amber and at least 60 s is red; a backwards frontend
wall-clock interval is unassessed. Skew is display-only and never grants freshness
or alters ordering, deadlines, endpoint checks or control authority.

The current MacBook-to-Mini route is direct SSH through `cmw-mini` to a literal
routable IPv6 address; there is no Tailscale. This code change does not configure
that route. Address stability, routable-SSH security and alias-based host-key
pinning need the pre-P3b review recorded in the architecture specification.
