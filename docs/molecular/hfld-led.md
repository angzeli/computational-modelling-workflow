# Native ORCA HFLD-LED (partial)

Status: **PARTIAL.** HFLD-LED is kept for future use; the remaining work is
tracked in [issue #114](https://github.com/angzeli/computational-modelling-workflow/issues/114).
It can be planned from Python, and ORCA finalize validates its outputs, but it
does not run end to end. The supported LED route is
[ORCA intermolecular LED](orca-intermolecular-led.md) (DLPNO-CCSD(T)).

## What exists

* **Planner.** `cmw.molecular.workflows.hfld_led.build_hfld_plan(structure,
  fragments, states, hfld_spec())` returns an `HFLDPlan` holding a
  non-executing `ExecutionPlan` of three ORCA single points:
  * `led_dimer`, the closed-shell HFLD supersystem with the fixed protocol in
    `hfld_spec()`;
  * `led_fragment_reference_1` and `led_fragment_reference_2`, RHF references
    for each fragment in its own basis at the complex geometry
    (`RHF_OWN_BASIS_AT_COMPLEX_GEOMETRY`).

  The planner accepts only that exact protocol, a validated closed-shell
  `StructureArtifact`, two `FragmentDefinition`s that cover every atom once,
  and closed-shell fragment states whose charges sum to the supersystem
  charge. Its nodes materialize through the existing `WorkflowPlanMaterializer`
  and ORCA renderer.
* **Finalize validation.** When a target's protocol carries `hfld_contract`
  (`native_hfld_led_rhf_own_basis_v1`), `cmw orca finalize` parses the output
  with `cmw.molecular.orca.hfld` (`parse_hfld` for the supersystem,
  `parse_rhf_reference` for a reference) and records `hfld_validation` in the
  attempt metadata. Missing, ambiguous or inconsistent native evidence marks the
  attempt scientifically invalid.
* **Assembly code.** `finalize_hfld_records(target_paths, metadata_paths)`
  requires three canonical parents that pass the ORCA reuse check and HFLD
  validation, checks the references' lineage against the supersystem, and
  returns the interaction energy and its components in Hartree from
  `assemble_hfld`.

## What does not exist

* No CLI and no Jobs profile. `cmw workflows intermolecular-led` is the
  DLPNO-CCSD(T) route, not HFLD.
* `finalize_hfld_records` has no caller and no test. It returns a plain
  dictionary, not a typed artifact, and has no reuse check of its own.
* No test drives the `hfld_validation` branch of ORCA finalize.
* The parsers do not check the ORCA version; only ORCA 6.1.1 output has been
  examined.

## Validation evidence

The parsers were checked against one fixture,
`tests/fixtures/orca/hfld/water_dimer_6_1_1_excerpt.out`: a 77-line ORCA 6.1.1
HFLD supersystem excerpt for a water dimer at a synthetic geometry. Tests read
its total energy and inter-fragment dispersion, reject edited copies of it, and
check the plan's rendered inputs and identities. The RHF reference parser and the
assembly closure are tested only with hand-written text and placeholder
reference energies. No complete supersystem with its two real reference outputs
has been used; #114 lists the outputs that validation needs.
