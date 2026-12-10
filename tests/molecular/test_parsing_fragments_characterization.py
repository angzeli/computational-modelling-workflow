"""Freeze ORCA parser records and two-fragment partition outcomes.

The expected values were recorded from the implementations before the shared
parsing, fragment and unit helpers were adopted, so that refactor cannot change
a parsed value, an error type or an error message. Parsed records are compared
as SHA-256 digests of the repository's canonical JSON; failures are compared as
``Type: message``.
"""

from __future__ import annotations

from dataclasses import asdict
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
from typing import Callable
import unittest

from cmw.core.provenance import stable_hash
from cmw.core.structure_artifacts import structure_artifact_from_file
from cmw.molecular.multiwfn.excited_states.ifct import _ifct_fragment_contract
from cmw.molecular.orca.excited_states import parse_orca_tda_excited_states
from cmw.molecular.orca.hfld import parse_hfld, parse_rhf_reference
from cmw.molecular.orca.led import (
    assemble_interfragment_led,
    parse_orca_interfragment_led,
    parse_orca_led_fragment_reference,
)
from cmw.molecular.orca.properties import (
    parse_ground_state_frontier_orbitals,
    parse_ground_state_properties,
)
from cmw.molecular.orca.status import parse_orca_output
from cmw.molecular.stacking.ground_state import stacking_geometry_metrics
from cmw.molecular.stacking.hole_electron import FragmentDefinition
from cmw.molecular.stacking.torsion_search import classify_interfragment_contacts
from cmw.molecular.workflows.hfld_led import (
    HFLDFragmentState,
    build_hfld_plan,
    hfld_spec,
)
from cmw.molecular.workflows.igmh import load_fragments
from cmw.molecular.workflows.intermolecular_led import _validated_partition
from tests.molecular.orca.test_properties import OUTPUT as PROPERTIES_OUTPUT
from tests.molecular.stacking.test_ground_state import CORES, geometry


ORCA = Path(__file__).resolve().parents[1] / "fixtures" / "orca"
WATER_DIMER = (
    "6\nwater pair\nO 0 0 0\nH .758 0 .504\nH -.758 0 .504\n"
    "O 0 0 2.9\nH .758 0 3.404\nH -.758 0 3.404\n"
)
RHF_REFERENCE = (
    "| 1> ! RHF def2-TZVP(-f) VeryTightSCF\n"
    "Total Energy : -76.050000000 Eh\n"
    "FINAL SINGLE POINT ENERGY -76.050000000\n"
    "ORCA TERMINATED NORMALLY\n"
)


def _outcome(call: Callable[[], object]) -> str:
    try:
        value = call()
    except Exception as exc:  # noqa: BLE001 - the failure itself is recorded
        return f"{type(exc).__name__}: {exc}"
    if isinstance(value, float):
        return f"float {value.hex()}"
    return stable_hash(json.loads(json.dumps(value, default=str)))


def _read(relative: str) -> str:
    return (ORCA / relative).read_text()


def _replace_once(text: str, old: str, new: str) -> str:
    if text.count(old) < 1:
        raise AssertionError(f"fixture mutation anchor is missing: {old!r}")
    return text.replace(old, new, 1)


def orca_records() -> dict[str, str]:
    records: dict[str, str] = {}
    for path in sorted(ORCA.rglob("*.out")):
        name = path.relative_to(ORCA).as_posix()
        text = path.read_text()
        records[f"status/{name}"] = _outcome(lambda: parse_orca_output(text).to_dict())
        records[f"properties/{name}"] = _outcome(
            lambda: parse_ground_state_properties(text).to_dict()
        )
    for name in sorted(p.name for p in (ORCA / "excited_states").glob("*.out")):
        text = _read(f"excited_states/{name}")
        records[f"excited_states/{name}"] = _outcome(
            lambda: parse_orca_tda_excited_states(text).to_dict()
        )
    for system in ("h4tabapy", "h4tbapy"):
        dimer_text = _read(f"led/{system}_dimer.out")
        records[f"led_dimer/{system}"] = _outcome(
            lambda: parse_orca_interfragment_led(dimer_text).to_dict()
        )
        references = []
        for fragment_id, suffix in (("A", "a"), ("B", "b")):
            fragment_text = _read(f"led/{system}_fragment_{suffix}.out")
            records[f"led_fragment/{system}_{suffix}"] = _outcome(
                lambda: parse_orca_led_fragment_reference(
                    fragment_text, fragment_id=fragment_id
                ).to_dict()
            )
            references.append(
                parse_orca_led_fragment_reference(fragment_text, fragment_id=fragment_id)
            )
        records[f"led_assembled/{system}"] = _outcome(
            lambda: assemble_interfragment_led(
                parse_orca_interfragment_led(dimer_text), references
            ).to_dict()
        )
    hfld = _read("hfld/water_dimer_6_1_1_excerpt.out")
    records["hfld/water_dimer"] = _outcome(lambda: parse_hfld(hfld).to_dict())
    records["rhf_reference/synthetic"] = _outcome(lambda: parse_rhf_reference(RHF_REFERENCE))
    records["properties/synthetic"] = _outcome(
        lambda: parse_ground_state_properties(PROPERTIES_OUTPUT).to_dict()
    )
    records["frontier/synthetic"] = _outcome(
        lambda: parse_ground_state_frontier_orbitals(
            PROPERTIES_OUTPUT, spin_mode="restricted"
        ).to_dict()
    )
    return records


def mutation_records() -> dict[str, str]:
    """Exercise the number helpers' Fortran, repeat and non-finite branches."""

    fragment = _read("led/h4tbapy_fragment_a.out")
    corrected = "E(CORR)(corrected)                         ...     -1.760165222\n"
    e0 = "E(0)                                       ...   -457.532876805\n"
    dimer = _read("led/h4tbapy_dimer.out")
    electrostatics = "Electrostatics (REF.)                  -0.223630311"
    hfld = _read("hfld/water_dimer_6_1_1_excerpt.out")
    singles = "Singles energy                          0.000000004\n"
    state = "STATE  1:  E=   0.101556 au"
    singlets = _read("excited_states/orca_6_1_1_tda_singlets.out")
    final = "FINAL SINGLE POINT ENERGY      -100.250000000000"
    cases: dict[str, Callable[[], object]] = {
        "led_fragment/fortran_exponent": lambda: parse_orca_led_fragment_reference(
            _replace_once(fragment, "-1.760165222", "-1.760165222D+00"), fragment_id="A"
        ).corrected_correlation_energy_hartree,
        "led_fragment/repeated": lambda: parse_orca_led_fragment_reference(
            _replace_once(fragment, corrected, corrected * 2), fragment_id="A"
        ),
        "led_fragment/missing": lambda: parse_orca_led_fragment_reference(
            fragment.replace(corrected, ""), fragment_id="A"
        ),
        "led_fragment/non_finite": lambda: parse_orca_led_fragment_reference(
            _replace_once(fragment, "-1.760165222", "1.0D+999"), fragment_id="A"
        ),
        "led_fragment/e0_differs": lambda: parse_orca_led_fragment_reference(
            _replace_once(fragment, e0, e0.replace("805", "806")), fragment_id="A"
        ),
        "led_fragment/e0_missing": lambda: parse_orca_led_fragment_reference(
            fragment.replace(e0, ""), fragment_id="A"
        ),
        "led_fragment/e0_non_finite": lambda: parse_orca_led_fragment_reference(
            _replace_once(fragment, e0, e0.replace("-457.532876805", "1.0D+999")),
            fragment_id="A",
        ),
        "led_dimer/repeated": lambda: parse_orca_interfragment_led(
            _replace_once(dimer, electrostatics, electrostatics + "\n" + electrostatics)
        ),
        "hfld/fortran_exponent": lambda: parse_hfld(
            _replace_once(hfld, singles, singles.replace("0.000000004", "4.0D-09"))
        ).singles,
        "hfld/repeated": lambda: parse_hfld(_replace_once(hfld, singles, singles * 2)),
        "hfld/missing": lambda: parse_hfld(hfld.replace(singles, "")),
        "hfld/non_finite": lambda: parse_hfld(
            _replace_once(hfld, singles, singles.replace("0.000000004", "1.0D+999"))
        ),
        "rhf_reference/missing": lambda: parse_rhf_reference(
            RHF_REFERENCE.replace("Total Energy : -76.050000000 Eh\n", "")
        ),
        "excited_states/non_finite": lambda: parse_orca_tda_excited_states(
            _replace_once(singlets, state, "STATE  1:  E=   1.0D+999 au")
        ),
        "properties/fortran_exponent": lambda: parse_ground_state_properties(
            _replace_once(PROPERTIES_OUTPUT, "-0.700000 ", "-7.0D-01 ")
        ).to_dict(),
        "properties/non_finite": lambda: parse_ground_state_properties(
            _replace_once(PROPERTIES_OUTPUT, "-0.700000 ", "1.0D+999 ")
        ),
        "status/fortran_exponent": lambda: parse_orca_output(
            _replace_once(PROPERTIES_OUTPUT, final, "FINAL SINGLE POINT ENERGY -1.0025D+02")
        ).final_energy_hartree,
        "status/non_finite": lambda: repr(
            parse_orca_output(
                _replace_once(PROPERTIES_OUTPUT, final, "FINAL SINGLE POINT ENERGY 1.0D+999")
            ).final_energy_hartree
        ),
    }
    return {name: _outcome(call) for name, call in cases.items()}


def _fragments(*groups: tuple[str, tuple[int, ...]]) -> tuple[FragmentDefinition, ...]:
    return tuple(FragmentDefinition(label, indices) for label, indices in groups)


def partition_records() -> dict[str, str]:
    """Record every two-fragment adopter's outcome for one rule broken at a time."""

    records: dict[str, str] = {}
    stack = geometry()
    mappings: dict[str, dict[str, tuple[int, ...]]] = {
        "valid": {"A": (0, 1, 2), "B": (3, 4, 5)},
        "one": {"A": (0, 1, 2, 3, 4, 5)},
        "three": {"A": (0, 1), "B": (2, 3), "C": (4, 5)},
        "empty": {"A": (), "B": (0, 1, 2, 3, 4, 5)},
        "duplicate": {"A": (0, 0, 1, 2), "B": (3, 4, 5)},
        "overlap": {"A": (0, 1, 2), "B": (2, 3, 4, 5)},
        "missing": {"A": (0, 1, 2), "B": (3, 4)},
        "invalid": {"A": (0, 1, 2), "B": (3, 4, 5, 6)},
        "text_indices": {"A": ("0", "1", "2"), "B": ("3", "4", "5")},
    }
    for name, fragments in mappings.items():
        records[f"stacking_metrics/{name}"] = _outcome(
            lambda: stacking_geometry_metrics(
                stack, fragments=fragments, core_indices=CORES
            ).to_dict()
        )
        records[f"torsion_contacts/{name}"] = _outcome(
            lambda: [
                asdict(record)
                for record in classify_interfragment_contacts(stack, fragments=fragments)
            ]
        )

    led_cases = {
        "valid": (6, (("A", (0, 1, 2)), ("B", (3, 4, 5)))),
        "one": (6, (("A", (0, 1, 2, 3, 4, 5)),)),
        "three": (6, (("A", (0, 1)), ("B", (2, 3)), ("C", (4, 5)))),
        "duplicate_ids": (6, (("A", (0, 1, 2)), ("A", (3, 4, 5)))),
        "no_atom_count": (None, (("A", (0, 1, 2)), ("B", (3, 4, 5)))),
        "overlap": (6, (("A", (0, 1, 2)), ("B", (2, 3, 4, 5)))),
        "missing": (6, (("A", (0, 1, 2)), ("B", (3, 4)))),
        "invalid": (6, (("A", (0, 1, 2)), ("B", (3, 4, 5, 6)))),
        "overlap_and_missing": (7, (("A", (0, 1, 2)), ("B", (2, 3, 4, 5)))),
    }
    for name, (atom_count, groups) in led_cases.items():
        records[f"intermolecular_led/{name}"] = _outcome(
            lambda: [
                item.to_dict()
                for item in _validated_partition(
                    SimpleNamespace(atom_count=atom_count), _fragments(*groups)
                )
            ]
        )

    with tempfile.TemporaryDirectory() as tmp:
        xyz = Path(tmp) / "water.xyz"
        xyz.write_text(WATER_DIMER)
        structure = structure_artifact_from_file(
            xyz, source="synthetic", charge=0, multiplicity=1
        )
        hfld_cases = {
            "valid": (("A", (0, 1, 2)), ("B", (3, 4, 5))),
            "one": (("A", (0, 1, 2, 3, 4, 5)),),
            "three": (("A", (0, 1)), ("B", (2, 3)), ("C", (4, 5))),
            "duplicate_ids": (("A", (0, 1, 2)), ("A", (3, 4, 5))),
            "overlap": (("A", (0, 1, 2)), ("B", (2, 3, 4, 5))),
            "missing": (("A", (0, 1, 2)), ("B", (3, 4))),
            "invalid": (("A", (0, 1, 2)), ("B", (3, 4, 5, 6))),
        }
        states = (HFLDFragmentState("A", 0, 1), HFLDFragmentState("B", 0, 1))
        for name, groups in hfld_cases.items():
            records[f"hfld_plan/{name}"] = _outcome(
                lambda: build_hfld_plan(
                    structure, _fragments(*groups), states, hfld_spec()
                ).partition_hash
            )

        ifct_cases: dict[str, tuple[object, tuple[object, ...]]] = {
            "valid": (5, (("fragment_A", (0, 1, 3)), ("fragment_B", (2, 4)))),
            "zero_atoms": (0, (("fragment_A", (0, 1, 3)), ("fragment_B", (2, 4)))),
            "bool_atoms": (True, (("fragment_A", (0,)), ("fragment_B", (1,)))),
            "one": (5, (("fragment_A", (0, 1, 2, 3, 4)),)),
            "three": (5, (("a", (0, 1)), ("b", (2, 3)), ("c", (4,)))),
            "empty_label": (5, ((" ", (0, 1, 3)), ("fragment_B", (2, 4)))),
            "duplicate_label": (5, (("fragment_A", (0, 1, 3)), ("fragment_A", (2, 4)))),
            "overlap": (5, (("fragment_A", (0, 1, 3)), ("fragment_B", (2, 3, 4)))),
            "negative": (5, (("fragment_A", (0, 1, 3)), ("fragment_B", (-1, 2, 4)))),
            "bool_index": (5, (("fragment_A", (0, 2, 3)), ("fragment_B", (True, 4)))),
            "repeated_index": (5, (("fragment_A", (0, 1, 1, 3)), ("fragment_B", (2, 4)))),
            "empty_fragment": (5, (("fragment_A", ()), ("fragment_B", (0, 1, 2, 3, 4)))),
            "missing": (5, (("fragment_A", (0, 1)), ("fragment_B", (2, 4)))),
            "invalid": (5, (("fragment_A", (0, 1, 3)), ("fragment_B", (2, 4, 5)))),
            "first_invalid_second_unlabelled": (
                5, (("fragment_A", (-1, 0, 1, 3)), ("", (2, 4)))
            ),
            "second_overlaps_and_negative": (
                5, (("fragment_A", (0, 1, 3)), ("fragment_B", (-1, 3, 2, 4)))
            ),
            "second_overlaps_and_bool": (
                5, (("fragment_A", (0, 1, 3)), ("fragment_B", (True, 2, 4)))
            ),
        }
        for name, (atom_count, groups) in ifct_cases.items():
            fragments = tuple(
                SimpleNamespace(fragment_id=label, atom_indices=indices)
                for label, indices in groups
            )
            records[f"ifct_contract/{name}"] = _outcome(
                lambda: list(_ifct_fragment_contract(fragments, atom_count))
            )

        igmh_cases = {
            "valid": {"A": [1, 2, 3], "B": [4, 5, 6]},
            "duplicate": {"A": [1, 1, 2, 3], "B": [4, 5, 6]},
            "out_of_range": {"A": [1, 2, 3], "B": [4, 5, 7]},
            "zero": {"A": [0, 1, 2, 3], "B": [4, 5, 6]},
            "overlap": {"A": [1, 2, 3, 4], "B": [3, 4, 5, 6]},
            "missing": {"A": [1, 2], "B": [4, 5]},
            "unsorted": {"A": [3, 1, 2], "B": [6, 5, 4]},
        }
        for name, fragments in igmh_cases.items():
            path = Path(tmp) / f"igmh_{name}.json"
            path.write_text(json.dumps({
                "schema_version": 1,
                "indexing": "one_based",
                "allow_overlap": False,
                "require_complete_partition": True,
                "fragments": fragments,
            }))
            records[f"igmh_fragments/{name}"] = _outcome(
                lambda: load_fragments(path, 6).to_dict()
            )

    definitions = {
        "valid": ("A", (2, 0, 1)),
        "blank_label": ("  ", (0, 1)),
        "negative": ("A", (-1, 0)),
        "repeated": ("A", (0, 0)),
        "empty": ("A", ()),
    }
    for name, (label, indices) in definitions.items():
        records[f"fragment_definition/{name}"] = _outcome(
            lambda: FragmentDefinition(label, indices).to_dict()
        )
    return records


EXPECTED: dict[str, str] = {
    'status/excited_states/orca_6_1_1_tda_mixed.out':
        '7f1fd467780dcc994d999c19712c6be04bfd376255febc1db7069a131acf4dc0',
    'properties/excited_states/orca_6_1_1_tda_mixed.out':
        'ValueError: ORCA ground-state properties require unambiguous SCF convergence',
    'status/excited_states/orca_6_1_1_tda_singlets.out':
        'cee936154b7bf8c7a7c7f0c522db14aa6812d51e6f8c6fa589cace7a300acf6e',
    'properties/excited_states/orca_6_1_1_tda_singlets.out':
        'ValueError: ORCA ground-state properties require unambiguous SCF convergence',
    'status/fatal.out': '971ee8c741d586e739ad755b34b7215e698a7e01e977c40258471c5d3ca85263',
    'properties/fatal.out': 'ValueError: ORCA ground-state properties require normal termination',
    'status/frequency_with_small_imaginary.out':
        'f430d7c388b10387303c7c86b94575e9408316495eaf600af15892f900b8c7a9',
    'properties/frequency_with_small_imaginary.out':
        'ValueError: ORCA output lacks one unambiguous orbital-energy table',
    'status/hfld/water_dimer_6_1_1_excerpt.out':
        '6a6d4113f286716b21a75b814f9f9f3511df09e45f7bc801018eadf1226d83e2',
    'properties/hfld/water_dimer_6_1_1_excerpt.out':
        'ValueError: ORCA ground-state properties require unambiguous SCF convergence',
    'status/led/h4tabapy_dimer.out':
        '618e9816a3468785b4867ac19f6f7207107252f086d8d8744c381745e440847a',
    'properties/led/h4tabapy_dimer.out':
        'ValueError: ORCA ground-state properties require unambiguous SCF convergence',
    'status/led/h4tabapy_fragment_a.out':
        'eca123ad5be270f99fff7847afaaa63e532a09bbc1e443faee191a5531ff06c1',
    'properties/led/h4tabapy_fragment_a.out':
        'ValueError: ORCA ground-state properties require unambiguous SCF convergence',
    'status/led/h4tabapy_fragment_b.out':
        'b04a0e0ec2deb87424a1ee52e754893a20b85c84e6837e1467d29da2aff353a0',
    'properties/led/h4tabapy_fragment_b.out':
        'ValueError: ORCA ground-state properties require unambiguous SCF convergence',
    'status/led/h4tbapy_dimer.out':
        'bcdf3c9fc1980a52e440d6c6d14bf8841b6bf17d2cd37d549af8cd1cca29decb',
    'properties/led/h4tbapy_dimer.out':
        'ValueError: ORCA ground-state properties require unambiguous SCF convergence',
    'status/led/h4tbapy_fragment_a.out':
        'b1affb03efe0f43e680fe3c1aeb284f2645a25348e8146eb92b4c7941c6c5ee7',
    'properties/led/h4tbapy_fragment_a.out':
        'ValueError: ORCA ground-state properties require unambiguous SCF convergence',
    'status/led/h4tbapy_fragment_b.out':
        'ee8556c0f0f373ae9493a0114902a7bb430defbbc31304549d8c6396a3084e21',
    'properties/led/h4tbapy_fragment_b.out':
        'ValueError: ORCA ground-state properties require unambiguous SCF convergence',
    'status/normal_but_invalid_freq.out':
        'c727ad9bdf14c62b353474d687bd03f18bbeee4aa3b8ab6de275141ceac108ff',
    'properties/normal_but_invalid_freq.out':
        'ValueError: ORCA output lacks one unambiguous orbital-energy table',
    'status/normal_but_invalid_opt.out':
        'c727ad9bdf14c62b353474d687bd03f18bbeee4aa3b8ab6de275141ceac108ff',
    'properties/normal_but_invalid_opt.out':
        'ValueError: ORCA output lacks one unambiguous orbital-energy table',
    'status/normal_but_invalid_scf.out':
        'ac20e6abc1d545627160e9e6c1c7b574dd697b02cbac0fc149f70f1ae8448896',
    'properties/normal_but_invalid_scf.out':
        'ValueError: ORCA ground-state properties require unambiguous SCF convergence',
    'status/protocol_dlpno_led.out':
        '95b29e4adbf7bea33d63faab592ceff4269f146b8718459089ab23793f50ea8e',
    'properties/protocol_dlpno_led.out':
        'ValueError: ORCA output lacks one unambiguous orbital-energy table',
    'status/protocol_wrong_method.out':
        '810db829dc5472b4668a78fc84e71672757c3b6facc806afab00582db69f7629',
    'properties/protocol_wrong_method.out':
        'ValueError: ORCA output lacks one unambiguous orbital-energy table',
    'status/truncated.out': '13e06b49689762d58e7f6bd671f53e526404b45b9d4f721f51384ade1a179f0c',
    'properties/truncated.out':
        'ValueError: ORCA ground-state properties require normal termination',
    'status/valid_opt.out': '7e3318de036cddbec4551d7afc4d61c17172965bd386b91d849bf3c15b943e46',
    'properties/valid_opt.out':
        'ValueError: ORCA output lacks one unambiguous orbital-energy table',
    'status/valid_sp.out': 'e4e4bb00fc1c761f5c20a3396e2359b46dedf622fdfa82717417dbc35ebdcc93',
    'properties/valid_sp.out':
        'ValueError: ORCA output lacks one unambiguous orbital-energy table',
    'excited_states/orca_6_1_1_tda_mixed.out':
        'bd597543b9825232d48f991918cf226aec47d1bcf58567afb642f69b06c3ca7d',
    'excited_states/orca_6_1_1_tda_singlets.out':
        'c9b5dacbe1398bc3245d405cccc648b8377963c6d45bbb1c82d15b87a2b7e261',
    'led_dimer/h4tabapy': 'ec9a4a010339b05c571ce3e3d5a08f1f5dce39dc9f2e77ba48e977d6ffc6bef5',
    'led_fragment/h4tabapy_a': 'c552680232998f315de75991b439cf83fb11ef0101d811ea73ae7b0b3c9d6ecd',
    'led_fragment/h4tabapy_b': 'da3f77a677e9d71799157cde64f689a00c22bd5df0fb09eb7c30388780029e04',
    'led_assembled/h4tabapy': 'db625f2de616bceea48a08a378070bde616cb3c94f5f88ceedd7d47eb9023a78',
    'led_dimer/h4tbapy': '4bdd7677bb0933328917d6c98cb39e5eabd66d250170a79c8a986b7594bcae6e',
    'led_fragment/h4tbapy_a': '271db6c039654e89000672b0555492b0e90beefce888b53462c80bef18ddf3d5',
    'led_fragment/h4tbapy_b': '7e4baef9ff6fb4abdc44b39d749f7e441cfa147bde30878fe603d6895e924b79',
    'led_assembled/h4tbapy': '67f9b59c96e667e8646d313c568799b0536aaacd0291f49308780a60f232f97d',
    'hfld/water_dimer': 'c764bb63f388c6803c59c73a3e7cf4038f87eb9f7e7c7e2831ace20476ebee01',
    'rhf_reference/synthetic': 'float -0x1.3033333333333p+6',
    'properties/synthetic': '252439f4282d00fe58f6d363089697bd31f8d24188224f5aa45fa8780dd7bc2f',
    'frontier/synthetic': 'fce2bd15244db9ba582cf49daa90964141a31e0d375627248b021710386aaef1',
    'led_fragment/fortran_exponent': 'float -0x1.c29a30200becap+0',
    'led_fragment/repeated':
        'OrcaLEDParseError: FAILED_LED_PARSE: fragment corrected correlation is ambiguous',
    'led_fragment/missing':
        'OrcaLEDParseError: FAILED_LED_PARSE: fragment corrected correlation is missing',
    'led_fragment/non_finite':
        'OrcaLEDParseError: FAILED_LED_PARSE: fragment corrected correlation is not finite',
    'led_fragment/e0_differs':
        'OrcaLEDParseError: FAILED_LED_PARSE: fragment reference E(0) is ambiguous',
    'led_fragment/e0_missing':
        'OrcaLEDParseError: FAILED_LED_PARSE: fragment reference E(0) is missing',
    'led_fragment/e0_non_finite':
        'OrcaLEDParseError: FAILED_LED_PARSE: fragment reference E(0) is not finite',
    'led_dimer/repeated': 'OrcaLEDParseError: FAILED_LED_PARSE: electrostatics is ambiguous',
    'hfld/fortran_exponent': 'float 0x1.12e0be826d695p-28',
    'hfld/repeated':
        'HFLDError: expected one native field: ^Singles energy\\s+([-+]?\\d+\\.\\d+(?:[EeDd][-+]?\\d+)?)\\s*$; found 2',
    'hfld/missing':
        'HFLDError: expected one native field: ^Singles energy\\s+([-+]?\\d+\\.\\d+(?:[EeDd][-+]?\\d+)?)\\s*$; found 0',
    'hfld/non_finite': 'HFLDError: nonfinite native energy',
    'rhf_reference/missing':
        'HFLDError: expected one native field: ^Total Energy\\s*:\\s*([-+]?\\d+\\.\\d+(?:[EeDd][-+]?\\d+)?)\\s+Eh; found 0',
    'excited_states/non_finite':
        'ExcitedStateParseError: FAILED_EXCITED_STATE_PARSE: ORCA output contains a non-finite number',
    'properties/fortran_exponent':
        '252439f4282d00fe58f6d363089697bd31f8d24188224f5aa45fa8780dd7bc2f',
    'properties/non_finite': 'ValueError: ORCA property output contains a non-finite number',
    'status/fortran_exponent': 'float -0x1.9100000000000p+6',
    'status/non_finite': 'ValueError: ORCA output contains non-finite numeric evidence',
    'stacking_metrics/valid': 'e596bbea362dde30d24b34db0c2f8e54c06d2bc53135bbc4d7f7b91f6ce7c08d',
    'torsion_contacts/valid': '30bf8f0f5b134ee63f5d5b8891ec3cbd72f0aa895a63507e7f52f364c549bfea',
    'stacking_metrics/one': 'ValueError: stacking geometry requires exactly two fragments',
    'torsion_contacts/one': 'ValueError: contact analysis requires exactly two fragments',
    'stacking_metrics/three': 'ValueError: stacking geometry requires exactly two fragments',
    'torsion_contacts/three': 'ValueError: contact analysis requires exactly two fragments',
    'stacking_metrics/empty':
        'ValueError: fragment definitions must partition every atom exactly once',
    'torsion_contacts/empty':
        'ValueError: fragment definitions must partition every atom exactly once',
    'stacking_metrics/duplicate':
        'ValueError: fragment definitions must partition every atom exactly once',
    'torsion_contacts/duplicate':
        'ValueError: fragment definitions must partition every atom exactly once',
    'stacking_metrics/overlap':
        'ValueError: fragment definitions must partition every atom exactly once',
    'torsion_contacts/overlap':
        'ValueError: fragment definitions must partition every atom exactly once',
    'stacking_metrics/missing':
        'ValueError: fragment definitions must partition every atom exactly once',
    'torsion_contacts/missing':
        'ValueError: fragment definitions must partition every atom exactly once',
    'stacking_metrics/invalid':
        'ValueError: fragment definitions must partition every atom exactly once',
    'torsion_contacts/invalid':
        'ValueError: fragment definitions must partition every atom exactly once',
    'stacking_metrics/text_indices':
        'e596bbea362dde30d24b34db0c2f8e54c06d2bc53135bbc4d7f7b91f6ce7c08d',
    'torsion_contacts/text_indices':
        '30bf8f0f5b134ee63f5d5b8891ec3cbd72f0aa895a63507e7f52f364c549bfea',
    'intermolecular_led/valid': '6a75fe28ece800147d316acd70a806fb746193f1d5e5a615b64c41bc014d4e22',
    'intermolecular_led/one':
        'IntermolecularLEDWorkflowError: FAILED_INTERMOLECULAR_LED_WORKFLOW: standard intermolecular LED requires exactly two fragments',
    'intermolecular_led/three':
        'IntermolecularLEDWorkflowError: FAILED_INTERMOLECULAR_LED_WORKFLOW: standard intermolecular LED requires exactly two fragments',
    'intermolecular_led/duplicate_ids':
        'IntermolecularLEDWorkflowError: FAILED_INTERMOLECULAR_LED_WORKFLOW: fragment identifiers must be unique',
    'intermolecular_led/no_atom_count':
        'IntermolecularLEDWorkflowError: FAILED_INTERMOLECULAR_LED_WORKFLOW: structure atom count is required',
    'intermolecular_led/overlap':
        'IntermolecularLEDWorkflowError: FAILED_INTERMOLECULAR_LED_WORKFLOW: fragment definitions overlap',
    'intermolecular_led/missing':
        'IntermolecularLEDWorkflowError: FAILED_INTERMOLECULAR_LED_WORKFLOW: fragment definitions must cover every structure atom',
    'intermolecular_led/invalid':
        'IntermolecularLEDWorkflowError: FAILED_INTERMOLECULAR_LED_WORKFLOW: fragment definitions must cover every structure atom',
    'intermolecular_led/overlap_and_missing':
        'IntermolecularLEDWorkflowError: FAILED_INTERMOLECULAR_LED_WORKFLOW: fragment definitions overlap',
    'hfld_plan/valid': '661b742ced0af4852611f2308588d7f4ad7ba3160cf8a035123c9f325aefa77d',
    'hfld_plan/one': 'HFLDError: two distinct physical fragments required',
    'hfld_plan/three': 'HFLDError: two distinct physical fragments required',
    'hfld_plan/duplicate_ids': 'HFLDError: two distinct physical fragments required',
    'hfld_plan/overlap': 'HFLDError: fragments must cover every atom exactly once',
    'hfld_plan/missing': 'HFLDError: fragments must cover every atom exactly once',
    'hfld_plan/invalid': 'HFLDError: fragments must cover every atom exactly once',
    'ifct_contract/valid': 'cbafc745f051cee404490861f4b53adf9e90b18fd4923e9e6fcb421601e8438f',
    'ifct_contract/zero_atoms':
        'MultiwfnExcitedStateError: FAILED_MULTIWFN_EXCITED_STATE: IFCT source atom count must be positive',
    'ifct_contract/bool_atoms':
        'MultiwfnExcitedStateError: FAILED_MULTIWFN_EXCITED_STATE: IFCT source atom count must be positive',
    'ifct_contract/one':
        'MultiwfnExcitedStateError: FAILED_MULTIWFN_EXCITED_STATE: the validated IFCT contract requires exactly two fragments',
    'ifct_contract/three':
        'MultiwfnExcitedStateError: FAILED_MULTIWFN_EXCITED_STATE: the validated IFCT contract requires exactly two fragments',
    'ifct_contract/empty_label':
        'MultiwfnExcitedStateError: FAILED_MULTIWFN_EXCITED_STATE: IFCT fragment labels are required',
    'ifct_contract/duplicate_label':
        'MultiwfnExcitedStateError: FAILED_MULTIWFN_EXCITED_STATE: IFCT fragment labels must be unique',
    'ifct_contract/overlap':
        'MultiwfnExcitedStateError: FAILED_MULTIWFN_EXCITED_STATE: IFCT fragment atom mappings overlap',
    'ifct_contract/negative':
        'MultiwfnExcitedStateError: FAILED_MULTIWFN_EXCITED_STATE: fragment definitions require unique zero-based atom indices',
    'ifct_contract/bool_index':
        'MultiwfnExcitedStateError: FAILED_MULTIWFN_EXCITED_STATE: fragment definitions require unique zero-based atom indices',
    'ifct_contract/repeated_index':
        'MultiwfnExcitedStateError: FAILED_MULTIWFN_EXCITED_STATE: fragment definitions require unique zero-based atom indices',
    'ifct_contract/empty_fragment':
        'MultiwfnExcitedStateError: FAILED_MULTIWFN_EXCITED_STATE: fragment definitions require unique zero-based atom indices',
    'ifct_contract/missing':
        'MultiwfnExcitedStateError: FAILED_MULTIWFN_EXCITED_STATE: IFCT fragments must cover the source structure exactly: missing=[3]',
    'ifct_contract/invalid':
        'MultiwfnExcitedStateError: FAILED_MULTIWFN_EXCITED_STATE: IFCT fragments must cover the source structure exactly: invalid=[5]',
    'ifct_contract/first_invalid_second_unlabelled':
        'MultiwfnExcitedStateError: FAILED_MULTIWFN_EXCITED_STATE: fragment definitions require unique zero-based atom indices',
    # Intended change: an invalid second fragment is now reported before its
    # overlap with the first (both were, and are, rejected).
    'ifct_contract/second_overlaps_and_negative':
        'MultiwfnExcitedStateError: FAILED_MULTIWFN_EXCITED_STATE: fragment definitions require unique zero-based atom indices',
    'ifct_contract/second_overlaps_and_bool':
        'MultiwfnExcitedStateError: FAILED_MULTIWFN_EXCITED_STATE: fragment definitions require unique zero-based atom indices',
    'igmh_fragments/valid': '3924130965758498c9bbf3418bce869177c51997a1b51fc1cd9ba23022805303',
    'igmh_fragments/duplicate': 'ValueError: fragment A contains duplicate atom indices',
    'igmh_fragments/out_of_range': 'ValueError: fragment B has invalid atom index: 7',
    'igmh_fragments/zero': 'ValueError: fragment A has invalid atom index: 0',
    'igmh_fragments/overlap': 'ValueError: fragment definitions overlap at atom index 3',
    'igmh_fragments/missing':
        'ValueError: fragment definitions are an incomplete partition; missing [3, 6]',
    'igmh_fragments/unsorted': '3924130965758498c9bbf3418bce869177c51997a1b51fc1cd9ba23022805303',
    'fragment_definition/valid':
        '279f166ffb091267177d000e4ef6c2e2201a31eb3bd87c192b5c580981befdf4',
    # Intended change: the shared class raises FragmentContractError (a
    # ValueError) instead of HoleElectronContractError; messages are unchanged.
    'fragment_definition/blank_label':
        'FragmentContractError: fragment identifier is required',
    'fragment_definition/negative':
        'FragmentContractError: fragment definitions require unique zero-based atom indices',
    'fragment_definition/repeated':
        'FragmentContractError: fragment definitions require unique zero-based atom indices',
    'fragment_definition/empty':
        'FragmentContractError: fragment definitions require unique zero-based atom indices',
    'status/thermochemistry/orca_6_1_1_freq_thermochemistry.out':
        '48e2f60991a2d5388fe751817fbb64902205c544aabc8e50af69dfa13c7d391b',
    'properties/thermochemistry/orca_6_1_1_freq_thermochemistry.out':
        'ValueError: ORCA ground-state properties require normal termination',
    'status/solvation/orca_6_1_1_smd_water.out':
        'fe4c634858f76d6ecb8aa6f7b4a15abec28f5a7d4c6c08f28568387da1d927db',
    'properties/solvation/orca_6_1_1_smd_water.out':
        'ValueError: ORCA ground-state properties require normal termination',
}


class ParsingAndFragmentCharacterizationTests(unittest.TestCase):
    maxDiff = None

    def assert_frozen(self, records: dict[str, str]) -> None:
        self.assertEqual(records, {key: EXPECTED.get(key) for key in records})

    def test_orca_parser_records_are_frozen(self) -> None:
        self.assert_frozen(orca_records())

    def test_number_helper_branches_are_frozen(self) -> None:
        self.assert_frozen(mutation_records())

    def test_partition_outcomes_are_frozen(self) -> None:
        self.assert_frozen(partition_records())

    def test_every_expected_record_is_produced(self) -> None:
        produced = {*orca_records(), *mutation_records(), *partition_records()}
        self.assertEqual(sorted(set(EXPECTED) - produced), [])


if __name__ == "__main__":
    for producer in (orca_records, mutation_records, partition_records):
        for key, value in producer().items():
            print(f"    {key!r}: {value!r},")
