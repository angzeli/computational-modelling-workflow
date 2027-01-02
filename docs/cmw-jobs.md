# CMW Jobs: local execution and bounded sharing

CMW Jobs runs already-prepared, trusted foreground commands in an explicit order.
Sequential mode is the default: exactly one managed execution may own the slot.
Explicit Bounded Sharing permits one primary plus at most one managed auxiliary;
primaries never overlap. External programs started outside Jobs remain outside
CMW execution ownership. This is a local POSIX feature. macOS Apple Silicon
remains the primary acceptance platform: local checks cover macOS 26.3 with
Python 3.14.3, and hosted CI covers macOS 15 arm64 with Python 3.14. Linux CI
covers Ubuntu 24.04 x64 with Python 3.11. Ubuntu runs on pull requests; main pushes
and manual runs also cover macOS. Website-only changes skip Python CI. Both
hosted lanes test the full synthetic suite, wheel/sdist builds, fresh core-wheel
installation, Sequential and Bounded Sharing lifecycles, cleanup, and console
initialization. Manual runs add fresh Jobs-wheel, sdist and editable installation
checks. This establishes the
tested synthetic contracts, without validating real scientific engines or all
Linux environments. Intel macOS and other OS/architecture combinations remain
untested; Windows Jobs execution is unsupported.

Python 3.11 or newer is required; Python 3.12–3.13 are not qualified.
The wheel includes Python runtime assets, including the Jobs payload helper.
Scientific shell workflows also require `scripts/` from a checkout or extracted
sdist and separately installed engines. This remains `0.1.0` / Pre-Alpha; use an
exact tested commit for wider dogfood. Formal release is a separate gate.

Install the existing checkout, including the optional console and the
`structure` extra (ASE, Gemmi) that VASP result review, studies and successors use:

```sh
python3 -m pip install -e '.[jobs,structure]'
cmw jobs status
```

Without the `structure` extra, those VASP result commands report
`DEPENDENCY_MISSING` with an install hint; queueing, ORCA and VASP progress work.

Without the `jobs` extra, non-interactive commands still work; `watch` reports the
missing optional dependency. Importing `cmw` and using existing commands do not
import Textual or initialize a UI. New Jobs records use the kernel boot session
and raw process start token. Legacy records use psutil birth evidence.

## Prepared jobs and controls

```sh
cmw jobs add --name prepared-SP --engine ORCA --cwd '/path/to/prepared case' \
  --cpus 8 --mpi-ranks 8 --threads-per-rank 1 --memory-gib 20 \
  --env PYTHON_BIN=/path/to/python \
  -- /bin/bash '/path/to/prepared case/run.sh'
cmw jobs start
cmw jobs watch
cmw jobs status --json
cmw jobs show J1.1
cmw jobs logs J1.1 --stream stderr --bytes 16384
cmw jobs pause
cmw jobs hold J2.1
cmw jobs move J3.1 1
cmw jobs release J2.1
cmw jobs resume
cmw jobs cancel J3.1
cmw jobs cancel J1.1 --yes
cmw jobs stop
```

To label an existing unstarted Multiwfn job `M1.1`, first pause dispatch (or leave
its controller offline), then use `cmw jobs rename-id J1.1 M1.1`. Only the single
uppercase prefix changes; `E` is reserved for external observations. Job/attempt
numbers, immutable attempt identity, commands and logs are preserved. Use the new
full ID for subsequent controls; numeric job IDs and the short `J1` alias remain
valid. This does not change engine classification or admission eligibility.

IDs above are illustrative; use IDs returned by `add`. Options for `add` precede
`--`; the remainder is an explicit argv array, not a shell command string.
Relative or empty `PATH` entries are evaluated from the job working directory;
internal receipt/ownership helpers do not depend on the payload search path.
`--state DIRECTORY`, `--node`, `--queue` and `--nodes-config` may go either right
after `jobs` or after the operation (`cmw jobs status --state DIR`); when both are
given, the later one wins. `manifest bind-queue` keeps its own `--node`/`--queue`
tokens. The `CMW_JOBS_STATE` environment variable applies the same isolation to
all clients.

`add` only enqueues. `status`, `show`, `logs` and `watch` never start or resume
execution. `start` explicitly starts a detached controller and enables dispatch
unless Unknown/Cancelling state requires attention. A second start is rejected;
use `resume` on an existing controller. `stop` requests controller shutdown and
pauses dispatch while the independent execution supervisor finishes an active
job. After shutdown, `start` reconciles that supervisor before dispatching.

Controller replacement requires confirmed loss of the recorded owner (or an
empty owner slot) and a free controller lock. A temporarily unreadable identity
or lock, or a lock still held during shutdown, gets a two-second observation
retry budget, starting at 50 ms and doubling to a 250 ms cap. This bounds retry
scheduling, not an already-blocked native or SQLite read. The serialized start
request rechecks both immediately before preparation. A still-verified
controller is never replaced. If evidence remains unavailable, `start` reports
`ownership temporarily unverifiable; retry`, the deciding check, and exit 75
(`UNVERIFIABLE` / `OWNERSHIP_UNVERIFIABLE` in JSON); it launches nothing and
stores no permanent refusal. A fresh request succeeds once the old owner is
confirmed GONE and the lock is free. Node-selected starts return the same
retryable code without an automatic retry: obtain a fresh preview and request.
Startup confirmation also retries observations without launching a second
controller; an unconfirmed launched controller still requires status inspection,
not a blind retry of the launch.

`pause` stops future dispatch and does not pause/kill the active job. Pending
cancellation does not disturb the active job. Running cancellation requires
`--yes` (or typing `CANCEL` in the console), transitions through Cancelling, then
pauses dispatch until explicit resume after termination is confirmed. TERM is
sent first, with KILL after a two-second grace period if required.

For a trusted MPI launcher that retains CMW's dedicated session but creates
separate rank process groups, opt in with `--env CMW_JOBS_OWN_SESSION=1`.
CMW then observes all live session members and signals verified subgroups before
its pinned leader. Completion waits for the session to drain; telemetry and the
external-workload guard use the same scope. Programs must not detach into new
sessions. Default jobs retain process-group-only ownership. This opt-in has been
tested locally with Open MPI 5.0.9; it does not validate scientific results.

Hold and order apply only to jobs that have not started. A held or blocked queue
head blocks later jobs. Move it explicitly, release it, fix its launch blocker,
or cancel that pending job. The persistent ORDER is independent of job ID and
screen row order. The console keeps rows stable while ORDER changes.

Console keys: Enter details, F files, G progress history, S scientific sources, N edit managed note, L logs, P toggle dispatch, H hold/release, O order,
X cancellation confirmation, U selected-job Suspend/Continue confirmation, B read-only scheduling details, Q or Ctrl-C detach. Arrow/Page keys scroll. Narrow
layouts keep JOB ID, NAME, STATUS and ELAPSED visible at 77×24 and 80×24.
A small FILES action immediately follows JOB ID, followed by NAME at every width. Names use literal single-line
text and a display-cell-aware middle ellipsis, retaining both the beginning and
distinguishing suffix; the saved name is never shortened. Enter/details and CLI
`show` expose the complete name. Duplicate names do not merge jobs or change
selection. Human `status` keeps the full name on each job line.

At 110 columns, current CPU/RSS return to the managed table; at 130, order,
engine (or Bounded Sharing role) and requested CPUs also fit. Wider layouts add
reason. Compact Bounded Sharing marks the ID with P/A; full role and omitted
resources remain available in selected details. Layout depends on width/mode,
not whether jobs are running or terminal. Below approximately 59 columns, the
five identification/navigation columns remain accessible by horizontal scrolling rather
than dropping NAME. Details and logs have scrollable
panels. Live log tails are bounded to 16 KiB per stream and unchanged logs are
not reread. Control sequences are stripped and UI markup is rendered literally.

## Controlled suspension of an enrolled local attempt

`pause` / `resume` control future dispatch. `hold` / `release` control pending
jobs. `suspend` / `continue` request execution control of the **same living
attempt** through its existing detached worker. Suspension is not termination,
checkpointing, STOPCAR, re-execution or a scientific restart. Continuation is
always explicit; there is no timed or automatic Continue.

```sh
cmw jobs suspend J1.1 --preview --json
cmw jobs suspend J1.1 --reason meeting
cmw jobs show J1.1 --json
cmw jobs continue J1.1 --preview
cmw jobs continue J1.1
```

Preview is read-only: it does not create/migrate the Jobs state, start a
controller, launch a probe, or signal a process. It reports the exact attempt,
backend/protocol, computational and protected scopes, retained RAM/CPU
commitments, attached storage, deadline policy and qualification limits.
Unsupported inspection is still a successful inspection; `ready: false` and
`reasons` explain the refusal. The submission itself rejects unavailable or
stale targets with the existing Jobs error/exit-2 convention.

Submission has an asynchronous contract. `ACCEPTED` means that the worker request
was recorded; it does **not** mean that computation has stopped. `PENDING`
remains incomplete; `COMPLETED` reflects recorded worker verification. Inspect
`show` or the portal for current evidence. The canonical lifecycle remains
active while orthogonal suspension metadata records Run → Suspending →
Suspended → Resuming → Run, or an unverified transition needing attention.
Repeated Suspend remains Suspend, and repeated Continue does not launch a job.
Scripts may supply `--expected-attempt-id` and `--expected-revision` to reject a
changed target. Reasons are private plain text, distinct from the job name,
Note and command.

New attempts can explicitly request `add --suspension-backend BACKEND` before
`--`. Registered backend names are `local-command-v1`, `vasp-port-v1` and
`orca-local-v1`; registration alone does not establish support. The exact
runner, ownership domain, versioned worker handshake and deadline contract must
succeed. An arbitrary command, engine label or supplied environment variable
cannot enroll an already-running legacy attempt. Such an attempt reports:
“Suspension unavailable for this attempt's runtime. Start a future job with the
qualified suspension contract.” Backend-specific launch contracts and
qualification evidence apply in addition to this control interface.

The visible **[U] Suspend job** button opens a confirmation for the selected
immutable attempt. A verified suspended attempt offers **[U] Continue job**.
The confirmation captures the intended action, worker authority, phase and
request revision. A changed selection or target requires a fresh confirmation;
a key repeat or double click cannot toggle suspension into continuation. The
reason field treats ordinary letters, including U/C/P/X/Q, literally. Enter in
the reason moves focus to the confirmation button; it does not submit. Escape
closes the view; Ctrl-C detaches. Notes retain their existing literal text keys.

If a target or computational-root identity is temporarily unreadable, the
worker keeps its control pipe and retries the observation. A recovered read
preserves confirmed suspension intervals. Immediately before delivering a
signal, the worker checks the attempt, request revision, status and termination
intent again. A cancellation that supersedes Continue takes its own preparation
path; the superseded Continue sends no signal. A confirmed replacement of the
computational root invalidates suspension accounting.

During Suspending/Resuming/unverified transitions the execution button is
disabled. X still opens the separate existing cancellation confirmation after
closing any modal. Cancellation means termination; it is never a hidden
Continue. Closing/reopening the portal or stopping the dispatch controller does
not change suspension intent. Q/Ctrl-C detach leaves execution state unchanged.

Suspended work retains its CPU/RAM admission commitments, write scope, owned
slot, memory and original processes. New dispatch is inhibited while suspension
is pending, confirmed or unresolved, without replacing persistent dispatch
intent. Continue does not clear a later dispatch pause. An already-running
auxiliary or another application remains separate and may still compute; the
confirmation lists other known active jobs rather than claiming a quiet host.

The table exposes the operational phase. A stored suspension whose worker
evidence is stale appears as `Suspended?` with a fresh-verification notice; it
does not imply the processes remain stopped. Details retains the complete
request, verification, clock, deadline and interval evidence. CPU/RSS remain measured
telemetry, never hardcoded zero. Native progress, incomplete blocks, source age,
read errors and scientific values are unchanged. Output inactivity while
suspended is expected, and does not establish a hang or scientific failure.
Operational suspension intervals are distinct from native engine wall/CPU time.

Memory, open files, Scratch and source/runtime storage must remain available.
Suspension grants no permission to eject storage, upgrade the active runtime,
log out or reboot. Unknown/replaced storage, missing control authority, changed
identities and incomplete verification refuse continued execution rather than
repairing paths or launching replacement ranks. A configured fixed hard wall
deadline remains fixed; pause-aware accounting applies only to its explicitly
selected execution budget. Real-engine and physical sleep/wake qualification
are separate gates. Synthetic or native-MPI evidence alone does not qualify a
scientific engine or make closing the lid safe.

### Runtime compatibility and operational limits

Enrollment upgrades the state to schema 3 only when no legacy active/unresolved
worker or legacy controller remains. New workers identify runtime protocol 3.
Old runtimes reject this schema; do not point an old installation at enrolled
state. Preview never upgrades it. Existing unenrolled schema-2 queues and v1
VASP result records retain their existing behavior.

The worker persists an attempt/claim/revision request before signaling. A private
inode-bound runner channel separately acknowledges deadline preparation,
confirmed stop accounting, accounting restoration and final release. The
computational domain is distinct from the protected anchor, worker, runner and
MPI controls. Same-session descendants are enumerated again after stopping
producers; two unchanged stopped observations are required. This is a bounded
protocol, not an atomic OS freeze. Escaped sessions, unknown/leaderless ancestry,
multiple concurrent MPI launchers and unobservable members refuse verification.
Partial delivery retains identities and inhibition; there is no automatic
SIGCONT rollback or replacement process. An unresolved transition requires
inspection and, if appropriate, the existing confirmed cancellation operation.

During enrolled cancellation the worker establishes termination intent and
obtains the runner's producer-inhibition acknowledgement. A qualified MPI
launcher initiates rank shutdown; the worker observes drainage before one
bounded, freshly identity-verified KILL fallback for surviving computation.
Serial computational producers receive TERM before termination-only CONT so
pending termination can be delivered while stopped. This is not user Continue.
The protected anchor, runner and wrapper chain stay runnable; their shared
control group is never a computational TERM/CONT/KILL target.

Launcher exit or a successful signal is not drainage. Original birth identities,
current owned members and recorded computational groups must be verified gone;
zombies, readable identities with unavailable topology, and denied observations
remain unresolved. EPERM is never equivalent to exit, and SID lookup ESRCH is
not independent absence proof. A denied nonzero signal is not blindly retried.
Genuine payload receipt and complete computational drainage precede normal
anchor RELEASE and verified control-domain drainage. A receipt that wins a
cancellation race uses that same completion gate. Only then may commitments be
released. Missing authority/evidence retains Unknown/Unverified and resources;
restarting a controller never adopts or resumes stopped processes. Legacy
unenrolled Jobs retain their existing cancellation contract.

The controlled ORCA shell verifies a private, exact-attempt completion record
and live worker/anchor authority before scientific copy-back or finalization.
Authenticated cancellation, including a cancel already pending when that gate
is checked, preserves external scratch and skips scientific attempt metadata.
The shell still emits its genuine payload exit receipt and releases operational
locks. Ordinary nonzero engine exits retain failed-attempt metadata; an exit
code such as 137 or 143 alone is never cancellation evidence. Missing or
inconsistent completion records withhold scientific finalization.

Durations use `mach_continuous_time` on macOS and `CLOCK_BOOTTIME` on Linux,
including sleep in both total and confirmed-suspension intervals. Boot/clock
changes and stale evidence make operational elapsed time uncertain. Transition
time counts toward unsuspended elapsed; only a verified stopped interval is
excluded from the new execution budget. Unsuspended elapsed is not CPU time.
Unenrolled port runs keep their original monotonic `--timeout` basis. The
explicit controlled protocol declares a continuous-clock hard `--timeout` and
a separately selected pause-aware `--execution-budget`; both use the same clock. No
physical sleep behavior is qualified by clock simulation.

`local-command-v1` is the bounded generic/fictional qualification route. Use its
coordinated foreground wrapper for a reviewed local command with no other
watchdog or stage producer, for example:

```sh
cmw jobs add --name benign --cwd /existing/private/test-directory \
  --suspension-backend local-command-v1 -- \
  python -m cmw.jobs.suspension_protocol --execution-budget 60 --hard-timeout 90 \
  -- python harmless_local_fixture.py
```

An arbitrary outer wrapper or unregistered watchdog is outside this contract.
The VASP port requires its managed controlled flag and positive execution budget;
advance STOPCAR and awake/power assertion routes are refused. ORCA initially
supports an ordinary rendered SP/OPT stage, including qualified local module
transitions; frequency task farms, compound jobs and multi-stage workflows are
refused. Neither engine name alone establishes eligibility.

MPI qualification is exact-runtime evidence, not a general MPI guarantee.
The local tested adapters select launcher-mediated TSTP/CONT for Open MPI 4.1.6
and Open MPI 5.0.9 with PRRTE 4.1.0; serial producers use direct STOP/CONT. MPI
controls remain runnable and ranks must be observed OS-stopped. The applicable
primary references are [POSIX signal semantics](https://pubs.opengroup.org/onlinepubs/9799919799/functions/V2_chap02.html),
[Open MPI job control](https://docs.open-mpi.org/en/main/launching-apps/gridengine.html),
and [current forwarding options](https://docs.open-mpi.org/en/main/man-openmpi/man1/mpirun.1.html).
Installed runtime behavior and native communication tests take precedence over
historical documentation examples. The qualification report separately records
software tests, native MPI, pending engine/sleep gates and deployment status.

## File locations and folder navigation

```sh
cmw jobs files J1.1
cmw jobs files J1.1 --json
cmw jobs files J1.1 --open --role output
cmw jobs files J1.1 --open --key LOCATION_KEY_FROM_JSON
```

Listing is read-only and never opens Finder or starts/reconciles the controller.
Use `--state DIRECTORY` immediately after `jobs` as usual. A Files cell beside each
managed JOB ID, or **F**, requests navigation for that exact state/job/attempt.
Enter still opens Details, O changes Order, and N edits Note; typing F in the note
editor inserts text normally. Hover, highlighting and refresh never open folders.

A unique declared output is the preferred target. Multiple stages, ambiguous or
unknown output, and unavailable preferred paths show a chooser with roles, stages,
full paths and diagnostics. Missing output does not silently fall back to inputs.
The original working directory and Jobs logs remain separately labelled. Source
file entries open their containing directory, never the file itself. Stale clicks
and changed paths require a fresh selection. Slow location checks run in one
bounded background worker; they do not block the console's event loop.

macOS uses the system folder opener after an explicit action and immediate path
revalidation. Success means **open requested**, not a visually verified Finder
window. Other platforms retain full paths and report `UNSUPPORTED_DESKTOP`.
External observations remain read-only; this delivery provides Files for managed
jobs only and does not infer associations from similar names or elapsed times.

See [the location contract](cmw-jobs-locations.md) for supported declarations,
accessibility states, CLI results and the session-local resolver API for future
engines. Location evidence is separate from process ownership and scientific
finalization. Files navigation does not parse progress or activate source bindings;
**S Sources** separately inspects or selects scientific observation files.

## Offline lifecycle observations

`cmw jobs observe JOB_ID [--json]` reads fresh execution evidence for one
recorded managed attempt. `show JOB_ID --json` adds `execution_observation` for
Starting, Run, Cancelling and Unknown. The existing persisted status and elapsed
time retain their meaning: they are stored lifecycle history, not a fresh claim
that a computation is alive. No controller is started for observation.

The shared observer checks the recorded worker identity, existing worker
lock, recorded process-group/session anchor, bounded attempt-local receipt and
controller availability. It opens existing schema-1/2/3 state read-only, inspects
only recorded PIDs, and never creates missing state or evidence. Unsupported
schemas and database journal formats are unavailable evidence. Path components
are pinned without following symlinks and checked again after inspection;
changed lifecycle/source identities invalidate the observation. Human note edits
and changing timing projections do not invalidate the attempt binding. Schema-3
bindings also retain worker protocol, termination intent, suspension phase,
request/revision/inhibition, capability and stable recorded domain evidence. Evidence carries its own timestamp and is
stale after five seconds.

`VERIFIED_WORKER` means a matching live worker, held lock and matching recorded
anchor; full domain membership and numerical progress remain unverified. A
stopped worker is identified within that same limited scope. An absent worker
does not exclude surviving ranks. An offline controller alone does not require
reconciliation when scoped worker/anchor evidence remains valid. Existing
Unknown remains unresolved even if the recorded worker is observed again.

For schema 3, `evidence.suspension` exposes the stored phase and control
constraints separately. `CONTROLLED_PHASE` means the worker/anchor was observed
while a stored suspension/control phase remains in force; it does not verify
that every computational rank is stopped, runnable or drained. Stored
Unverified/inhibited metadata cannot be overridden by worker positivity.
Unsupported runtime or IPC versions remain unavailable. The observer does not
read or acknowledge runner IPC, call suspension readiness, or grant RELEASE.
The table retains P2's operational phase display; the selected panel separately
labels the raw stored primary status.

Legacy `payload-exit.json` contains only an exit code and time. A regular,
syntactically valid, attempt-local receipt is still not bound to an immutable
claim and complete domain drainage. Missing, malformed, stale, contradictory or
unbound receipts cannot establish Done, Fail or Cancelled.

The selected watch panel separates **Stored** status, **Execution** evidence and
scientific evidence freshness. A stale Run with missing worker visibly says
UNVERIFIED and reconciliation required, including compact screens. Parser OK is
only a successful scientific-output read. Selected observations run in one
background worker; selection/attempt changes discard delayed results. Detaching
changes no jobs. Full observation evidence is available in Details.

`cmw jobs reconcile JOB_ID --preview [--json]` describes a read-only conditional
recovery proposal. Missing worker plus an existing unheld lock and no controller
authority can propose a future conservative Unknown transition with dispatch
disabled and all commitments retained. Inaccessible or active authority blocks
that proposal. A changed lifecycle/controller binding rejects stale proposals.
No proposal grants mutation or terminal authority. Schema-3 previews always
propose no transition; P2 recovery apply is not implemented or qualified.

**Persistent apply is deferred.** `--apply` is rejected before observation or
mutation. The observation interfaces support the fixed P2 state contract, but
conflict-aware persistent recovery needs its own implementation and qualification. Observation and preview
never signal, adopt, cancel, restart, release reservations, enable dispatch or
write scientific files. No native MPI, engine or sleep qualification is implied.

## Selected-job live progress

`cmw jobs progress JOB_ID [--json]` provides bounded, read-only observation without
a controller. The console automatically observes the selected supported job when
recognized runner argv, recorded execution layout, workflow metadata and any
add-time source declarations agree. No Sources interaction is needed. Enter
Details exposes cached evidence. Adapters cover the bounded VASP dialect and
[ordinary ORCA SCF/geometry output](molecular/orca-live-progress.md); their metric
definitions and criteria remain engine-specific.

**S Sources** inspects the current association, exact paths and qualification.
For an opaque wrapper with no declaration, it offers explicit configuration.
**Validate** checks sources without activating them; **Use This Session** rechecks
identity and begins observation. Conflicting declarations report
`SOURCE_CONFLICT`; a session override requires explicit review and keeps the
conflict warning. A known but missing/inaccessible file or unsupported parser
retains its binding and reports that separate limitation. F stays folder
navigation. Sources never searches for a nearby output or evaluates shell text.

Session selections are private to this portal, canonical Jobs state and immutable
attempt. Switching jobs preserves isolation; closing the portal discards them.
Future opaque jobs can optionally record sources at creation:

```sh
cmw jobs add --name "Opaque VASP wrapper" --engine VASP \
  --cwd /absolute/work --hold \
  --progress-source outcar=/absolute/run/OUTCAR \
  --progress-source oszicar=/absolute/run/OSZICAR \
  -- /bin/bash /absolute/work/trusted-wrapper.sh
```

Options precede `--`; normal supported runners need none of these source options.
The new attempt's immutable declaration survives reload and restart, with origin
`user-declared-at-add` and scientific lineage unverified. Missing future files
are allowed at add time. The existing invocation-local `progress --source`
override remains available and does not alter portal state or stored metadata.

Progress never changes job status, Guard, dispatch or scientific finalization.
G opens generic Progress History: Enter drills into children, D shows evidence,
Backspace returns, `[` / `]` page, and S/V select stage/segment within that screen.
`cmw jobs progress JOB_ID --history --json` exposes bounded pages with explicit
coverage and cursors. Native LOOP/LOOP+ timing remains separate from qualified
observer intervals; missing historical timing stays unavailable. Unsupported
engines and ORCA stages retain Files navigation and raw logs. See the
[live-progress and adapter contract](cmw-jobs-progress.md) for reconciliation,
source validation, metric meanings, incremental-read limits and extension examples.

## Scientific dashboard and handoff text

The selected-job scientific card keeps adapter-defined metric groups aligned and
labels the latest complete electronic row separately from a newer native iteration
header. VASP actively compares eligible declared OSZICAR/stdout/OUTCAR prefixes;
source-only values and the checked frontier remain distinct. **S Sources** exposes
stdout as its own alternative and never searches for a nearby file.

**Y Copy** opens a frozen selected-attempt Summary, Diagnostics or JSON preview.
Ctrl+C with selected text consumes the copy event even if the clipboard fails;
without selection the existing screen-specific behavior remains. Details, History
and Logs also offer selectable frozen text. See the [progress and copy contract](cmw-jobs-progress.md)
for verification scope, target precedence, CLI `--snapshot`, path redaction and
clipboard limitations. These observations never establish scientific acceptance
or change execution state.

## Managed job notes

A managed job may carry one optional plain-text `note`, stored only in the existing
Jobs state. It is mutable human annotation, not execution or scientific evidence.
It never changes the name, display ID, immutable job/attempt identity, command,
queue order, hold/dispatch state, resource declarations, ownership or result.
Words such as “converged” or “continue from J47” do not assert validation or create
a dependency. External observations cannot receive notes.

These examples use a separate synthetic held-job state. `add` does not execute the
command, and `--note` must precede the argv separator:

```sh
cmw jobs --state /absolute/isolated-demo-state add --name synthetic-review \
  --cwd /absolute/existing-demo-directory --hold \
  --note "Inspect the synthetic example after lunch" -- /bin/echo synthetic
cmw jobs --state /absolute/isolated-demo-state annotate J1.1 \
  --note "Reviewed locally; awaiting the next decision"
cmw jobs --state /absolute/isolated-demo-state show J1.1 --json
cmw jobs --state /absolute/isolated-demo-state annotate J1.1 \
  --note "Replacement based on revision 1" --expected-revision 1 --json
cmw jobs --state /absolute/isolated-demo-state annotate J1.1 --clear-note
cmw jobs --state /absolute/isolated-demo-state watch
```

Use the ID returned by `add`; normal managed-ID aliases also work. `annotate`
requires exactly one of `--note TEXT` or `--clear-note`. A replacement without
`--expected-revision` intentionally replaces the latest note atomically. Clients
that first read a note should pass its `note_revision` to reject stale edits.
Success (including an unchanged value) exits 0. Invalid edits, missing jobs,
external IDs, permissions and revision conflicts exit 2; `--json` returns the
existing `JOBS_ERROR` response for store errors. Annotating a missing job does not
create a state directory or queue.

Notes support multiline Unicode plain text, punctuation, quotes, brackets and
meaningful whitespace, up to **4096 Unicode code points after newline
normalization**. CRLF and CR become LF. Tabs and LF are allowed; NUL and other
Unicode control, format or surrogate characters (categories Cc/Cf/Cs) are
rejected. Over-limit values are rejected without truncation. Names and notes are
rendered literally through the established safe-text filter; no Markdown, Rich
markup, shell expansion or instruction interpretation occurs.

Jobs without note fields read as `note=""`, `note_revision=0` and
`note_updated_at=null`, without read-only backfilling. New jobs have those same
revision/update defaults even when an initial note is supplied. A changed note
increments the revision and records its update time; saving an unchanged note
does neither and emits no event. Ordinary events contain only “Note updated” or
“Note cleared”, never the note contents or a revision history. Full note text and
metadata remain visible to readers of the private Jobs state and JSON; existing
state ownership/privacy checks apply without changing directory permissions.

The main table keeps NAME and has no NOTE column. The selected panel provides a
bounded preview, while Enter/details shows the full scrollable name and note.
**N** opens the note editor for the selected managed job. Type ordinary multiline
text; **Ctrl-S** or Save commits, **Esc** or Cancel discards, and **Ctrl-C** detaches
without saving. Inside the editor, F, Q, P, H, X, O, L, B and N are text, and Enter
inserts a newline. Outside it, Q/Ctrl-C retain their detach behavior. No edit
signals a controller or payload, and refresh/resize never saves or resets a
buffer. Tab indents within the text; Shift-Tab moves focus to the editor controls.

An editor captures the immutable internal job ID, attempt ID and note revision.
A status transition or display-prefix change cannot redirect it. Two editors
cannot silently overwrite each other: stale save reports a conflict and retains
the buffer; explicit Reload loads the latest note/revision for a new decision.
Validation, permission and missing-target failures also retain unsaved text.
API clients use `Store.annotate(internal_id, text, expected_attempt_id=attempt_id,
expected_revision=revision)` for the same identity-bound edit contract. The store
rereads the row inside a short transaction; no transaction stays open while typing.

Current-schema jobs can be annotated in every lifecycle state, including Run,
Done and Unknown, even with the controller offline. This does not resolve Unknown
or grant recovery authority. Current runtime lifecycle writes preserve the latest
annotation even when supplied a stale job dictionary. Inspected pre-feature
runtime paths generally reread whole records inside their transactions and retain
unknown fields; that is not a guarantee for arbitrary mixed runtime versions.
Already-running controllers and supervisors do not hot-reload this protection.
Load the new runtime after existing work drains; do not restart live work merely
to enable notes. Existing legacy-active migration safeguards remain authoritative,
and the read-only NAME display remains usable.

## Native job manifests

Phase 1a of [#41](https://github.com/angzeli/computational-modelling-workflow/issues/41)
([design](design/job-manifests.md)): single-node and owner-only. A
manifest-enabled project gives each new job a permanent flat ID `J<n>`, a
directory `<project>/jobs/J<n>/` that never moves, and a read-only
`.cmw-manifest/job.json`. The queue database stays the operational authority.

```bash
cmw jobs manifest init --project-root ROOT --project-key KEY --legacy-inventory FILE   # or --no-legacy-ids
cmw jobs manifest reserve --project-root ROOT [--request-uuid UUID]
cmw jobs add --manifest-project ROOT --cwd ROOT/jobs/J<n> --name NAME --engine VASP -- \
  run-vasp.sh --input ROOT/jobs/J<n>/inputs --output ROOT/jobs/J<n>/run ... --managed-foreground
```

- `init` writes `.cmw-project.json` and `.cmw/ids.sqlite3`, owned by the node UUID of
  the enrolled local queue. It refuses an existing project. The legacy inventory is the
  reviewed, complete all-node list of queue IDs and labels
  (`{"schema_version": 1, "project_key", "complete": true, "names": [...], "reviewed_other_names": [...]}`);
  native IDs start above the highest `J<n>[.<m>]` integer, and names with other digits
  must be listed as reviewed. Legacy node/queue mappings stay empty until backfill.
- `reserve` allocates the next ID in one `BEGIN IMMEDIATE` transaction and creates the
  job directory. Retrying the same request UUID returns the same ID. IDs are never
  reused, including after a failed registration or a deleted directory.
- `add --manifest-project` requires a reserved `jobs/J<n>` working directory. It hashes
  the inputs, publishes `job.json` read-only (no-clobber), appends a `manifest` receipt
  with its exact SHA-256 to `.cmw/integrity.jsonl`, registers the job **on Hold**, then
  appends a `registration` receipt binding the ID to the queue job and attempt.
  Release it with the usual `cmw jobs release`.
- VASP uses the managed `run-vasp.sh` route with `--input jobs/J<n>/inputs` and
  `--output jobs/J<n>/run`. `job.json` records INCAR/POSCAR/KPOINTS SHA-256, POTCAR
  dataset identities (never content), the launch argv, MPI ranks and only explicit
  `--env` keys with prefixes `OMP_`, `OPENBLAS_`, `MKL_`, `VECLIB_`, `GFORTRAN_`,
  `OMPI_MCA_`. Checkpoints for `--restart wavecar|chgcar|both` are hashed synchronously
  into `restart_inputs`; `parent` stays null. Other engines record null VASP inputs.
- `--restart-from J<p>` (VASP) restarts from a parent in the same project and queue.
  The parent needs a single registration receipt, a `job.json` matching it, and a
  terminal queue status (Done, Fail or Cancelled). For the runner's `--restart` mode,
  CMW copies each checkpoint from `jobs/J<p>/run/` into `jobs/J<n>/inputs/` (read-only),
  hashing while copying, re-hashing the copy and requiring the parent file unchanged.
  `job.json` records `parent: J<p>` and the copy digests in `restart_inputs`. It refuses
  `--restart none`, an existing checkpoint in `inputs/`, and legacy or cross-project
  parents; on refusal no copy is left behind. INCAR restart settings (ISTART/ICHARG)
  stay yours to set.
- If publication succeeds but registration fails, the ID is burned: reserve a new one.
  An incomplete or corrupt journal tail blocks further writes for explicit review.
- A non-owner node, `--node`/`--queue`, and plain `cmw jobs add` inside a project's
  `jobs/` tree are refused. There is no fallback allocator.

**Execution state (Phase 2b).** The executing node keeps `jobs/J<n>/.cmw-manifest/state.json`
as a projection of its queue record, published after each committed queue transaction that
saved the job (registration, hold/release, start, finish, Unknown, retirement, notes).
`status` maps `Queue`/`Hold`/`Starting` → `queued`, `Run`/`Cancelling` → `running`, `Done`
→ `done`, `Fail` → `failed`, `Cancelled` → `cancelled` and `Unknown` → null, with
`native_status` preserved. Each changed projection gets the next `revision`; unchanged
ones are not rewritten. Writes are atomic, serialized per job, fenced to the registered
node/queue/job/attempt, and refused if `job.json` no longer matches its registered digest.
When a VASP attempt first reaches a terminal status, the SCF classifier reads `run/OUTCAR`
and `run/stdout.log` once for `scf_result` and the final-row metrics. WAVECAR/CHGCAR in
`run/` of a bound attempt are listed in `restart_outputs` with null digests and
`hashes_pending: true`; a detached hasher (log: `<state>/manifest-hashes.log`) then
fills each digest only if the file stayed unchanged (device, inode, size, mtime) while it
was read, otherwise leaves it null with an evidence item, and clears `hashes_pending`.
Hashing never blocks drainage, `Done` or resource release. Retry it with
`cmw jobs manifest hash-outputs JOB`. A failed
publication never changes the queue outcome: it is recorded as a job event. `state.json`
never gates completion, releases resources or unblocks dispatch.

**Remote targets (Phase 1b).** The owner node is the frontend that hands out IDs:

```bash
cmw jobs --state OWNER_STATE --node mini submit --spec SPEC.json --manifest-project ROOT
```

- The frontend checks it owns ROOT (its local enrolled queue's node UUID), checks the
  endpoint advertises `native_manifests`, and reserves `J<n>` keyed by the spec's
  `request_id`. Nothing is reserved if either check fails; `--preview` is refused
  because it would burn an ID.
- It freezes `job.json` from the target's own `submit.preview` (argv, runtime
  fingerprint), the bundle's input digests and the POTCAR dataset identities, keeps the
  owner copy at `ROOT/jobs/J<n>/.cmw-manifest/job.json`, and appends the `manifest`
  receipt before any destination mutation.
- The target recomputes every derivable field and refuses any drift rather than
  rewriting. It writes a project replica `<storage>/<project key>/.cmw-project.json`
  (no ledger), publishes the same bytes at
  `<storage>/<project key>/jobs/J<n>/.cmw-manifest/job.json`, and registers on Hold with
  cwd `jobs/J<n>`. VASP output goes to `jobs/J<n>/run`; inputs stay in the verified
  published bundle.
- The owner then appends the `registration` receipt with the target node, queue, job and
  attempt. Retrying the same spec after a lost reply returns the same ID and attempt
  without new receipts.
- VASP and Command only; restart files never travel (`--restart none`). On a PBS node they
  can be [copied there](cmw-dual-node.md#continuing-a-finished-vasp-job). Non-owner
  frontends, `jobs --node … add --manifest-project`, and plain adds inside a replica's
  `jobs/` tree are refused.

**PBS nodes (#81).** A `VASP` job on a [PBS node](cmw-dual-node.md#submitting-to-a-pbs-node)
takes a manifest the same way. If it continues a finished job with that job's WAVECAR or
CHGCAR, `job.json` records their digests in `restart_inputs`, and as `parent` the finished
job's manifest ID if it has one. If it takes only the structure, `parent` is null, and only
the queue record names the finished job. Its `state.json` differs in three points, because
nothing of CMW's stays on a login node:

- A finished job is published when a frontend next asks for a status, one job per reply and
  the newest first. The same step repairs a file that is missing or behind the queue. A
  publication that fails is listed under `reconciliation.problems` in the status.
- The digests in `restart_outputs` are the ones the runner recorded on the compute node,
  and count only while the file still has the recorded size. The detached hasher is never
  started and `hashes_pending` is always false: a missing digest is null, and `evidence`
  says why, for example that too little walltime was left.
- Output is used only if the runner's record names this attempt's own PBS job. An OUTCAR or
  `stdout.log` over 32 MiB is not read; `scf_result` is then `unknown`, with a note.

**Annotations (Phase 3a).** Human judgement on a native job is an append-only event
history in the owner's `ROOT/jobs/J<n>/.cmw-manifest/annotations.json`, for local and
remote jobs alike:

```bash
cmw jobs annotate J28 --manifest-project ROOT --outcome checkpoint-only \
  --purpose "NKRED pre-convergence" --note "Stopped by LABORT after DAV 22"
```

- Each call appends one event (`sequence`, UTC `timestamp`, this node's UUID as
  `author_node`, and `label`/`purpose`/`system`/`outcome`/`note`). Omitted fields are
  null, meaning no change; an empty value clears label, purpose, system or note
  (`--clear-note` clears the note). `--outcome` is `reported`, `superseded`,
  `checkpoint-only` or `discarded` and cannot be cleared yet. An event that changes
  nothing is refused. The JSON result shows the folded `current` values.
- `--expected-revision N` refuses the append unless the history is still at revision N.
  `--request-uuid` makes a retry return the original event instead of appending again.
- Only the project owner writes, without `--node`/`--queue`; `job.json` must still match
  its `manifest` receipt. Earlier events are never rewritten.
- This is separate from the replaceable queue note: `annotate JOB --note` keeps its
  behavior, and neither form writes or migrates the other.
- `cmw jobs annotations ID --manifest-project ROOT [--json]` shows them, read-only, for
  a native `J<n>` or a backfilled `NODE/QUEUE:J<n>.<m>`. It runs the integrity check for
  that one job and shows the current values with every receipt-matched event
  (sequence, timestamp, author node, changed fields; an empty value is a clear).
  Annotations that do not match their receipts are not shown. Project-level errors
  (a damaged journal, a foreign ledger) are shown too. Exit 0 when the job and the
  project verify, 2 otherwise, as `check` for that ID.

**Integrity check (Phase 3b).** On the project owner, verify native manifests against
their permanent anchors without writing anything:

```bash
cmw jobs check --manifest-project ROOT            # every reserved, anchored or present J<n>
cmw jobs check --manifest-project ROOT J28 --rehash --json
```

- `job.json` must be a read-only regular file whose exact bytes match its `manifest`
  receipt, with this project's id, provenance and owner; a hand edit is reported as
  `job_json_changed`. Missing receipts mean unverifiable, never accepted.
- The journal must be contiguous; a damaged tail is reported and the valid prefix is
  still checked. Each ID has one manifest receipt and at most one registration with the
  same digest. A reserved ID without job.json is `reserved`; a job directory the ledger
  never reserved is an error; an unregistered (burned) ID is a notice.
- For jobs registered in this queue: the queue record carries the same digest and
  attempt, `state.json` is bound to the registration receipt, INCAR/POSCAR/KPOINTS still
  match their digests, and restart copies are present (rehashed only with `--rehash`).
  A parent's hashed restart outputs are compared with the recorded copy digests
  (`match`, `differs`, `pending`, `unavailable`). Remote jobs are a `remote` notice:
  their state lives on the executing node.
- `annotations.json` must equal its ledger receipts; committed but unpublished receipts
  are a notice (the next append publishes them).
- Backfilled legacy jobs (Phase 4c) are checked under their queue-qualified IDs
  (`check --manifest-project ROOT node-a/project-queue:J27.1`):
  - The sidecar is found beside the job's bound queue record, in its working
    directory or the directory holding its run output. There is no search.
  - `job.json` is anchored like a native one, with `provenance: backfilled` and a null
    ID owner.
  - `state.json` must be read-only and have no binding or writer.
  - Restart lineage is compared with the backfilled parent's restart outputs.
  - A queue that cannot be resolved here makes the job `unverifiable` with a notice.
  - Malformed `legacy_alias` receipts count as journal damage.
- Exit 0 when verified, 2 with any error finding. `check --spec` is unchanged. Full JSON
  Schema validation is not run here (`jsonschema` is a test extra and `schemas/` is not
  packaged); writer output stays schema-tested in CI. SQLite may leave its transient
  `-wal`/`-shm` files beside the ledger.

**Listing (Phase 3c).** On the project owner, list native and backfilled jobs in numeric ID
order (J2 before J10; `node-a/project-queue:J27.1` before J28), read-only and without any cache:

```bash
cmw jobs ls --manifest-project ROOT
cmw jobs ls --manifest-project ROOT --system Si --outcome reported --json
cmw jobs ls --manifest-project ROOT --status done --scf-result converged --parent J27
cmw jobs ls --manifest-project ROOT --engine ORCA
```

- Each listing is one pass of the Phase 3b check (without `--rehash`), so every row
  carries its integrity status (`verified`, `failed`, `reserved`, `unverifiable`) and
  shows fields only from accepted sources: an edited `job.json` or `annotations.json`
  contributes nothing to its row. Integrity failures stay listed; `check` explains them.
- Filters are exact and combine with AND: `--system` and `--outcome` (manifest
  annotations), `--status` and `--scf-result` (`state.json`), `--engine` (`VASP`, `ORCA`,
  `Multiwfn` or `Command`, from `job.json`), `--parent J<n>` or a
  queue-qualified legacy ID (restart parent in `job.json`). Remote jobs show `remote`: their status and SCF result live on
  the executing node and never match those filters.
- A job registered on this node's queue shows its queue job ID (`queue J7.1`; JSON
  `queue_job_id`). In the other direction, `cmw jobs status` ends that job's row with
  `NATIVE J<n>`. Jobs registered elsewhere show no queue ID here.
- Exit 0 whenever the project is readable, including with integrity errors. Plain `ls`
  needs `--manifest-project`; use `query` for the queue catalogue.
- `CMW_MANIFEST_PROJECT` supplies an omitted `--manifest-project` to the owner-side
  reads `ls`, `views`, `backfill` and `check` (without `--spec`); the option always
  wins. It is never read by `add`, `annotate` or `submit`, where `--manifest-project`
  changes what the command does.

**Legacy queue bindings (Phase 4a, [#76](https://github.com/angzeli/computational-modelling-workflow/issues/76)).**
Separate queue databases reuse the same local integers, so a legacy job is named by
its origin, `<node>/<queue>:J<n>.<m>` (for example `node-a/research:J27.1`). On the
project owner, record each of its local legacy queues once:

```bash
cmw jobs manifest bind-queue --project-root ROOT --node node-a --queue research --state-root PATH
cmw jobs manifest resolve node-a/research:J27.1 --project-root ROOT --json
```

- `bind-queue` appends one `queue_binding` receipt to the integrity journal with:
  - the enrolled queue UUID, or null for an unenrolled queue;
  - the state root;
  - the root and database `[device, inode]` pairs;
  - the containing volume UUID, observed by `manifest_volume.sh` (`diskutil` on
    macOS, `findmnt` on Linux).

  An unknown volume UUID refuses the binding.
- Each binding is permanent:
  - Rebinding a token is refused. So is binding one database under a second token.
  - All of the owner's queues share one node token.
  - A queue enrolled to another node is refused.
  - Retrying with the same `--request-uuid` returns the original receipt.
- The queue itself is only read, never written.
- `resolve` returns the one record the reference names. Before and after reading,
  it checks the volume UUID, the root and database inodes, and the enrolled UUID
  recorded in the queue. Device numbers are diagnostic only, so a remount that
  changes them still resolves. `check`, `ls`, `views` and `backfill` resolve all
  of a pass's references to one queue in a single read, with the same checks
  before and after it, so each queue's volume is observed twice per pass rather
  than twice per job.
- `resolve` refuses:
  - a moved or replaced queue;
  - bare `J27.1` and short `node-a:J27.1` forms;
  - duplicate display IDs;
  - a renamed display ID (for example `M11.1`), which needs explicit mapping review.
- Its output leaves out argv and env.
- `check` validates `queue_binding` receipts and reports a token or database bound twice.

**Legacy backfill dry-run (Phase 4b, [#76](https://github.com/angzeli/computational-modelling-workflow/issues/76)).**
For terminated legacy jobs in bound queues, a reviewed inventory gives each job's
queue-qualified ID, its existing job wrapper and the labels it was observed under:

```json
{"schema_version": 1, "project_key": "example-project",
 "jobs": [{"reference": "node-a/project-queue:J27.1", "wrapper": "/runs/J27", "labels": ["J27.1"]}]}
```

```bash
cmw jobs backfill --manifest-project ROOT --inventory FILE --json
```

- It runs on the project owner and is read-only. It writes no sidecar, receipt,
  queue record or file.
- Each job is `ready`, `conflict` or `deferred`. Exit 0 means every job is ready,
  1 means at least one is not, 2 is an error. A malformed or ambiguous inventory
  is refused whole.
- Deferred: an unresolved reference, or a queue status that is not Done, Fail or
  Cancelled.
- Every manifest field is reported as `evidence`, `missing` or `conflict`, with
  its source. The report includes the `job.json`, `state.json` and
  `annotations.json` documents and `legacy_alias` receipts that an apply would
  publish. Sources:
  - status, times, exit code, argv, MPI ranks and allowed-prefix environment
    from the bound queue record; `created_at` is the queue's enqueue time;
  - input and restart digests from the runner's staging record, only when it
    verifies against the attempt's registration binding;
  - `scf_result`, final-row metrics and restart outputs from the run output,
    only when that staging verifies. A wrapper replaced at the same path does not;
  - a parent only when every staged restart file matches one inventory job's
    verified output. Only same-size outputs are hashed. These are conflicts,
    never a guess:
    - several matches, or a partial match;
    - an output that cannot be hashed;
    - a match with an unverified output.
- Node fields, `binding`, POTCAR identities, executable and preparation record
  stay null.
- Conflicts:
  - a wrapper that is not the job's working directory or the directory
    holding its run output;
  - a symlinked wrapper, or one inside the native `jobs/` tree;
  - an existing `.cmw-manifest/`;
  - a job that already has a manifest receipt.

**Reviewed backfill apply (Phase 4c).** Save the dry-run's `--json` report, review it,
then apply exactly that report:

```bash
cmw jobs backfill --manifest-project ROOT --inventory FILE --json > report.json
cmw jobs backfill --manifest-project ROOT --inventory FILE --apply --report report.json
```

- Apply plans again from the same sources and checks everything before the first
  write. Nothing is written when:
  - the inventory differs from the report's;
  - a reviewed ready job is no longer ready, or its documents changed;
  - another receipt already anchors it;
  - its `.cmw-manifest/` holds any other file, a different one, or a frozen file
    that has become writable.
- For each reviewed ready job it publishes `.cmw-manifest/` files that never replace
  an existing file: `job.json` and `state.json` read-only, and `annotations.json`
  with no events. It then appends the job's `manifest` receipt (binding null) and one
  `legacy_alias` receipt per label. Jobs not ready in the report are skipped.
- Request UUIDs derive from the project, reference and label. A retry after an
  interruption resumes, and a repeated apply is a no-op. Existing files, paths,
  permissions and queue records are never changed.
- Exit 0 when applied, 2 when refused. `check` and `ls` then cover the backfilled jobs.
  Manifest `annotate` still takes native IDs only.

**By-system views (Phase 5).** On the project owner, regenerate disposable symlinks
that group verified jobs by their annotated system:

```bash
cmw jobs views --manifest-project ROOT --dry-run   # report the links, write nothing
cmw jobs views --manifest-project ROOT
```

- Each job whose manifest annotations name a system gets
  `views/system/<system>/<job ID>`, pointing at its job directory. Native jobs get
  relative links into `jobs/`. Backfilled jobs get absolute links to their wrapper,
  but they can't be annotated yet, so none appear.
- Links come from one pass of the integrity check. Failed or unverifiable jobs are
  skipped with the reason, and jobs without a system are counted.
- Folder and link names are percent-encoded so they're reversible: `/`, `%` and
  control characters are encoded, and a leading `.` becomes `%2E`. Systems that
  differ only by case or Unicode form, or names over 255 bytes, are skipped with
  the reason rather than merged.
- Views are never read back and never authoritative. Only this command writes
  them; `annotate` doesn't refresh them.
- A rebuild replaces the whole tree. The `.cmw-views.json` marker records every
  link it wrote and the link's target. A rebuild refuses a `views/` without that
  marker, and one holding any folder, link or file the marker doesn't record,
  including a recorded link that now points elsewhere. So it never deletes
  anything a user added.
- Exit 0 when written or previewed, 2 on an error.

Not yet: node-to-node allocation for a frontend that isn't the owner, legacy/cross-project parents for
native jobs, backfill parents outside the inventory, annotations for backfilled jobs, other nodes' queues,
short legacy references and relocation (`queue_locator`). The project file's
`legacy_nodes`/`legacy_queues` maps stay empty: bindings live only in the journal.

## Status, resources and failure policy

| Status | Meaning |
| --- | --- |
| Queue | Pending in the persistent dispatch order; REASON explains the wait |
| Hold | Pending and explicitly held by the user |
| Starting | Launch intent committed; the slot is reserved before process launch |
| Run | The execution supervisor has persisted ownership and admitted execution |
| Cancelling | Cancellation requested; termination has not yet been confirmed |
| Done | Foreground execution and its managed process group completed with exit 0 |
| Fail | A concrete launch/execution failure, or an explicitly recorded administrative retirement of an Unknown attempt; retirement does not claim an observed exit |
| Cancelled | Cancelled before start or managed group termination confirmed |
| Unknown | Ownership/completion cannot be safely established; progression stops |

Done does **not** establish scientific validity, geometry convergence or energy
quality. CHECK is hidden from the main table and details say Not evaluated.
Existing runner validation still runs; Jobs does not copy unrelated check results
or introduce new scientific gates.

### Waiting for a job to end

`cmw jobs wait JOB [--timeout SECONDS] [--interval SECONDS] [--expected-attempt-id ID] [--json]`
blocks until the job ends and returns its outcome as the exit code:

| Exit | Outcome |
| --- | --- |
| 0 | Done |
| 1 | Fail |
| 3 | Cancelled |
| 75 | Unknown, or the record stayed unreadable for three reads in a row |
| 124 | `--timeout` reached; the last read is taken at the deadline |
| 2 | No such job, an invalid option, or the attempt is not (or no longer) the one waited on |
| 130 | Interrupted |

It only reads: each poll is one read of the job record, with no process scan,
history projection, reconciliation, start or release. Reads are 5 s apart by
default (minimum 1 s). With `--node`, it uses the node's `lookup` operation no
faster than the node's poll interval; scheduler-backed nodes refuse `lookup`.
A held job is waited on, with one notice on stderr. There is no default timeout.
An Unknown job ends the wait at once: inspect it with `observe` before acting.
As above, Done is the execution outcome, not scientific validity.

Default `--on-failure pause` stops later dispatch after Fail. Explicit
`--on-failure continue` allows independent subsequent commands to run after a
confirmed failure. It never bypasses Unknown or unconfirmed cancellation.
A missing executable or cwd remains a pending launch blocker, regardless of policy.

CPU slots, MPI ranks, threads/rank and memory are separate **requested** fields.
They are not measured RSS, hardware limits, reservations, VASP NCORE, or settings
injected into input files. Missing resource data is displayed as a dash. Header
resource totals describe active/uncertain attempts only. ELAPSED excludes queue
waiting time and is fixed after completion; hours can exceed 24. Controller
heartbeat age and stale/offline state are displayed independently of job state.

## Current CPU and RAM usage

The machine line describes the whole local Mac: CPU is a percentage from changes
in host CPU-time counters. RAM shows used / total in GiB, with used defined as
`total - available`. This is psutil's platform accounting, not a claim of byte-for-byte agreement
with macOS Activity Monitor. Details retain the `psutil T−avail` source
explanation; the compact header omits that badge and retains the existing
admission quantity. On macOS, psutil available memory is
inactive plus raw free pages; CMW does not use psutil's separate active-plus-wired
`used` field. The total-minus-available result includes physical compressor
occupancy within system accounting; no logical compressed amount or swap is
added to it. Native category counters are overlapping diagnostics, not terms to
sum. Unsupported categories remain unavailable. System swap used is exposed
separately in JSON and existing Details. No memory-pressure percentage is inferred.
The machine measurement is independent of visible workload totals.

CPU NOW displays **100% per fully busy logical CPU**: summed process CPU-time
deltas divided by monotonic elapsed time, multiplied by 100. `710%` means roughly
7.1 logical CPUs' worth of CPU time over the sample interval. Workload CPU can
exceed 100%; it is not capped by requested CPUs or NPROC. The machine header
retains the whole-host 0–100% scale. JSON retains raw `cpu_cores` for compatibility.
The first observation needs a baseline and shows `…` (warming up), not fake zero.
A sampling gap longer than five seconds also starts a fresh CPU baseline.
The console retains its sampler and updates in the existing two-second background
observation cycle. One-shot `status`/`show` starts a new sampler, so CPU ordinarily
warms up there while available RAM is reported immediately.

RAM NOW is current aggregate RSS from verified live members, labelled `RSSΣ`.
The existing selected-job line adds measured process/rank coverage and sample age;
it does not add a dashboard row. The separate execution observation's worker/anchor
scope is not the resource scope. A payload-owned session includes verified members
across its process groups, including MPI ranks; the outside guardian worker is not
part of that payload sum. Members are deduplicated by birth identity and checked
before and after measurement. Declared MPI-rank coverage is reported only when a
rank count exists; missing executable metadata cannot establish complete coverage.
A disappearing nominated member or missing/invalid counter leaves a partial sample.

On macOS, an optional unprivileged `proc_pid_rusage(RUSAGE_INFO_V0)` read supplies
`ri_phys_footprint`. Its separately labelled sum, source, timestamp and coverage
appear in existing Details/JSON. Unsupported platforms and access failures retain
RSS and mark footprint unavailable. Neither aggregate establishes unique physical
RAM ownership or exact Activity Monitor equivalence. All values are bytes in JSON
and divided by 2**30 for GiB; decimal GB would require division by 10**9.

RAM NOW retains RSS as its primary metric. **Summing RSS can
count shared pages more than once**; it is not exact physical memory ownership or
reserved RAM. Requested CPU slots, MPI ranks, threads/rank and memory remain
unchanged in job declarations and details. External requested resources remain
unknown. Pending and terminal jobs show no current workload usage; Done does not
keep a previous Run measurement labelled current.

The table uses `*` for a partial measurement, `~` for stale values, `?` for an
unavailable cached value and `—` when no value is available. Details show CPU and
RAM quality separately, measurement age, and measured/total member counts. New
members need their own CPU baseline; a partial RSS subtotal remains visible when
some relevant members are inaccessible. Samples older than five seconds are
stale. Sampling runs outside rendering and failures retain distinguishable
last-known data without changing execution state.

`cmw jobs status --json` adds `machine_usage`, plus `usage` on each active managed
job and external observation. Numbers remain raw CPU percentages/core-equivalents
and bytes, accompanied by timestamps, age, stale, quality, member counts and
reason. `cmw jobs show <JOB_OR_OBS_ID>` uses the same projection. No telemetry is
stored as database history or emitted as per-sample queue events.

Telemetry is advisory: zero CPU does not mean a sleeping/stopped computation has
finished, unavailable RSS does not invalidate an external observation, and low
machine CPU alone cannot bypass BUSY. In explicitly enabled Bounded Sharing,
fresh host telemetry adds admission vetoes after identity, declarations and
commitment checks; it never releases an existing commitment. Existing ownership, guard, cancellation and
completion evidence remain authoritative. There are no peaks, history, resource
limits, automatic tuning, arbitrary parallel scheduling, IO/GPU metrics or
ETA. Optional CPU temperature below is independent host telemetry. The supported runtime boundary remains local macOS with the locked psutil
dependency; tests use deterministic samples and owned benign processes.

### Optional average CPU temperature

The shared local and node-selected machine line is exactly:

```text
Machine: CPU 71%; avg 63°C RAM 27.1 / 36.0 GiB
```

These values are illustrative. CPU and RAM still use the psutil accounting above;
macmon's CPU ratios and memory estimates are never substituted. Temperature is
rounded to an integer Celsius value, from **the arithmetic average of supported
CPU sensors reported by macmon**, not a maximum, GPU or SoC hotspot reading.
No new panel, thermal warning colour or control is added.

Temperature is disabled by default and has no package dependency. On macOS arm64,
opt in for an observer using an explicitly trusted, absolute executable path:

```sh
CMW_THERMAL_MACMON=/Applications/macmon/0.10.0/macmon cmw jobs watch
```

The executable must already be installed and trusted. CMW does not install or
discover an arbitrary PATH executable. CMW reads these environment variables,
not `~/.config/cmw/thermal.env` automatically; a separate observer launcher must
explicitly load a reviewed configuration file before starting CMW. Changing the
configuration requires reopening that observer and does not change a running
controller or other observers. The optional
`CMW_THERMAL_INTERVAL_SECONDS` accepts 15–30 seconds (default 20). Executable
version and pipe options are checked in the background before sampling. This
adapter supports the inspected macmon 0.10.x interface: fixed argv
`pipe --samples 1 --interval 1000`, one newline-delimited JSON object containing
`temp.cpu_temp_avg`, in Celsius. Its native timestamp is retained when present;
otherwise age conservatively starts at the sampling invocation. Other versions, null or
missing sensors, incompatible units/schema, booleans, nonfinite numbers, zero
sentinels and invalid readings produce unavailable diagnostics. No shell command
is taken from telemetry JSON.

The provider uses one worker and at most one direct child per observer, independent
of redraws and scientific polling. Each version/help probe has a 2-second deadline, a sample has 3 seconds,
and output is bounded to 64 KiB stdout / 4 KiB stderr. Stop allows 0.5 seconds
after termination and 0.5 seconds after forced termination of its own child.
Failures retry after 20 then 40 seconds at the default cadence; three consecutive
failures disable the observer session. Redraws do not reset this limit. After
correcting the reported configuration or provider problem, close and reopen the
observer to start a new bounded session; no service restart or job action is
needed. Closing the observer reaps its own provider child. Separate observers
have separate provider bounds; no shared service is installed. An unconfigured provider creates no worker or child.
One-shot CLI observation may finish before an optional thermal sample is ready.
Blocked/missing thermal collection never waits in CPU/RAM sampling or control
requests. Admission samplers do not start a thermal provider.

Temperature has its own clock: up to 30 seconds is fresh, over 30 through 60
seconds is stale (`avg 63°C~`), and older evidence displays `avg —`.
Failures and invalid new samples can make temperature unavailable earlier.
The source timestamp, age, Celsius units, kind, provider, quality and bounded
reason remain in `machine_usage.thermal` and machine Details. Provider status,
last failure category, consecutive failure and successful sample counts,
last successful observation, retry delay and recovery guidance remain separate
from observation freshness. Last-success age and retry delay are labelled as
reported by the provider snapshot; cached or disconnected frontends do not turn
these diagnostics into a live countdown. JSON retains the validated provider
version and executable identity, including its content digest. Frozen Copy snapshots retain bounded recovery diagnostics
and identity fields without copying provider environment, raw stderr or commands.
No previous boot or previous observer sample is restored. CPU/RAM and temperature
are not an atomic observation. No raw provider stderr or environment is copied by default.

This is ephemeral, optional host observation. It never changes admission,
commitments, scheduling, process ownership, Hold/Release, Suspend/Continue,
cancellation, scientific evidence/convergence or finalization, and is not stored
in the Jobs database. It does not diagnose throttling or certify hardware health.

The macmon interface is qualified with synthetic provider fixtures and a bounded
Apple M3 Max / macOS 27.2 / macmon 0.10.0 observation: eight scheduled samples
at the default cadence, two independent observers and disposable dashboard
renders. This establishes that tested combination only. Physical Mac mini
qualification, including M5 Pro with its installed macOS and provider combination,
remains pending; upstream chip support alone does not establish usable sensors.
Unsupported systems retain CPU/RAM with `avg —`.
See the [upstream pipe and sensor contract](https://github.com/vladkens/macmon)
for its private macOS API and version limitations.

## Integration and foreground command contract

Use the existing prepared CMW shell command, including its existing arguments,
execution profile environment, runtime contract, layout, preflight and
finalization. Jobs determines **when** to invoke it; those runners still determine
scientific intent, settings, output layout and validation. For example, a
materialized `run.sh` may be passed through `/bin/bash` as above. Existing
project queues/authorization remain independent; Jobs does not bypass their guards.

An optional `--layout /path/to/layout.json` resolves an existing v1/v2 CMW layout,
checks that its working directory matches `--cwd`, and records its exact target
and attempt identity. It does not prepare inputs or replace runner checks. The
queue's own attempt UUID identifies the operational invocation, separately from
the referenced scientific attempt. A new enqueue creates a new operational
attempt; no existing attempt/log is overwritten and there is no retry command.

Commands must remain in the controlled foreground process group until their work
finishes and propagate payload failure through their exit status. Scripts should
use explicit interpreter/script argv. Bash/zsh receive `-e -o pipefail`; POSIX sh
receives `-e`. This prevents an ordinary failed command followed by a final echo
from silently reporting success. Scripts that deliberately suppress failures,
reset these options, hide errors inside language runtimes, or implement their own
success policy remain responsible for propagating failure. Jobs cannot recover
exit codes that an arbitrary wrapper deliberately discards.

A pinned shell group leader remains alive while same-group children drain, even
if the outer command exits first. Cancellation targets that verified group,
including its children, rather than only the outer script. Arbitrary daemonizing
commands, `setsid`/process-group escape, detached scheduler/MPI workers, remote
launches, and unowned external processes are unsupported. Do not enqueue wrappers
that return before detached computations finish. No name-based process takeover
or machine-wide termination is performed.

Computational stdin is `/dev/null`; interactive engine prompts are unsupported.
Payload stdout/stderr go to attempt log files, not console pipes. The preserved
shell wait status is recorded as `exit_code`; values above 128 can represent a
signal or an explicit program exit and are not guessed into a signal identity.
A signal is recorded separately when the supervisor knows it sent that final
termination signal. Engine-specific output files remain where the runner writes them.

## Persistence, lifecycle and recovery

Default state is `~/Library/Application Support/cmw/jobs` on macOS; on Linux it
would be `$XDG_STATE_HOME/cmw/jobs` or `~/.local/state/cmw/jobs`. It is independent
of the current directory. Use a stable local filesystem, not network/removable
storage. Explicit isolated state is supported for tests/demos.

- `queue.sqlite3`: transactional queue order, controls, jobs and bounded-query events.
- `controller.lock`, `start.lock`: kernel ownership locks, never PID-only takeover.
- `controller.log`: controller/supervisor lifecycle diagnostics.
- `attempts/<UUID>/`: stdout/stderr, worker lock and atomic payload exit receipt.

On POSIX systems, a new state directory is created with mode 0700. Mutations
(including enqueue and controller start) require an existing root to be owned by
the current user with no group/other permissions. A shared or differently owned
root is refused with its path, mode and guidance to select a private `--state`
directory; CMW never silently changes existing directory permissions. Read-only
status/observation does not create state or change its permissions. Newly created
database, lock, receipt and log files use mode 0600; the payload keeps its inherited
umask for its own scientific files. Existing file permissions are preserved under
the private root. These are POSIX ownership/mode checks, not an encryption boundary.

Environment overrides and exact argv are persisted there and visible in job details. No scientific
inputs, geometries, scripts, binaries, restart files, outputs or external data
are snapshotted or guaranteed immutable. No directory checksums, file copies,
source receipts, data handoffs, automatic cleanup or input rewrites occur.
Enqueueing does not freeze the scientific working directory.

The controller starts a detached session with independent descriptors. Each
execution has an independent supervisor and payload group. Q, Ctrl-C, closing
watch, or closing the original start terminal leaves authorized execution and
subsequent dispatch alive during the current logged-in OS session. No LaunchAgent,
service, login item or shell startup hook is installed. Logout, reboot, shutdown,
crash and power loss are outside the survival guarantee.

Use `cmw jobs ownership JOB [--role group|worker|controller] [--json]` to
inspect the recorded local identity. The default role is the protected group
anchor. Each sub-check reports its recorded and observed values, the outcome
and a reason. Exit 0 means VERIFIED, 2 means GONE (or an invalid command),
and 75 means UNVERIFIABLE. A held or never-started job may have no anchor yet.
The command reads the selected queue without taking control or writing to it.
[Identity rules, legacy records and supervision recovery](architecture/multi-host-nodes.md#39-process-identity-and-supervision-d34).

An ordinary session worker retains supervision when signal delivery is denied
or its outcome is unreadable. It records a control hold and retries passive
group-absence observations with backoff. It sends no further control while the
group remains present or unreadable. After 60 seconds it records a coalesced
attention event while keeping the job's state, pipe and commitments. Elapsed
time or an unreadable probe never establishes a contradiction. Confirmed absence permits fresh checks of the remaining
operation. Confirmed anchor loss follows the loss path. A persistently live
group needs operator attention; a readable identity alone cannot establish
that signal permission recovered. The original failed send is never replayed.

If delivery to the anchor's own group is uncertain, a genuine receipt and
complete session drainage can resolve the hold while the anchor stays alive.
The worker then rechecks the ordinary receipt, drainage and intent gates before
RELEASE. It never substitutes a successful KILL outcome for that receipt.

Once the payload has started, the shell ignores group TERM and INT, so neither
can replace the payload's exit status. The payload itself still receives TERM.
The receipt writer inherits the shell's protection while it publishes the
genuine exit status durably, and the shell retains it until the worker verifies
drainage and sends RELEASE.

Every ownership hold has a re-evaluation driver. A read that returns, changes
phase (`DomainPending`), or discovers superseding intent resolves or transfers
its hold before returning. Unexpected read exceptions remain visible and
retryable; an orphaned hold is an immediate runtime invariant error. A single
transient read fault must not prevent eventual progress once the process domain
has been verified, or close the worker's control pipe. The never-observed-domain
exception below retains evidence and requires manual verification. The final absence observation distinguishes PRESENT, ABSENT and
UNAVAILABLE; EPERM and EAGAIN are both unavailable evidence.

A final-admission refusal closes the never-started helper's stdin and reaps it
through the same driven retry policy. Each wait is bounded to 0.25 seconds;
that is an observation interval, not a signal grace. Neither the previous
five-second wait nor this retry path sends TERM or KILL. An exit after two
seconds is reaped without signalling; a child that remains alive beyond five
seconds keeps its driver and attention evidence until exit can be established.

After RELEASE, the original worker keeps completion evidence in memory and
retries receipt verification, absence observations and the completion transaction
with the same 0.25–5 second backoff. This phase needs no live anchor and is shown
as **completion pending**. Controls remain refused and resource commitments stay
reserved until completion commits. The transaction identifies the original
attempt and claim, reads back an uncertain COMMIT before any repeated mutation,
and records the terminal event only once. Operational timing is frozen from
completion evidence, not the later database publication time. The ordinary hard
cancellation path still requires confirmed reap/absence and does not invent a
payload receipt or a RELEASE.

These retries belong to the original worker. Worker death, restart recovery,
durable completion records and release acknowledgement are not implemented; that
proposal was closed as not planned in [issue #23](https://github.com/angzeli/computational-modelling-workflow/issues/23).

### Process domain never observed

A coordinated runner can register and finish before the worker verifies its
first live process domain. A receipt proves payload exit, not the missing
historical domain or complete drainage. The attempt stays resource-committed
in its existing Run/Cancelling state, with this exact reason in its event,
`cmw jobs status`/`show`, and the portal's selected-job details:

> process domain never observed; receipt present; manual verification required

The worker retains its pipe, refuses controls, and never signals or sends RELEASE
in this phase. It continues checking the attempt's binding and reporting the
hold; after 60 seconds it emits one attention event without changing to Unknown.
No amount of waiting reconstructs the missing live observation. This is the
explicit exception to the bounded-completion guarantee, separately counted in
the fault-injection sweep. It is not a successful or failed scientific result.

There is **no positive minimum affected job duration**. The runner does not wait
for the worker's census; arbitrarily short workloads can disappear before it.
The worker normally polls every 150 ms. One failed read adds an initial 250 ms
backoff, so a workload with at most 250 ms of life remaining at that observation
can finish inside that delay, plus scan/scheduling time. This is an exposure
window, not a measured production frequency or a maximum total job duration.
Fast controlled commands, smoke fixtures, quick ORCA failures and short serial
jobs are realistic examples. Long ORCA/VASP computations are normally observed
early, but early launch failures can still fit the window. The same constraint
applies to any enrolled VASP controlled runner; ordinary uncoordinated/raw-shell
workers do not use this coordinated-domain gate. A guaranteed-first-census
handshake was closed as not planned in [issue #24](https://github.com/angzeli/computational-modelling-workflow/issues/24),
like [durable completion, #23](https://github.com/angzeli/computational-modelling-workflow/issues/23).

#### Operator procedure for the never-observed-domain hold

This is a separately authorized manual recovery, not `reconcile --apply` or an
automatic release. Do not clear the hold just to resume dispatch.

1. On the owning node, select the exact state directory with `cmw jobs --state
   STATE`. Pause dispatch (`pause`), then stop its controller (`stop`) while
   leaving the original worker and anchor alone. Confirm the recorded controller
   is GONE and its lock is free before proceeding. Archive the queue, attempt
   records and logs without changing originals; use a consistent SQLite backup,
   not a copy of a live database alone.
2. Capture `show JOB --json`, `ownership JOB --role worker --json`, `ownership
   JOB --role group --json`, `observe JOB --json` and `reconcile JOB --preview
   --json`. Inspect the receipt's exact bytes and hash, registration, original
   worker/anchor identities, attempt and claim. Check the queue's node/storage
   identities as applicable. A refused/unreadable check means stop and retain
   the pending attempt, not assume absence.
3. Inspect all original session and process groups, the registered runner/root
   and any recorded descendants or launchers, including reparented and separately
   grouped MPI processes. Compare raw start tokens and boot-session identities;
   names or numeric PIDs alone are insufficient. Check for surviving ORCA/MPI
   children or escaped/detached work. A current census cannot prove the absence
   of an unrecorded detached child: if the launch contract, process evidence and
   operator investigation cannot rule that out, retain the hold and escalate.
4. If any computation remains, do not complete the attempt or release resources.
   Investigate it under a separately approved, identity-checked termination or
   completion plan. If all computation is conclusively gone and the genuine
   receipt is consistent, document that evidence and approve control-only cleanup.
5. There is no existing CLI command to inject RELEASE into the original anonymous
   pipe. Do not attach a replacement writer or edit a registration to fabricate
   proof. For manual closure, freshly verify and stop only the original worker;
   then freshly verify and terminate only the now-childless original anchor.
   The receipt-phase anchor ignores TERM/INT, so an explicitly authorized KILL
   of that verified control shell may be necessary. Never use a broad group KILL
   in place of the census. Confirm both original identities and all original
   groups are absent; unreadability is not absence.
6. With the controller still stopped and worker lock free, an operator-reviewed
   offline transaction may record the closure using the existing `runtime.finish`
   function, bound to the unchanged job, attempt and claim. Supply the genuine
   receipt disposition (Cancelled if cancellation was accepted, Fail/124 for an
   established timeout, otherwise Done/Fail from the receipt), an explicit manual
   verification reason, and evidence-derived timing. If exact duration is not
   established, preserve accounting uncertainty rather than using recovery time
   as execution duration. Re-read all bindings and receipt hash immediately
   before this transaction; refuse any contradiction or independent Unknown.
   Keep the evidence, manual rationale and approval in the archive and a job
   note; Cancelled retains the existing standard terminal reason rather than
   the supplied free-text reason. This is a
   reviewed use of an internal API, **not a supported force-completion CLI**.
7. Read back the terminal record/event and confirm absence again before an
   explicit controller start/resume. Operational closure does not confer
   scientific acceptance or authorize artifact reuse without its normal checks.

Normal RELEASE remains available only to the original worker when its proof
requirements were met. The handshake/durable-completion proposals must provide
a supported recovery path before these manual steps can become automatic.

Restart acquires the controller kernel lock and reconciles active attempts by
worker lock, recorded process identity and persisted launch claims. A live
verified supervisor remains responsible for completion; the same attempt is not
relaunched. The supervisor records completion only after exit evidence and
process-group drainage, with a final kernel check that the group is absent after
its leader is reaped. A process-enumeration race therefore cannot release the
queue early. Missing PID/log text/files alone never mean success.
A crash near spawn without sufficient ownership metadata becomes Unknown after
a short admission grace period and blocks the queue. A lost supervisor can also
leave a pinned shell or a computation alive; Jobs will not signal unverified
ownership. Inspect details/controller logs and resolve the underlying process
situation manually. There is deliberately no “force Done”, blind retry, or
unsafe override for Unknown. In particular, do not erase state to resume a queue
while an old execution might still be alive.

A workerless `Starting` attempt has a five-second grace period on its original
boot. If its legacy claim lacks a monotonic stamp or the stamp belongs to a
previous boot, Jobs immediately records `Unknown` and pauses dispatch. The
job reason in `cmw jobs status` and its event say “launch grace cannot be
established from a legacy or previous-boot stamp”. This path sends no signal.

Keep dispatch paused. Inspect `cmw jobs show JOB --json`, `cmw jobs observe JOB
--json`, the controller log and the original attempt's receipt and payload
logs. Establish whether the original execution is still running and which
supervisor, if any, can supply closure. Use `cmw jobs reconcile JOB --preview`
to inspect the supported recovery evidence. If ownership or completion remains
unresolved, retain the original state and give the evidence to the queue
operator for a separately authorized recovery. When every recorded identity is
confirmed GONE and the recorded sessions/groups are empty, use the local
`cmw jobs --state QUEUE_STATE retire JOB --reason TEXT [--json]` operation.
It is the supported administrative recovery after worker loss, reboot-related
loss of recorded authority, or an ownership contradiction; it records `Fail`
with execution outcome unknown, never success. It does not adopt a workerless
claim, signal processes, alter job files, or enable dispatch. A live or
UNVERIFIABLE identity refuses. Read the [retirement safety rules, reboot limits
and J4.1 cutover procedure](cmw-jobs-retirement.md) before using it.

For an Unknown job, `cmw jobs show J1.1` adds an ephemeral
`ownership_observation`: the worker identity is matched, gone, unavailable,
or missing, and its attempt lock is held, unheld, missing, or
unavailable. This advisory observation includes a timestamp and reasons. It
does not update stored state or authorize recovery, signalling, or dispatch.
The lock check briefly probes an existing file with a nonblocking kernel lock;
it creates no files. A held lock alone does not identify its owner, and the
process and lock observations are not an atomic snapshot.

This is conservative recognition of existing managed execution, not exactly-once
execution across arbitrary crashes and not scientific checkpoint/restart support.

## Safe reproducible demo

From an installed checkout, this creates only synthetic commands in a fresh
local temporary directory. Save the printed directory if revisiting the demo.
Use a new terminal to verify controller survival after closing the original one.

```sh
cmw_demo_dir=$(mktemp -d -t cmw-jobs-demo)
export CMW_JOBS_STATE="$cmw_demo_dir/state"
printf 'Demo state: %s\n' "$CMW_JOBS_STATE"
cmw jobs add --name A --engine Synthetic --cwd "$cmw_demo_dir" --cpus 1 -- \
  /bin/bash -c 'printf "A starts\n"; sleep 3; printf "A ends\n"'
cmw jobs add --name B --engine Synthetic --cwd "$cmw_demo_dir" --cpus 1 -- \
  /bin/bash -c 'printf "B starts\n"; sleep 2; printf "B ends\n"'
cmw jobs add --name C --engine Synthetic --cwd "$cmw_demo_dir" --hold -- \
  /bin/echo 'C released'
cmw jobs status
cmw jobs start
cmw jobs watch
# Q detaches. These commands use the same isolated state:
cmw jobs release J3.1
cmw jobs status --json
cmw jobs logs J1.1
# Once jobs finish, stop the demo controller. Retain logs for inspection.
cmw jobs stop
unset CMW_JOBS_STATE
```

Automated acceptance is in `tests/jobs`: real subprocess ordering/cancellation,
controller crash/restart, same-group descendants, actual PTY terminal closure,
console keys/resize/selection, bounded safe logs and a queued existing CMW
workflow with fake ORCA. Tests require local process-identity and terminal access;
a restrictive sandbox may deny macOS sysctl/PTY operations. All test queues and
processes are isolated.

## External activity and admission guard

`cmw jobs status`, `cmw jobs status --json` and `cmw jobs watch` observe external
activity even with no managed jobs and an offline controller. Starting or resuming
is not needed to observe. External observations have `E...` identifiers and a
separate read-only table; `cmw jobs show E...` displays current evidence. They are
never inserted into the managed `jobs` array. External logs, cancel, hold, order,
retry, adoption and scientific checks are unavailable. An observation disappearing
means **no longer observed**, not Done, Fail or scientific completion.

Default scope is the current local user and accessible local process metadata,
validated here on macOS Apple Silicon. The recognized OS executable basenames
are `vasp_std`, `vasp_gam`, `vasp_ncl` and the ORCA main executable `orca`.
An editor, shell, Python analysis script, `mpirun` or `caffeinate` does not match
merely because its arguments mention an engine. No `orca_*` wildcard is used.
Arbitrarily renamed engines, independent workers with other names, other users,
containers and remote machines are outside the recognition guarantee.

For a differently named executable, an optional `external-activity.json` in the
selected Jobs state directory accepts only an additive exact-path mapping:

```json
{"executables": {"/absolute/path/to/custom-engine": "VASP"}}
```

Values are `VASP` or `ORCA`; paths are resolved without executing any hooks.
Defaults cannot be disabled. Invalid/unreadable configuration blocks admission.
There is no force option or per-PID ignore list. Existing resource profiles do
not provide a global engine executable registry; this small mapping supplies
only that missing recognition information. No process environments, open files,
scientific inputs/logs or full command-line inventories are read.

| Guard state | Meaning and admission effect |
| --- | --- |
| NO_MATCH | No recognized external computation observed in a usable fresh scan; remaining controller, user intent, order, ownership and preflight gates still apply |
| BUSY | Recognized live external computation observed; blocks Sequential dispatch; only a valid explicit coexistence reservation can permit an Auxiliary under Bounded Sharing |
| UNCERTAIN | Material identity, executable, ownership or intended-scope coverage gap; block new dispatch |
| UNAVAILABLE | Collection/configuration error, timeout or unusable stale evidence; block new dispatch |

Evidence, coverage warnings, observation time and source are separate JSON fields
under `external_activity`; `controller_guard` reports the controller/supervisor's
last evaluation, distinct from a newer client scan. `admission` is a client
projection, never a launch token. Existing managed JSON fields keep their
meanings. Missing optional cwd is a missing detail. When an OS executable path is unavailable but the process name is not a
recognized engine or configured executable basename, report a non-blocking scope
limitation. This is not a per-PID exemption or proof of executable identity.
Recognized names with unresolved executable/identity evidence remain UNCERTAIN;
missing user-scope/name metadata and scan failures still fail closed.
Verified other-user processes are excluded before further inspection. Sleeping
and stopped engines still block; verified zombies alone do not, and surviving
workers are evaluated independently.

The collector uses fresh process objects and OS executable evidence rather than
psutil's shared `process_iter` cache or its argv-based executable fallback. Each
scan has a one-second budget and at most one in-flight daemon collector per
observer. A timed-out collector never authorizes launch; no unbounded retry
threads are created. Stale last-known observations remain display evidence only.
Clients refresh observations modestly in a background worker; the controller
scans independently of clients and checks again in the supervisor before payload
GO. Scans run outside SQLite write transactions; controls and queue order are
revalidated under the existing claim/admission transactions. A caught blocker
leaves/restores the job pending without a payload start or fabricated receipt.
Guard transition events are bounded to the latest 100; full polling inventories
are not appended to event history.

A blocked controller may remain online with dispatch intent ON. The guard does
not turn queued jobs into user-Hold, Fail or Cancelled. Once a fresh scan clears,
dispatch proceeds according to the configured mode only while intent remains enabled and all
other gates pass. Manual pause, held head, failure policy, Unknown ownership and
unconfirmed cancellation retain their existing effects. Resume does not bypass
the guard. External activity appearing during managed execution produces a
conflict warning; neither process is interrupted automatically.

The dashboard uses a separate presentation classification. A fresh, complete
NO_MATCH scan with one running Sequential Primary, an online non-stale controller
and enabled dispatch shows **Scheduling: Sequential · Slot occupied by J…** in
restrained styling, including the queued count when applicable. No pending work
shows an idle summary. These summaries do not change `admission.permitted`, its
original reason, CLI status/JSON, or any launch check. Offline/stale controllers,
Unknown ownership, stale/unavailable/uncertain observations, overlap conflicts and
Bounded Sharing refusals retain visible caution or warning styling. Dispatch ON
is still intent, not permission to launch.

With zero external rows, the dashboard collapses the external table and retains
an observation summary with access to **B Scheduling**. An unavailable observer
is labelled unavailable or stale, never a healthy zero. Coverage warnings remain
visible even for NO_MATCH. Structured non-blocking scope limitations can coexist
with ordinary slot occupancy; material or unclassified coverage uncertainty
retains caution. Zero observed means no recognized computation was observed in
the declared scope, not that the machine is idle. **B Scheduling** retains the
complete original admission/guard diagnostic, every coverage warning, scan scope
and source, and the separate controller observation. External rows remain
read-only when present.

Only verified ownership in the selected queue exempts a managed engine: its
persisted, birth-verified pinned group/session, live supervisor and held worker
lock. Equal names or working directories confer no ownership. Another queue's
process remains external unless this queue proves ownership; no filesystem search
for other state databases is performed.

Grouping identifies an observed family, never execution ownership. Homogeneous
engine executables sharing a verified direct MPI-launcher parent may group when
the launcher leads their session. A nested launcher also qualifies when a
birth-verified ancestry (at most eight nodes, including launcher and leader)
reaches a noninteractive `/bin/bash` session/group leader running this CMW
installation's exact packaged `payload.sh`. Intermediate wrappers are allowed;
every ancestor must have the same current user/session, no controlling terminal,
and verified executable and process identity. This supports payload shell →
Python wrapper → `prterun` → VASP ranks without changing how VASP is launched.

Cwd, names, a generic shell, session equality or bare PGID alone never group
computations. Separate MPI launchers remain separate families even beneath one
payload shell. Rank parent/group/session and full launcher ancestry are rechecked
before publishing the observation. Launcher/ancestor loss or ambiguity removes
grouping; surviving engines remain visible separately, or uncertainty blocks
admission. The guard stays BUSY and the family stays external/read-only.

Family reservations bind engine members/executables, launcher identity/executable,
and the nested session-leader/ancestry proof. PID reuse, executable replacement,
ancestry changes or changed rank membership invalidate the previous reservation.
The stronger binding also conservatively expires reservations from before this
grouping fix; review fresh evidence before declaring a replacement. Grouping
success never creates consent: explicit CPU and conservative memory budgets are
still required. NPROC is observed process count, not an allocated CPU budget;
current RSS is not a future memory bound. AGE is the oldest observed member's
process age, not an authoritative job start time, and can change when it exits.
External requested CPUs/RAM remain unknown.

This is **best-effort conflict avoidance, not machine-wide mutual exclusion**.
No-match does not prove the machine idle. A manual engine can start after a scan
or after a managed payload begins. Independent state directories have no shared
global machine lock. Sequential exclusivity and the explicit primary/auxiliary
limits apply to the selected managed queue only.

An already-running controller retains the code it loaded. To obtain this guard,
use the normal explicit stop/start lifecycle when you choose; installing or
opening a new client does not upgrade that controller. No production controller
was restarted as part of this refinement. An already-open watch client also needs
to be detached and reopened to load new display code.


## Bounded Sharing: one primary and one auxiliary

This mode is explicit admission control, not an OS-enforced CPU/RAM limit. Existing
state and jobs remain Sequential and Primary/exclusive after migration, with IDs,
attempts, order, logs and events preserved. Configuration never starts a controller
or enables dispatch. Returning to Sequential stops future overlaps without
interrupting already-running work.

Legacy schema-1 state remains readable without migration. New mutations migrate
it transactionally to schema 2 only after legacy active attempts have finished
and the original controller is no longer present by owner/lock evidence. The old
running implementation cannot read schema 2 safely: let its attempts finish,
then stop that controller using its original installation before performing new
mutations. CMW does not automatically kill work, stop controllers or restart them
to migrate. These restrictions apply to legacy-state migration, not ordinary
sharing-consent changes in an already-schema-2 queue.

A primary is ordinary production work. Primaries remain strictly sequential.
An auxiliary is explicitly independent work with declared CPU/RAM requirements,
a trusted resource contract and a known write directory. Engine names, expected
duration, low observed CPU and NPROC never imply eligibility. Declared MPI ranks
and threads/rank must not imply more CPUs than the sharing commitment. Only the first
pending auxiliary can bypass waiting primaries during a sharing window; a held
auxiliary blocks later auxiliaries. This is not arbitrary backfill or best-fit
selection. With no primary/shareable external workload, ordinary queue order
applies; an auxiliary may execute alone in that ordinary sequential position.

A managed primary must consent to coexistence. Enqueue with `--allow-auxiliary`,
or change only that consent while it is active in an already-schema-2 queue,
without restarting the primary. Pending-job declarations can be edited through
`sharing`; active resource budgets, role and write scope cannot be rewritten.
An auxiliary that outlives its anchor continues independently,
but the next primary waits until it finishes. At most one auxiliary is active.
Both jobs retain their own supervisors, logs, verified cancellation scope and
completion evidence. Restart reconciles both; failure/cancellation can pause
future dispatch but never automatically kills the other execution. Starting,
Run, Cancelling and Unknown retain commitments; Unknown/Cancelling block new
admission. Only confirmed terminal state releases a managed commitment.

### Policy and declarations

```sh
cmw jobs config
cmw jobs config --mode bounded-sharing --cpu-budget 10 --memory-budget-gib 24 \
  --cpu-reserve 1 --min-available-gib 4
cmw jobs config --mode sequential
cmw jobs sharing J1.1 --allow-auxiliary
cmw jobs sharing J1.1 --revoke-auxiliary
cmw jobs sharing J2.1 --role auxiliary --independent --trust-resources \
  --write-scope /absolute/independent-analysis
cmw jobs status --json
```

Values and IDs above are examples, not defaults or recommended budgets. First
activation requires all four explicit policy values; configuration checks logical
CPU and physical RAM capacity. `--cpus`/`--memory-gib` on `add` remain per-job
requests and must already exist before marking a pending job Auxiliary.
`--trust-resources` records `trusted-declared`: the user vouches for
conservative bounds and a prepared command that respects them. CMW neither proves
arbitrary scientific independence nor silently rewrites inputs, threads, MPI,
NCORE or analysis options. Opaque commands default to exclusive Primary.

Requested, committed, observed and enforced resources are separate concepts;
CMW does not enforce hard OS resource limits. Admission requires the
sum of existing commitments plus the auxiliary's declared request to fit both
configured budgets. A current `713%` reading does not reduce an eight-slot
commitment; low RSS does not release committed RAM. Missing CPU or memory
requests prevent sharing. A valid external reservation contributes its declared
CPU and memory budgets, not NPROC or measured RSS.

Sharing also requires two fresh host observations, at least 0.5 seconds apart,
within a five-second window, with the latest no older than two seconds. The
minimum estimated free logical CPU capacity across that window must cover the
auxiliary's CPU request plus the configured reserve. Minimum available RAM must
cover its declared memory plus the safety margin. Available means total minus
currently used as defined by the existing telemetry model. A warming-up, stale
or unavailable window refuses new auxiliary admission. The controller and final
supervisor obtain their own private fresh evidence; opening the console never
authorizes GO. A one-shot `status` or `show` client starts a new sampling window
and may report warming up even while the controller has usable evidence. `watch`
retains its client sampler and needs roughly two observation cycles after CPU
warm-up to populate the two-sample sharing window. Client and controller timing
remain independent; the controller/supervisor always recheck before launch.

A sustained observed CPU overrun across the two samples or a current RSS subtotal
above declared memory produces a warning and stops further admission. RSS may
count shared pages twice, so this is a conservative admission stop, not proof of
physical ownership. No existing workload is automatically killed, paused,
reniced or retuned. Conditions may change after admission. When available, an increase in the existing psutil swap-out byte counter across
the fresh window also vetoes new auxiliary admission. Historical nonzero swap
usage alone is not a veto. Missing swap counters do not replace the mandatory
CPU/available-RAM checks; a separate memory-pressure tool/subsystem is deferred.

Write scopes default to resolved working directories. Same, parent/child,
missing or inaccessible trees prevent coexistence. Independent scopes do not
prove safe scientific dependencies: `--independent` also asserts that the
auxiliary neither needs the primary to finish nor consumes unsafely changing
outputs. There is no detailed file-access analysis or scientific artifact handoff.

### External VASP plus a prepared independent analysis

First inspect the actual observation; do not guess an E ID or derive budgets from
NPROC/current usage. This non-executed template assumes the user has independently
verified the external launch bounds and prepared an analysis command with matching
thread/memory behavior:

```sh
cmw jobs status
cmw jobs show E_REPLACE_WITH_CURRENT_OBSERVATION_ID
cmw jobs config --mode bounded-sharing --cpu-budget 10 --memory-budget-gib 24 \
  --cpu-reserve 1 --min-available-gib 4
cmw jobs reserve E_REPLACE_WITH_CURRENT_OBSERVATION_ID --cpus 8 --memory-gib 8 \
  --write-scope /absolute/vasp-case
cmw jobs add --name independent-Multiwfn --engine Multiwfn \
  --cwd /absolute/completed-independent-analysis --role auxiliary \
  --cpus 1 --memory-gib 1 --independent --trust-resources \
  --write-scope /absolute/completed-independent-analysis \
  -- /bin/bash /absolute/completed-independent-analysis/prepared-run.sh
cmw jobs status --json
cmw jobs start
cmw jobs watch
```

The example budgets are user declarations, not Multiwfn defaults or enforced
limits; Multiwfn is not inherently lightweight. Prepare and verify its own
threading/settings before using the trusted contract. The analysis directory
must be independent of the ongoing VASP case. No real Multiwfn or VASP is launched
by documentation validation.

`reserve` records one identity-bound coexistence declaration from a fresh complete
external observation. It keeps the workload external/read-only and the guard
BUSY. It never creates a managed attempt or signalling authority. The binding
includes current verified family members and executable/launcher/group evidence;
changed identity, membership or disappearance invalidates it conservatively.
Unknown metadata or an additional unreserved external computation blocks new
admission. An inaccessible/inconsistent external cwd needs an explicit write
scope. `cmw jobs unreserve` revokes consent without touching running processes.
A lingering auxiliary still blocks the next primary after its external anchor
expires. No new VASP can inherit an earlier reservation through PID reuse.

The console shows commitments, roles and the auxiliary slot separately from live
CPU/RSS. In narrow tables `P`/`A` beside the ID means Primary/Auxiliary. Press B
for the complete read-only scheduling decision: anchor, external reservation,
write scopes, headroom, policy, warnings and exact refusal reason. Enter retains
job/external details; external actions remain read-only. JSON exposes the same
`scheduler`, `admission`, `scheduling` and `sharing_anchor` data without formatted
numeric values. Sampling alone writes no telemetry history.

### Isolated synthetic demonstration

This optional demonstration creates a separate queue and two benign waiting shell
commands. It does not use scientific engines. Observe admission with `status`;
headroom may legitimately prevent overlap on a busy host.

```sh
demo=$(mktemp -d)
mkdir "$demo/primary" "$demo/auxiliary"
cmw jobs --state "$demo/state" config --mode bounded-sharing --cpu-budget 2 \
  --memory-budget-gib 1 --cpu-reserve 1 --min-available-gib 1
cmw jobs --state "$demo/state" add --name primary-fixture --cwd "$demo/primary" \
  --cpus 1 --memory-gib 0.25 --allow-auxiliary \
  -- /bin/sh -c 'while [ ! -f release ]; do /bin/sleep 0.1; done'
cmw jobs --state "$demo/state" add --name auxiliary-fixture --cwd "$demo/auxiliary" \
  --role auxiliary --cpus 1 --memory-gib 0.25 --independent --trust-resources \
  -- /bin/sh -c 'while [ ! -f release ]; do /bin/sleep 0.1; done'
cmw jobs --state "$demo/state" start
cmw jobs --state "$demo/state" status
# After both are Run, release only these fixture commands:
touch "$demo/primary/release" "$demo/auxiliary/release"
# Confirm both Done before stopping this isolated controller:
cmw jobs --state "$demo/state" status
cmw jobs --state "$demo/state" stop
```

Do not treat a temporary state directory as isolation from real external engine
observation: an unreserved real VASP correctly blocks this demonstration. The test
suite uses a private fixture-observation seam to avoid dependence on research
processes; there is no production bypass. The feature does not implement arbitrary
N-job scheduling, HPC, automatic retry, global machine locking, process adoption,
SIGSTOP/SIGCONT time slicing or hard resource enforcement.

## Reviewed molecular submission

ORCA SP/OPT/FREQ and supported compositions, and Multiwfn HOMO/LUMO, density/ESP,
IGMH and two-fragment IFCT have a shared read-only `jobs check --spec` and explicit
held `jobs submit --spec` route. See the [reviewed molecular Jobs contract](molecular-jobs.md)
for exact schemas, automatic source binding, installed runners, resource semantics
and the distinction between process outcome and scientific validation.
