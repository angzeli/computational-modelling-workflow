"""Convert a molecular XYZ file to a validated VASP POSCAR vacuum cell."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Sequence

from cmw.cli_output import fail, missing_structure_dependency, print_json

from .cell_modes import CELL_MODES


def build_parser(prog: str | None = None) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=prog, description=__doc__)
    parser.add_argument("input_xyz", type=Path)
    parser.add_argument("--output", type=Path, default=Path("POSCAR"))
    parser.add_argument("--vacuum", type=float, default=10.0, metavar="ANGSTROM")
    parser.add_argument("--cell-mode", choices=CELL_MODES, default="auto")
    parser.add_argument(
        "--net-charge",
        type=int,
        default=0,
        help="formal total molecular charge supplied by the caller (default: 0)",
    )
    parser.add_argument("--species-order", nargs="+", metavar="ELEMENT")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="validate and display the proposed conversion without writing files",
    )
    return parser


def main(argv: Sequence[str] | None = None, *, prog: str | None = None) -> int:
    args = build_parser(prog).parse_args(argv)
    try:
        # ASE-backed; imported after parsing so --help and refusals need no extra.
        from .conversion import inspect_xyz_to_poscar, xyz_to_poscar
    except ModuleNotFoundError as exc:
        hint = missing_structure_dependency(exc)
        if hint is None:
            raise
        return fail("DEPENDENCY_MISSING", hint, exit_code=64, error=type(exc).__name__)
    try:
        if args.dry_run:
            result = inspect_xyz_to_poscar(
                args.input_xyz,
                vacuum=args.vacuum,
                cell_mode=args.cell_mode,
                net_charge=args.net_charge,
                species_order=args.species_order,
            )
        else:
            result = xyz_to_poscar(
                args.input_xyz,
                args.output,
                vacuum=args.vacuum,
                cell_mode=args.cell_mode,
                net_charge=args.net_charge,
                species_order=args.species_order,
            )
        print_json(result)
        return 0
    except (OSError, UnicodeError, ValueError, TypeError, RuntimeError) as exc:
        return fail(
            getattr(exc, "code", "INVALID_ARGUMENT"), str(exc), exit_code=64,
            error=type(exc).__name__,
        )


if __name__ == "__main__":
    raise SystemExit(main())
