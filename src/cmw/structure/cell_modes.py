"""ASE-free cell-mode and vacuum defaults shared by conversion and its CLIs.

Kept apart from :mod:`cmw.structure.conversion` so that registering the
structure commands does not import ASE, SciPy or NumPy.
"""

from __future__ import annotations

from typing import Literal


RequestedCellMode = Literal["auto", "orthorhombic", "cubic"]
CELL_MODES: tuple[RequestedCellMode, ...] = ("auto", "orthorhombic", "cubic")
DEFAULT_VACUUM_ANGSTROM = 10.0

__all__ = ["CELL_MODES", "DEFAULT_VACUUM_ANGSTROM", "RequestedCellMode"]
