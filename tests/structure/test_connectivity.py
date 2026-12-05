from __future__ import annotations

import unittest

from cmw.structure.connectivity import covalent_bonds
from cmw.structure.xyz import Atom, XYZGeometry


def chain() -> XYZGeometry:
    return XYZGeometry(
        (
            Atom("C", 0.0, 0.0, 0.0),
            Atom("C", 1.5, 0.0, 0.0),
            Atom("H", 1.5, 1.0, 0.0),
            Atom("O", 4.0, 0.0, 0.0),
        )
    )


class CovalentBondTests(unittest.TestCase):
    def test_all_atoms_by_default(self) -> None:
        self.assertEqual(covalent_bonds(chain()), {(0, 1), (1, 2)})

    def test_pairs_follow_index_order_and_selection(self) -> None:
        self.assertEqual(covalent_bonds(chain(), (2, 1, 3)), {(2, 1)})

    def test_scale_widens_the_cutoff(self) -> None:
        self.assertEqual(covalent_bonds(chain(), scale=0.95), {(1, 2)})
        self.assertIn((1, 3), covalent_bonds(chain(), scale=1.8))

    def test_cutoff_equality_depends_on_inclusive(self) -> None:
        geometry = XYZGeometry((Atom("H", 0.0, 0.0, 0.0), Atom("H", 0.62, 0.0, 0.0)))

        self.assertEqual(covalent_bonds(geometry, scale=1.0), {(0, 1)})
        self.assertEqual(covalent_bonds(geometry, scale=1.0, inclusive=False), set())

    def test_unknown_element_fails_closed(self) -> None:
        geometry = XYZGeometry((Atom("C", 0.0, 0.0, 0.0), Atom("Zn", 2.0, 0.0, 0.0)))

        with self.assertRaisesRegex(ValueError, "element Zn"):
            covalent_bonds(geometry)
        self.assertEqual(covalent_bonds(geometry, (0,)), set())


if __name__ == "__main__":
    unittest.main()
