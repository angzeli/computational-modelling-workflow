"""Argparse presentation for VASP preparation and result evidence."""

from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path

from .potentials import build_potcar, inspect_potcar, list_potentials, read_poscar_blocks


def _check_inputs(args: argparse.Namespace) -> int:
    from .inputs import check_inputs

    result = check_inputs(args.directory, record_path=args.preparation_record)
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(f"Input check: {result['status']} (bounded preparation scope)")
        for item in result["findings"]:
            print(f"{item['severity']}: {item['code']}: {item['message']}")
    return result["exit_code"]


def _scratch_root(args):
    from cmw.core.cli_defaults import option_or_environment
    return option_or_environment(args.scratch_root, "CMW_SCRATCH_ROOT", "--scratch-root")


def _scratch_mount(args):
    from cmw.core.cli_defaults import option_or_environment
    return option_or_environment(args.scratch_mount, "CMW_SCRATCH_MOUNT", "--scratch-mount", required=False)


def _prepare(args: argparse.Namespace) -> int:
    from cmw.core.preparation_publication import PublicationError
    from .preparation import PreparationError, prepare

    try:
        result = prepare(args.spec, output=args.output, scratch_root=_scratch_root(args),
                         record_directory=args.record_directory, scratch_mount=_scratch_mount(args),
                         dry_run=args.dry_run)
    except (OSError, ValueError) as error:
        result = {"status": "error", "code": getattr(error, "code", "PREPARATION_REJECTED"), "message": str(error)}
        if isinstance(error, PreparationError):
            result["findings"] = error.findings
        if isinstance(error, PublicationError):
            result.update(record_path=error.record_path, incomplete=error.incomplete)
        print(json.dumps(result, indent=2, sort_keys=True) if args.json else f"{result['code']}: {error}")
        return 2
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(f"Preparation: {result['publication']['state']}")
        print(f"Inputs: {result['publication']['input_path']}")
        print(f"Scratch record: {result['publication']['record_path']}")
        if result["differences"] is not None:
            print("Baseline comparison: " + json.dumps(result["differences"], sort_keys=True))
        print("Effective inputs: unobserved; scientific suitability: unassessed")
    return 0


def _check_runner(args: argparse.Namespace) -> int:
    from .runner_compatibility import check_runner, format_check

    argv = args.argv[1:] if args.argv[:1] == ['--'] else args.argv
    result = check_runner(args.runner, argv, project_root=args.project_root)
    print(json.dumps(result, indent=2, sort_keys=True) if args.json else format_check(result))
    return result['exit_code']


def _identity_options(args: argparse.Namespace) -> dict[str, object]:
    requirements = None
    if args.requirements is not None:
        requirements = json.loads(args.requirements.read_text(encoding="utf-8"))
    return {"requirements": requirements, "library_release": args.library_release,
            "strict": args.strict_identity}


def _build(args: argparse.Namespace) -> int:
    result = build_potcar(args.poscar, args.output, root=args.potcar_root, pots=args.pot,
                          force=args.force, dry_run=args.dry_run, **_identity_options(args))
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0
    print("POTCAR resolution")
    print("POSCAR species: " + " ".join(result["species"]))
    for element, label in zip(result["species"], result["potentials"]):
        marker = "  [CLI override]" if element in result["overrides"] else ""
        print(f"  {element} -> {label}{marker}")
    print(f"POTPAW root: {result['root']}\nOutput: {result['output']}")
    print(f"Validation: species order PASS; datasets {result['datasets']}; "
          + ("preview only (no files written)" if args.dry_run else "POTCAR written PASS"))
    print(f"Selection identity: {result['selection']['selection_status']}; scientific suitability: unassessed")
    return 0


def _list(args: argparse.Namespace) -> int:
    labels = list_potentials(args.element, args.potcar_root)
    if args.json:
        print(json.dumps({"element": args.element, "potentials": labels}, indent=2))
    else:
        print(f"Available potentials for {args.element}:")
        print("\n".join(f"  {label}" for label in labels) if labels else "  (none)")
    return 0


def _check(args: argparse.Namespace) -> int:
    species, counts = read_poscar_blocks(args.poscar)
    record = inspect_potcar(args.potcar.read_bytes(), species=species, counts=counts,
                             **_identity_options(args))
    if args.json:
        print(json.dumps(record, indent=2, sort_keys=True))
        return 0 if record["identity_valid"] else 2
    print(f"POSCAR: {args.poscar}\nPOTCAR: {args.potcar}")
    for dataset in record["datasets"]:
        label = f"  [{dataset['label']}]" if dataset["label"] else ""
        print(f"  {dataset['element']}  PASS{label}")
    identity = "PASS" if record["identity_valid"] else "FAILED"
    print(f"Datasets: {record['dataset_count']}; species order: PASS; requested identity checks: {identity}")
    print("Selection and scientific suitability: unassessed; unestablished fields: "
          + (", ".join(record["unestablished"]) or "none"))
    return 0 if record["identity_valid"] else 2


def _json(value: dict) -> None:
    print(json.dumps(value, indent=2, sort_keys=True, allow_nan=False))


def _print_differences(differences) -> None:
    for entry in differences:
        stored = json.dumps(entry["stored"], sort_keys=True)
        observed = json.dumps(entry["observed"], sort_keys=True)
        print(f"  {entry['field']}: stored {stored}, observed {observed}")


def _failure(error: Exception, *, as_json: bool) -> int:
    from cmw.core.preparation_publication import PublicationError

    result = {"status": "error", "code": getattr(error, "code", "RESULT_REQUEST_REJECTED"),
              "message": str(error), "exit_code": 2}
    if hasattr(error, "findings"):
        result["findings"] = error.findings
    if getattr(error, "differences", None):
        result["differences"] = error.differences
    if result["code"] == "LIVE_QUEUE_UNAVAILABLE":
        result.update(status="UNVERIFIABLE", exit_code=75)
    if isinstance(error, PublicationError):
        result.update(record_path=error.record_path, incomplete=error.incomplete)
    if as_json:
        _json(result)
    else:
        print(f"{result['code']}: {error}")
        _print_differences(result.get("differences", []))
        if result.get("record_path"):
            print(f"Scratch record: {result['record_path']}; incomplete: {result['incomplete']}")
    return result["exit_code"]


def _summary(result: dict) -> None:
    print(f"Result evidence: {result['status']}")
    current = result.get("selected_segment")
    if current:
        print(f"Mode: {result.get('mode', {}).get('calculation', 'unavailable')}; VASP: {current.get('version') or 'unobserved'}")
        print(f"Selected segment: {current['index']}; identity: {current['segment_id']}")
        evaluations = current.get("evaluations", [])
        native = Counter(item.get("native_convergence") for item in evaluations)
        numeric = Counter(item.get("numeric_convergence", "UNKNOWN") for item in evaluations)
        print(f"Evaluations: {len(evaluations)}; complete: {sum(item.get('complete') is True for item in evaluations)}")
        print(f"Native electronic convergence: yes {native[True]}, no {native[False]}, unknown {native[None]}")
        print("Numeric electronic convergence: " + ", ".join(f"{key} {numeric[key]}" for key in ("PASS", "FAIL", "UNKNOWN", "NOT_APPLICABLE")))
        termination = current.get("termination", {})
        print("Normal terminal output: " + ("observed" if termination.get("normal_footer") else "unestablished"))
        execution = (result.get("binding") or {}).get("execution") or result.get("execution", {})
        print("Process exit: " + (str(execution["exit_code"]) if execution.get("exit_code") is not None else "unobserved"))
        endpoint = result.get("endpoint", {})
        print("Evaluated endpoint: " + ("available" if endpoint.get("geometry") else "unavailable"))
        for name, comparison in endpoint.get("comparisons", {}).items():
            print(f"  {name}: {comparison['status']}")
        summary = endpoint.get("force_summary")
        if summary:
            for group in ("all", "free", "fixed"):
                value = summary[group]
                if value is None:
                    print(f"Force {group}: unavailable constraint evidence")
                    continue
                maximum = value["maximum_norm"]
                display = "unavailable" if maximum is None else f"{maximum:.8g} eV/Angstrom"
                print(f"Force {group}: {value['count']} atoms; maximum norm {display}")
        for reason in result.get("mode", {}).get("reasons", []):
            print(f"Unsupported scope: {reason}")
    elif result.get("segments"):
        print("Select a zero-based --segment:")
        for item in result["segments"]:
            print(f"  {item['index']}: VASP {item['version']}; evaluations {item['evaluation_count']}; terminal footer {item['normal_footer']}")
    print(f"Source snapshot: {result['snapshot_id']}")
    if result.get("error"):
        print(f"Source error: {result['error']}")
    if result.get("conflicts"):
        print("Evidence conflicts: " + ", ".join(item["code"] for item in result["conflicts"]))
    assessment = result.get("policy_assessment")
    live = ((result.get("binding") or {}).get("execution") or {}).get("live_queue")
    if live:
        print(f"Original Jobs queue: {live['status']}")
        _print_differences(live["differences"])
    if assessment:
        print(f"Policy {assessment['policy_identity']['name']}: {assessment['status']}")
        for check in assessment.get("checks", []):
            if check["status"] not in {"PASS", "NOT_APPLICABLE"}:
                print(f"  {check['code']}: {check['status']}")


def _inspect(args: argparse.Namespace) -> int:
    from .result_finalization import inspect_with_policy

    try:
        result = inspect_with_policy(args.directory, policy_path=args.policy, spec_path=args.spec,
                                     segment=args.segment, stdout=args.stdout, max_bytes=args.max_bytes)
        _json(result) if args.json else _summary(result)
        return result["exit_code"]
    except (OSError, ValueError, TypeError) as error:
        return _failure(error, as_json=args.json)


def _finalize(args: argparse.Namespace) -> int:
    from .result_finalization import finalize_result

    try:
        result = finalize_result(args.directory, policy_path=args.policy, spec_path=args.spec,
                                 scratch_root=_scratch_root(args), record_directory=args.record_directory,
                                 scratch_mount=_scratch_mount(args), segment=args.segment, stdout=args.stdout,
                                 dry_run=args.dry_run)
        if args.json:
            _json(result)
        else:
            print(f"Finalization: {result['publication']['state']}")
            print(f"Scratch record: {result['publication']['record_path']}")
            print(f"Record identity: {result['record_id']}")
            print(f"Artifacts: {result['artifact_bundle']['artifact_count']}")
            print(f"Policy {result['policy_identity']['name']}: {result['validation_decision']['status']}")
        return 0
    except (OSError, ValueError, TypeError) as error:
        return _failure(error, as_json=args.json)


def _verify(args: argparse.Namespace) -> int:
    from .result_finalization import verify_finalization

    try:
        result = verify_finalization(args.record, policy_path=args.policy)
        result = {**result, "artifacts": [item.to_dict() for item in result.get("artifacts", [])]}
        result["exit_code"] = {True: 0, False: 2, None: 75}[result["valid"]]
        if args.json:
            _json(result)
        else:
            description = {True: "valid for current recorded sources", False: "invalid", None: "temporarily unverifiable"}
            print("Finalization record: " + description[result["valid"]])
            if result.get("live_queue"):
                print(f"Original Jobs queue: {result['live_queue']['status']}")
            for finding in result.get("findings", []):
                print(f"  {finding}")
            _print_differences(result.get("differences", []))
        return result["exit_code"]
    except (OSError, ValueError, TypeError) as error:
        return _failure(error, as_json=args.json)


def _register_results(commands: argparse._SubParsersAction) -> None:
    inspecting = commands.add_parser("inspect-result", help="read-only evidence from an existing VASP run")
    inspecting.add_argument("directory", type=Path, help="existing run directory")
    inspecting.add_argument("--policy", type=Path, help="explicit JSON acceptance policy")
    inspecting.add_argument("--spec", type=Path, help="optional execution/input binding specification; requires --policy")
    inspecting.add_argument("--max-bytes", type=int, help="per-large-file read limit; limited evidence is not complete")
    inspecting.set_defaults(handler=_inspect)
    finalizing = commands.add_parser("finalize-result", help="finalize accepted artifact identities in a new Scratch record")
    finalizing.add_argument("directory", type=Path, help="existing run directory")
    finalizing.add_argument("--policy", type=Path, required=True, help="explicit JSON acceptance policy")
    finalizing.add_argument("--spec", type=Path, required=True, help="execution/input binding and artifact specification")
    finalizing.add_argument("--scratch-root", type=Path, help="existing explicit Scratch root (or CMW_SCRATCH_ROOT)")
    finalizing.add_argument("--record-directory", type=Path, required=True, help="new record directory; relative to Scratch root")
    finalizing.add_argument("--scratch-mount", type=Path, help="optional required mounted filesystem containing Scratch (or CMW_SCRATCH_MOUNT)")
    finalizing.add_argument("--dry-run", action="store_true", help="validate and preview without writing")
    finalizing.set_defaults(handler=_finalize)
    for parser in (inspecting, finalizing):
        parser.add_argument("--segment", type=int, help="explicit zero-based OUTCAR segment index")
        parser.add_argument("--stdout", type=Path, help="explicit electronic table source instead of OSZICAR")
        parser.add_argument("--json", action="store_true", help="print structured evidence")
    verifying = commands.add_parser("verify-result-record", help="read-only recheck of a finalization record and its required sources")
    verifying.add_argument("record", type=Path, help="Scratch finalization.json")
    verifying.add_argument("--policy", type=Path, help="optionally require this same policy content identity")
    verifying.add_argument("--json", action="store_true")
    verifying.set_defaults(handler=_verify)


def register(subcommands: argparse._SubParsersAction) -> None:
    vasp = subcommands.add_parser("vasp", help="prepare VASP inputs and inspect existing result evidence")
    commands = vasp.add_subparsers(dest="vasp_command", required=True)
    runner = commands.add_parser('check-runner', help='read-only argument compatibility for the explicit managed run-vasp.sh route',
        description='Inspect known wrapper and literal parser declarations without importing or executing runner code. '
                    'Exit 0 means declared arguments match only; lifecycle and result binding remain NOT ESTABLISHED.')
    runner.add_argument('--runner', type=Path, required=True, help='selected scripts/run-vasp.sh source entry point')
    runner.add_argument('--project-root', type=Path, help='optional project source locator for read-only Git identity')
    runner.add_argument('--json', action='store_true')
    runner.add_argument('argv', nargs=argparse.REMAINDER, help='after --, the complete explicit intended port arguments; never executed')
    runner.set_defaults(handler=_check_runner)
    checking = commands.add_parser("check-inputs", help="read-only checks of a four-file input bundle")
    checking.add_argument("directory", type=Path)
    checking.add_argument("--preparation-record", "--record", type=Path, help="optional external Scratch preparation.json")
    checking.add_argument("--json", action="store_true")
    checking.set_defaults(handler=_check_inputs)
    preparing = commands.add_parser("prepare", help="prepare explicit static/fixed-cell inputs and a separate Scratch record")
    preparing.add_argument("--spec", type=Path, required=True, help="JSON preparation specification")
    preparing.add_argument("--output", type=Path, required=True, help="new calculation input directory (exactly four files)")
    preparing.add_argument("--scratch-root", type=Path, help="existing explicit Scratch root (or CMW_SCRATCH_ROOT)")
    preparing.add_argument("--record-directory", type=Path, required=True, help="new record directory; relative to Scratch root")
    preparing.add_argument("--scratch-mount", type=Path, help="optional required mounted filesystem containing Scratch (or CMW_SCRATCH_MOUNT)")
    preparing.add_argument("--dry-run", action="store_true", help="resolve and validate without any writes")
    preparing.add_argument("--json", action="store_true")
    preparing.set_defaults(handler=_prepare)
    description = (
        "Use local licensed POTCAR files; CMW does not provide potentials. "
        "Build defaults to the suffix-free directory matching each POSCAR species. "
        "Repeat --pot ELEMENT=VARIANT for explicit one-off overrides. "
        "Supply --potcar-root PATH or set CMW_VASP_POTCAR_ROOT; CLI takes precedence."
    )
    potcar = commands.add_parser("potcar", help="build, list or check local POTCAR datasets", description=description)
    operations = potcar.add_subparsers(dest="potcar_command", required=True)
    build = operations.add_parser("build", help="assemble in POSCAR species order", description=description)
    build.add_argument("poscar", nargs="?", type=Path, default=Path("POSCAR"), help="VASP 5/6 POSCAR (default: ./POSCAR)")
    build.add_argument("--output", type=Path, default=Path("POTCAR"), help="destination (default: ./POTCAR)")
    build.add_argument("--pot", action="append", default=[], metavar="ELEMENT=VARIANT", help="override one species; may be repeated")
    build.add_argument("--force", action="store_true", help="explicitly replace an existing output")
    build.add_argument("--dry-run", action="store_true", help="resolve the exact selected bytes without writing")
    build.set_defaults(handler=_build)
    listing = operations.add_parser("list", help="discover actual local variants", description=description)
    listing.add_argument("element", help="case-sensitive element symbol")
    listing.add_argument("--json", action="store_true", help="print structured output")
    listing.set_defaults(handler=_list)
    for parser in (build, listing):
        parser.add_argument("--potcar-root", type=Path, help="local POTPAW library; overrides CMW_VASP_POTCAR_ROOT")
    check = operations.add_parser("check", help="validate dataset count and chemical species order")
    check.add_argument("poscar", nargs="?", type=Path, default=Path("POSCAR"), help="POSCAR (default: ./POSCAR)")
    check.add_argument("--potcar", type=Path, default=Path("POTCAR"), help="POTCAR to check (default: ./POTCAR)")
    for parser in (build, check):
        parser.add_argument("--json", action="store_true", help="print structured non-payload identity output")
        parser.add_argument("--requirements", type=Path, help="JSON comparability requirements")
        parser.add_argument("--library-release", help="separately caller-declared library release; never inferred from dates")
        parser.add_argument("--strict-identity", action="store_true", help="require parsed variant and family metadata")
    check.set_defaults(handler=_check)
    _register_results(commands)
    from .analysis_cli import register as register_analysis

    register_analysis(commands)
