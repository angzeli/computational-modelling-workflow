"""Machine-readable shell bridge for ORCA runtime semantics."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from cmw.cli_output import fail, print_json
from cmw.core.artifacts import Artifact, artifact_from_dict
from cmw.core.execution_layout import ExecutionLayout, resolve_recorded_layout
from cmw.core.execution_profiles import load_execution_profiles
from cmw.core.job import GeometryLineage
from cmw.core.lock_cli import add_lock_commands
from cmw.core.plan_materialization import ExecutionPlan, WorkflowPlanMaterializer
from cmw.core.provenance import atomic_write_json
from cmw.core.structure_artifacts import structure_artifact_from_file

from .geometry import OrcaGeometryInput, prepare_orca_geometry_input
from .input import (
    OrcaResources,
    OrcaStageSpec,
    make_target_from_geometry_input,
    render_orca_input,
    resolve_orca_resources,
)
from .job import check_reuse, finalize_attempt, revalidate_attempt, write_target
from .runtime import (
    materialize_orca_runtime_contract,
    prepare_orca_runtime,
    runtime_environment,
    runtime_environment_exports,
    validate_orca_runtime_contract,
)
from .renderer import ORCA_RENDERER_ID, OrcaExecutionRenderer
from .status import FrequencyPolicy, StageType, classify_execution, read_orca_output, validate_stage


def _prepare(args: argparse.Namespace) -> int:
    spec = OrcaStageSpec(StageType(args.stage), args.keywords, tuple(args.block))
    execution: dict[str, object] | None = None
    if args.execution_config is not None:
        resolved = resolve_orca_resources(
            load_execution_profiles(Path(args.execution_config)).selected
        )
        if args.nprocs is not None and args.nprocs != resolved.resources.nprocs:
            raise ValueError("explicit nprocs contradicts the execution profile")
        if (
            args.maxcore is not None
            and args.maxcore != resolved.resources.maxcore_mb_per_process
        ):
            raise ValueError("explicit maxcore contradicts the execution profile")
        resources = resolved.resources
        execution = resolved.to_dict()
    else:
        resources = OrcaResources(
            args.nprocs if args.nprocs is not None else 1,
            args.maxcore if args.maxcore is not None else 1000,
        )
    input_path = Path(args.input)
    source_artifact = structure_artifact_from_file(
        Path(args.structure).resolve(),
        source=args.lineage_source,
        charge=args.charge,
        multiplicity=args.multiplicity,
        provenance={"adapter": "cmw.molecular.orca.cli"},
    )
    geometry_path = (input_path.parent / "input.xyz").resolve()
    geometry_input = prepare_orca_geometry_input(
        source_artifact,
        geometry_path,
        provenance={"preparation": "orca_cli"},
    )
    target = make_target_from_geometry_input(geometry_input, spec=spec)
    lineage = GeometryLineage(
        source=args.lineage_source,
        geometry_sha256=target.geometry_sha256,
        parent_stage=args.parent_stage or None,
        parent_target_id=args.parent_target_id or None,
        parent_artifact_sha256=args.parent_artifact_sha256 or None,
    )
    geometry_contract_path = input_path.parent / "geometry-input.json"
    atomic_write_json(geometry_contract_path, geometry_input.to_dict())
    input_path.write_text(
        render_orca_input(
            geometry_input=geometry_input,
            charge=args.charge,
            multiplicity=args.multiplicity,
            spec=spec,
            resources=resources,
        ),
        encoding="utf-8",
    )
    write_target(Path(args.target), target, lineage)
    result: dict[str, object] = {
        "target_id": target.target_id,
        "input": str(input_path),
        "target": args.target,
        "resources": resources.to_dict(),
        "execution_intent": spec.execution_intent.to_dict(),
        "geometry_contract": str(geometry_contract_path),
        "geometry_input": geometry_input.to_dict(),
    }
    if execution is not None:
        result["execution"] = execution
    print_json(result)
    return 0


def _status(args: argparse.Namespace) -> int:
    evidence = read_orca_output(Path(args.output), stderr_path=Path(args.stderr) if args.stderr else None)
    execution = classify_execution(
        evidence, process_running=args.running, process_exit_code=args.process_exit_code
    )
    scientific = validate_stage(
        evidence,
        StageType(args.stage),
        execution=execution,
        frequency_policy=FrequencyPolicy(args.require_minimum, args.imaginary_tolerance),
    )
    print_json(
        {
            "schema_version": 1,
            "execution": {**execution.__dict__, "status": execution.status.value},
            "scientific": {**scientific.__dict__, "status": scientific.status.value, "stage_type": scientific.stage_type.value},
            "evidence": evidence.to_dict(),
        }
    )
    return 0 if scientific.valid else 70


def _finalize(args: argparse.Namespace) -> int:
    artifacts: dict[str, Path] = {}
    for value in args.artifact:
        role, separator, path = value.partition("=")
        if not separator or not role or not path:
            raise ValueError(f"invalid artifact declaration: {value!r}")
        artifacts[role] = Path(path)
    record = finalize_attempt(
        target_path=Path(args.target),
        metadata_path=Path(args.metadata),
        input_path=Path(args.input),
        output_path=Path(args.output),
        stderr_path=Path(args.stderr),
        process_exit_code=args.process_exit_code,
        executable={"path": args.orca_exe, "version": args.orca_version or None},
        resources={"nprocs": args.nprocs, "maxcore_mb_per_process": args.maxcore},
        artifacts=artifacts,
        repository=Path(args.repository) if args.repository else None,
        frequency_policy=FrequencyPolicy(args.require_minimum, args.imaginary_tolerance),
        parent_attempt_id=args.parent_attempt_id or None,
        execution_layout=(
            resolve_recorded_layout(
                json.loads(Path(args.layout).read_text(encoding="utf-8")),
                metadata_path=Path(args.layout),
            )
            if args.layout
            else None
        ),
        geometry_input=(
            OrcaGeometryInput.from_mapping(
                json.loads(Path(args.geometry_contract).read_text(encoding="utf-8"))
            )
            if args.geometry_contract
            else None
        ),
        geometry_contract_path=(
            Path(args.geometry_contract) if args.geometry_contract else None
        ),
    )
    print_json(record)
    return 0 if record["reusable"] else 70


def _reuse(args: argparse.Namespace) -> int:
    result = check_reuse(Path(args.target), Path(args.metadata))
    print_json(result)
    return 0 if result["reuse"] else 3


def _revalidate(args: argparse.Namespace) -> int:
    record = revalidate_attempt(
        target_path=Path(args.target),
        metadata_path=Path(args.metadata),
        reason=args.reason,
        repository=Path(args.repository) if args.repository else None,
        frequency_policy=FrequencyPolicy(
            args.require_minimum, args.imaginary_tolerance
        ),
    )
    print_json(record)
    return 0 if record["reusable"] else 70


def _runtime_prepare(args: argparse.Namespace) -> int:
    profile = load_execution_profiles(Path(args.execution_config)).selected
    record = prepare_orca_runtime(
        profile, orca_executable=Path(args.orca_exe)
    )
    atomic_write_json(Path(args.output), record)
    print_json(record)
    return 0


def _runtime_validate(args: argparse.Namespace) -> int:
    value = json.loads(Path(args.runtime).read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("ORCA runtime contract must be a mapping")
    record = validate_orca_runtime_contract(
        value, orca_executable=Path(args.orca_exe)
    )
    print_json(
        {
            "runtime_id": record["runtime_id"],
            "environment": runtime_environment(record),
            "launch_overlay": record["launch_overlay"],
            "validation": record["validation"],
        }
    )
    return 0


def _runtime_env(args: argparse.Namespace) -> int:
    if args.validated == "-":
        value = json.load(sys.stdin)
    else:
        value = json.loads(Path(args.validated).read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("validated ORCA runtime must be a mapping")
    inherited: dict[str, str] = {}
    for item in args.inherit:
        name, separator, current = item.partition("=")
        if not separator or not name:
            raise ValueError(f"invalid inherited variable: {item!r}")
        inherited[name] = current
    exports = runtime_environment_exports(value, inherited=inherited)
    if args.emit0:
        if any("\0" in item for _, item in exports):
            raise ValueError("ORCA runtime environment value contains NUL")
        sys.stdout.write("".join(f"{name}={item}\0" for name, item in exports))
    else:
        print_json({"exports": [{"name": name, "value": item} for name, item in exports]})
    return 0


def _runtime_materialize(args: argparse.Namespace) -> int:
    value = json.loads(Path(args.runtime).read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("ORCA runtime contract must be a mapping")
    record = materialize_orca_runtime_contract(
        value,
        orca_executable=Path(args.orca_exe),
        working_directory=Path(args.working_directory),
        copy_working_directory_overlay=args.copy_working_directory_overlay,
    )
    atomic_write_json(Path(args.output), record)
    print_json(record)
    return 0


def _artifact_manifest(path: str) -> dict[str, tuple[Artifact, ...]]:
    if not path:
        return {}
    value = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("artifact manifest must be a mapping")
    raw = value.get("artifacts_by_node", value)
    if not isinstance(raw, dict):
        raise ValueError("artifacts_by_node must be a mapping")
    parsed: dict[str, tuple[Artifact, ...]] = {}
    for node_id, artifacts in raw.items():
        values = artifacts if isinstance(artifacts, list) else [artifacts]
        if any(not isinstance(item, dict) for item in values):
            raise ValueError("artifact manifest entries must be objects")
        parsed[str(node_id)] = tuple(
            artifact_from_dict(dict(item)) for item in values
        )
    return parsed


def _materialize_plan(args: argparse.Namespace) -> int:
    raw_plan = json.loads(Path(args.plan).read_text(encoding="utf-8"))
    raw_runtime = json.loads(
        Path(args.runtime_contract).read_text(encoding="utf-8")
    )
    if not isinstance(raw_plan, dict):
        raise ValueError("execution plan must be a mapping")
    if not isinstance(raw_runtime, dict):
        raise ValueError("runtime contract must be a mapping")
    plan = ExecutionPlan.from_mapping(raw_plan)
    profile = load_execution_profiles(Path(args.execution_config)).selected
    materializer = WorkflowPlanMaterializer(
        {ORCA_RENDERER_ID: OrcaExecutionRenderer()}
    )
    result = materializer.materialize_node(
        plan,
        args.node,
        project_root=Path(args.project_root),
        system_identifier=args.system,
        resource_profile=profile,
        runtime_identity=raw_runtime,
        artifacts_by_node=_artifact_manifest(args.artifact_manifest),
    )
    print_json(result.to_dict())
    return 0


def _summarize(args: argparse.Namespace) -> int:
    from .summary import summarize, write_csv

    result = summarize(args.root)
    if args.csv:
        result["csv"] = str(write_csv(result, args.csv))
    print_json(result)
    return 0


def build_parser(prog: str | None = None) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=prog, description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    prepare = sub.add_parser("prepare")
    prepare.add_argument("--stage", choices=[item.value for item in StageType], required=True)
    prepare.add_argument("--structure", required=True)
    prepare.add_argument("--charge", type=int, required=True)
    prepare.add_argument("--multiplicity", type=int, required=True)
    prepare.add_argument("--keywords", required=True)
    prepare.add_argument("--block", action="append", default=[])
    prepare.add_argument("--nprocs", type=int)
    prepare.add_argument("--maxcore", type=int)
    prepare.add_argument("--execution-config")
    prepare.add_argument("--input", required=True)
    prepare.add_argument("--target", required=True)
    prepare.add_argument("--lineage-source", default="input_structure")
    prepare.add_argument("--parent-stage", default="")
    prepare.add_argument("--parent-target-id", default="")
    prepare.add_argument("--parent-artifact-sha256", default="")
    prepare.set_defaults(handler=_prepare)

    status = sub.add_parser("status")
    status.add_argument("--stage", choices=[item.value for item in StageType], required=True)
    status.add_argument("--output", required=True)
    status.add_argument("--stderr", default="")
    status.add_argument("--process-exit-code", type=int)
    status.add_argument("--running", action="store_true")
    status.add_argument("--require-minimum", action="store_true")
    status.add_argument("--imaginary-tolerance", type=float, default=0.0)
    status.set_defaults(handler=_status)

    summary = sub.add_parser(
        "summarize",
        help="read-only table of finalized ORCA stage records under a directory",
        description="List every ORCA stage job.json under ROOT with its recorded verdicts, final energy, "
                    "imaginary-frequency count, ORCA's printed thermochemistry and the restricted HOMO/LUMO "
                    "gap. Output files are read only while they match their recorded SHA-256; validity is "
                    "never re-judged and nothing is written except the optional new CSV.",
    )
    summary.add_argument("root", help="absolute directory to search (symbolic links are not followed)")
    summary.add_argument("--csv", help="also write the table to this new absolute file; never overwritten")
    summary.set_defaults(handler=_summarize)

    finalize = sub.add_parser("finalize")
    finalize.add_argument("--target", required=True)
    finalize.add_argument("--metadata", required=True)
    finalize.add_argument("--input", required=True)
    finalize.add_argument("--output", required=True)
    finalize.add_argument("--stderr", required=True)
    finalize.add_argument("--process-exit-code", type=int, required=True)
    finalize.add_argument("--orca-exe", required=True)
    finalize.add_argument("--orca-version", default="")
    finalize.add_argument("--nprocs", type=int, default=1)
    finalize.add_argument("--maxcore", type=int, default=1000)
    finalize.add_argument("--artifact", action="append", default=[])
    finalize.add_argument("--repository", default="")
    finalize.add_argument("--require-minimum", action="store_true")
    finalize.add_argument("--imaginary-tolerance", type=float, default=0.0)
    finalize.add_argument("--parent-attempt-id", default="")
    finalize.add_argument("--layout", default="")
    finalize.add_argument("--geometry-contract", default="")
    finalize.set_defaults(handler=_finalize)

    reuse = sub.add_parser("reuse")
    reuse.add_argument("--target", required=True)
    reuse.add_argument("--metadata", required=True)
    reuse.set_defaults(handler=_reuse)

    revalidate = sub.add_parser(
        "revalidate",
        help="re-evaluate immutable attempt evidence without rerunning ORCA",
    )
    revalidate.add_argument("--target", required=True)
    revalidate.add_argument("--metadata", required=True)
    revalidate.add_argument("--reason", required=True)
    revalidate.add_argument("--repository", default="")
    revalidate.add_argument("--require-minimum", action="store_true")
    revalidate.add_argument("--imaginary-tolerance", type=float, default=0.0)
    revalidate.set_defaults(handler=_revalidate)

    runtime_prepare = sub.add_parser("runtime-prepare")
    runtime_prepare.add_argument("--execution-config", required=True)
    runtime_prepare.add_argument("--orca-exe", required=True)
    runtime_prepare.add_argument("--output", required=True)
    runtime_prepare.set_defaults(handler=_runtime_prepare)

    runtime_validate = sub.add_parser("runtime-validate")
    runtime_validate.add_argument("--runtime", required=True)
    runtime_validate.add_argument("--orca-exe", required=True)
    runtime_validate.set_defaults(handler=_runtime_validate)

    runtime_env = sub.add_parser(
        "runtime-env",
        help="compose the ORCA launch environment from a runtime-validate result",
    )
    runtime_env.add_argument(
        "--validated", required=True, help="runtime-validate JSON file, or - for stdin"
    )
    runtime_env.add_argument(
        "--inherit", action="append", default=[], metavar="NAME=VALUE",
        help="the caller's current value; omitted names count as unset",
    )
    runtime_env.add_argument(
        "--emit0", action="store_true", help="print NUL-terminated NAME=value exports"
    )
    runtime_env.set_defaults(handler=_runtime_env)

    runtime_materialize = sub.add_parser("runtime-materialize")
    runtime_materialize.add_argument("--runtime", required=True)
    runtime_materialize.add_argument("--orca-exe", required=True)
    runtime_materialize.add_argument("--working-directory", required=True)
    runtime_materialize.add_argument(
        "--copy-working-directory-overlay", action="store_true"
    )
    runtime_materialize.add_argument("--output", required=True)
    runtime_materialize.set_defaults(handler=_runtime_materialize)

    materialize_plan = sub.add_parser(
        "materialize-plan",
        help="prepare one execution-plan node without launching ORCA",
    )
    materialize_plan.add_argument("--plan", required=True)
    materialize_plan.add_argument("--node", required=True)
    materialize_plan.add_argument("--project-root", required=True)
    materialize_plan.add_argument("--system", required=True)
    materialize_plan.add_argument("--execution-config", required=True)
    materialize_plan.add_argument("--runtime-contract", required=True)
    materialize_plan.add_argument("--artifact-manifest", default="")
    materialize_plan.set_defaults(handler=_materialize_plan)

    add_lock_commands(sub)
    return parser


def main(argv: Sequence[str] | None = None, *, prog: str | None = None) -> int:
    arguments = build_parser(prog).parse_args(argv)
    try:
        return int(arguments.handler(arguments))
    except (OSError, UnicodeError, ValueError, KeyError, TypeError) as exc:
        return fail(
            getattr(exc, "code", "INVALID_ARGUMENT"), str(exc), exit_code=64,
            error=type(exc).__name__,
        )


if __name__ == "__main__":
    raise SystemExit(main())
