# Summarizing finalized ORCA stages

`cmw orca summarize ROOT [--csv NEW_FILE]` lists every finalized ORCA stage
record (`job.json`) under an absolute directory and prints one JSON document. It
covers the flat Jobs layout and workflow attempts alike, and it is read-only:
nothing is written except the optional CSV, which must be a new absolute file.

```sh
cmw orca summarize /absolute/project/runs --csv /absolute/reports/orca-summary.csv
```

## What each row reports

| Column | Source |
| --- | --- |
| `record`, `stage_type`, `target_id`, `attempt_id` | the stage record |
| `execution_status`, `scientific_status`, `reusable` | the verdicts recorded at finalization; never re-judged |
| `final_energy_hartree`, `imaginary_frequency_count` | the evidence stored in the record |
| `output_status` | `VERIFIED` when the recorded output still matches its size and SHA-256; otherwise `CHANGED`, `MISSING`, `UNRECORDED`, or `UNRESOLVED` when the record's layout cannot be resolved. Outputs are located as reuse checking locates them, including attempts moved by layout migration |
| `thermochemistry_status` and the thermochemistry columns | ORCA's printed `THERMOCHEMISTRY AT` block, read only from a `VERIFIED` output |
| `homo_lumo_gap_ev`, `gap_status` | the restricted frontier orbitals of a `VERIFIED` output |

## Thermochemistry exactly as printed

Values are ORCA's printed tokens in ORCA's units (`Eh`, `K`, `atm`): electronic
energy, zero-point energy, total thermal energy and correction, enthalpy
correction, total enthalpy, entropy term and correction, final Gibbs free energy
and `G-E(el)`. ORCA's own model choices are reported, not assumed: `quasi_rrho`,
`cutoff_frequency_cm1` and the `symmetry_number` it used. Nothing is defaulted,
recomputed or converted.

`thermochemistry_status` is:

- `COMPLETE`: one block with every required field (temperature, pressure,
  electronic energy, zero-point energy, total enthalpy, final Gibbs free energy).
- `INCOMPLETE`: one block with a required field missing, or a value ORCA printed
  twice with different tokens; that value is left empty.
- `MULTIPLE`: more than one block (for example several temperatures). Choosing
  one is a scientific decision, so the columns stay empty.
- `NONE`: no block; `NOT_READ`: the output was not verified.

## HOMO/LUMO gap

The gap is the LUMO minus HOMO energy in eV from ORCA's printed orbital energies,
using the existing restricted frontier parser. Unrestricted, partially occupied,
unconverged or abnormally terminated outputs report `UNAVAILABLE` with the
reason. Outputs above 64 MiB report `OUTPUT_TOO_LARGE`, because the gap needs the
whole output text.

## Bounds

At most 4096 records are read per call; larger trees fail with an instruction to
summarize a narrower directory. Records above 4 MiB, records that cannot be read (for example, permission denied) and other
`job.json` files (for example native job manifests) are counted in
`skipped_records`. Symbolic links are not followed. CSV cells that look like
spreadsheet formulas are prefixed with `'`; numbers are written as printed.
