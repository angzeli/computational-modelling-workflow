"""Bit-exact characterization of stacking registry measurements and bond sets.

The expected values were recorded from the pre-refactor implementations so the
shared geometry helpers can be adopted without changing any scientific output.
Floats are compared through ``float.hex`` so even signed zeros must match.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from cmw.core.structure_artifacts import structure_artifact_from_file
from cmw.molecular.stacking import (
    PeriodicPairDefinition,
    assemble_vertical_dimer,
    extract_stacking_template,
)
from cmw.molecular.stacking import torsion_search
from cmw.molecular.stacking.assembly import _observed_geometry
from cmw.molecular.stacking.ground_state import (
    compare_stacking_geometries,
    stacking_geometry_metrics,
)
from cmw.molecular.stacking.models import core_frame, measure_core_registry
from cmw.molecular.stacking.torsion_search import (
    TorsionSearchProtocol,
    deterministic_torsion_search,
    identify_peripheral_rotatable_bonds,
)
from cmw.structure.connectivity import covalent_bonds
from cmw.structure.xyz import Atom, XYZGeometry, geometry_hash, read_xyz
from tests.molecular.stacking.test_ground_state import CORES, FRAGMENTS, geometry
from tests.molecular.stacking.test_stacking_workflow import MONOMER_XYZ, periodic_xyz
from tests.molecular.stacking.test_torsion_search import monomer


def _bits(value: object) -> object:
    if isinstance(value, float):
        return value.hex()
    if isinstance(value, dict):
        return {key: _bits(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_bits(item) for item in value]
    return value


def _search_fragment_a() -> XYZGeometry:
    return XYZGeometry(
        (
            Atom("C", 0.0, 0.0, 0.0),
            Atom("C", -1.4, 0.0, 0.0),
            Atom("C", -0.7, 1.2, 0.0),
            Atom("C", 1.4, 0.0, 0.0),
            Atom("C", 1.4, 1.4, 0.0),
            Atom("H", 1.4, 2.4, 0.0),
        )
    )


def _search_geometry() -> XYZGeometry:
    return XYZGeometry(
        (
            *_search_fragment_a().atoms,
            Atom("C", 0.0, 0.0, 3.4),
            Atom("C", -1.4, 0.0, 3.4),
            Atom("C", -0.7, 1.2, 3.4),
            Atom("H", 1.4, 1.7, 0.4),
        )
    )


SEARCH_FRAGMENTS = {"A": tuple(range(6)), "B": tuple(range(6, 10))}
SEARCH_CORES = {"A": (0, 1, 2), "B": (6, 7, 8)}
PERIODIC_FRAGMENTS = {"A": (0, 1, 2, 3), "B": (4, 5, 6, 7)}
PERIODIC_CORES = {"A": (0, 1, 2), "B": (4, 5, 6)}

ROTATED_SLIP = [0.2886751345946667, 0.3720084679280001, 0.0]
REVERSED_SLIP = [-0.4360042339639125, -0.1778312163511477, 0.0]
CENTROID = 3.432451548608281


def _metrics(geometry_value: XYZGeometry, fragments, cores) -> dict[str, object]:
    value = stacking_geometry_metrics(
        geometry_value, fragments=fragments, core_indices=cores
    ).to_dict()
    value.pop("shortest_interfragment_contacts")
    return value


class PeriodicFixture(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.periodic_path = self.root / "periodic.xyz"
        self.periodic_path.write_text(periodic_xyz(), encoding="utf-8")
        self.periodic_geometry = read_xyz(self.periodic_path)

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def assertExact(self, actual: object, expected: object) -> None:
        self.assertEqual(_bits(actual), _bits(expected))

    def periodic_artifact(self):
        return structure_artifact_from_file(
            self.periodic_path,
            source="synthetic periodic structure",
            metadata={
                "periodic": True,
                "periodic_origin": {
                    "cell": "synthetic",
                    "image_selection": "explicit_pair",
                },
            },
        )

    def template_geometry(self, molecules, cores) -> dict[str, object]:
        pair = PeriodicPairDefinition(("generic_unit", "generic_unit"), molecules, cores)
        return extract_stacking_template(
            self.periodic_artifact(),
            pair,
            extraction_method="ordered_core_plane_fit_v1",
        ).metadata["geometry"]


class GroundStateRegistryCharacterizationTests(PeriodicFixture):
    def test_ground_state_fixture(self) -> None:
        self.assertExact(
            _metrics(geometry(shift_b=0.2), FRAGMENTS, CORES),
            {
                "core_plane_separation_angstrom": 3.4,
                "centroid_distance_angstrom": 3.40587727318528,
                "slip_vector_angstrom": (0.2, 0.0, 0.0),
                "slip_magnitude_angstrom": 0.2,
                "relative_rotation_degrees": 0.0,
                "plane_normal_angle_degrees": 0.0,
            },
        )

    def test_periodic_fixture_in_both_fragment_orders(self) -> None:
        self.assertExact(
            _metrics(self.periodic_geometry, PERIODIC_FRAGMENTS, PERIODIC_CORES),
            {
                "core_plane_separation_angstrom": 3.4,
                "centroid_distance_angstrom": CENTROID,
                "slip_vector_angstrom": ROTATED_SLIP,
                "slip_magnitude_angstrom": 0.4708753906750562,
                "relative_rotation_degrees": 30.000000000012566,
                "plane_normal_angle_degrees": 0.0,
            },
        )
        self.assertExact(
            _metrics(
                self.periodic_geometry,
                {"B": (4, 5, 6, 7), "A": (0, 1, 2, 3)},
                {"B": (4, 5, 6), "A": (0, 1, 2)},
            ),
            {
                "core_plane_separation_angstrom": 3.4,
                "centroid_distance_angstrom": CENTROID,
                "slip_vector_angstrom": REVERSED_SLIP,
                "slip_magnitude_angstrom": 0.4708753906750563,
                "relative_rotation_degrees": -30.000000000012566,
                "plane_normal_angle_degrees": 0.0,
            },
        )

    def test_periodic_fixture_with_antiparallel_second_normal(self) -> None:
        self.assertExact(
            _metrics(
                self.periodic_geometry,
                PERIODIC_FRAGMENTS,
                {"A": (0, 1, 2), "B": (4, 6, 5)},
            ),
            {
                "core_plane_separation_angstrom": 3.4,
                "centroid_distance_angstrom": CENTROID,
                "slip_vector_angstrom": ROTATED_SLIP,
                "slip_magnitude_angstrom": 0.4708753906750562,
                "relative_rotation_degrees": 120.00000000001256,
                "plane_normal_angle_degrees": 0.0,
            },
        )


class PeriodicRegistryCharacterizationTests(PeriodicFixture):
    def test_extracted_template_geometry(self) -> None:
        self.assertExact(
            self.template_geometry(PERIODIC_FRAGMENTS, PERIODIC_CORES),
            {
                "stacking_axis": [0.0, 0.0, 1.0],
                "plane_separation_angstrom": 3.4,
                "centroid_separation_angstrom": CENTROID,
                "slip_vector_angstrom": ROTATED_SLIP,
                "rotation_degrees": 30.000000000012566,
            },
        )

    def test_swapped_pair_orients_axis_along_displacement(self) -> None:
        self.assertExact(
            self.template_geometry(
                {"A": (4, 5, 6, 7), "B": (0, 1, 2, 3)},
                {"A": (4, 5, 6), "B": (0, 1, 2)},
            ),
            {
                "stacking_axis": [-0.0, -0.0, -1.0],
                "plane_separation_angstrom": 3.4,
                "centroid_separation_angstrom": CENTROID,
                "slip_vector_angstrom": REVERSED_SLIP,
                "rotation_degrees": 30.000000000012566,
            },
        )

    def test_antiparallel_second_normal(self) -> None:
        self.assertExact(
            self.template_geometry(
                PERIODIC_FRAGMENTS, {"A": (0, 1, 2), "B": (4, 6, 5)}
            ),
            {
                "stacking_axis": [0.0, 0.0, 1.0],
                "plane_separation_angstrom": 3.4,
                "centroid_separation_angstrom": CENTROID,
                "slip_vector_angstrom": ROTATED_SLIP,
                "rotation_degrees": 120.00000000001256,
            },
        )

    def test_unknown_convention_is_rejected(self) -> None:
        frame = core_frame(
            tuple(self.periodic_geometry.atoms[index].coordinates for index in (0, 1, 2))
        )
        with self.assertRaisesRegex(ValueError, "unknown core registry convention"):
            measure_core_registry(frame, frame, convention="unoriented")  # type: ignore[arg-type]


class AssemblyRegistryCharacterizationTests(PeriodicFixture):
    @staticmethod
    def observed(geometry_value: XYZGeometry, core_b=(0, 1, 2)) -> dict[str, object]:
        return _observed_geometry(
            geometry_value, split=4, core_a=(0, 1, 2), core_b=core_b
        )

    def test_periodic_pair_in_both_orders(self) -> None:
        forward = {
            "plane_separation_angstrom": 3.4,
            "centroid_separation_angstrom": CENTROID,
            "slip_vector_angstrom": ROTATED_SLIP,
            "rotation_degrees": 30.000000000012566,
            "interplane_alignment": 1.0,
        }
        self.assertExact(self.observed(self.periodic_geometry), forward)
        atoms = self.periodic_geometry.atoms
        self.assertExact(
            self.observed(XYZGeometry((*atoms[4:], *atoms[:4]))),
            {
                "plane_separation_angstrom": 3.4,
                "centroid_separation_angstrom": CENTROID,
                "slip_vector_angstrom": REVERSED_SLIP,
                "rotation_degrees": -30.000000000012566,
                "interplane_alignment": 1.0,
            },
        )
        self.assertExact(
            self.observed(self.periodic_geometry, core_b=(0, 2, 1)),
            {**forward, "rotation_degrees": 120.00000000001256},
        )

    def test_assembled_dimer(self) -> None:
        monomer_path = self.root / "monomer.xyz"
        monomer_path.write_text(MONOMER_XYZ, encoding="utf-8")
        monomer_artifact = structure_artifact_from_file(
            monomer_path,
            source="synthetic monomer",
            metadata={"molecule_id": "generic_unit"},
        )
        template = extract_stacking_template(
            self.periodic_artifact(),
            PeriodicPairDefinition(
                ("generic_unit", "generic_unit"), PERIODIC_FRAGMENTS, PERIODIC_CORES
            ),
            extraction_method="ordered_core_plane_fit_v1",
        )
        output = self.root / "assembled.xyz"
        assemble_vertical_dimer(monomer_artifact, template, output)
        self.assertExact(
            self.observed(read_xyz(output)),
            {
                "plane_separation_angstrom": 3.4,
                "centroid_separation_angstrom": CENTROID,
                "slip_vector_angstrom": ROTATED_SLIP,
                "rotation_degrees": 30.000000000012566,
                "interplane_alignment": 1.0,
            },
        )


class BondSetCharacterizationTests(unittest.TestCase):
    def test_ground_state_fragment_bonds(self) -> None:
        def bonds(geometry_value, fragments):
            return [
                sorted(covalent_bonds(geometry_value, fragment, scale=1.25))
                for fragment in fragments.values()
            ]

        self.assertEqual(
            bonds(geometry(), FRAGMENTS), [[(0, 1), (0, 2)], [(3, 4), (3, 5)]]
        )
        self.assertEqual(
            bonds(geometry(break_a=True), FRAGMENTS), [[(0, 1)], [(3, 4), (3, 5)]]
        )
        self.assertEqual(
            bonds(_search_geometry(), SEARCH_FRAGMENTS),
            [
                [(0, 1), (0, 2), (0, 3), (1, 2), (3, 4), (4, 5)],
                [(6, 7), (6, 8), (7, 8)],
            ],
        )

    def test_geometry_comparison_connectivity_changes(self) -> None:
        def changes(initial, final, fragments, cores):
            return compare_stacking_geometries(
                initial, final, fragments=fragments, core_indices=cores
            ).to_dict()["connectivity_changes"]

        self.assertEqual(
            changes(geometry(), geometry(break_a=True), FRAGMENTS, CORES),
            {
                "broken_intrafragment_bonds": [[0, 2]],
                "formed_intrafragment_bonds": [],
                "formed_interfragment_bonds": [],
                "catastrophic_clashes": [],
            },
        )
        self.assertEqual(
            changes(geometry(break_a=True), geometry(), FRAGMENTS, CORES),
            {
                "broken_intrafragment_bonds": [],
                "formed_intrafragment_bonds": [[0, 2]],
                "formed_interfragment_bonds": [],
                "catastrophic_clashes": [],
            },
        )
        self.assertEqual(
            changes(
                _search_geometry(), _search_geometry(), SEARCH_FRAGMENTS, SEARCH_CORES
            ),
            {
                "broken_intrafragment_bonds": [],
                "formed_intrafragment_bonds": [],
                "formed_interfragment_bonds": [[4, 9]],
                "catastrophic_clashes": [[4, 9]],
            },
        )

    def test_torsion_bond_graph(self) -> None:
        self.assertEqual(
            torsion_search._bond_graph(monomer(), covalent_scale=1.25),
            ((1, 2, 3), (0, 2), (0, 1), (0, 4), (3,)),
        )
        self.assertEqual(
            torsion_search._bond_graph(_search_geometry(), covalent_scale=1.25),
            (
                (1, 2, 3), (0, 2), (0, 1), (0, 4), (3, 5, 9),
                (4,), (7, 8), (6, 8), (6, 7), (4,),
            ),
        )
        self.assertEqual(
            torsion_search._bond_graph(_search_geometry(), covalent_scale=1.6),
            (
                (1, 2, 3, 4), (0, 2), (0, 1, 3, 4), (0, 2, 4), (0, 2, 3, 5, 9),
                (4, 9), (7, 8), (6, 8), (6, 7), (4, 5),
            ),
        )

    def test_torsion_fragment_bonds(self) -> None:
        def bonds(scale):
            return [
                sorted(covalent_bonds(_search_geometry(), fragment, scale=scale))
                for fragment in SEARCH_FRAGMENTS.values()
            ]

        self.assertEqual(
            bonds(1.25),
            [
                [(0, 1), (0, 2), (0, 3), (1, 2), (3, 4), (4, 5)],
                [(6, 7), (6, 8), (7, 8)],
            ],
        )
        self.assertEqual(
            bonds(1.6),
            [
                [(0, 1), (0, 2), (0, 3), (0, 4), (1, 2), (2, 3), (2, 4), (3, 4), (4, 5)],
                [(6, 7), (6, 8), (7, 8)],
            ],
        )

    def test_torsion_connectivity_change_count(self) -> None:
        bonded = {(0, 1), (0, 2)}
        broken = {(0, 1)}

        def count(geometry_value, reference):
            return torsion_search._fragment_connectivity_change_count(
                geometry_value,
                (0, 1, 2),
                reference,
                preserved_bond_scale=1.35,
                new_bond_scale=1.05,
            )

        self.assertEqual(count(geometry(break_a=True), bonded), 1)
        self.assertEqual(count(geometry(), broken), 1)
        self.assertEqual(count(geometry(), bonded), 0)

    def test_torsion_detection_and_search(self) -> None:
        self.assertEqual(
            [
                item.to_dict()
                for item in identify_peripheral_rotatable_bonds(
                    _search_fragment_a(), core_indices=(0, 1, 2), fragment_id="A"
                )
            ],
            [
                {
                    "torsion_id": "A_torsion_01",
                    "fragment_id": "A",
                    "fixed_atom": 0,
                    "rotating_atom": 3,
                    "rotating_atoms": (3, 4, 5),
                    "reference_atoms": (1, 0, 3, 4),
                    "classification": "core_peripheral_aryl",
                    "core_graph_depth": 0,
                    "bond": [0, 3],
                },
                {
                    "torsion_id": "A_torsion_02",
                    "fragment_id": "A",
                    "fixed_atom": 3,
                    "rotating_atom": 4,
                    "rotating_atoms": (4, 5),
                    "reference_atoms": (0, 3, 4, 5),
                    "classification": "peripheral_carbon_bridge",
                    "core_graph_depth": 1,
                    "bond": [3, 4],
                },
            ],
        )
        torsions = identify_peripheral_rotatable_bonds(
            _search_fragment_a(), core_indices=(0, 1, 2), fragment_id="A"
        )[:1]
        result = deterministic_torsion_search(
            _search_geometry(),
            fragments=SEARCH_FRAGMENTS,
            core_indices=SEARCH_CORES,
            torsions=torsions,
            protocol=TorsionSearchProtocol(
                coarse_candidate_count=24, fine_passes=1, pair_refinement_passes=0
            ),
        )
        self.assertEqual(result.selected_angles_degrees, (-60.0,))
        self.assertEqual(result.selected_candidate_id, 6)
        self.assertEqual(result.selected_score.hex(), (0.051213013622722056).hex())
        self.assertEqual(
            geometry_hash(result.geometry),
            "a8089cae9e8fc283e07a6521db5840add1c34c307f5897fd7750788133019ea3",
        )
        self.assertEqual(
            [item["connectivity_change_count"] for item in result.candidate_records],
            [0] * 56,
        )


if __name__ == "__main__":
    unittest.main()
