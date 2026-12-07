# Dated work records

These files record what was observed, measured or decided at one time. They are
evidence, not contracts. When a record disagrees with the
[capability map](../../CAPABILITY_MAP.md), a linked contract or the source, the
current contract and source win.

Records are kept as written. A path, command or commit inside one names what
existed then; for example, a record may cite its own earlier location under
`docs/evaluations/` or `docs/incidents/`.

| Record | Period | What it records |
| --- | --- | --- |
| [Real VASP acceptance evaluation](real-zis-vasp-acceptance-2026-09.md) | September 2026 | Bounded comparison of CMW's VASP result evidence with independently extracted native evidence from 15 existing calculations, and the provenance gaps left open |
| [J4.1 clock-step incident](2026-11-j4.1-clock-step.md) | November 2026 | A managed VASP job lost its supervision channel after a wall-clock step; the evidence and its limits behind decision D34 |

Earlier records (the Jobs implementation record, the 2026-09-12 stabilization
record and the stacking excited-state artifact audit) were removed in `7ff76ac`
and remain in Git history.
