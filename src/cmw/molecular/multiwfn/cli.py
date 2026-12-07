"""Machine-readable shell bridge for the Multiwfn runtime."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Sequence

from cmw.cli_output import fail, print_json
from cmw.core.execution_profiles import load_execution_profiles
from cmw.core.process_health import format_status_line
from cmw.core.provenance import atomic_write_json

from .runtime import parallelism_warning, prepare_runtime, sample_health


def _prepare(args: argparse.Namespace) -> int:
    execution_profile = (
        load_execution_profiles(args.execution_config).selected
        if args.execution_config is not None
        else None
    )
    runtime = prepare_runtime(
        attempt_directory=args.attempt_directory,
        executable=args.multiwfn_exe,
        settings_source=args.settings_source,
        cli_threads=args.threads,
        execution_profile=execution_profile,
    )
    atomic_write_json(args.metadata, {"schema_version": 1, "runtime": runtime.to_dict()})
    print_json(runtime.to_dict())
    return 0


def _health(args: argparse.Namespace) -> int:
    report, _ = sample_health(args.pid, args.state, args.activity)
    observation = parallelism_warning(args.threads, report)
    result = {
        "state": report.assessment.state.value,
        "reason": report.assessment.reason,
        "status_line": format_status_line(report),
        "effective_cores": observation.effective_cores,
        "warning": observation.warning,
        "diagnostic_only": True,
        "process_count": report.snapshot.process_count,
        "aggregate_cpu_percent": report.snapshot.cpu_percent,
        "aggregate_rss_bytes": report.snapshot.rss_bytes,
        "cumulative_cpu_seconds": report.snapshot.cumulative_cpu_seconds,
    }
    if args.history is not None:
        args.history.parent.mkdir(parents=True, exist_ok=True)
        with args.history.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(result, sort_keys=True) + "\n")
    print_json(result)
    return 0


def build_parser(prog: str | None = None) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=prog, description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    prepare = sub.add_parser("prepare")
    prepare.add_argument("--attempt-directory", type=Path, required=True)
    prepare.add_argument("--metadata", type=Path, required=True)
    prepare.add_argument("--multiwfn-exe")
    prepare.add_argument("--settings-source", type=Path)
    prepare.add_argument("--threads")
    prepare.add_argument("--execution-config", type=Path)
    prepare.set_defaults(handler=_prepare)
    health = sub.add_parser("health")
    health.add_argument("--pid", type=int, required=True)
    health.add_argument("--state", type=Path, required=True)
    health.add_argument("--activity", type=Path, action="append", default=[])
    health.add_argument("--threads", type=int, required=True)
    health.add_argument("--history", type=Path)
    health.set_defaults(handler=_health)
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
