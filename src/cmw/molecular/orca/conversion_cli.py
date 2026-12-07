"""Structured shell bridge for ORCA wavefunction conversion."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Sequence

from cmw.cli_output import fail, print_json

from .conversion import (
    finalize_molden_conversion,
    plan_molden_conversion,
    prepare_molden_conversion,
)


def _plan(args: argparse.Namespace, *, prepare: bool) -> int:
    plan = plan_molden_conversion(
        source_result=args.source,
        output_root=args.output,
        converter=args.converter,
        spin_mode=args.spin_mode,
    )
    print_json(prepare_molden_conversion(plan) if prepare else plan.to_dict())
    return 10 if plan.reusable else 0


def _finalize(args: argparse.Namespace) -> int:
    print_json(
        finalize_molden_conversion(
            plan_path=args.plan, process_exit_code=args.process_exit_code
        )
    )
    return 0


def _common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--converter", type=Path, required=True)
    parser.add_argument(
        "--spin-mode", choices=("restricted", "unrestricted"), required=True
    )


def build_parser(prog: str | None = None) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=prog, description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    plan = sub.add_parser("plan")
    _common(plan)
    plan.set_defaults(handler=lambda args: _plan(args, prepare=False))
    prepare = sub.add_parser("prepare")
    _common(prepare)
    prepare.set_defaults(handler=lambda args: _plan(args, prepare=True))
    finalize = sub.add_parser("finalize")
    finalize.add_argument("--plan", type=Path, required=True)
    finalize.add_argument("--process-exit-code", type=int, required=True)
    finalize.set_defaults(handler=_finalize)
    return parser


def main(argv: Sequence[str] | None = None, *, prog: str | None = None) -> int:
    args = build_parser(prog).parse_args(argv)
    try:
        return int(args.handler(args))
    except (OSError, UnicodeError, ValueError, KeyError, TypeError) as exc:
        return fail(
            getattr(exc, "code", "INVALID_ARGUMENT"), str(exc), exit_code=64,
            error=type(exc).__name__,
        )


if __name__ == "__main__":
    raise SystemExit(main())
