# Computational Modelling Workflow

A public, reusable, stage-aligned computational modelling architecture spanning
finite molecular systems and periodic materials systems. The project is intended
to turn proven research workflows into inspectable Python infrastructure without
erasing the scientific differences between molecular and periodic modelling.

Find an existing workflow or API: [CAPABILITY_MAP.md](CAPABILITY_MAP.md).

## Current status

This repository currently contains:

- the existing static website that visualises the computational architecture;
- an installable `cmw` Python package with safe YAML loading for domain adapters;
- advisory process-tree health monitoring;
- strict XYZ parsing and stable geometry identity;
- ASE-based molecular XYZ-to-POSCAR conversion with deterministic species
  grouping, atom mapping, vacuum validation, and provenance;
- ordered, fully occupied CIF import with represented-cell preservation,
  explicit symmetry expansion, immutable periodic geometry and site lineage;
- local VASP POTCAR assembly, variant discovery, and species-order checking
  with explicit per-element overrides and no supplied licensed datasets;
- bounded static/fixed-cell VASP preparation with exact four-file inputs,
  Scratch-only preparation records, and read-only input-bundle checks;
- bounded VASP output evidence, explicit acceptance policies, and retrospective
  energy/periodic-structure finalization into verified Scratch records;
- factual ORCA output parsing with separate OPT/FREQ/SP/TDDFT validation;
- versioned targets, attempts, artifacts, lineage, local locks, and fail-closed
  reuse;
- [ExecutionLayout v2](docs/execution-layout-v2.md), which keeps full scientific
  identities in authoritative manifests while paths use one short opaque target
  display layer, with transactional v1 migration and registry-backed resolution;
- deterministic, dry-run-first cleanup of provably superseded attempts with
  bounded provenance tombstones, explicit purge confirmation, and crash-safe
  recovery;
- a system-agnostic calculation/aggregation/derived-result workflow graph with
  typed scientific artifact contracts;
- optional method-aware ORCA protocol validation for method, basis, PNO, LED,
  fragment, SCF, optimization, and frequency evidence;
- ORCA 6.1.1 fixed-geometry intermolecular LED with exact ghost-basis fragment
  references, six-component numerical reconstruction, typed finalization, and
  hash-validated reuse;
- shell-owned ORCA execution;
- a configurable, resumable `opt`, `opt+sp`, `opt+freq`, or `opt+freq+sp`
  molecular workflow with synthetic integration tests;
- a reusable Multiwfn 3.8.x runtime with immutable run-local settings,
  eight-thread default, executable provenance, and advisory process health;
- independent, source-aware HOMO/LUMO, density/ESP, and interfragment IGMH cube
  workflows with structural validation, grid compatibility, and fail-closed
  reuse, plus deterministic command/output contracts and typed
  density-to-IGMH artifact lineage; and
- a molecule-agnostic vertical stacking framework for explicit periodic
  registry extraction, deterministic dimer assembly, constrained/full
  relaxation planning, TDDFT/TDA and NTO artifacts, and Multiwfn-style
  hole/electron analysis.

It does **not** redistribute Multiwfn or contain dimer-selection science,
catalytic pathways, pymatgen, VASP execution, cluster scheduler execution,
cluster locking, or generic retry ladders.

## Architectural scope

The molecular branch proceeds from chemical identity and finite structures
through shared structure modelling, validation, ORCA, and ORCA/Multiwfn
post-processing. The periodic branch proceeds from crystallographic evidence
through shared structure modelling, validation, VASP, and periodic analysis.
Both branches should converge on common provenance, validation concepts,
analysis, plotting, and reporting where that convergence is scientifically
meaningful.

Long-term development may extend the implemented molecular foundation toward
shared structure modelling, additional molecular analysis, periodic workflows,
and common reporting where scientifically justified. See
[`docs/architecture/README.md`](docs/architecture/README.md) for the target
architecture. The workflow website preserves the more detailed visual reference
and current method strategy.

The composite graph, typed artifact, compatibility, and protocol-validation
contracts are documented in
[`docs/architecture/composite-workflow-engine.md`](docs/architecture/composite-workflow-engine.md).
The reusable stacking contracts and artifact lineage are documented in
[`docs/architecture/vertical-stacking-workflow.md`](docs/architecture/vertical-stacking-workflow.md).
The generic cleanup eligibility, plan-hash, transaction, registry, and purge
contracts are documented in
[`docs/architecture/attempt-cleanup.md`](docs/architecture/attempt-cleanup.md).

## Repository layout

```text
.
├── .github/
│   ├── ISSUE_TEMPLATE/
│   ├── PULL_REQUEST_TEMPLATE.md
│   └── workflows/           # pages.yml, python-package.yml
├── docs/
│   ├── *.md                 # Jobs, nodes, doctor, layout and other guides
│   ├── architecture/        # contracts and specifications
│   ├── design/
│   ├── development/
│   ├── evaluations/
│   ├── molecular/
│   ├── operations/
│   ├── periodic/
│   ├── records/             # dated work records, not contracts
│   ├── structure/
│   └── website/
├── examples/molecular/orca/
├── schemas/                 # native job-manifest JSON Schemas
├── scripts/
│   ├── ci/
│   ├── multiwfn/
│   ├── orca/
│   ├── workflows/
│   ├── cmw                  # installed console launcher
│   └── runtime_python.sh    # shared shell helpers for the runners
├── src/
│   └── cmw/
│       ├── cli.py           # the cmw front door
│       ├── analysis/
│       ├── core/
│       ├── doctor/
│       ├── jobs/
│       ├── maintenance/     # one-time execution-layout migration
│       ├── molecular/       # orca/, multiwfn/, stacking/, workflows/
│       ├── nodes/
│       ├── periodic/vasp/
│       ├── progress/
│       └── structure/
├── tests/                   # mirrors src/, plus campaign/, fixtures/,
│                            # runtime/ and workflows/
├── .gitignore
├── AGENTS.md
├── CAPABILITY_MAP.md
├── LICENSE
├── README.md
├── pyproject.toml
└── uv.lock
```

The installed `cmw` command and `python -m cmw` are one front door. It runs
`cmw jobs`, `nodes`, `vasp`, `structure`, `doctor` and the layout and cleanup
commands, and forwards `cmw orca|multiwfn|workflows|scratch|storage …` and
`cmw structure xyz-to-poscar` unchanged to the module bridges. The bridges'
`python -m` forms, such as `python -m cmw.molecular.orca.cli`, stay supported
for runner scripts and recorded job argv. The
[capability map](CAPABILITY_MAP.md) lists the entry point for each task.

## Development philosophy

- Extract abstractions from demonstrated workflows instead of designing an
  empty framework in advance.
- Keep execution success separate from scientific validity.
- Treat provenance, methodological comparability, and reproducibility as
  first-class requirements.
- Align molecular and periodic stages where concepts are genuinely shared;
  preserve backend-specific behavior where they differ.
- Prefer deterministic, offline tests and scientifically meaningful validation
  over expensive routine calculations.

## Molecular workflow

The distribution is `computational-modelling-workflow`; its import namespace is
`cmw`. Version `0.1.0` remains a pre-alpha API. ASE provides structure I/O and
PyYAML is used with `safe_load` for explicit adapter configuration. ASE and Gemmi
are the optional `structure` extra: structure import and embedding, and VASP result
inspection, finalization, review, studies and successors need it. ORCA, Multiwfn,
VASP preparation and progress, and the Jobs commands do not.
Inspect a public synthetic example without launching ORCA. Shell entrypoints
need an explicit absolute `PYTHON_BIN`; they never pick an interpreter from
`PATH`. Use the environment's own `bin/python` path (inside the environment,
`python -c 'import sys; print(sys.executable)'` prints it):

```sh
PYTHON_BIN=/absolute/environment/bin/python ./examples/molecular/orca/opt_freq_sp/run.sh --plan
```

The four modes, JSON configuration, override precedence, validation policy,
geometry lineage, and resume behavior are documented in
[`docs/molecular/orca-opt-freq-sp.md`](docs/molecular/orca-opt-freq-sp.md).
Shell owns operational orchestration; Python owns scientific semantics and
structured state.

The generic three-calculation intermolecular LED contract, numerical equations,
ORCA 6.1.1 grammar boundary, and refinalization/reuse behavior are documented in
[`docs/molecular/orca-intermolecular-led.md`](docs/molecular/orca-intermolecular-led.md).

Molecular XYZ files can be converted to centered orthorhombic or cubic VASP
POSCAR cells with charge-aware automatic cell selection, per-face vacuum,
deterministic species grouping, read-back validation, atom-index mapping, and
conversion provenance. See
[`docs/structure/xyz-to-poscar.md`](docs/structure/xyz-to-poscar.md).

`cmw vasp potcar build` assembles local licensed potentials in POSCAR species
order, defaulting to each element's suffix-free directory. Use repeated
`--pot ELEMENT=VARIANT` for one-off overrides and `--potcar-root PATH` or
`CMW_VASP_POTCAR_ROOT` for the local library. `cmw vasp potcar list ELEMENT`
discovers variants; `cmw vasp potcar check` checks dataset identities and order.
See the [POTCAR guide](docs/periodic/vasp-potcar.md) for paths and overwrite safety.

`cmw vasp prepare` renders explicit static or fixed-cell relaxation inputs from a
caller-owned profile while preserving prepared POSCAR bytes. Its input directory
contains only INCAR, KPOINTS, POSCAR and POTCAR; `preparation.json` lives only in
explicit Scratch. `cmw vasp check-inputs` checks inputs without sidecars or writes.
See the [preparation guide](docs/periodic/vasp-preparation.md) for synthetic installed
examples, required context, runtime distinctions and publication limits.
`cmw vasp inspect-result` separates native facts from a caller-selected policy.
`cmw vasp finalize-result` additionally requires explicit retrospective input and
saved Jobs binding, then publishes only `finalization.json` in Scratch.
`cmw vasp verify-result-record` rechecks its required sources before reuse. See
the [bounded result contract](docs/periodic/vasp-result-evidence.md) for supported
modes, policy/specification examples and the synthetic demonstration.
`cmw structure embed-molecule` provides separate molecular embedding with its
mapping in Scratch; legacy converter publication remains available.

`cmw structure import-cif` imports one ordered, fully occupied CIF block through
Gemmi and writes POSCAR through ASE. It preserves the represented cell and records
source-site, symmetry-expansion and POSCAR ordering separately. Only POSCAR is
published at the selected input location; the import record is stored in Scratch
and can establish exact-byte lineage for `cmw vasp prepare`. See the
[CIF import guide](docs/structure/cif-import.md) and
[immutable periodic model](docs/structure/periodic-model.md). Slab construction,
lattice matching, strain and interface assembly require separate scientific
choices and are not implemented by this import command.

Validated ORCA results can be consumed independently by the downstream FMO,
ESP, and IGMH shell interfaces. Their source contract, explicit grid/fragment
configuration, runtime behavior, cube validation, and plan examples are
documented in
[`docs/molecular/multiwfn-cubes.md`](docs/molecular/multiwfn-cubes.md).

Prepared local commands run through `cmw jobs`, with a persistent queue, detached
controller and optional terminal console. Sequential is the default; opt-in
Bounded Sharing permits one Primary plus at most one Auxiliary. Resource requests,
commitments and observed usage are distinct, and declarations are not enforced
as hard OS limits. Telemetry can veto admission, but never certifies completion
or releases commitments when usage is low. External BUSY remains BUSY even when
explicit sharing consent permits bounded coexistence. See
[`docs/cmw-jobs.md`](docs/cmw-jobs.md) for installation, controls, ownership
limits and a safe synthetic demo.

Development checks use synthetic engines and require no ORCA, VASP or Multiwfn
installation. Include the optional console and structure dependencies for the tests:

```sh
python3 -m pip install -e '.[jobs,structure]'
python3 -m unittest discover -s tests
```

## Tested support

Python 3.11 or newer is required. The qualification matrix is Python 3.11 on
Ubuntu 24.04 x64 and Python 3.14 on macOS 15 Apple Silicon; Python 3.12–3.13
are not qualified. The [Python/package CI](.github/workflows/python-package.yml)
uses [fast, merge and full tiers](docs/development/ci-tiers.md). PR pushes run
Ubuntu's full suite and core wheel (without the `jobs` and `structure` extras);
ready PRs also run macOS. Critical paths add
the full fault matrix on both platforms, and packaging changes add every install
mode. Prose/site-only PRs run lint, publication hygiene and documentation checks.
Nightly runs and every main push execute the complete set on both platforms.
Deployment candidates require a successful full nightly or main run at their
exact commit. Local acceptance also covers Python 3.14.3 on macOS 26.3
Apple Silicon. Other OS/architecture combinations have not been qualified in
this campaign. macOS Apple Silicon remains the primary
Jobs acceptance platform; Linux evidence covers these synthetic checks. Windows
Jobs execution is unsupported. These checks do not validate real scientific engines.

The wheel supplies the Python package and its runtime assets. Scientific shell
workflows also require the repository `scripts/` tree from a checkout or extracted
sdist, plus separately installed engines. Use an exact tested commit when trying
this `0.1.0` Pre-Alpha package; formal release remains a separate gate. See the
[Jobs support and ownership boundaries](docs/cmw-jobs.md).

## Website

The static HTML/CSS/JavaScript source lives in `docs/website/` and has no build
step or external dependency. Preview it locally with:

```sh
python3 -m http.server --directory docs/website 8000
```

Then visit `http://localhost:8000`. GitHub Pages deployment is defined by
`.github/workflows/pages.yml`, which publishes `docs/website/` directly.

## License

This project is licensed under the MIT License. See `LICENSE` for details.

## Author

**Angze Li**

Computational chemistry and materials modelling.
