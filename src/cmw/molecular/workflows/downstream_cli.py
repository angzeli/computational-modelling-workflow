"""Machine-readable shell bridge for FMO and ESP Multiwfn workflows."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any, Mapping, Sequence

from cmw.cli_output import fail, print_json
from cmw.core.lock_cli import add_lock_commands
from cmw.molecular.multiwfn.adapter import MultiwfnAdapterError
from cmw.molecular.multiwfn.runtime import resolve_threads

from .multiwfn_analysis import (
    AnalysisOperation,
    diagnose_density,
    finalize_analysis,
    normalize_outputs,
    plan_analysis,
    prepare_analysis,
    write_menu,
)


def _plan(args: argparse.Namespace) -> int:
    plan = plan_analysis(
        operation=AnalysisOperation(args.operation),
        source_path=args.source,
        output_root=args.output,
        grid_spacing_bohr=args.grid_spacing_bohr,
        threads=resolve_threads(cli_value=args.threads),
        fragment_path=args.fragments,
        igmh_config_path=args.config,
        grid_origin_bohr=tuple(args.grid_origin_bohr) if args.grid_origin_bohr else None,
        grid_dimensions=tuple(args.grid_dimensions) if args.grid_dimensions else None,
    )
    print_json(plan)
    return 0


def _prepare(args: argparse.Namespace) -> int:
    plan = plan_analysis(
        operation=AnalysisOperation(args.operation),
        source_path=args.source,
        output_root=args.output,
        grid_spacing_bohr=args.grid_spacing_bohr,
        threads=resolve_threads(cli_value=args.threads),
        fragment_path=args.fragments,
        igmh_config_path=args.config,
        grid_origin_bohr=tuple(args.grid_origin_bohr) if args.grid_origin_bohr else None,
        grid_dimensions=tuple(args.grid_dimensions) if args.grid_dimensions else None,
    )
    if plan["reuse"]["reuse"]:
        print_json(plan)
        return 10
    print_json(prepare_analysis(plan))
    return 0


def _menu(args: argparse.Namespace) -> int:
    print_json(
        write_menu(
            target_path=args.target,
            runtime_path=args.runtime,
            destination=args.destination,
        )
    )
    return 0


def _finalize(args: argparse.Namespace) -> int:
    record = finalize_analysis(
        target_path=args.target,
        runtime_path=args.runtime,
        menu_path=args.menu,
        attempt_directory=args.attempt_directory,
        process_exit_code=args.process_exit_code,
        repository=args.repository,
    )
    print_json(record)
    return 0


def _normalize(args: argparse.Namespace) -> int:
    print_json(
        normalize_outputs(
            target_path=args.target, attempt_directory=args.attempt_directory
        )
    )
    return 0


def _diagnostics_summary(report: Mapping[str, Any]) -> str:
    metrics = report["metrics"]
    discrepancy = report["electron_discrepancy"]
    lines = [
        "[DIAGNOSTICS] %s: boundary max %.3e (%s), integral %.4f, electron discrepancy %s; %s" % (
            report["status"], metrics["max_boundary_density"], metrics["max_boundary_face"],
            metrics["trapezoidal_integral"],
            "n/a" if discrepancy is None else "%+.4f" % discrepancy,
            report["diagnostics_path"],
        )
    ]
    lines.extend("[DIAGNOSTICS] " + reason for reason in report["reasons"])
    return "\n".join(lines)


def _diagnose(args: argparse.Namespace) -> int:
    report = diagnose_density(
        args.result, output_path=args.diagnostics_output, isovalue=args.isovalue,
        max_boundary_density=args.max_boundary_density,
        max_electron_discrepancy=args.max_electron_discrepancy,
    )
    summary = _diagnostics_summary(report) if args.stderr_summary else None
    print_json(report)
    if summary is not None:
        print(summary, file=sys.stderr)
    return 3 if report["status"] == "FAIL" else 0


def _common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--operation", choices=[item.value for item in AnalysisOperation], required=True
    )
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--grid-spacing-bohr", type=float)
    parser.add_argument("--grid-origin-bohr", type=float, nargs=3, metavar=("X", "Y", "Z"))
    parser.add_argument("--grid-dimensions", type=int, nargs=3, metavar=("NX", "NY", "NZ"))
    parser.add_argument("--fragments", type=Path)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--threads")


def build_parser(prog: str | None = None) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=prog, description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    plan = sub.add_parser("plan")
    _common(plan)
    plan.set_defaults(handler=_plan)
    prepare = sub.add_parser("prepare")
    _common(prepare)
    prepare.set_defaults(handler=_prepare)
    menu = sub.add_parser("menu")
    menu.add_argument("--target", type=Path, required=True)
    menu.add_argument("--runtime", type=Path, required=True)
    menu.add_argument("--destination", type=Path, required=True)
    menu.set_defaults(handler=_menu)
    normalize = sub.add_parser("normalize")
    normalize.add_argument("--target", type=Path, required=True)
    normalize.add_argument("--attempt-directory", type=Path, required=True)
    normalize.set_defaults(handler=_normalize)
    finalize = sub.add_parser("finalize")
    finalize.add_argument("--target", type=Path, required=True)
    finalize.add_argument("--runtime", type=Path, required=True)
    finalize.add_argument("--menu", type=Path, required=True)
    finalize.add_argument("--attempt-directory", type=Path, required=True)
    finalize.add_argument("--process-exit-code", type=int, required=True)
    finalize.add_argument("--repository", type=Path)
    finalize.set_defaults(handler=_finalize)
    diagnose = sub.add_parser("diagnose", help="advisory density-cube diagnostics for an ESP result")
    diagnose.add_argument("--result", type=Path, required=True)
    diagnose.add_argument("--diagnostics-output", type=Path)
    diagnose.add_argument("--isovalue", type=float, default=0.001)
    diagnose.add_argument("--max-boundary-density", type=float)
    diagnose.add_argument("--max-electron-discrepancy", type=float)
    diagnose.add_argument(
        "--stderr-summary", action="store_true",
        help="also print the human-readable summary to stderr",
    )
    diagnose.set_defaults(handler=_diagnose)
    add_lock_commands(sub, require_job_id=True)
    return parser


def main(argv: Sequence[str] | None = None, *, prog: str | None = None) -> int:
    args = build_parser(prog).parse_args(argv)
    try:
        return int(args.handler(args))
    except MultiwfnAdapterError as exc:
        return fail(exc.code, exc.reason, exit_code=64, details=dict(exc.details))
    except (
        OSError,
        UnicodeError,
        ValueError,
        KeyError,
        TypeError,
        RuntimeError,
    ) as exc:
        return fail(
            getattr(exc, "code", "INVALID_ARGUMENT"), str(exc), exit_code=64,
            error=type(exc).__name__,
        )


if __name__ == "__main__":
    raise SystemExit(main())
