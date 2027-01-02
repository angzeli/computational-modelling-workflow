# CMW capability map

**Find an existing route before building another one.** This is a routing index
for the current checkout, not execution authorization or a scientific recipe.
Read the relevant row, then its linked contract, which is authoritative for
scope and limits. Verify the entry point before use, and report any drift.

For a **usage request**, use the supported interface. For **development**, extend
that implementation only after identifying a concrete unsupported requirement or
contract mismatch. A small project adapter can compose existing APIs; it must not
replace their validation, materialization, provenance or execution gates.

**Status labels:**
* **IMPLEMENTED:** the route exists within its contract's scope.
* **PARTIAL:** only the named part exists.
* **EXTERNAL INTEGRATION:** needs a separately supplied implementation.
* **DEFERRED:** an explicit boundary.
* **NOT WIRED / NOT DEPLOYED:** code exists, but no live route uses it.
* **PROCEDURE:** a manual review, not code.

None of these labels certifies science.

**Entry-point forms:**
* `cmw …` is the installed console command; `python -m cmw …` is equivalent.
* `python -m …` is a module entry point. `cmw orca|multiwfn|workflows|scratch|storage …`
  and `cmw structure xyz-to-poscar` forward to these module bridges unchanged;
  the `python -m` forms stay supported for runner scripts and recorded job argv.
* Paths under `scripts/` need the checkout or an extracted sdist.
* API rows are importable Python interfaces.

Tests live under `tests/`, mirroring `src/`. Supported platforms are listed in
[tested support](README.md#tested-support).

## Structure

| Task | Entry point | Status and key boundary | Contract |
| --- | --- | --- | --- |
| Put an ordinary molecule in a periodic box | `cmw structure embed-molecule` | IMPLEMENTED; explicit cell, charge and vacuum intent; needs the `structure` extra | [Guide](docs/structure/xyz-to-poscar.md) |
| Import an ordered periodic CIF | `cmw structure import-cif` | IMPLEMENTED; ordered, fully occupied CIF only; needs the `structure` extra | [Guide](docs/structure/cif-import.md) |
| Validate molecular XYZ / keep geometry identity | `cmw.structure.xyz.read_xyz`, `geometry_hash`; `structure_artifact_from_file` | IMPLEMENTED (API) | [Contract](docs/architecture/orca-status-and-xyz.md) |
| Find distance-based covalent bonds in an ordered XYZ geometry | `cmw.structure.connectivity.covalent_bonds`, `COVALENT_RADII_ANGSTROM` | IMPLEMENTED (API); scaled summed radii for a fixed element table; unknown elements fail; no bond orders | [Source](src/cmw/structure/connectivity.py) |
| Consume imported periodic geometry | `PeriodicStructure`, `PeriodicAtom` | IMPLEMENTED (API) | [Model](docs/structure/periodic-model.md) |
| Maintain an existing XYZ conversion integration | `scripts/workflows/xyz_to_poscar.sh`; `cmw structure xyz-to-poscar`; `cmw.structure.conversion.xyz_to_poscar` | IMPLEMENTED, **legacy publication** (overwrites, adjacent sidecars); new work uses `embed-molecule` | [Guide](docs/structure/xyz-to-poscar.md) |

## Periodic and VASP

| Task | Entry point | Status and key boundary | Contract |
| --- | --- | --- | --- |
| Discover local potential variants | `cmw vasp potcar list ELEMENT` | IMPLEMENTED; caller-supplied library, no download | [Guide](docs/periodic/vasp-potcar.md) |
| Build/check POTCAR in POSCAR block order | `cmw vasp potcar build` / `check` | IMPLEMENTED; repeated species blocks preserved | [Contract](docs/periodic/vasp-potcar.md) |
| Prepare static inputs from a reviewed POSCAR | `cmw vasp prepare --spec …` (`calculation: static`) | IMPLEMENTED; POSCAR bytes preserved | [Guide](docs/periodic/vasp-preparation.md) |
| Prepare fixed-cell relaxation | `cmw vasp prepare --spec …` (`calculation: fixed-cell-relaxation`) | IMPLEMENTED; no variable-cell relaxation | [Guide](docs/periodic/vasp-preparation.md) |
| Check an existing four-file bundle | `cmw vasp check-inputs DIRECTORY [--preparation-record …]` | IMPLEMENTED, read-only; a pass is not scientific validation | [Contract](docs/periodic/vasp-input-checking.md) |
| Compare a baseline / retain structure lineage | spec `baseline` / `source_record`; `compare_inputs` | IMPLEMENTED; needs complete hash-matched records | [Guide](docs/periodic/vasp-preparation.md#baseline-comparison-and-structure-lineage) |
| Inspect or assess native VASP result evidence | `cmw vasp inspect-result DIRECTORY [--policy …] [--spec …]`; `inspect_result` / `assess_result` | IMPLEMENTED; bounded 6.4.3/6.6.1 static/fixed-cell; no policy means no acceptance; needs the `structure` extra | [Contract](docs/periodic/vasp-result-evidence.md) |
| Analyze SCF, independent electronic levels or per-ion magnetization | `cmw vasp analyze-scf DIRECTORY`; `analyze-electronic DIRECTORY --only …` (including `magnetization`); `scf_analysis` / `electronic_levels` | IMPLEMENTED; analysis only, no artifact acceptance; magnetization collinear ISPIN=2 only, as printed | [Contract](docs/periodic/vasp-analysis.md) |
| Classify one bound VASP invocation's SCF outcome | `scf_classifier.classify(outcar_lines, stdout_lines, invocation_bound=…)` / `classify_run(OUTCAR, stdout, …)` | IMPLEMENTED (API), #41 Phase 2a: diagnostic `scf_result` and final-row metrics; never completion, signal policy or acceptance; recorded in native `state.json` at terminal status (2b) | [Rules](docs/design/job-manifests.md#scientific-result-classification) |
| Finalize accepted VASP energies or periodic endpoint | `cmw vasp finalize-result DIRECTORY --policy … --spec …`; `verify-result-record RECORD` | IMPLEMENTED; explicit retrospective binding; no relocation or wavefunction finalization; needs the `structure` extra | [Contract](docs/periodic/vasp-result-evidence.md#commands-output-and-reuse) |
| Execute prepared VASP inputs | Caller-supplied foreground runner, optionally through Jobs | EXTERNAL INTEGRATION; no native VASP launcher | [Runner integration](docs/cmw-jobs.md#integration-and-foreground-command-contract) |
| Check the selected managed VASP port interface | `cmw vasp check-runner --runner … [--project-root …] -- <port arguments>` | IMPLEMENTED, read-only; exit 0 means argument compatibility only; warm restart from `--input` accepted, not finalizable | [Contract](docs/periodic/vasp-result-evidence.md#check-a-managed-runner-interface) |

The [real-calculation acceptance study](docs/records/real-zis-vasp-acceptance-2026-09.md)
records the bounded native corpus and remaining provenance gaps.

## Molecular workflows

Engines and converters are supplied separately. Planning and preparation never
execute.

| Task | Entry point | Status and key boundary | Contract |
| --- | --- | --- | --- |
| Run OPT, OPT+SP, OPT+FREQ or OPT+FREQ+SP | `scripts/workflows/run_opt_freq_sp.sh`; state bridge `cmw workflows plan\|init\|next\|advance` | IMPLEMENTED, checkout workflow; `--plan` does not execute | [Guide](docs/molecular/orca-opt-freq-sp.md) |
| Check and submit reviewed ORCA/Multiwfn Jobs | `cmw jobs check --spec … --json`; `cmw jobs submit --spec … [--preview]`; `--node` equivalents | IMPLEMENTED, bounded profiles; registers on Hold; implicit solvation only as one `CPCM(<solvent>)` or `SMD(<solvent>)` keyword, optionally declared in the protocol and checked against ORCA's printed model and solvent | [Jobs guide](docs/molecular-jobs.md) |
| Register a batch of ORCA workflow jobs | `cmw jobs batch plan --spec BATCH.json`; `cmw jobs batch register --spec BATCH.json --approve-digest D` | IMPLEMENTED, local queue only; workflow profiles, at most 64 structures with SHA-256; digest-approved; every job on Hold; rerun resumes | [Batches](docs/molecular-jobs.md#batches-of-orca-workflow-jobs) |
| Suspend/continue a newly enrolled local managed attempt | `cmw jobs suspend JOB [--preview --json]`, `cmw jobs continue JOB`; portal `U` | IMPLEMENTED, bounded qualification; VASP port and ordinary ORCA SP/OPT only | [Jobs contract](docs/cmw-jobs.md#controlled-suspension-of-an-enrolled-local-attempt) |
| Prepare/check/finalize/reuse one ORCA stage | `cmw orca` (`prepare`, `status`, `finalize`, `reuse`, `revalidate`, `summarize`; `runtime-prepare`, `runtime-validate`, `runtime-env`, `runtime-materialize`); runner `scripts/orca/run_orca.sh` | IMPLEMENTED; `runtime-env` composes the launch environment from a `runtime-validate` result; `python -m cmw.molecular.orca.cli` is the same bridge | [Lifecycle](docs/architecture/orca-runtime.md) |
| Convert a validated ORCA wavefunction | `scripts/orca/convert_orca_wavefunction.sh`; bridge `cmw orca convert plan\|prepare\|finalize` | IMPLEMENTED, checkout workflow; needs a finalized source and supplied converter | [Source contract](docs/molecular/multiwfn-cubes.md#validated-source-contract) |
| Generate HOMO/LUMO, density/ESP or IGMH cubes | `scripts/workflows/generate_{homo_lumo,esp,igmh}_cubes.sh`; bridge `cmw workflows downstream` (`diagnose` re-evaluates a result) | IMPLEMENTED; validated source, explicit grids/fragments; ESP explicit common grid (Multiwfn 2026.7.15, direct workflow only) and advisory density diagnostics with optional gates; IGMH consumes validated density | [Guide](docs/molecular/multiwfn-cubes.md) |
| Prepare/run a two-fragment IFCT revalidation | `scripts/multiwfn/run_ifct.sh SPEC.json NEW_ATTEMPT_DIRECTORY`; bridge `cmw multiwfn ifct prepare\|finalize` | IMPLEMENTED, checkout runner; Multiwfn 2026.7.15 grammar; singlet states only; protocol hash from input content, not paths | [Spec and finalizer](src/cmw/molecular/multiwfn/ifct_job.py) |
| Render/parse NTO and non-fragment hole/electron analysis | `cmw.molecular.multiwfn.excited_states`; `cmw.molecular.stacking.hole_electron` | IMPLEMENTED (API); no automatic CT-like state choice | [Guide](docs/molecular/multiwfn-3.8-excited-state-analysis.md) |
| Plan/assemble intermolecular LED | `cmw workflows intermolecular-led` (`plan`, `finalize`, `reuse`) | IMPLEMENTED; fixed geometry, two explicit fragments | [Guide](docs/molecular/orca-intermolecular-led.md) |
| Plan native HFLD-LED and validate its ORCA outputs | `cmw.molecular.workflows.hfld_led.build_hfld_plan`, `hfld_spec`; `cmw orca finalize` validation via `cmw.molecular.orca.hfld` | PARTIAL; Python planner and finalize validation; no CLI or Jobs profile; final assembly untested; see [#114](https://github.com/angzeli/computational-modelling-workflow/issues/114) | [Status](docs/molecular/hfld-led.md) |
| Extract a molecular registry / assemble a vertical dimer | `extract_stacking_template`, `assemble_vertical_dimer`; shared `stacking.models.measure_core_registry` | IMPLEMENTED (API); not slab/interface assembly | [Guide](docs/architecture/vertical-stacking-workflow.md) |

## Execution and operations

| Task | Entry point | Status and key boundary | Contract |
| --- | --- | --- | --- |
| Schedule prepared foreground commands sequentially | `cmw jobs add`, then separately authorized `start` | IMPLEMENTED; `add` only enqueues | [Guide](docs/cmw-jobs.md#prepared-jobs-and-controls) |
| Identify managed jobs in history | `cmw jobs status`, `show JOB_ID`, `watch` | IMPLEMENTED | [Guide](docs/cmw-jobs.md#prepared-jobs-and-controls) |
| Annotate a managed job | `cmw jobs add --note`, `annotate JOB_ID --note` / `--clear-note`; `watch` N | IMPLEMENTED; never scheduling or scientific evidence | [Contract](docs/cmw-jobs.md#managed-job-notes) |
| Record human judgement on a native job | `cmw jobs annotate J<n> --manifest-project ROOT [--label/--purpose/--system/--outcome/--note]` | IMPLEMENTED, Phase 3a: owner-only append-only `annotations.json`; separate from the queue note; read-only viewer `cmw jobs annotations ID --manifest-project ROOT` shows current values and receipt-matched history | [Contract](docs/cmw-jobs.md#native-job-manifests) |
| Verify native manifests against their anchors | `cmw jobs check --manifest-project ROOT [ID …] [--rehash]` (ID: `J<n>` or `NODE/QUEUE:J<n>.<m>`) | IMPLEMENTED, Phase 3b (backfilled jobs #76): read-only, owner-side; job.json receipts, registrations, state binding, annotations, input/restart/parent digests; backfilled sidecars located beside their bound queue record; no runtime JSON Schema validation | [Contract](docs/cmw-jobs.md#native-job-manifests) |
| List native and backfilled manifest jobs | `cmw jobs ls --manifest-project ROOT [--system/--status/--scf-result/--outcome/--parent/--engine …]` | IMPLEMENTED, Phase 3c (backfilled jobs #76): read-only, owner-side, numeric ID order; one 3b check pass per listing, integrity status on every row, no cache; remote status unavailable; local rows show their queue job ID, and `jobs status` shows `NATIVE J<n>` | [Contract](docs/cmw-jobs.md#native-job-manifests) |
| Bind a legacy queue and resolve its qualified IDs | `cmw jobs manifest bind-queue --project-root ROOT --node T --queue T --state-root PATH`; `manifest resolve NODE/QUEUE:J<n>.<m>` | IMPLEMENTED, Phase 4a (#76): owner-local queues only, one `queue_binding` journal receipt each (volume UUID + inode), read-only resolution of the queue-qualified form; no short forms, relocation or backfill yet | [Contract](docs/cmw-jobs.md#native-job-manifests) |
| Backfill manifests for terminated legacy jobs | `cmw jobs backfill --manifest-project ROOT --inventory FILE [--json]`; `… --apply --report REPORT` | IMPLEMENTED, Phases 4b-4c (#76): owner-side dry-run with per-field evidence/missing/conflict (active or unresolved jobs deferred; parent only from a unique restart-digest match); apply replans the reviewed report and publishes no-clobber sidecars plus manifest and alias receipts, resumable; never run on a real project without an authorized window | [Contract](docs/cmw-jobs.md#native-job-manifests) |
| Group verified manifest jobs by system in symlink views | `cmw jobs views --manifest-project ROOT [--dry-run]` | IMPLEMENTED, Phase 5 (#41): owner-side, explicit regeneration of disposable `views/system/<system>/<ID>` links from one integrity-check pass; never authoritative; refuses a `views/` it did not generate | [Contract](docs/cmw-jobs.md#native-job-manifests) |
| Give a new job a permanent ID and read-only manifest | `cmw jobs manifest init` / `reserve`; `jobs add --manifest-project ROOT --cwd ROOT/jobs/J<n> [--restart-from J<p>]`; remote: `jobs --node N submit --spec … --manifest-project ROOT` | IMPLEMENTED, Phases 1a–1b, 2b: the owner frontend allocates, targets verify and register on Hold; the executing node projects `state.json` and hashes restart outputs asynchronously (`manifest hash-outputs` retries), while a `pbs` node takes `VASP` manifests and uses the digests its runner recorded on the compute node; native same-queue VASP parents only; no non-owner frontends, state.json or backfill | [Contract](docs/cmw-jobs.md#native-job-manifests) |
| Discover managed job files / open a declared folder | `cmw jobs files JOB_ID [--json] [--open --role output]`; `watch` Files / F | IMPLEMENTED, read-only; OPT/FREQ/SP state jobs are recognized in module-bridge and `cmw workflows` front-door argv | [Guide](docs/cmw-jobs.md#file-locations-and-folder-navigation), [location API](docs/cmw-jobs-locations.md) |
| Observe selected-job live progress and history | `cmw jobs progress JOB_ID [--history --limit N --cursor …] [--json]`; `watch` card, G, S, Y | IMPLEMENTED, read-only; bounded VASP 6.4.3/6.6.1 and ORCA 6.1.x readers; no ETA or acceptance | [Contract](docs/cmw-jobs-progress.md), [ORCA scope](docs/molecular/orca-live-progress.md) |
| Declare future scientific progress sources | `cmw jobs add --progress-source ROLE[@STAGE]=ABSOLUTE_PATH` | IMPLEMENTED, optional; user-declared, not verified provenance | [Contract](docs/cmw-jobs-progress.md#declarations-for-future-jobs) |
| Bind staged POSCAR for new supported VASP attempts | `Store.add` / `cmw jobs add` with managed `run-vasp.sh` argv | IMPLEMENTED, bounded; new attempts only | [Contract](docs/cmw-jobs-progress.md#automatic-poscar-identity-for-future-vasp-attempts) |
| Review one selected scientific result on its owner node | `cmw jobs review JOB [--inspect] [--policy … --spec …] [--export …] --json`; `watch` R | IMPLEMENTED, bounded; no finalization or job mutation. The output of a managed VASP runner job is tied to the job by the runner's own record; on submitting `pbs` nodes without `--spec` | [Contract](docs/cmw-jobs-result-review.md) |
| Plan and prepare an explicit successor calculation | `cmw jobs plan-next` / `materialize-next` / `register-next` | IMPLEMENTED, geometry-only; no automatic execution | [Contract](docs/cmw-jobs-successors.md) |
| Plan and compare an explicit VASP convergence study | `cmw jobs study plan/materialize/register/compare/view`; catalogue S | IMPLEMENTED, bounded static subset; at most 64 cases | [Contract](docs/cmw-jobs-studies.md) |
| Organize and query research attempts | `cmw jobs query`; `catalogue show/edit/relations/relate/retract`; `watch` Search, T | IMPLEMENTED, bounded; human metadata only | [Contract](docs/cmw-jobs-catalogue.md) |
| Run one independent auxiliary beside a primary | `cmw jobs config --mode bounded-sharing`; `sharing` / `add` declarations | IMPLEMENTED; one primary and one auxiliary, explicit consent | [Guide](docs/cmw-jobs.md#bounded-sharing-one-primary-and-one-auxiliary) |
| Permit coexistence with an external computation | `cmw jobs reserve OBSERVATION_ID`, `unreserve` | IMPLEMENTED; never starts jobs or adopts processes | [Guide](docs/cmw-jobs.md#external-vasp-plus-a-prepared-independent-analysis) |
| Observe external VASP/ORCA and the admission guard | `cmw jobs status`, `watch`, `show E…` | IMPLEMENTED, read-only; recognizes `vasp_std`/`vasp_gam`/`vasp_ncl`, `orca` or an explicit VASP/ORCA path map, not Multiwfn; no adoption | [Guide](docs/cmw-jobs.md#external-activity-and-admission-guard) |
| Inspect current CPU/RAM and optional CPU temperature | `cmw jobs status --json`, `show`, `watch` | IMPLEMENTED; temperature is never an admission input | [Guide](docs/cmw-jobs.md#current-cpu-and-ram-usage) |
| Observe active/offline managed execution | `cmw jobs observe JOB_ID [--json]` | IMPLEMENTED, read-only | [Contract](docs/cmw-jobs.md#offline-lifecycle-observations) |
| Wait for a job to end | `cmw jobs wait JOB [--timeout S] [--json]`, also with `--node` | IMPLEMENTED, read-only; exit 0/1/3/75/124/2/130 = Done/Fail/Cancelled/Unknown or unverifiable/timeout/no such job or attempt changed/interrupted | [Guide](docs/cmw-jobs.md#waiting-for-a-job-to-end) |
| Diagnose local process ownership | `cmw jobs ownership JOB [--role group\|worker\|controller] [--json]` | IMPLEMENTED, read-only; exit 0/2/75 = VERIFIED/GONE/UNVERIFIABLE | [Guide](docs/cmw-jobs.md) |
| Recover transient ownership and completion observations | Original Jobs worker | IMPLEMENTED, NOT DEPLOYED; no worker-death recovery ([#23](https://github.com/angzeli/computational-modelling-workflow/issues/23)) | [Recovery contract](docs/cmw-jobs.md#process-domain-never-observed) |
| Run a payload under its GO/RELEASE anchor | `cmw.jobs.anchor`: `launch`, `go`, `release`, `read_receipt`, `drained`, `absent`, `reap`; used by the Jobs worker | IMPLEMENTED (API), no CLI; the caller owns every queue and hold decision | [Lifecycle contract](docs/cmw-jobs.md#persistence-lifecycle-and-recovery) |
| Understand a managed Unknown attempt | `cmw jobs show JOB_ID`, `observe JOB_ID`, `logs JOB_ID` | IMPLEMENTED, read-only; no force-Done or takeover | [Guide](docs/cmw-jobs.md#persistence-lifecycle-and-recovery) |
| Preview conservative lifecycle reconciliation | `cmw jobs reconcile JOB_ID --preview [--json]` | IMPLEMENTED, read-only; apply DEFERRED | [Contract](docs/cmw-jobs.md#offline-lifecycle-observations) |
| Retire an Unknown attempt whose recorded execution is gone | `cmw jobs --state QUEUE_STATE retire JOB --reason TEXT [--json]` | IMPLEMENTED, local only; every recorded identity must be GONE | [Contract](docs/cmw-jobs-retirement.md) |
| Diagnose a runtime, node/job or capability; export a support capsule | `cmw doctor [--state STATE --job JOB \| --node ALIAS --queue QUEUE] [--capability NAME] [--json] [--export NEW_DIRECTORY]`; Details → D | IMPLEMENTED, read-only; also reports the queue volume's free space and a selected node's clock skew, as information only | [Contract](docs/cmw-doctor.md) |
| Submit to and observe explicitly enrolled execution nodes | `cmw nodes enroll/connect/list/check`; runtime re-pin `cmw nodes switch-runtime`, `nodes connect --replace-runtime`; `cmw jobs --node ALIAS --queue QUEUE …`; `cmw jobs watch --all-nodes`; `cmw jobs status --all-nodes` (exit 2 if any node does not answer) | IMPLEMENTED, explicit; bounded SSH endpoint, no pooled scheduler. A read-only `pbs` node (#81 Phase 1) is reached through a user-opened SSH session (auth `session`, `AUTH_REQUIRED` when absent); `nodes connect/check`, `jobs --node ALIAS status` and its `watch --all-nodes` lane show the user's scheduler jobs read-only. A `pbs` node can also be enrolled to submit (#81 Phase 2, schema 4): a PBS-owned queue, one network storage, typed `Probe` and `VASP` profiles, pinned `qsub`/`qdel` and a walltime limit; `jobs --node ALIAS submit` registers a typed job on Hold there, `release` submits it once through `qsub`, and `cancel` uses `qdel`; states follow PBS records and payload receipts. A `VASP` job (#81 Phase 3) runs the owner's own build through the packaged `run-vasp.sh` on one or more nodes, with a timed stop, shows its progress, history and file locations like other node jobs, and can carry a native manifest with `state.json` and `scf_result`; `submit --continue-from` starts one from a finished job's last structure, WAVECAR and CHGCAR, copied on the cluster; `fetch` copies its selected files except POTCAR and WAVECAR, and `review` inspects its result on the login node. Checked live in a sandbox on 2026-12-26 with two probe jobs, VASP not yet; a production enrollment needs the owner's separate authorization | [Contract](docs/cmw-dual-node.md) · [PBS nodes](docs/cmw-dual-node.md#read-only-pbs-backed-nodes) · [Submitting PBS nodes](docs/cmw-dual-node.md#enrolling-a-pbs-node-that-can-submit) · [Held submission to PBS nodes](docs/cmw-dual-node.md#submitting-to-a-pbs-node) · [Continuing a job](docs/cmw-dual-node.md#continuing-a-finished-vasp-job) · [Release and cancel](docs/cmw-dual-node.md#releasing-and-cancelling-pbs-jobs) · [Session connections](docs/cmw-dual-node.md#session-connections) · [Runtime switch](docs/cmw-dual-node.md#switching-an-enrolled-nodes-runtime) |
| Classify node failure and recover observation | `transport_events`, `NodesApp` per-node lanes | IMPLEMENTED P1 CODE, NOT DEPLOYED | [Node guide](docs/cmw-dual-node.md#portal-reachability-and-recovery) |
| Read node telemetry independently of status polling | `cmw.nodes.telemetry.NodeTelemetry` | IMPLEMENTED P1 CODE, NOT DEPLOYED | [Node guide](docs/cmw-dual-node.md) |
| Verify runtime trust for a status response | `RuntimeVerifier.verify_request`, `runtime_boundary_observed` | IMPLEMENTED P1 CODE, NOT DEPLOYED | [Trust contract](docs/cmw-dual-node.md#runtime-metadata-and-operation-authority) |
| Record and inspect runner interpreter pins | `cmw.nodes.runner_profiles`, profile schema 2 | IMPLEMENTED P1 DATA, NOT DEPLOYED; no launch enforcement | [Guide](docs/cmw-dual-node.md#runner-interpreter-profile-records) |
| Evaluate cancellation and node observation decisions | `cmw.nodes.contracts` | CANCELLATION UNWIRED; OBSERVATION WIRED IN P1 | [Specification](docs/architecture/multi-host-nodes.md) |
| Assess an author-supplied VASP plan for a target node | `cmw.nodes.vasp_plan.plan_vasp`, `Hardware`, `VaspPlan.require_submission` | PHASE 0 CONTRACTS, NOT WIRED | [Specification](docs/architecture/multi-host-nodes.md#37-author-inputs-runner-hardware-and-builds-d17d22) |
| Qualify parity with deployed CMW revisions | Required cutover review | PROCEDURE | [Parity procedure](docs/architecture/deployed-runtime-parity.md) |

**Independent Multiwfn beside external VASP:** choose a supported prepared
analysis runner, verify its actual thread and memory use, identify the live
external observation and obtain explicit coexistence consent. Then declare the
reservation, auxiliary resources and disjoint write scope in the same Jobs state,
and request execution authorization. Low usage or a passing help command grants
none of these.

## Shared mechanisms

| Task | Entry point | Status and key boundary | Contract |
| --- | --- | --- | --- |
| Express task intent / execution resources | `ExecutionIntent`, `load_execution_profiles` | IMPLEMENTED (API); memory declaration is not enforcement | [Profiles](docs/architecture/execution-resource-profiles.md) |
| Materialize dependency-ready workflow nodes | `WorkflowPlanMaterializer`; `cmw orca materialize-plan` | IMPLEMENTED; no launch, no universal VASP renderer | [Guide](docs/architecture/workflow-plan-materialization.md) |
| Preserve identities, provenance and artifact lineage | `JobTarget`, `ExecutionAttempt`, `Artifact`; `finalize_artifact_bundle` | IMPLEMENTED (API) | [Graph/artifact contract](docs/architecture/composite-workflow-engine.md) |
| Verify a recorded attempt before reuse | `cmw.core.attempt_records.verify_attempt_record`, `ReuseDecision` | IMPLEMENTED (API); layout, typed-artifact and artifact-integrity checks; callers keep their domain checks and order | [Source](src/cmw/core/attempt_records.py) |
| Publish prepared inputs apart from provenance | `publication_plan`, `publish_preparation`, `inspect_publication`; `record_publication_plan`, `publish_record` | IMPLEMENTED (API); no-clobber staging | [Contract](docs/periodic/preparation-publication.md) |
| Resolve/migrate execution layouts | `ExecutionLayout`, `resolve_attempt` (`cmw.core.execution_layout`); `cmw execution-layout-status`; `cmw migrate-execution-layout` (`cmw.maintenance.layout_migration`) | IMPLEMENTED; plan first, apply needs exact confirmation and holds the campaign lock; damaged migration registry fails closed | [Guide](docs/execution-layout-v2.md) |
| Clean provably superseded attempts | `cmw cleanup-attempts --campaign … --superseded-only` | IMPLEMENTED; dry run by default, purge needs `--confirm-plan`; recovery always resumes a purge once `deletion_started`; a damaged cleanup registry blocks new attempt numbers | [Guide](docs/architecture/attempt-cleanup.md) |
| Stage execution on external Scratch | ORCA runner external-scratch options; `cmw scratch prepare\|running\|copy-back\|fail\|cleanup\|inspect\|process-environment`; `prepare_external_scratch`, `copy_back_external_scratch`, `cleanup_external_scratch` | IMPLEMENTED; no fallback when unavailable | [Runner lifecycle](docs/architecture/orca-runtime.md) |
| Inspect process health / disk admission | `cmw.core.process_health` (psutil); `cmw storage --path … --minimum-free-gb …`; `check_storage_capacity`; Multiwfn `cmw multiwfn health` | IMPLEMENTED; advisory, never scientific success | [Health guide](docs/architecture/process-health.md) |
| Wait until a selected startup workload releases | `cmw.core.process_gate.ProcessGate`, `wait_for_release` | IMPLEMENTED (API), no CLI or runtime caller; read-only; sampling errors and an unpermitted empty selection fail closed | [Release gate](docs/architecture/process-health.md#startup-workload-release-gate) |
| Prove a recorded local process alive or gone | `cmw.core.process_identity.capture`, `observe`; used by `cmw.core.locks` (owner schema 2), attempt cleanup, Jobs ownership and the release gate | IMPLEMENTED (API); kernel boot session and start token, macOS/Linux; only positive evidence is GONE | [Identity contract](docs/architecture/process-health.md#shared-process-identity) |
| Hold a stage lock from shell | `cmw orca lock` / `cmw workflows downstream lock` (`inspect`, `acquire [--replace-stale]`, `release`); `cmw.core.lock_cli`; runner helpers `cmw_lock_acquire`, `cmw_lock_release` | IMPLEMENTED; one handler; `{"acquired": false}` and exit 5 when unavailable | [Lock helper](src/cmw/core/lock_cli.py), [shell helpers](scripts/runtime_python.sh) |
| Read bridge JSON fields or exports from shell | runner helpers `cmw_json_fields`, `cmw_json_assign`, `cmw_export0`; `python -m cmw.core.json_fields` | IMPLEMENTED; one Python call per document, NUL-separated; a missing key fails unless its field ends in `?` | [Grammar](src/cmw/core/json_fields.py), [shell helpers](scripts/runtime_python.sh) |
| Emit bridge JSON and the canonical failure document | `cmw.cli_output.print_json`, `fail` | IMPLEMENTED (API); failures are `{status: FAILED, code, reason, exit_code}` plus legacy keys such as `error` | [Helper](src/cmw/cli_output.py) |
| Durable atomic writes, UTC timestamps, strict JSON | `cmw.core.fsio`: `atomic_write_bytes`/`_text`, `sync_directory`, `utc_now_iso`/`utc_now_z`, `loads_strict` | IMPLEMENTED (API); callers keep their own bytes, formats and errors | [Source](src/cmw/core/fsio.py) |
| Parse ORCA/Multiwfn numbers, define two fragments, convert molecular units | `cmw.molecular.parsing` (`parse_number`, `single_number`); `cmw.molecular.fragments` (`FragmentDefinition`, `validate_binary_partition`); `cmw.molecular.units` | IMPLEMENTED (API); Fortran `D` exponents and exactly-one-value extraction; VASP readers keep their own grammar | [Parsing](src/cmw/molecular/parsing.py), [fragments](src/cmw/molecular/fragments.py) |

## Analysis and reporting

| Task | Entry point | Status and key boundary | Contract |
| --- | --- | --- | --- |
| Prepare DOS/projection/band-path arrays | `cmw.analysis.electronic`; band paths from VASP line-mode KPOINTS via `cmw vasp analyze-electronic --only band-path`; VASP total and projected DOS via `cmw vasp analyze-electronic --only dos` | IMPLEMENTED (API); caller owns reference, grouping and plotting; the band-path reader is a mapping check only; the DOS reader keeps printed field names and applies no Fermi shift | [Guide](docs/electronic-arrays.md) |
| Tabulate finalized ORCA stages with printed thermochemistry and HOMO/LUMO gap | `cmw orca summarize ROOT [--csv NEW_FILE]`; `cmw.molecular.orca.thermochemistry.read_thermochemistry` | IMPLEMENTED, read-only; values exactly as ORCA printed them; outputs read only while their recorded SHA-256 matches; several thermochemistry blocks are reported, never chosen; restricted gap only | [Guide](docs/molecular/orca-summary.md) |
| Normalize/join excited-state results | `normalize_tda_manifold`, `join_excited_state_tables` | IMPLEMENTED (API) | [State contract](docs/molecular/orca-6.1-tda-excited-states.md) |
| End-to-end periodic result reporting | VASP evidence/finalization plus array preparation | PARTIAL; general readers and reports not implemented | [Result contract](docs/periodic/vasp-result-evidence.md) |

## Workflow boundaries at a glance

```mermaid
flowchart TD
    XYZ["Ordinary molecular XYZ"] --> EMB["Molecular embedding"]
    CIF["Ordered CIF"] --> IMP["Periodic import and symmetry expansion"]
    EMB --> POS["Reviewed POSCAR"]
    IMP --> POS
    POS --> VP["VASP preparation and bounded checks"]
    PROFILE["Explicit profile and local potential library"] --> VP
    VP --> FOUR["Four inputs plus separate Scratch record"]
    ORCA["ORCA scientific plan"] --> MAT["Supported materializer"]
    MAT --> CONTRACT["Prepared execution contract"]
    MW["Validated Multiwfn source and explicit analysis"] --> CONTRACT
    FOUR -. "external runner integration required" .-> CONTRACT
    CONTRACT -. "optional authorized scheduling" .-> JOBS["CMW Jobs"]
    JOBS --> RUNNER["Existing foreground runner"]
    RUNNER --> ENGINE["Separately supplied engine"]
    ENGINE -. "existing VASP output" .-> VE["Bounded native evidence"]
    VE --> VA["Explicit policy and retrospective binding"]
    VA --> VF["Core artifacts and Scratch-only finalization record"]
    EXT["External running computation"] -. "read-only" .-> OBS["Activity Guard and telemetry"]
    OBS -. "admission evidence only" .-> JOBS
    FUTURE["DEFERRED: interface or heterostructure construction"]
```

Dotted arrows are optional orchestration, external integration or read-only
evidence. Preparation never starts the execution branch automatically.

## High-risk routing distinctions

* **Molecular embedding versus periodic import.**
  * Use embedding only to *construct* a periodic model from ordinary molecular
    XYZ. It is not lossless periodic conversion, and it rejects periodic extended
    XYZ and CIF.
  * Ordered CIF goes to `cmw structure import-cif`, never to embedding or an ad
    hoc ASE script.
  * The [CIF contract](docs/structure/cif-import.md) defines block selection,
    occupancy, symmetry expansion, orientation and site mappings.
* **Prepared POSCAR.** Check or prepare a reviewed POSCAR directly. Do not
  re-embed, sort, wrap, center or regenerate it.
* **POTCAR.** It is supplied locally. CMW never bundles or fetches it, and real
  payloads must not enter Git. Element/variant, exact selected bytes and the
  declared library release are different evidence.
* **Evidence is not success.**
  * Preparation is not execution.
  * An input-check pass is not SCF or ionic convergence.
  * Jobs Done is operational completion, not scientific success.
  * ORCA validation needs stage-specific evidence.
* **Outputs.**
  * Canonical VASP preparation writes exactly `INCAR`, `KPOINTS`, `POSCAR` and
    `POTCAR`, plus `preparation.json` in an explicit Scratch record directory.
  * Embedding and CIF import write `POSCAR` plus that record.
  * Neither writes adjacent metadata, a README or `run.sh`.
  * Molecular workflows follow their own layouts.
  * See [split publication](docs/periodic/preparation-publication.md).

## Known gaps and deferred capabilities

| Task | Availability / boundary |
| --- | --- |
| Two CIFs into an interface or heterostructure | DEFERRED; model construction, not concatenation. [Handoff](docs/structure/cif-import.md#future-interface-construction-handoff) |
| Disordered, magnetic, superspace or unsupported special CIF | Not supported; do not resolve the model by choosing occupancies or bypassing the importer |
| Native VASP launch and general result validation | Not implemented beyond bounded static/fixed-cell evidence. [Scope](docs/periodic/vasp-result-evidence.md#native-dialect-and-modes) |
| Cluster scheduling, cluster locks, backfill or generic retry ladders | Outside the local contracts. [Jobs limits](docs/cmw-jobs.md). A read-only `pbs` node kind for a PBS Pro cluster exists (#81 Phase 1). Phase 2 submits typed jobs to PBS, which orders and runs them; so far only the packaged probe, checked live in a sandbox. [Design and phase status](docs/architecture/scheduler-nodes.md) |
| Automatic CT-like state choice or general fragment-resolved HEA | DEFERRED. [Analysis boundary](docs/molecular/multiwfn-3.8-excited-state-analysis.md#unsupported-and-deferred-analysis) |
| HFLD-LED CLI, Jobs profile and validated final assembly | Not implemented; the planner and finalize validation exist. [Status](docs/molecular/hfld-led.md), [#114](https://github.com/angzeli/computational-modelling-workflow/issues/114) |

## Using CMW from another project

CMW's AGENTS.md and this map are not loaded automatically in another repository;
that project's guidance must point here. If a command seems missing, first
identify the selected installation and interpreter:

```sh
command -v cmw
cmw --help
# CMW_PYTHON is the interpreter belonging to that selected installation.
"$CMW_PYTHON" -c 'import sys, cmw; from importlib.metadata import version; print(sys.executable); print(cmw.__file__); print(version("computational-modelling-workflow"))'
# From a declared checkout whose dependencies are available:
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$CMW_CHECKOUT/src" "$CMW_PYTHON" -m cmw structure import-cif --help
```

A failed help command, stale installation or wrong environment does not prove a
capability is missing, and CLI absence does not prove API absence. Report the
mismatch; do not install, duplicate or bypass silently.

Copyable consumer-project guidance (`CMW_CHECKOUT` is a placeholder to resolve):

> Locate the declared `CMW_CHECKOUT` and read its root `CAPABILITY_MAP.md` plus the
> relevant feature contract. Verify that the selected installation exposes the
> required CLI/API, or use the documented checkout workflow. Prefer that capability
> over a duplicate local implementation. Keep this project's instructions,
> scientific choices and execution-approval requirements in force. Report missing
> or unsupported requirements; do not silently bypass CMW checks. This reference
> supplies routing guidance, not the whole CMW repository policy.

## Maintenance

* A change that adds, renames, removes or materially changes a user-facing
  capability updates its row in the same change.
* Keep rows to one line: details belong in the linked contract, which stays
  authoritative.
* Do not add test counts, test links or version-based maturity claims.
* Rows link current contracts or source. Dated work records live in
  [docs/records](docs/records/README.md) and are evidence, not contracts.
