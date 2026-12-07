# Multiwfn cube workflows

The existing workflows also have a reviewed first-class **Multiwfn** Jobs route
with explicit runtime evidence, held submission and automatic observation; see
[Multiwfn in Jobs](multiwfn-jobs.md). The direct checkout workflow below remains
available with its existing preparation and runtime-probe semantics.

CMW provides shell-first downstream workflows for validated molecular results.
These analyses are siblings of one another: FMO does not precede ESP, and
neither is added to the ORCA `opt+freq+sp` mode string.

The reusable layer has three explicit contracts:

- `MultiwfnCommandSpec` records the executable/source argument vector, stdin
  file, working directory, environment contract, declared outputs, and runtime
  provenance;
- `MultiwfnOutputSpec` maps semantic output roles to known raw Multiwfn paths
  and caller-selected public paths; and
- the analysis workflow maps a validated wavefunction or density source to a
  typed CMW artifact. IGMH requires a validated `DensityArtifact` and produces
  an `IGMHArtifact`.

The shell remains responsible for the child process, descriptors, signals,
temporary runtime alias, and cleanup. Python owns command validation, menu
generation, output discovery, scientific cube validation, artifact identity,
and provenance.

## Validated source contract

`--source` identifies a version-1 CMW ORCA result manifest. The manifest must:

- be reusable, with successful execution and `VALID` scientific status;
- record intact `wavefunction` and `geometry` artifacts;
- have a target geometry identity equal to the strict XYZ geometry artifact;
- record `wavefunction_semantics.spin_mode`; and
- record an explicit Multiwfn-compatible format (`molden`, `mwfn`, `wfn`,
  `wfx`, `fch`, or `fchk`); and
- for FMO, record positive, contiguous, one-based `homo_index` and
  `lumo_index` values.

The preferred source is a finalized CMW ORCA result whose explicit artifacts
were recorded at ORCA finalization. Workflows never select the first file with
a convenient suffix. A standalone wavefunction with no validated result and
geometry lineage is intentionally rejected in this milestone.

An ORCA `.gbw` file is not guessed to be directly compatible. If conversion is
needed, the converted wavefunction must be an explicit, hash-recorded source
artifact; CMW will not run an unrecorded conversion behind the user's back.

The generic ORCA-to-Molden conversion finalizer derives restricted HOMO/LUMO
identity from the finalized ORCA output's occupation table. It requires normal
termination, unambiguous SCF convergence, a strict `2.0 -> 0.0` occupation
boundary, and monotonically ordered orbital rows. ORCA's printed orbital label
is retained as `source_index`, while the downstream Multiwfn contract records
the orbital's one-based ordinal as `index`, `homo_index`, and `lumo_index`.
CMW then cross-validates both frontier ordinals, occupations, and energies
against the generated Molden `[MO]` records before finalizing the converted
wavefunction.

The resulting `WavefunctionArtifact` records the source result, attempt,
scientific-artifact parent when available, ORCA output hash, GBW hash,
converter hash, geometry identity, typed frontier records, and the
`orca_molden_frontier_v1` semantic contract. These inputs are also part of the
conversion target/reuse contract, so a changed ORCA result cannot silently
reuse frontier metadata from an earlier conversion.

For the supported FMO subset, `spin_mode` must be `restricted`, multiplicity
must be one, `orbital_indexing` must be `one_based`, and the LUMO must be the
first unoccupied orbital immediately after the HOMO. Unrestricted and
open-shell conversions retain their spin provenance but deliberately omit a
flat frontier pair; FMO fails clearly because alpha and beta frontiers are not
silently collapsed. Version-1 legacy source manifests with positive flat
frontier indices and no `orbital_indexing` field remain readable as one-based,
but newly converted ORCA results always carry the explicit typed contract.

## Runtime

Set an explicit absolute `PYTHON_BIN` for the shell workflows, for example
`export PYTHON_BIN=/absolute/environment/bin/python`. Python is never selected
through `PATH`; retain a virtual environment's executable symlink path. See the
[installed-runner contract](multiwfn-jobs.md#installed-runners).

Executable precedence is explicit option, Python configuration, `MULTIWFN_EXE`,
then an unambiguous `Multiwfn`/`multiwfn` on `PATH`. The automated menu profile
is currently supported for the demonstrably tested 3.8.x series; unknown or
other versions fail before a scientific launch.

Thread precedence is explicit option, `MULTIWFN_NTHREADS`, Python workflow
configuration, then the public default of 8. Contradictory supplied values fail
instead of being silently reconciled. For example:

```sh
MULTIWFN_NTHREADS=4 \
./scripts/workflows/generate_esp_cubes.sh \
  --source /path/to/validated-result.json \
  --output /path/to/analyses \
  --grid-spacing-bohr 0.20
```

CMW derives a read-only attempt-local `settings.ini`, records the source and
effective hashes, and never edits installation settings. Unique short aliases
under `TMPDIR` expose both `Multiwfnpath` and the validated wavefunction source
only for the child lifetime because recent Multiwfn builds may truncate long
configuration or input paths. The original absolute source remains the
provenance identity; the temporary alias is only an execution detail and is
removed when the child exits. Executable hash, version, settings, requested
threads, and process-health samples are execution provenance, not scientific
target identity.

The first caught INT or TERM selects the signal forwarded to an active, verified
direct child and the wrapper's interrupt status (130 for INT, 143 for TERM).
Later signals do not override that choice, trigger another forward, or shorten
the grace period. The wrapper allows about two seconds for cooperation, then
sends KILL to a still-verified child and waits for bounded drainage. Confirmed
termination removes the aliases. If a job-table query fails or termination
cannot be verified, the wrapper returns 75 and reports the aliases it retained.
Jobs wrapping adds its own process-group completion check; wrapper exit alone
does not release a Jobs commitment or establish scientific validity.

An optional generic execution profile may supply `nthreads` through the same
runtime path. Its declared total memory is recorded in runtime provenance, but
CMW does not translate it into a fictitious Multiwfn memory keyword. An
explicit thread override that contradicts the selected profile fails closed.

Health sampling follows the owned process tree and selected output files.
`POSSIBLY_STALLED` and low observed core use are advisory diagnostics; neither
changes cube validity nor terminates a process.

## HOMO and LUMO cubes

Inspect a run without creating output:

```sh
./scripts/workflows/generate_homo_lumo_cubes.sh \
  --source /path/to/validated-result.json \
  --output /path/to/analyses \
  --grid-spacing-bohr 0.20 \
  --plan
```

Execution produces `homo.cube`, `lumo.cube`, an immutable attempt record, and a
target-level `result.json`. Each cube must have a complete header and scalar
payload and must reproduce the ordered source atoms and coordinates. The two
cubes must share dimensions, origin, axes, and geometry. Target identity
includes the source wavefunction hash, the explicit frontier indices, the
operation profile, and grid spacing.

## Density and ESP cubes

```sh
./scripts/workflows/generate_esp_cubes.sh \
  --source /path/to/validated-result.json \
  --output /path/to/analyses \
  --grid-spacing-bohr 0.20 \
  --plan
```

Execution produces `density.cube` and `esp.cube` as one paired scientific
product. Both cubes are validated independently and then compared for exact
dimensions and explicitly tolerant floating-point origin, axis, and atomic
geometry agreement. Visualization isovalues are not cube-generation defaults.

### Explicit common grid

To put several systems on one shared grid, add an explicit box:

```sh
./scripts/workflows/generate_esp_cubes.sh \
  --source /path/to/validated-result.json \
  --output /path/to/analyses \
  --grid-spacing-bohr 0.25 \
  --grid-origin-bohr -12 -12 -10 \
  --grid-dimensions 97 97 81 \
  --plan
```

- The grid is axis-aligned and isotropic, all in bohr. Origin and spacing
  must be finite, the spacing positive, and each dimension an integer ≥ 2. The
  far corner is `origin + (dimensions - 1) × spacing`.
- The grid keys enter the target identity only when they're given. Existing
  spacing-only targets keep their IDs and results.
- `--plan` refuses a box that leaves any nucleus outside it. It reports
  `explicit_grid` with the margin at each face (`x-` … `z+`, bohr), the
  estimated size of the cube pair and the free disk space, and refuses when the
  free space is smaller than that estimate.
- Each exported cube must match the requested origin, spacing and dimensions
  (raw bohr header values, within Multiwfn's six-decimal printed precision), as
  well as its partner. CMW never resamples. A mismatch fails the attempt, and
  reuse applies the same check.
- The menu (grid option 5) is confirmed only for Multiwfn **2026.7.15**. Other
  versions refuse explicit grids as not natively qualified; spacing-only runs
  are unchanged.
- Explicit grids are ESP-only. FMO refuses them, and managed Jobs ESP
  submission refuses them too; use this direct workflow.

### Advisory density diagnostics

After each ESP run, and on reuse, the workflow evaluates the density cube in one
streaming pass and writes `density-diagnostics.json` next to `result.json`. It
reports:

- minimum and maximum density;
- the maximum density in the outer two grid layers, by face (`x-` … `z+`), and
  which face is highest;
- whether the reference isosurface (default 0.001 e/bohr³,
  `--diagnostic-isovalue`) reaches the outermost layer, and on which faces;
- the trapezoidal integral and the box volume (bohr³);
- the discrepancy between that integral and the wavefunction electron count
  Multiwfn printed in `multiwfn.log` (`Total/Alpha/Beta electrons`), never the
  nuclear charges (ECPs).

The diagnostics are advisory: the workflow prints a one-line `[DIAGNOSTICS]`
summary to stderr and keeps stdout as the result JSON. Optional gates make
them binding: `--max-boundary-density V` and `--max-electron-discrepancy V`
(absolute, electrons). A failed gate exits **3**. A requested gate whose
evidence is missing (no electron count in the log) fails closed. Malformed,
truncated, non-finite or mismatched cubes are hard failures, and so is a cube
whose hash differs from the recorded result.

The policy sits outside the target identity and the result record, so changing
thresholds re-evaluates without rerunning Multiwfn. Existing results can be
diagnosed directly:

```sh
cmw workflows downstream diagnose \
  --result /path/to/analyses/esp/<target-id>/result.json \
  --max-boundary-density 1e-4 --max-electron-discrepancy 0.05
```

`python -m cmw.molecular.workflows.downstream_cli diagnose …` remains the
equivalent module form used by the runner scripts.

The integral mostly reflects grid resolution near nuclear cusps, not box
coverage. Boundary density and the plan's face margins are the coverage
signals. These diagnostics establish sanity, not grid convergence.

## Reuse and layout

Results are stored under `<output>/<operation>/<target-id>/`. Attempts are
append-only children of that target directory. Reuse requires the same source
wavefunction hash and scientific configuration plus structurally valid cube
files whose sizes and hashes still match. Changing a grid, frontier identity,
or source wavefunction creates a sibling target; older artifacts are retained.

## Interfragment IGMH

IGMH is an independent downstream analysis. CMW does not select structures,
rank candidates, infer fragments, or interpret interactions. Its public
contract accepts one validated compatible wavefunction, one explicit fragment
file, and one explicit IGMH configuration:

```sh
MULTIWFN_NTHREADS=4 \
./scripts/workflows/generate_igmh_cubes.sh \
  --source /path/to/validated-result.json \
  --fragments /path/to/fragments.json \
  --config /path/to/igmh.json \
  --output /path/to/analyses \
  --plan
```

Fragment configuration schema 1 uses public **one-based** atom indices (the
same convention forwarded to the supported Multiwfn profile). Exactly two
non-empty fragments, `A` and `B`, are required. Overlap is prohibited and the
two fragments must form a complete partition of the ordered source atoms:

```json
{
  "schema_version": 1,
  "indexing": "one_based",
  "allow_overlap": false,
  "require_complete_partition": true,
  "fragments": {"A": [1], "B": [2, 3]}
}
```

The IGMH configuration separately records its scientific profile, mandatory
grid spacing, cube-generation intent, visualization metadata, and optional
output mapping. No project-derived spacing is used as a default:

```json
{
  "schema_version": 1,
  "profile": "interfragment",
  "grid_spacing_bohr": 0.20,
  "cube_generation": true,
  "outputs": [
    {
      "role": "delta_g_inter_cube",
      "raw_path": "dg_inter.cub",
      "output_path": "cubes/interaction-field.cube"
    },
    {
      "role": "sign_lambda2_rho_cube",
      "raw_path": "sl2r.cub",
      "output_path": "cubes/signed-density.cube"
    },
    {
      "role": "delta_g_intra_cube",
      "raw_path": "dg_intra.cub",
      "output_path": "cubes/intrafragment-field.cube",
      "required": false
    }
  ],
  "visualization": {
    "format": "cube",
    "recommended_isovalue": 0.01
  }
}
```

The backward-compatible output contract uses `dg_inter.cub` (interfragment
delta-g) plus `sl2r.cub` (sign(lambda2)rho), but these are defaults rather than
public-path assumptions. Each role declares the raw file expected from the
supported Multiwfn profile and a safe relative public path. Additional outputs
such as an intrafragment field may be declared as required or optional. Every
discovered cube must be structurally complete, match the source geometry, and
share a compatible grid. Missing required roles are reported together as
`MISSING_REQUIRED_OUTPUT` rather than being inferred from directory contents.

Source wavefunction, source geometry, fragments, grid, requested output roles,
and operation profile enter target identity. Visualization metadata is retained
in artifact provenance and does not alter scientific artifact identity.
Executable/version/hash, threads, run-local settings, timestamps, menu-input
hash, and health evidence describe the attempt.

During a long run, CMW repeatedly samples the owned process tree and the
Multiwfn log. Advisory states, including `POSSIBLY_STALLED`, never terminate the
job and never substitute for post-run cube validation. Reuse requires the exact
source/fragment/grid target and both intact validated cubes.

Successful IGMH results contain the parent `DensityArtifact`, generating
program and Multiwfn version, complete analysis protocol, source/menu/command
input locations, discovered output locations, immutable attempt metadata,
validation checks, and visualization metadata. No PDI, HOF, ORR, or other
molecule-specific selection logic is present in this layer.
