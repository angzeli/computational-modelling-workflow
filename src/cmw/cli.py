"""Canonical command-line interface for CMW platform operations."""

from __future__ import annotations

import argparse
import importlib
import json
from pathlib import Path
import sys
from typing import Sequence

from cmw.core.attempt_cleanup import (
    CLEANUP_TOOL_VERSION,
    DEFAULT_DIAGNOSTIC_TAIL_BYTES,
    DEFAULT_TOMBSTONE_MAX_BYTES,
    CleanupError,
    CleanupExitCode,
    CleanupMode,
    apply_cleanup_plan,
    build_cleanup_plan,
    cleanup_exit_code,
    format_cleanup_plan,
)
from cmw.core.execution_layout import (
    ExecutionLayoutVersion,
    format_layout_status,
    resolve_recorded_layout,
)
from cmw.core.provenance import atomic_write_json


# Fixed installed entry points; enumerating support must not import optional
# scientific providers merely to explain why one of them is missing.
COMMAND_MODULES = {
    'cleanup-attempts': 'core/attempt_cleanup.py',
    'migrate-execution-layout': 'maintenance/layout_migration.py',
    'execution-layout-status': 'core/execution_layout.py',
    'jobs': 'jobs/cli.py', 'nodes': 'nodes/cli.py', 'vasp': 'periodic/vasp/cli.py',
    'structure': 'structure/embedding.py', 'doctor': 'doctor/cli.py',
    'orca': 'molecular/orca/cli.py', 'multiwfn': 'molecular/multiwfn/cli.py',
    'workflows': 'molecular/workflows/cli.py', 'scratch': 'core/external_scratch_cli.py',
    'storage': 'core/storage_cli.py',
}
# Runner scripts and recorded job argv invoke these bridges as `python -m
# MODULE`; `cmw GROUP [OPERATION] ARGS…` forwards ARGS to the same main(argv)
# before any cmw parsing, so output, errors and exit codes are the module's own.
DELEGATED_COMMANDS = {
    ('orca',): 'cmw.molecular.orca.cli',
    ('orca', 'convert'): 'cmw.molecular.orca.conversion_cli',
    ('multiwfn',): 'cmw.molecular.multiwfn.cli',
    ('multiwfn', 'ifct'): 'cmw.molecular.multiwfn.ifct_job',
    ('workflows',): 'cmw.molecular.workflows.cli',
    ('workflows', 'downstream'): 'cmw.molecular.workflows.downstream_cli',
    ('workflows', 'intermolecular-led'): 'cmw.molecular.workflows.intermolecular_led_cli',
    ('structure', 'xyz-to-poscar'): 'cmw.structure.cli',
    ('scratch',): 'cmw.core.external_scratch_cli',
    ('storage',): 'cmw.core.storage_cli',
}
_DELEGATED_GROUP_HELP = {
    'orca': "ORCA stage bridge (prepare, status, finalize, reuse, summarize, lock, …); 'orca convert' converts wavefunctions",
    'multiwfn': "Multiwfn runtime bridge (prepare, health); 'multiwfn ifct' prepares/finalizes IFCT",
    'workflows': "OPT/FREQ/SP workflow state (plan, init, next, advance); 'workflows downstream' and "
                 "'workflows intermolecular-led' for cube and LED bridges",
    'scratch': 'external scratch transactions (prepare, running, copy-back, fail, cleanup, inspect)',
    'storage': 'check immediately allocatable filesystem capacity before a launch',
}
# The one-time layout migration is imported only when its command runs, so the
# parser spells out the patch-or-block MutableBackupStrategy values and leaves
# the numeric limits to MutableBackupPolicy defaults.
_LARGE_RECORD_POLICIES = ("STRUCTURED_INVERSE_PATCH", "BLOCK_UNSAFE_LARGE_RECORD")
_MUTABLE_POLICY_OPTIONS = (
    "full_copy_max_bytes",
    "structured_patch_max_changed_fields",
    "structured_patch_max_line_bytes",
    "structured_patch_max_backup_bytes",
    "large_record_policy",
)


def _cleanup_attempts(args: argparse.Namespace) -> int:
    if not args.superseded_only:
        raise CleanupError(
            "SUPERSEDED_ONLY_REQUIRED",
            "v1 cleanup requires --superseded-only; canonical/current deletion is unsupported",
            CleanupExitCode.INVALID_ARGUMENT,
        )
    plan = build_cleanup_plan(
        args.campaign,
        mode=args.mode,
        reason=args.reason,
        tombstone_max_bytes=args.tombstone_max_bytes,
        diagnostic_tail_bytes=args.diagnostic_tail_bytes,
    )
    if not args.apply:
        payload = {"operation": "DRY_RUN", "mutated": False, "plan": plan.to_dict()}
        print(json.dumps(payload, indent=2, sort_keys=True) if args.json else format_cleanup_plan(plan))
        return int(cleanup_exit_code(plan))
    result = apply_cleanup_plan(
        plan,
        confirm_plan=args.confirm_plan,
        reason=args.reason,
        tombstone_max_bytes=args.tombstone_max_bytes,
        diagnostic_tail_bytes=args.diagnostic_tail_bytes,
    )
    payload = {"operation": "APPLY", "plan": plan.to_dict(), "result": result.to_dict()}
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(format_cleanup_plan(plan))
        print(
            f"applied: {result.status}; transaction: {result.transaction_id or '-'}; "
            f"cleaned: {result.attempts_cleaned}; removed: {result.bytes_removed} bytes"
        )
    return int(cleanup_exit_code(plan, result))


def _migrate_execution_layout(args: argparse.Namespace) -> int:
    from cmw.maintenance.layout_migration import (
        LayoutMigrationError,
        apply_migration_plan,
        audit_migration,
        build_migration_plan,
        format_migration_plan,
        resume_migration,
        rollback_migration,
    )
    from cmw.maintenance.mutable_metadata import MutableBackupPolicy

    if args.resume or args.rollback or args.audit:
        if not args.transaction:
            raise LayoutMigrationError(
                "TRANSACTION_REQUIRED",
                "--resume/--rollback/--audit requires --transaction",
                2,
            )
        if not args.audit and args.evidence_dir is None:
            raise LayoutMigrationError(
                "EVIDENCE_DIRECTORY_REQUIRED",
                "recovery requires --evidence-dir",
                2,
            )
        if args.audit:
            result = audit_migration(
                args.campaign, transaction_id=args.transaction
            )
        else:
            result = (
                resume_migration(
                    args.campaign,
                    transaction_id=args.transaction,
                    evidence_directory=args.evidence_dir,
                )
                if args.resume
                else rollback_migration(
                    args.campaign,
                    transaction_id=args.transaction,
                    evidence_directory=args.evidence_dir,
                )
            )
        print(json.dumps(result, indent=2, sort_keys=True) if args.json else f"migration: {result['status']}")
        return 0
    plan = build_migration_plan(
        args.campaign,
        source_version=ExecutionLayoutVersion(args.source_version),
        destination_version=ExecutionLayoutVersion(args.destination_version),
        short_id_width=args.short_id_width,
        include_roots=args.include_root,
        mutable_backup_policy=MutableBackupPolicy(
            **{
                name: getattr(args, name)
                for name in _MUTABLE_POLICY_OPTIONS
                if getattr(args, name) is not None
            },
            overlay_only_records=tuple(
                str(path.expanduser().resolve()) for path in args.overlay_only_record
            ),
        ),
    )
    if args.plan_output is not None:
        atomic_write_json(args.plan_output.expanduser().resolve(), plan.to_dict())
    if not args.apply:
        payload = {"operation": "DRY_RUN", "mutated": False, "plan": plan.to_dict()}
        print(json.dumps(payload, indent=2, sort_keys=True) if args.json else format_migration_plan(plan))
        return 11 if plan.blockers else 0
    if not args.confirm_plan:
        raise LayoutMigrationError(
            "CONFIRM_PLAN_REQUIRED",
            "--apply requires the exact dry-run --confirm-plan SHA-256",
            2,
        )
    if args.evidence_dir is None:
        raise LayoutMigrationError(
            "EVIDENCE_DIRECTORY_REQUIRED",
            "--apply requires --evidence-dir outside the campaign",
            2,
        )
    result = apply_migration_plan(
        plan,
        confirm_plan=args.confirm_plan,
        evidence_directory=args.evidence_dir,
    )
    payload = {"operation": "APPLY", "plan": plan.to_dict(), "result": dict(result)}
    print(json.dumps(payload, indent=2, sort_keys=True) if args.json else f"migration: {result['status']}")
    return 0


def _execution_layout_status(args: argparse.Namespace) -> int:
    layout_path = args.layout.expanduser().resolve(strict=True)
    layout = resolve_recorded_layout(
        json.loads(layout_path.read_text(encoding="utf-8")),
        metadata_path=layout_path,
    )
    if args.json:
        payload = {
            "layout_version": layout.version.value,
            "system": layout.system_identifier,
            "stage": layout.workflow_node_identifier,
            "target": layout.display_target_identifier,
            "attempt": layout.attempt_identifier,
            "path": str(layout.working_directory),
        }
        if args.verbose:
            payload["full_target_id"] = layout.target_identifier
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(format_layout_status(layout, verbose=args.verbose))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="cmw", description=__doc__)
    from cmw.doctor.service import distribution_version
    parser.add_argument("--version", action="version", version="CMW distribution " + distribution_version())
    subcommands = parser.add_subparsers(dest="command", required=True)
    cleanup = subcommands.add_parser(
        "cleanup-attempts",
        help="dry-run or apply crash-safe cleanup of provably superseded attempts",
        description=(
            "Build a deterministic cleanup plan first. The default is a read-only "
            "minimal-provenance dry run; purge is irreversible and requires the exact plan hash."
        ),
        epilog=(
            "Examples:\n"
            "  cmw cleanup-attempts --campaign /path/to/campaign --superseded-only\n"
            "  cmw cleanup-attempts --campaign /path/to/campaign --superseded-only "
            "--mode minimal-provenance --apply\n"
            "  cmw cleanup-attempts --campaign /path/to/campaign --superseded-only "
            "--mode purge --apply --confirm-plan FULL_SHA256"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    cleanup.add_argument("--campaign", type=Path, required=True, help="campaign path or registered campaign id")
    cleanup.add_argument(
        "--superseded-only",
        action="store_true",
        help="required v1 safety scope; never select canonical/current attempts",
    )
    cleanup.add_argument(
        "--mode",
        choices=tuple(item.value for item in CleanupMode),
        default=CleanupMode.MINIMAL_PROVENANCE.value,
    )
    cleanup.add_argument("--apply", action="store_true", help="apply the displayed fresh plan")
    cleanup.add_argument("--confirm-plan", help="exact 64-character plan SHA-256 required for purge")
    cleanup.add_argument("--reason", help="operator-supplied cleanup reason")
    cleanup.add_argument("--json", action="store_true", help="emit one machine-readable JSON document")
    cleanup.add_argument(
        "--tombstone-max-bytes",
        type=int,
        default=DEFAULT_TOMBSTONE_MAX_BYTES,
        help=f"maximum minimal-provenance tombstone size (default: {DEFAULT_TOMBSTONE_MAX_BYTES})",
    )
    cleanup.add_argument(
        "--diagnostic-tail-bytes",
        type=int,
        default=DEFAULT_DIAGNOSTIC_TAIL_BYTES,
        help=f"maximum retained diagnostic tail (default: {DEFAULT_DIAGNOSTIC_TAIL_BYTES})",
    )
    cleanup.set_defaults(handler=_cleanup_attempts)
    migration = subcommands.add_parser(
        "migrate-execution-layout",
        help="plan or apply a crash-safe execution-layout migration",
        description=(
            "Build a deterministic v1-to-v2 plan. Dry run is the default; apply "
            "requires its exact plan hash and an external evidence directory."
        ),
    )
    migration.add_argument("--campaign", type=Path, required=True)
    migration.add_argument(
        "--from",
        dest="source_version",
        choices=("v1",),
        default="v1",
    )
    migration.add_argument(
        "--to",
        dest="destination_version",
        choices=("v2",),
        default="v2",
    )
    migration.add_argument("--short-id-width", type=int, default=12)
    migration.add_argument(
        "--include-root",
        type=Path,
        action="append",
        default=[],
        help="migrate only v1 targets whose recorded scientific leaf is under this root",
    )
    migration.add_argument("--apply", action="store_true")
    migration.add_argument("--confirm-plan")
    migration.add_argument("--evidence-dir", type=Path)
    migration.add_argument("--plan-output", type=Path)
    migration.add_argument(
        "--full-copy-max-bytes",
        type=int,
        help="maximum mutable-record size eligible for an exact full-copy backup",
    )
    migration.add_argument("--structured-patch-max-changed-fields", type=int)
    migration.add_argument("--structured-patch-max-line-bytes", type=int)
    migration.add_argument("--structured-patch-max-backup-bytes", type=int)
    migration.add_argument("--large-record-policy", choices=_LARGE_RECORD_POLICIES)
    migration.add_argument(
        "--overlay-only-record",
        type=Path,
        action="append",
        default=[],
        help="leave this resolver-backed record byte-identical and use the migration registry",
    )
    recovery = migration.add_mutually_exclusive_group()
    recovery.add_argument("--resume", action="store_true")
    recovery.add_argument("--rollback", action="store_true")
    recovery.add_argument("--audit", action="store_true")
    migration.add_argument("--transaction")
    migration.add_argument("--json", action="store_true")
    migration.set_defaults(handler=_migrate_execution_layout)
    layout_status = subcommands.add_parser(
        "execution-layout-status",
        help="show a readable v1/v2 attempt identity",
    )
    layout_status.add_argument("--layout", type=Path, required=True)
    layout_status.add_argument("--verbose", action="store_true")
    layout_status.add_argument("--json", action="store_true")
    layout_status.set_defaults(handler=_execution_layout_status)
    from cmw.jobs.cli import register
    register(subcommands)
    from cmw.nodes.cli import register as register_nodes
    register_nodes(subcommands)
    from cmw.periodic.vasp.cli import register as register_vasp
    register_vasp(subcommands)
    from cmw.structure.embedding import register as register_structure
    register_structure(subcommands)
    from cmw.doctor.cli import register as register_doctor
    register_doctor(subcommands)
    for name, text in _DELEGATED_GROUP_HELP.items():
        group = subcommands.add_parser(name, help=text, add_help=False)
        group.add_argument("arguments", nargs=argparse.REMAINDER)
        group.set_defaults(handler=lambda args, name=name: run_delegated([name, *args.arguments]))
    return parser


def _delegated_command(values: Sequence[str]) -> tuple[str, list[str]] | None:
    for length in (2, 1):
        prefix = tuple(values[:length])
        if len(prefix) == length and prefix in DELEGATED_COMMANDS:
            return DELEGATED_COMMANDS[prefix], list(values[length:])
    return None


def run_delegated(values: Sequence[str]) -> int:
    """Run `cmw GROUP …` through the module bridge that owns GROUP."""

    module_name, arguments = _delegated_command(values)
    prog = " ".join(("cmw", *values[:len(values) - len(arguments)]))
    result = importlib.import_module(module_name).main(arguments, prog=prog)
    return 0 if result is None else int(result)


def _layout_migration_errors() -> tuple[type[Exception], ...]:
    """Match migration failures without importing the maintenance package."""

    module = sys.modules.get("cmw.maintenance.layout_migration")
    return (module.LayoutMigrationError,) if module is not None else ()


def main(argv: Sequence[str] | None = None) -> int:
    values = list(sys.argv[1:] if argv is None else argv)
    if _delegated_command(values) is not None:
        return run_delegated(values)
    # Doctor/version remain usable when scientific command dependencies are broken.
    if values and values[0] == 'doctor':
        parser = argparse.ArgumentParser(prog='cmw', description=__doc__)
        from cmw.doctor.cli import register as register_doctor
        register_doctor(parser.add_subparsers(dest='command', required=True))
    elif values == ['--version']:
        from cmw.doctor.service import distribution_version
        print('CMW distribution ' + distribution_version())
        return 0
    else:
        parser = build_parser()
    try:
        args = parser.parse_args(values)
        return int(args.handler(args))
    except CleanupError as exc:
        json_requested = bool("--json" in (argv if argv is not None else sys.argv[1:]))
        payload = {"status": "FAILED", "code": exc.code, "reason": str(exc), "exit_code": int(exc.exit_code)}
        if json_requested:
            print(json.dumps(payload, indent=2, sort_keys=True))
        else:
            print(f"cmw cleanup-attempts: {exc.code}: {exc}", file=sys.stderr)
        return int(exc.exit_code)
    except _layout_migration_errors() as exc:
        json_requested = bool("--json" in (argv if argv is not None else sys.argv[1:]))
        payload = {
            "status": "FAILED",
            "code": exc.code,
            "reason": str(exc),
            "exit_code": int(exc.exit_code),
        }
        if json_requested:
            print(json.dumps(payload, indent=2, sort_keys=True))
        else:
            print(f"cmw migrate-execution-layout: {exc.code}: {exc}", file=sys.stderr)
        return int(exc.exit_code)
    except ModuleNotFoundError as exc:
        from cmw.cli_output import missing_structure_dependency

        hint = missing_structure_dependency(exc)
        if hint is None:
            raise
        json_requested = bool("--json" in (argv if argv is not None else sys.argv[1:]))
        if json_requested:
            print(json.dumps({"status": "FAILED", "code": "DEPENDENCY_MISSING", "reason": hint,
                              "exit_code": 2}, indent=2, sort_keys=True))
        else:
            print(f"cmw: DEPENDENCY_MISSING: {hint}", file=sys.stderr)
        return 2
    except (OSError, UnicodeError, ValueError, KeyError, TypeError) as exc:
        payload = {
            "status": "FAILED",
            "code": "INVALID_ARGUMENT",
            "reason": str(exc),
            "exit_code": int(CleanupExitCode.INVALID_ARGUMENT),
        }
        json_requested = bool("--json" in (argv if argv is not None else sys.argv[1:]))
        if json_requested:
            print(json.dumps(payload, indent=2, sort_keys=True))
        else:
            print(f"cmw: INVALID_ARGUMENT: {exc}", file=sys.stderr)
        return int(CleanupExitCode.INVALID_ARGUMENT)


if __name__ == "__main__":
    raise SystemExit(main())
