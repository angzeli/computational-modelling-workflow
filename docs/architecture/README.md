# Computational architecture

For current task routing, use the root [capability map](../../CAPABILITY_MAP.md).
The target architecture below also includes explicitly future work.

The [multi-host nodes delta specification](multi-host-nodes.md) records the
existing `cmw nodes` baseline, approved decisions and phased changes. Its P1
observation code is used by `cmw nodes` and the portal; its cancellation rules are
not wired into runtime commands.

The [scheduler-backed nodes design](scheduler-nodes.md) extends it with a `pbs`
node kind for a PBS Pro cluster (issue #81). Phases 1 and 2 are implemented and
were checked live in a sandbox; later phases are in progress. The design's status
line and phase table are the current record.

The [cutover runbook](../operations/cutover-runbook.md) consolidates deployment
ordering, qualification, rollback and the MacBook sandbox rehearsal. The Mini
cutover took place on 15 November 2026, as the closing note of
[issue #23](https://github.com/angzeli/computational-modelling-workflow/issues/23) records.

Worker-death recovery (durable completion) is not implemented. Its
[archived proposal](https://github.com/angzeli/computational-modelling-workflow/blob/a281651/docs/architecture/durable-completion-proposal.md)
was closed as not planned in [issue #23](https://github.com/angzeli/computational-modelling-workflow/issues/23) after the cutover. The supported
route for an attempt whose recorded execution is gone is
[`cmw jobs retire`](../cmw-jobs-retirement.md).

This document describes the architecture the repository implements
progressively. The first reusable molecular foundation now exists; other
branches in the diagrams remain targets rather than implementation claims.

> The website describes the broader computational architecture; the Python and
> shell layers implement only the explicitly documented reusable milestones.

## Implemented molecular stack

The current package implements an OPT / optional FREQ / optional SP workflow
for ORCA and a reusable directed-acyclic workflow graph for
calculation, aggregation, and derived-result nodes. Shell owns executable discovery, environment handling,
process launch, descriptors, signals, temporary directories, traps, cleanup,
and sequential calls into Python. Python owns XYZ and ORCA parsing, validation,
scientific targets, execution attempts, provenance, artifacts, geometry
lineage, locks, reuse decisions, plans, and structured results.

The validated ORCA result is also an explicit downstream source contract. A
shell-owned Multiwfn runtime launches three independent analyses while Python
owns source identity, operation semantics, cube parsing, paired-grid checks,
fragment validation, target/attempt provenance, and reuse:

```text
validated ORCA result
        │
        ▼
compatible recorded wavefunction
        │
        ├──────────────┬─────────────────┐
        ▼              ▼                 ▼
  HOMO/LUMO          density + ESP      IGMH
     cubes             cubes            cubes
        └──────────────┴─────────────────┘
                       │
                       ▼
          validated provenance-rich artifacts
```

IGMH additionally requires an explicit two-fragment complete partition and an
explicit grid configuration. These analyses are downstream siblings, not new
`opt+freq+sp` mode combinations.

Process health is operational evidence only and cannot certify scientific
completion. ORCA execution and scientific status remain separate. Target
identity represents scientific intent; attempt identity represents the
resources and executable used for one realization. Reuse fails closed unless
target identity, scientific validity, and artifact integrity all agree.
Provably superseded attempts can be compacted or purged through the
[crash-safe attempt cleanup contract](attempt-cleanup.md); cleanup is an
operational overlay and never changes scientific identity.
Optional named runtime allocations follow the separate
[execution resource profile contract](execution-resource-profiles.md); profile
changes are execution provenance and do not alter scientific or artifact
identity.

See the focused boundary documents in this directory and the
[workflow guide](../molecular/orca-opt-freq-sp.md). Composite graphs, typed
artifacts, and method-aware validation are described in the
[composite workflow engine guide](composite-workflow-engine.md). The
molecule-agnostic
[vertical stacking workflow](vertical-stacking-workflow.md) composes explicit
periodic registry extraction, deterministic dimer assembly, hierarchical
relaxation, TDDFT/TDA planning, and Multiwfn hole/electron analysis through
those same contracts.
Domain-specific translation remains outside the core graph and belongs in the
project that uses it, composing these generic graph and artifact contracts.
Program-specific analysis adapters remain molecule agnostic. The
[Multiwfn analysis layer](../molecular/multiwfn-cubes.md) maps validated
wavefunction or density inputs through deterministic command and output
contracts to typed analysis artifacts, including density-to-IGMH lineage.

## Implemented periodic preparation

The periodic branch currently implements ordered, fully occupied CIF import,
an immutable cell/atom model, POSCAR publication, local POTCAR selection, and
explicit static/fixed-cell VASP input preparation. Gemmi parses core CIF 1.1;
the importer expands validated symmetry in the represented cell, records source
and expanded-site identities, and uses ASE to write POSCAR. Molecular embedding
shares stable species grouping but retains its separate cell-construction policy.

Only requested inputs are published at the input destination. Import metadata,
site mappings and full-bundle preparation provenance live in separate Scratch
records through the shared no-clobber publication contract. A supplied import
record can establish exact-byte structure lineage in later VASP preparation.
This layer performs no engine execution, Jobs admission or scientific-result
acceptance. See [CIF import](../structure/cif-import.md),
[periodic geometry](../structure/periodic-model.md), and
[VASP preparation](../periodic/vasp-preparation.md).

Separate [VASP result evidence and finalization](../periodic/vasp-result-evidence.md)
now reads bounded native static/fixed-cell output, applies an explicit policy,
and binds selected energies or a periodic relaxation endpoint through the shared
typed-artifact finalizer. Retrospective source declarations and supplied native
Jobs completion evidence are required for finalization; input preparation itself
still performs no result acceptance. Only a new Scratch `finalization.json` is
published. Source revalidation before publication and reuse does not create an
atomic cross-file snapshot or an authenticated pre-run receipt. Native VASP
execution and general result analysis remain outside this adapter.

Two imported periodic structures are suitable explicit inputs to a future
interface-construction operation. That operation remains unimplemented; its
required scientific choices are documented in the
[future interface handoff](../structure/cif-import.md#future-interface-construction-handoff).

## Domain branches

Finite and molecular systems follow this target path:

```text
finite / molecular systems
        │
        ├── structural definition
        └── shared structure modelling
                     │
                     ▼
                    ASE
                     │
              structure validation
                     │
                     ▼
                   ORCA
                     │
       validated ORCA result + Multiwfn
                     │
                     ▼
         validated molecular result ──┐
                                      │
                                      ▼
                            common Python analysis
                                      │
                                      ▼
                             scientific outputs
```

Periodic and materials systems follow a distinct target path:

```text
periodic / materials systems
        │
        ├── crystallographic evidence
        └── shared structure modelling
                     │
              Gemmi + ASE today
             broader tools later
                     │
              structure validation
                     │
                     ▼
                   VASP
                     │
          periodic analysis stack
                     │
                     ▼
          validated periodic result ──┘
                                      │
                                      ▼
                            common Python analysis
                                      │
                                      ▼
                             scientific outputs
```

The branches should share configuration, environment handling, execution,
provenance, status, monitoring, validation, resource management, testing,
automated QA, data management, and reproducibility concepts where appropriate.
A process that exits successfully is not necessarily scientifically valid, and
results are comparable only when their methods and provenance support the
comparison.

## Package decomposition

The implemented core, structure, ORCA, Multiwfn runtime, and downstream
workflow directories establish the molecular decomposition. Periodic preparation
and bounded policy-based result finalization also exist; native periodic execution,
interface construction and general analysis remain future scope:

```text
cmw
├── core
├── structure
├── molecular
│   ├── orca
│   ├── multiwfn
│   └── stacking
├── periodic
│   ├── vasp
│   └── pymatgen       (future; not installed or implemented)
└── analysis
```

These are conceptual boundaries, not directories to create pre-emptively. A
module should be introduced only when a demonstrated workflow supplies a real,
reusable implementation and a meaningful behavioral contract.

Molecular and periodic workflows should converge on shared validation,
provenance, status, and analysis concepts where scientifically justified. They
should not be forced into artificial symmetry: ORCA and VASP have different
inputs, execution models, outputs, and domain-specific validation requirements.

Reusable code belongs under `src/cmw/`; the website belongs under
`docs/website/`; and architecture documentation belongs under
`docs/architecture/`. Molecule- or material-specific assumptions, private
research data, machine-specific paths, licensed software, and unpublished
results remain outside this public package unless they are demonstrably generic
and legally distributable.
