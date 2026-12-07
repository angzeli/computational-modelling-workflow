"""Distance-based covalent connectivity for ordered XYZ geometries."""

from __future__ import annotations

import math
from typing import Mapping, Sequence

from .xyz import XYZGeometry


# Pyykko-style single-bond covalent radii in angstrom for common molecular
# elements. Unknown elements fail closed instead of receiving a guessed radius.
COVALENT_RADII_ANGSTROM: Mapping[str, float] = {
    "H": 0.31,
    "B": 0.84,
    "C": 0.76,
    "N": 0.71,
    "O": 0.66,
    "F": 0.57,
    "Si": 1.11,
    "P": 1.07,
    "S": 1.05,
    "Cl": 1.02,
    "Br": 1.20,
    "I": 1.39,
}


def covalent_bonds(
    geometry: XYZGeometry,
    indices: Sequence[int] | None = None,
    *,
    scale: float = 1.25,
    inclusive: bool = True,
) -> set[tuple[int, int]]:
    """Return atom pairs closer than ``scale`` times their summed covalent radii.

    Only pairs within ``indices`` (every atom by default) are tested. Each pair
    is ordered as its atoms appear in ``indices``. A pair exactly at the cutoff
    counts as bonded only when ``inclusive`` is true.
    """

    selected = (
        tuple(range(geometry.atom_count))
        if indices is None
        else tuple(int(index) for index in indices)
    )
    radii: dict[int, float] = {}
    for index in selected:
        element = geometry.atoms[index].element
        if element not in COVALENT_RADII_ANGSTROM:
            raise ValueError(f"no covalent radius is configured for element {element}")
        radii[index] = COVALENT_RADII_ANGSTROM[element]
    bonds: set[tuple[int, int]] = set()
    for position, first in enumerate(selected):
        coordinates = geometry.atoms[first].coordinates
        for second in selected[position + 1 :]:
            distance = math.sqrt(
                sum(
                    (a - b) * (a - b)
                    for a, b in zip(coordinates, geometry.atoms[second].coordinates)
                )
            )
            cutoff = scale * (radii[first] + radii[second])
            if distance < cutoff or (inclusive and distance == cutoff):
                bonds.add((first, second))
    return bonds


__all__ = ["COVALENT_RADII_ANGSTROM", "covalent_bonds"]
