# ExecutionLayout v2

ExecutionLayout v2 separates scientific identity from filesystem display
identity. The filesystem path is not scientific identity.

## Path and identity contract

The canonical v2 formula is:

```text
<scientific-leaf>/[<operational-stage>/]target-<display-id>/attempts/attempt_NNN/
```

`scientific-leaf` is the human-readable project hierarchy, such as
`ground_state/sp/aa` or `excited_state/tda/ab`. An operational stage is used
only for a distinct child operation such as `orca_to_molden`. Geometry,
structure, protocol, execution-plan, source-artifact, and fragment-partition
hashes are not separate path layers.

The full target ID remains authoritative. The default display ID is the first
12 hexadecimal characters, prefixed by `target-`; its width is configurable and
recorded. The display ID is never used for equality, reuse, cleanup, or
lineage. If an existing display directory's target manifest has a different
full ID, creation fails with `SHORT_TARGET_DISPLAY_ID_COLLISION`; CMW does not
overwrite or silently lengthen the name.

Each v2 target has `target-manifest.json`. It records the layout version,
display and full target IDs, width, scientific node and operation, system,
source artifact IDs, geometry hash, fragment partition and protocol/method
identities when applicable, execution intent, plan ID, and creation
provenance. Consumers read the manifest and never recover identity from the
short directory name.

Attempt directories retain `attempt_NNN`, retry lineage, canonical/reuse state,
and cleanup-overlay behavior. Purged attempt numbers remain reserved by the
cleanup registry.

## Relative records and compatibility

V2 execution-layout records store paths relative to the scientific leaf and a
non-scientific root hint. Supplying a new root context relocates the record
without changing any scientific ID. V1 records remain readable and are never
silently interpreted as v2.

Generic target and attempt resolution supports native v1, native v2, and
migrated immutable v1 records. A committed migration registry maps each old
full path to its new full path together with the full target ID, attempt ID,
transaction ID, layout versions, and plan hash. It never resolves by a display
prefix. This runtime read path (`resolve_target`, `resolve_attempt`,
`resolve_recorded_layout` and `load_migration_registry`) lives in
`cmw.core.execution_layout`. A campaign without a registry has no migration. A
registry that cannot be read or has an unsupported schema fails closed with
`INVALID_MIGRATION_REGISTRY` instead of hiding migrated paths.

## Migration and filesystem objects

The one-time migration is maintenance code in `cmw.maintenance.layout_migration`,
with its mutable-record patcher in `cmw.maintenance.mutable_metadata`. The CLI
imports it only when `migrate-execution-layout` runs.

`cmw migrate-execution-layout --campaign PATH --from v1 --to v2` is read-only
by default. Its deterministic plan includes target and attempt inventories,
source/destination paths, full/display IDs, collisions, filesystem-entry and
byte counts, mutable references, and a SHA-256 authorization hash.

For mixed historical trees, repeat `--include-root SCIENTIFIC_ROOT` to authorize
only explicit scientific leaves. Out-of-scope targets are recorded as
`HISTORICAL_KEEP_V1`; they are not moved or reinterpreted.

Apply requires all of:

```text
--apply --confirm-plan PLAN_SHA256 --evidence-dir EXTERNAL_DIRECTORY
```

The plan is recomputed before mutation; changed state fails with
`STALE_MIGRATION_PLAN`. The transaction journal advances through `PLANNED`,
`STAGING`, `MOVING`, `METADATA_UPDATING`, `VALIDATING`, and `COMMITTED`.
Interrupted transactions enter `RESUME_PENDING` and can be continued with
`--resume --transaction ID` or reversed with `--rollback --transaction ID`.
Apply and resume run the same steps. Before anything changes, each target must
be either unmoved (source present, destination absent) or already moved (source
absent, destination present), and the migration registry must be readable.
Resume starts again at `STAGING`.
Apply, resume, and rollback hold the campaign lock `.cmw/cleanup.lock`, the
same lock attempt cleanup takes, and fail with `ACTIVE_CAMPAIGN` while another
cleanup or migration holds it. Scientific payload is moved with same-filesystem atomic rename. Cross-filesystem
migration fails closed. Mutable-record recovery uses an explicit strategy; a
JSON filename or a location under `results/` does not by itself make a document
control-plane metadata:

- `FULL_COPY` preserves exact bytes for records at or below the configurable
  `full_copy_max_bytes` limit (1 MiB by default). This is conservatively above
  the observed normal control records (the largest in the motivating migration
  was about 248 kB) while far below payload-bearing watcher state.
- `STRUCTURED_INVERSE_PATCH` handles supported, versioned JSON above that limit.
  Bounded streaming planning records exact JSON pointers for ordinary records,
  or hash-scoped byte/token locators with the field name for enormous indented
  records, plus old/new values, record schema, implementation and patch
  identities, and pre/post hashes. Forward application requires the preimage
  hash; inverse application requires the postimage hash. Both are atomic and
  preserve every unrelated byte; neither is a fuzzy text patch.
- `MIGRATION_OVERLAY_ONLY` is an explicit opt-in for immutable records whose
  consumers already resolve legacy paths through the migration registry. The
  source stays byte-identical and rollback removes the transaction's registry
  entries.
- `BLOCK_UNSAFE_LARGE_RECORD` fails planning before mutation if a large record
  has unsupported structure/schema, ambiguous keys, too many changed fields,
  or when large-record patching is disabled.

The plan hash includes the policy and selected strategies. Each transaction
stores its plan once, as `.cmw/layout-migrations/transactions/ID.plan.json`.
The plan holds each record's strategy, forward mutation and pre/post hashes;
the inverse mutation is the forward mutation reversed. Recovery therefore
accepts only a proven preimage or postimage. After the plan is written, the
journal `ID.json` records only the state, the moved targets, and each record's
backup location and apply/rollback status, so its size does not grow with the
target inventory. Resume, rollback and audit still accept schema-2 journals,
which embedded the plan. Plans and journals in the superseded v1 plan schema
are refused with `UNSUPPORTED_PLAN_SCHEMA`; re-plan them with the current tool.

The limits are operational safety policy, not scientific invariants;
the CLI exposes `--full-copy-max-bytes`,
`--structured-patch-max-changed-fields`,
`--structured-patch-max-line-bytes`,
`--structured-patch-max-backup-bytes`, and `--large-record-policy`.
`--overlay-only-record` requires prior proof that all relevant readers honor the
existing resolver. Compressing a multi-gigabyte payload-bearing document is not
a substitute for this boundary.

After destination validation, the transaction removes empty v1 display-only
parent directories below each scientific leaf. It never removes a non-empty
directory, and rollback recreates the required v1 parents.

Inventory uses `lstat` semantics. Symbolic links are never dereferenced,
hashed, copied, or rewritten; the link entry and exact stored link text are
preserved, including broken or externally targeted links. Hardlinked regular
files retain their inode relationship under rename, and logical and
unique-inode physical bytes are reported separately.

Immutable historical v1 records are not rewritten. Mutable current pointers
are updated transactionally, while old immutable paths resolve through the
migration registry. Scientific output hashes, geometry hashes, target IDs,
attempt IDs, and artifact IDs must remain unchanged.

## Payload-boundary finding

A completed molecular-stacking migration exposed the failure mode behind this
contract. Two roughly 4.99-GB watcher/summary JSON documents were copied in full
even though only 547 path-valued fields in each changed. Their top-level
`systems` values embed parsed and selected excited states, artifact snapshots,
analyses, and execution history: scientific, derived, and execution payload
mixed with a small amount of control state. The summary also duplicated the
watcher's multi-gigabyte `systems` value. Under this policy these direct-reader
records use structured inverse patches; the mere existence of a registry does
not make them overlay-safe.

Repeated full-state embedding and whole-document rewrites remain a separate
watcher-storage concern. Migration is now bounded in the presence of that
smell; this change deliberately does not redesign project-specific persistence.

## Cleanup and LED compatibility

Attempt cleanup discovers v1 and v2 attempts recursively but derives target
identity only from authoritative metadata. Its eligibility, canonical,
reference, and recovery rules continue to use full IDs. Migration does not run
cleanup; a cleanup dry run is a separate acceptance check. Historical attempts
whose stored layout conflicts with their authoritative identity are blocked
individually rather than aborting discovery of the rest of the campaign. A
reference record above the cleanup subsystem's bounded in-memory scan limit
blocks the whole cleanup plan until streaming reference support is available;
it is never skipped as if it contained no references.

Intermolecular LED dimer and frozen-fragment-reference targets use the same v2
materializer path contract. Layout display choices are excluded from execution
plan and scientific target identity, so the three-parent LED assembly and
refinalization contracts are unchanged.

## Operator examples

```bash
cmw migrate-execution-layout --campaign /path/to/campaign --from v1 --to v2 --json
cmw migrate-execution-layout --campaign /path/to/campaign --from v1 --to v2 --full-copy-max-bytes 1048576 --json
cmw migrate-execution-layout --campaign /path/to/campaign --from v1 --to v2 --apply --confirm-plan SHA256 --evidence-dir /external/evidence
cmw migrate-execution-layout --campaign /path/to/campaign --resume --transaction TRANSACTION_ID --evidence-dir /external/evidence
cmw migrate-execution-layout --campaign /path/to/campaign --rollback --transaction TRANSACTION_ID --evidence-dir /external/evidence
```

Run migration only after project-specific process, lock, watcher, queue, and
terminal-state preflight proves a safe boundary.

For the completed HOF stacking migration, representative path changes were:

```text
excited_state/tda/aa/calculation/aa/aa_stack__tda/<full-target-id>/
  -> excited_state/tda/aa/target-800e066a84bb/

excited_state/tda/aa/calculation/<geometry-hash>/orca_to_molden/<full-target-id>/
  -> excited_state/tda/aa/orca_to_molden/target-ece06e04d198/

ground_state/sp/aa/calculation/aa/aa_stack__ground_state_sp/<full-target-id>/
  -> ground_state/sp/aa/target-b466171aa92c/
```

The full identities represented by the abbreviated source placeholders remain
in manifests and the migration registry; those placeholders are explanatory
only and are not accepted by the migration command. A committed transaction
can be inspected without mutation with:

```bash
cmw migrate-execution-layout --campaign /path/to/campaign --audit --transaction TRANSACTION_ID --json
cmw execution-layout-status --layout /path/to/execution-layout.json
cmw execution-layout-status --layout /path/to/execution-layout.json --verbose
cmw cleanup-attempts --campaign /path/to/campaign --superseded-only --json
```
