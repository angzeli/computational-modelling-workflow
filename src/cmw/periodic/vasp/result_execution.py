"""Read versioned native Jobs execution evidence without modifying Jobs state.

Jobs records foreground completion, not scientific output identities. Schema 4
also requires the original enrolled queue and its retained node lineage. The
finalization specification must separately bind the scientific snapshot.

Explicit retrospective binding associates exact observed content with an
operational attempt through a caller declaration. It is not an authenticated
pre-run input receipt or scientific target.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
from pathlib import Path
import re
import sqlite3

from .result_sources import MAX_JSON_BYTES, SourceSnapshotError, field_differences, read_json_source


_JOB_FIELDS = ("id", "attempt_id", "engine", "argv", "cwd", "layout", "status", "started_at",
               "finished_at", "exit_code", "signal", "cancel_requested", "termination_requested",
               "logs", "node_submission", "worker_protocol")
_SUSPENSION_FIELDS = ("backend", "protocol", "phase", "desired", "revision", "request",
                      "inhibited", "intervals", "capability", "clock", "accounting_uncertain")
_LOCATION_EXAMPLE = {"state_root": "", "root_identity": [0, 0], "database_identity": [0, 0]}
_ENROLLMENT_EXAMPLE = {**_LOCATION_EXAMPLE, "schema": 1, "node_id": "", "queue_id": "", "host_id": ""}
_OPTIONAL_EXAMPLES = {
    "signal": 0, "exit_code": 0, "worker_protocol": 0, "finished_at": 0.0, "started_at": 0.0,
    "termination_requested": False, "layout": {"path": "", "target_id": "", "attempt_id": ""},
    "clock": {"kind": "", "boot": 0.0},
    "node_submission": {"schema": 1, "node_id": "", "queue_id": "", "request_id": "", "digest": "", "runtime_id": ""},
}
_UNEXPECTED = object()
_REDACTED = {"present": True, "redacted": True}


def _diagnostic_value(value, example):
    """An unexpected field exposes its presence; an unexpected type exposes its name."""
    if example is _UNEXPECTED:
        return _REDACTED
    if value is None:
        return None
    if isinstance(value, dict) and isinstance(example, dict):
        return {key: _diagnostic_value(item, example.get(key, _UNEXPECTED)) for key, item in value.items()}
    if isinstance(value, list) and isinstance(example, list):
        item_example = example[0] if example else _UNEXPECTED
        return [_diagnostic_value(item, example[i] if i < len(example) else item_example) for i, item in enumerate(value)]
    if type(value) is type(example) or (type(value) in (int, float) and type(example) is float):
        return value
    return {"type": type(value).__name__}


def _native_differences(field, stored, observed, example):
    # Redaction only formats the result. Two different private values can have
    # the same safe display and must still contradict the original record.
    if not field_differences(field, stored, observed):
        return []
    before, after = _diagnostic_value(stored, example), _diagnostic_value(observed, example)
    if type(stored) is not type(observed):
        if field == "queue_identity" and stored is None and isinstance(observed, dict):
            return [{"field": field, "stored": None, "observed": {"type": "dict"}},
                    *field_differences(field, {}, after)]
        return [{"field": field, "stored": before, "observed": after}]
    return field_differences(field, before, after) or [{"field": field, "stored": before, "observed": after}]


def _timestamp(value: object) -> bool:
    if type(value) not in (int, float) or value < 0:
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _recorded_path(value: object) -> Path | None:
    if not isinstance(value, str) or not value or "\0" in value:
        return None
    path = Path(value)
    if not path.is_absolute():
        return None
    try:
        return path.resolve()
    except (OSError, RuntimeError, ValueError):
        return None


def _inspect_execution(
    snapshot_path: Path | str | None,
    receipt_path: Path | str | None,
    *,
    job_id: int,
    attempt_id: str,
    run_directory: Path | str,
    runner_record: dict | None = None,
    native_sources=(),
    expected_target: dict | None = None,
    snapshot_document: dict | None = None,
    require_live_queue: bool = False,
    reviewing: bool = False,
) -> dict:
    """Check a selected Jobs invocation and its native receipt, read-only.

    ``job_id`` is the numeric Jobs ID; ``attempt_id`` is its operational UUID,
    not the scientific attempt ID carried by an optional execution layout.
    An exported snapshot may be anywhere. The receipt must still have its exact
    recorded ``state_directory/attempts/UUID/payload-exit.json`` location.
    An explicit supported runner record can bind a wrapper input cwd to its
    original payload output cwd. No queue discovery or state mutation occurs.

    ``reviewing`` is for a review, which finalizes nothing. It reads the managed runner's own
    record without a declaration, and finds a PBS job's receipt and logs in its submission's folder.
    """
    result = {
        "schema_version": 1,
        "kind": "cmw_jobs_execution_evidence",
        "status": "unknown",
        "operational_success": None,
        "exit_code": None,
        "signal": None,
        "job": None,
        "sources": [],
        "checks": {},
        "findings": [],
        "limitations": [
            "Jobs completion does not establish scientific convergence.",
            "Jobs does not snapshot scientific inputs or outputs; their association requires an explicit finalization binding.",
            "Saved snapshots and receipts are local evidence, not authenticated or tamper-proof records.",
        ],
    }

    def check(name: str, value: bool | None, message: str) -> None:
        result["checks"][name] = value
        if value is not True:
            result["findings"].append({
                "code": f"execution.{name}",
                "severity": "error" if value is False else "unknown",
                "scope": "execution",
                "message": message,
            })

    def finish() -> dict:
        values = tuple(result["checks"].values())
        live_status = result.get("live_queue", {}).get("status")
        if False in values or live_status == "CONTRADICTED":
            result["status"] = "invalid"
        elif live_status == "UNAVAILABLE":
            result["status"] = "unverifiable"
        else:
            result["status"] = "unknown" if None in values else "eligible"
        result["operational_success"] = (
            True if result["status"] == "eligible" else False if result["status"] == "invalid" else None
        )
        return result

    check("selection", type(job_id) is int and job_id > 0
          and isinstance(attempt_id, str) and re.fullmatch(r"[0-9a-f]{32}", attempt_id) is not None,
          "An exact positive Jobs ID and lowercase operational attempt UUID are required")
    if result["checks"]["selection"] is False:
        return finish()

    documents = {}
    for role, path in (("jobs_snapshot", snapshot_path), ("jobs_receipt", receipt_path)):
        if role == "jobs_snapshot" and snapshot_document is not None:
            try:
                raw = json.dumps(snapshot_document, sort_keys=True, separators=(",", ":"),
                                 allow_nan=False).encode("utf-8")
                if len(raw) > MAX_JSON_BYTES:
                    raise ValueError("snapshot exceeds bounded JSON limit")
                documents[role] = json.loads(raw)
                result["snapshot_identity"] = {"kind": "in-memory-jobs-snapshot",
                                               "sha256": hashlib.sha256(raw).hexdigest()}
                check(role, True, "The supplied snapshot was captured as bounded JSON")
            except (ValueError, TypeError, RecursionError) as exc:
                check(role, False, f"Cannot use in-memory Jobs snapshot: {exc}")
            continue
        if path is None:
            check(role, None, f"Explicit {role} is required for operational completion evidence")
            continue
        try:
            value, source = read_json_source(path, role)
        except SourceSnapshotError as exc:
            if exc.record:
                result["sources"].append(exc.record)
            check(role, None, f"Cannot use {role}: {exc}")
            continue
        result["sources"].append(source)
        check(role, source.get("stable") is True and source.get("coverage") == "complete",
              f"The {role} source must be stable and completely observed")
        documents[role] = value
    if len(documents) != 2:
        return finish()

    snapshot = documents["jobs_snapshot"]
    receipt = documents["jobs_receipt"]
    snapshot_shape = (isinstance(snapshot, dict) and type(snapshot.get("schema")) is int
                      and snapshot["schema"] in {2, 3, 4} and isinstance(snapshot.get("jobs"), list)
                      and all(isinstance(item, dict) for item in snapshot["jobs"]))
    check("snapshot_schema", snapshot_shape, "Expected a supported native Jobs schema-2, schema-3 or schema-4 snapshot")
    receipt_shape = (isinstance(receipt, dict) and set(receipt) == {"exit_code", "recorded_at"}
                     and type(receipt.get("exit_code")) is int and 0 <= receipt["exit_code"] <= 255
                     and _timestamp(receipt.get("recorded_at")))
    check("receipt_schema", receipt_shape, "Expected native payload-exit.json with integer exit_code and finite recorded_at")
    if not snapshot_shape or not receipt_shape:
        return finish()

    selected = [item for item in snapshot["jobs"] if item.get("id") == job_id
                or item.get("attempt_id") == attempt_id]
    exact = (len(selected) == 1 and type(selected[0].get("id")) is int
             and selected[0]["id"] == job_id and selected[0].get("attempt_id") == attempt_id)
    check("job_identity", exact, "Jobs ID and attempt UUID must identify exactly one matching snapshot job")
    if not exact:
        return finish()
    job = selected[0]
    # Preserve only execution fields used here, not arbitrary saved environment secrets.
    result["job"] = {name: job.get(name) for name in (
        "id", "display_id", "attempt_id", "engine", "argv", "cwd", "layout",
        "status", "started_at", "finished_at", "exit_code", "signal",
        "cancel_requested", "termination_requested", "logs", "worker_protocol",
        "suspension", "node_submission",
    )}
    result["exit_code"] = job.get("exit_code")
    result["signal"] = job.get("signal")
    root = _recorded_path(snapshot.get("state_directory"))
    actual_receipt = _recorded_path(str(Path(receipt_path).absolute()))
    evidence = None if root is None else root / "attempts" / attempt_id
    scheduled = reviewing and job.get("pbs") is not None
    if scheduled:
        from cmw.jobs.locations import evidence_directory
        evidence = evidence_directory(root, job)
    expected_receipt = None if evidence is None else evidence / "payload-exit.json"
    check("receipt_attempt_location", root is not None and actual_receipt == expected_receipt,
          "Receipt must occupy the selected Jobs attempt's recorded native location")
    result["binding"] = {
        "state_directory": None if root is None else str(root),
        "expected_receipt": None if expected_receipt is None else str(expected_receipt),
        "operational_attempt_id": attempt_id,
        "scientific_layout": job.get("layout"),
        "scientific_source_binding": "not_provided_by_jobs",
    }
    result["snapshot_schema"] = snapshot["schema"]
    _inspect_queue(snapshot, job, root, expected_target, result, check, require_live_queue)
    suspension = job.get("suspension")
    if suspension is not None:
        supported = (isinstance(suspension, dict) and type(suspension.get("protocol")) is int
                     and suspension["protocol"] == 1
                     and suspension.get("backend") in {"local-command-v1", "vasp-port-v1", "orca-local-v1"})
        check("suspension_schema", supported, "Suspension evidence must use its supported protocol and backend")
        if supported:
            intervals = suspension.get("intervals")
            closed = (isinstance(intervals, list) and all(isinstance(item, dict)
                      and _timestamp(item.get("start")) and _timestamp(item.get("end"))
                      and item["end"] >= item["start"] for item in intervals))
            check("suspension_terminal", suspension.get("phase") == "Run"
                  and suspension.get("desired") == "Run" and closed,
                  "Unverified or unfinished suspension cannot establish clean completion")
    if "termination_requested" in job:
        check("not_terminated", job["termination_requested"] is None or job["termination_requested"] is False,
              "A terminated producer is not successful execution evidence")
    actual_run = _recorded_path(str(Path(run_directory).absolute()))
    run, unproven = None, None
    if reviewing and runner_record is None:
        from cmw.jobs.input_sources import finished_run
        try:
            run = finished_run(job, run_directory, receipt, native_sources)
        except ValueError as exc:
            unproven = f"The runner's own record does not prove that this run belongs to the job: {exc}"
    if run is not None or unproven is not None:
        # Unproven is not failed: the exit code below says how the command itself ended.
        check("runner_association", None if run is None else True, unproven)
        if run is not None:
            result["sources"].append(run.pop("source"))
            result["runner"] = run
            result["binding"].update(wrapper_cwd=job.get("cwd"), payload_cwd=run["output"])
    elif runner_record is None:
        check("working_directory", actual_run is not None and _recorded_path(job.get("cwd")) == actual_run,
              "The recorded working directory must match the inspected run directory")
    else:
        from .result_runner import inspect_runner
        runner = inspect_runner(runner_record, job, receipt, run_directory, native_sources)
        result["sources"].extend(runner["sources"])
        result["runner"] = runner["facts"]
        check("runner_association", runner["valid"], runner["error"] or "Runner association is invalid")
        if runner["valid"]:
            result["binding"].update({key: runner["facts"][key] for key in ("wrapper_cwd", "payload_cwd")})
    argv = job.get("argv")
    check("command", isinstance(argv, list) and bool(argv)
          and all(isinstance(arg, str) and "\0" not in arg for arg in argv) and bool(argv[0]),
          "The snapshot must retain the explicit nonempty foreground command")
    logs = job.get("logs")
    check("attempt_logs", root is not None and isinstance(logs, dict)
          and all(_recorded_path(logs.get(stream)) == evidence / f"{stream}.log"
                  for stream in ("stdout", "stderr")),
          "The snapshot's log paths must belong to the selected Jobs attempt")

    status = job.get("status")
    terminal = True if status == "Done" else False if status in {"Fail", "Cancelled"} else None
    check("terminal_done", terminal, "The selected Jobs invocation must record terminal Done")
    exit_code = job.get("exit_code")
    check("exit_code_type", type(exit_code) is int if exit_code is not None else None,
          "The snapshot must record an integer process exit code")
    if type(exit_code) is int:
        check("exit_agreement", exit_code == receipt["exit_code"], "Snapshot and receipt exit codes conflict")
        check("exit_zero", exit_code == 0, "The foreground command did not exit successfully")
    else:
        check("exit_agreement", None, "Snapshot exit evidence is absent or malformed")
    check("no_signal", job.get("signal") is None if "signal" in job else None,
          "Signal absence must be explicitly recorded; a signalled job is ineligible")
    check("not_cancelled", job.get("cancel_requested") is False if "cancel_requested" in job else None,
          "The selected invocation must explicitly record no cancellation request")
    times = [job.get("started_at"), receipt["recorded_at"], job.get("finished_at"), snapshot.get("observed_at")]
    if scheduled:
        times.pop()  # The compute node recorded the others; this one comes from another host's clock.
    valid_times = all(_timestamp(value) for value in times)
    check("timestamps", valid_times if all(value is not None for value in times) else None,
          "Start, receipt, finish and snapshot observations require finite numeric timestamps")
    if valid_times:
        check("time_order", times == sorted(times), "Receipt must lie within the selected attempt and precede its saved snapshot")
    return finish()


def _selected_fields(record, fields):
    # Native legacy records can omit optional fields equivalent to explicit null.
    return {key: record.get(key) for key in fields}


def _native_field_differences(prefix, saved, current, fields):
    differences = []
    for key in fields:
        stored, observed = saved.get(key), current.get(key)
        example = stored if stored is not None else _OPTIONAL_EXAMPLES.get(key)
        differences.extend(_native_differences(f"{prefix}.{key}", stored, observed, example))
    return differences


def _inspect_queue(snapshot, job, root, expected_target, result, check, require_live_queue):
    """Revalidate one explicit original queue, never discover or create state."""
    schema = snapshot["schema"]
    declared = snapshot.get("queue_identity")
    if schema < 4:
        check("schema_lineage", declared is None and job.get("node_submission") is None
              and (isinstance(snapshot.get("controller", {}), dict)
                   and snapshot.get("controller", {}).get("schema", schema) == schema),
              "Enrolled schema-4 evidence must not be downgraded to a legacy snapshot")
    needs_live = require_live_queue or schema == 4 or declared is not None or expected_target is not None
    if root is not None and not needs_live:
        # Historical schema-2/3 local evidence may never have included a DB.
        # Only a confirmed absence qualifies for that route; permission failures
        # and a database which disappears after detection require verification.
        try:
            (root / "queue.sqlite3").lstat()
        except FileNotFoundError:
            pass
        except OSError:
            needs_live = True
        else:
            needs_live = True
    actual = None
    identity_matches = None
    unavailable = False
    if needs_live and root is not None:
        from cmw.jobs.lifecycle import JobObservationConflict, JobObservationUnavailable, read_job_with_identity_retry
        from cmw.jobs.store import JobsError, Store

        differences = []
        live = result["live_queue"] = {"status": "MATCH", "differences": differences}
        try:
            # The owner that the snapshot names must be the one the queue itself records.
            owner = declared.get("scheduler") if isinstance(declared, dict) else None
            current, control, actual = read_job_with_identity_retry(Store(root, scheduler=owner), job["id"])
        except JobObservationUnavailable as exc:
            unavailable = True
            live.update(status="UNAVAILABLE", reason=str(exc))
            check("native_queue", None, f"Original queue unavailable after bounded read retries: {exc}")
        except JobObservationConflict as exc:
            controller = snapshot.get("controller")
            stored = {"job.id": job["id"], "schema": schema, "queue_identity": declared,
                      "controller.runtime_protocol": controller.get("runtime_protocol", 3)
                      if isinstance(controller, dict) else 3}
            examples = {"job.id": 0, "schema": 0, "queue_identity": _ENROLLMENT_EXAMPLE,
                        "controller.runtime_protocol": 0}
            for name, value in exc.fields.items():
                differences.extend(_native_differences(name, stored[name], value, examples[name]))
            if exc.location is not None:
                enrollment = exc.fields["queue_identity"]
                differences.extend(_native_differences("queue_location", _selected_fields(enrollment, exc.location),
                                                       exc.location, _LOCATION_EXAMPLE))
            if not differences:
                differences.append({"field": "queue.structure", "stored": "valid native record", "observed": str(exc)})
            live.update(status="CONTRADICTED", reason=str(exc))
            check("native_queue", False, str(exc))
        except (JobsError, sqlite3.Error, ValueError, TypeError, KeyError, IndexError) as exc:
            live.update(status="CONTRADICTED", reason=str(exc))
            differences.append({"field": "queue.structure", "stored": "valid native record", "observed": str(exc)})
            check("native_queue", False, f"Original queue contradicts the required native format: {exc}")
        else:
            schema_diffs = field_differences("schema", schema, control["schema"])
            differences.extend(schema_diffs)
            check("native_queue_schema", not schema_diffs,
                  "Snapshot schema must match its original native queue schema")
            job_diffs = _native_field_differences("job", job, current, _JOB_FIELDS)
            # A missing enrollment and an empty legacy projection both supplied
            # null for every compared suspension field in earlier records.
            suspensions = [item.get("suspension") or {} for item in (job, current)]
            saved, observed = suspensions
            if isinstance(saved, dict) and isinstance(observed, dict):
                job_diffs.extend(_native_field_differences("job.suspension", saved, observed, _SUSPENSION_FIELDS))
            else:
                job_diffs.extend(_native_differences("job.suspension", saved, observed, {}))
            differences.extend(job_diffs)
            check("native_attempt", not job_diffs, "Saved invocation must match the selected original native attempt")
            if declared is not None or (schema < 4 and actual is not None):
                identity_diffs = _native_differences("queue_identity", declared, actual, _ENROLLMENT_EXAMPLE)
                differences.extend(identity_diffs)
                identity_matches = not identity_diffs
            if differences:
                live["status"] = "CONTRADICTED"
    if schema == 4:
        check("queue_identity", identity_matches,
              "Schema-4 completion needs matching exported original enrollment; re-export older snapshots missing queue_identity")
        if declared is not None:
            result["binding"]["queue_identity"] = declared
    identity = declared if unavailable else actual
    if job.get("node_submission") is not None:
        submission = job["node_submission"]
        valid = (isinstance(submission, dict) and type(submission.get("schema")) is int
                 and submission["schema"] == 1
                 and (identity is None or isinstance(identity, dict)
                      and all(submission.get(key) == identity.get(key) for key in ("node_id", "queue_id")))
                 and all(isinstance(submission.get(key), str) and re.fullmatch(pattern, submission[key])
                         for key, pattern in (("request_id", r"[a-f0-9]{32}"), ("digest", r"[a-f0-9]{64}"))))
        check("node_submission", None if valid and unavailable else bool(valid and actual is not None),
              "Recorded node request must match the original enrollment and exact request identity")
        result["binding"]["node_submission"] = submission
    if expected_target is not None:
        required = {"node_id", "queue_id", "job_id", "attempt_id"}
        valid = (isinstance(expected_target, dict) and required <= set(expected_target)
                 and not set(expected_target) - required - {"host_id", "runtime_id"}
                 and type(expected_target.get("job_id")) is int
                 and expected_target["job_id"] == job["id"]
                 and expected_target.get("attempt_id") == job["attempt_id"])
        if valid and identity is not None:
            valid = isinstance(identity, dict) and all(expected_target[key] == identity.get(key)
                for key in ("node_id", "queue_id", "host_id") if key in expected_target)
        check("owner_target", None if valid and unavailable else bool(valid and actual is not None),
              "Review target must match the original node, queue and operational attempt")
        if isinstance(expected_target, dict) and "runtime_id" in expected_target:
            submission = job.get("node_submission")
            runtime = submission.get("runtime_id") if isinstance(submission, dict) else None
            check("submission_runtime", expected_target["runtime_id"] == runtime if runtime else None,
                  "Requested runtime identity needs matching recorded submission-runtime evidence")


def inspect_execution(snapshot_path, receipt_path, *, job_id, attempt_id, run_directory,
                      runner_record=None, native_sources=(), expected_target=None, require_live_queue=False):
    """Inspect explicit saved records; retain their complete file source identities."""
    return _inspect_execution(snapshot_path, receipt_path, job_id=job_id, attempt_id=attempt_id,
                              run_directory=run_directory, runner_record=runner_record,
                              native_sources=native_sources, expected_target=expected_target,
                              require_live_queue=require_live_queue)


def inspect_execution_snapshot(snapshot, receipt_path, *, job_id, attempt_id, run_directory,
                               runner_record=None, native_sources=(), expected_target=None, reviewing=False):
    """Inspect a captured native snapshot without writing an export or queue file.

    Its canonical digest is an in-memory observation identity, never a fabricated
    file source. Finalization still requires an explicit saved snapshot/spec.
    """
    return _inspect_execution(None, receipt_path, job_id=job_id, attempt_id=attempt_id,
                              run_directory=run_directory, runner_record=runner_record,
                              native_sources=native_sources, expected_target=expected_target,
                              snapshot_document=snapshot, reviewing=reviewing)


ARTIFACT_ROLES = frozenset({"energy:free_energy", "energy:without_entropy",
                            "energy:sigma_to_zero", "periodic-structure"})
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_REQUIRED = {"schema_version", "intent", "producing_calculation", "snapshot_id", "segment_id",
             "policy_id", "source_identities", "execution", "artifact_roles"}
_OPTIONAL = {"parents", "expected_runtime_overlay", "preparation_record"}


def _digest(value):
    return isinstance(value, str) and _DIGEST.fullmatch(value) is not None


def _path(value):
    return isinstance(value, str) and bool(value.strip()) and "\0" not in value


def _identities(value):
    return (isinstance(value, dict) and bool(value)
            and all(isinstance(role, str) and bool(role) and _digest(identity)
                    for role, identity in value.items()))


def _same(first, second):
    # JSON booleans are not interchangeable with integer INCAR values.
    if isinstance(first, bool) or isinstance(second, bool):
        return type(first) is type(second) and first == second
    if isinstance(first, list) and isinstance(second, list):
        return len(first) == len(second) and all(_same(a, b) for a, b in zip(first, second))
    return first == second


def _validate_spec(value):
    if not isinstance(value, dict) or not _REQUIRED <= set(value) or set(value) - _REQUIRED - _OPTIONAL:
        raise ValueError("Finalization specification has missing or unknown fields")
    if type(value["schema_version"]) is not int or value["schema_version"] != 1:
        raise ValueError("Finalization specification requires schema_version 1")
    if value["intent"] != "retrospective":
        raise ValueError("Only explicitly retrospective finalization intent is supported")
    if not isinstance(value["producing_calculation"], str) or not value["producing_calculation"].strip():
        raise ValueError("producing_calculation must be a nonempty caller declaration")
    if not all(_digest(value[name]) for name in ("snapshot_id", "segment_id", "policy_id")):
        raise ValueError("Snapshot, segment and policy identities require lowercase SHA-256 values")
    if not _identities(value["source_identities"]):
        raise ValueError("source_identities must explicitly map every native source role to SHA-256")
    execution = value["execution"]
    if (not isinstance(execution, dict)
            or set(execution) - {"runner_record"} != {"snapshot", "receipt", "job_id", "attempt_id", "source_identities"}
            or not all(_path(execution[name]) for name in ("snapshot", "receipt"))
            or type(execution["job_id"]) is not int or execution["job_id"] <= 0
            or not isinstance(execution["attempt_id"], str)
            or re.fullmatch(r"[0-9a-f]{32}", execution["attempt_id"]) is None
            or not _identities(execution["source_identities"])
            or set(execution["source_identities"]) != {"jobs_snapshot", "jobs_receipt"}):
        raise ValueError("execution must select one exact native Jobs attempt and both source identities")
    if "runner_record" in execution:
        from .result_runner import validate_declaration
        validate_declaration(execution["runner_record"])
    roles = value["artifact_roles"]
    if (not isinstance(roles, list) or not roles or not all(isinstance(role, str) for role in roles)
            or len(set(roles)) != len(roles) or set(roles) - ARTIFACT_ROLES):
        raise ValueError("artifact_roles must uniquely select supported energy roles or periodic-structure")
    overlay = value.get("expected_runtime_overlay", {})
    if (not isinstance(overlay, dict) or set(overlay) - {"NCORE", "KPAR"}
            or any(type(count) is not int or count <= 0 for count in overlay.values())):
        raise ValueError("expected_runtime_overlay permits only explicit positive integer NCORE and KPAR")
    parents = value.get("parents", [])
    if not isinstance(parents, list):
        raise ValueError("parents must be a list of explicit artifact declarations")
    for parent in parents:
        if (not isinstance(parent, dict) or set(parent) != {"record", "sha256", "artifact_id", "relationship"}
                or not _path(parent["record"]) or not _digest(parent["sha256"])
                or not _digest(parent["artifact_id"]) or parent["relationship"] != "input-structure"):
            raise ValueError("Each parent requires an exact record identity, artifact ID and input-structure relationship")
    if len({parent["artifact_id"] for parent in parents}) != len(parents):
        raise ValueError("Duplicate parent artifact declarations are unsupported")
    if "preparation_record" in value:
        preparation = value["preparation_record"]
        if (not isinstance(preparation, dict) or set(preparation) != {"path", "sha256"}
                or not _path(preparation["path"]) or not _digest(preparation["sha256"])):
            raise ValueError("preparation_record requires an explicit path and exact SHA-256")
    return value


def _resolved_spec(spec, base):
    resolved = copy.deepcopy(spec)

    def absolute(value):
        path = Path(value).expanduser()
        return str(path if path.is_absolute() else base / path)

    for field in ("snapshot", "receipt"):
        resolved["execution"][field] = absolute(resolved["execution"][field])
    if "runner_record" in resolved["execution"]:
        declaration = resolved["execution"]["runner_record"]
        declaration["path"] = absolute(declaration["path"])
    for parent in resolved.get("parents", []):
        parent["record"] = absolute(parent["record"])
    if "preparation_record" in resolved:
        resolved["preparation_record"]["path"] = absolute(resolved["preparation_record"]["path"])
    return resolved


def inspect_binding(spec_path, evidence, policy_id, *, require_live_queue=False):
    """Validate one declaration against already parsed native evidence, read-only.

    Parent declaration syntax is checked here; the artifact finalizer must verify
    the referenced parent records and required core artifact relationships.
    Only an explicit runner declaration reads and hashes POTCAR/KPOINTS. No
    input payload text is retained. The original queue, when needed, is read-only.
    """
    result = {"schema_version": 1, "kind": "vasp-retrospective-binding", "valid": False,
              "input_binding": False, "input_comparison_valid": False, "execution": None,
              "spec": None, "resolved_spec": None, "sources": [], "findings": [], "checks": {},
              "input_comparisons": [], "preparation": None,
              "limitations": [
                  "Retrospective caller declaration binds exact local evidence, not authenticated pre-run inputs.",
                  "Jobs evidence does not independently record scientific input or output identities.",
                  "Uncaptured effective settings, potential payloads and k-point comparability remain unassessed.",
                  "Parent declarations require separate artifact-record verification before finalization.",
              ]}

    def check(name, passed, message):
        result["checks"][name] = None if passed is None else passed is True
        if passed is not True:
            result["findings"].append({"code": "binding." + name, "severity": "unknown" if passed is None else "error",
                                       "scope": "binding", "message": message})

    try:
        raw, source = read_json_source(spec_path, "finalization_spec")
        result["sources"].append(source)
        spec = _validate_spec(raw)
    except (SourceSnapshotError, ValueError, TypeError) as exc:
        if isinstance(exc, SourceSnapshotError):
            result["sources"].append(exc.record)
        check("specification", False, str(exc))
        return result
    result["spec"] = spec
    resolved = _resolved_spec(spec, Path(source["absolute_path"]).parent)
    result["resolved_spec"] = resolved
    selected = evidence.get("selected_segment") or {}
    check("snapshot_identity", spec["snapshot_id"] == evidence.get("snapshot_id"),
          "Declared snapshot identity does not match inspected native content")
    check("segment_identity", spec["segment_id"] == selected.get("segment_id"),
          "Declared segment identity does not match the explicitly selected segment")
    check("policy_identity", spec["policy_id"] == policy_id,
          "Declared policy identity does not match the supplied acceptance policy")
    native = evidence.get("sources", [])
    actual_sources = {item.get("role"): item.get("sha256") for item in native}
    exact_sources = (bool(native) and len(actual_sources) == len(native)
                     and actual_sources == spec["source_identities"])
    check("source_identities", exact_sources,
          "Native source declarations must exhaustively match every inspected role and exact hash")
    complete = bool(native) and all(item.get("stable") is True and item.get("coverage") == "complete"
                                   and item.get("error") is None for item in native)
    check("source_coverage", complete, "Native sources must all be stable and completely observed")
    run_directory = evidence.get("run_directory")
    check("run_directory", _path(run_directory), "Inspected run directory is missing")
    if _path(run_directory):
        declared = resolved["execution"]
        execution = inspect_execution(declared["snapshot"], declared["receipt"],
                                      job_id=declared["job_id"], attempt_id=declared["attempt_id"],
                                      run_directory=run_directory,
                                      runner_record=declared.get("runner_record"), native_sources=native,
                                      require_live_queue=require_live_queue)
        result["execution"] = execution
        result["sources"].extend(execution["sources"])
        result["findings"].extend(execution["findings"])
        observed = {item["role"]: item["sha256"] for item in execution["sources"]
                    if item["role"] in {"jobs_snapshot", "jobs_receipt"}}
        check("execution_source_identities", observed == declared["source_identities"],
              "Saved Jobs snapshot or receipt content differs from its declared exact identity")
        if execution["status"] == "unverifiable":
            check("execution", None, "The original Jobs queue is temporarily unverifiable")
        else:
            check("execution", execution["status"] == "eligible",
                  "Saved native Jobs evidence does not establish successful terminal completion")

    parsed = evidence.get("filesystem_inputs", {})
    poscar = parsed.get("POSCAR", {})
    incar = parsed.get("INCAR", {})
    check("input_sources", {"POSCAR", "INCAR"} <= set(actual_sources),
          "Both POSCAR and INCAR exact source identities are required")
    check("input_parsing", poscar.get("status") == "valid" and incar.get("status") == "valid",
          "Current POSCAR and INCAR must be usable under the supported parser contract")
    initial = evidence.get("endpoint", {}).get("comparisons", {}).get("initial_poscar", {})
    check("initial_geometry", initial.get("status") == "match",
          "Native initial positions, cell and species must match the bound POSCAR")
    constraints = evidence.get("constraints", {})
    flags = poscar.get("selective_dynamics")
    constraints_ok = (constraints.get("source_role") == "POSCAR" and constraints.get("flags") == flags
                      and (flags is None or isinstance(flags, list) and len(flags) == poscar.get("atom_count")
                           and all(isinstance(row, list) and len(row) == 3
                                   and all(type(flag) is bool for flag in row) for row in flags)))
    check("constraints", constraints_ok, "Bound selective-dynamics flags must be complete and retain atom order")
    input_checks = ("snapshot_identity", "segment_identity", "source_identities", "source_coverage",
                    "input_sources", "input_parsing", "initial_geometry", "constraints")
    result["input_binding"] = all(result["checks"][name] for name in input_checks)

    filesystem = incar.get("settings", {})
    effective = {tag: record.get("value") for tag, record in selected.get("settings", {}).items()}
    overlay = spec.get("expected_runtime_overlay", {})
    differences_valid = True
    for tag in sorted(set(filesystem) | set(overlay)):
        current, observed = filesystem.get(tag), effective.get(tag)
        status = "unassessed" if tag not in effective else "match" if _same(current, observed) else "conflict"
        if tag in overlay:
            expected = overlay[tag]
            allowed = tag in effective and type(observed) is int and observed == expected
            if allowed and not _same(current, observed):
                status = "declared_runtime_overlay"
            if not allowed:
                status = "conflict"
        if status == "conflict":
            differences_valid = False
        result["input_comparisons"].append({"tag": tag, "filesystem": current, "effective": observed,
                                             "expected_runtime": overlay.get(tag), "status": status})
    check("input_comparison", differences_valid,
          "Filesystem and observed effective settings differ without an exact supported runtime declaration")
    result["input_comparison_valid"] = differences_valid

    if "preparation_record" in resolved:
        declaration = resolved["preparation_record"]
        try:
            preparation, prep_source = read_json_source(declaration["path"], "preparation_record")
            result["sources"].append(prep_source)
            check("preparation_identity", prep_source["sha256"] == declaration["sha256"],
                  "Preparation record does not match its declared exact content identity")
            valid_shape = (isinstance(preparation, dict) and type(preparation.get("schema_version")) is int
                           and preparation["schema_version"] == 1
                           and preparation.get("record_kind") == "vasp-input-preparation"
                           and isinstance(preparation.get("publication"), dict)
                           and preparation["publication"].get("state") == "complete"
                           and isinstance(preparation.get("prepared_inputs"), dict)
                           and isinstance(preparation.get("resolved_settings"), dict)
                           and isinstance(preparation["resolved_settings"].get("incar"), dict))
            check("preparation_schema", valid_shape, "Preparation evidence requires a completed schema-1 VASP input record")
            if valid_shape:
                prepared_poscar = preparation["prepared_inputs"].get("POSCAR", {})
                check("preparation_poscar", isinstance(prepared_poscar, dict)
                      and _digest(prepared_poscar.get("sha256"))
                      and prepared_poscar["sha256"] == actual_sources.get("POSCAR"),
                      "Prepared POSCAR content must exactly match the bound input source")
                prepared = preparation["resolved_settings"]["incar"]
                comparisons = []
                valid_comparison = True
                for tag in sorted(set(prepared) | set(filesystem)):
                    declared, current = prepared.get(tag), filesystem.get(tag)
                    match = tag in prepared and tag in filesystem and _same(declared, current)
                    runtime = (tag in overlay and current == overlay[tag] and type(current) is int
                               and effective.get(tag) == overlay[tag])
                    status = "match" if match else "declared_runtime_overlay" if runtime else "conflict"
                    valid_comparison &= status != "conflict"
                    comparisons.append({"tag": tag, "prepared": declared, "filesystem": current,
                                        "effective": effective.get(tag), "status": status})
                check("preparation_incar", valid_comparison,
                      "Prepared and current INCAR settings differ outside the explicitly declared runtime overlay")
                result["preparation"] = {"source": prep_source, "record_kind": preparation["record_kind"],
                                         "preparation_content_id": preparation.get("preparation_content_id"),
                                         "input_path": preparation["publication"].get("input_path"),
                                         "comparisons": comparisons, "potentials": "unassessed", "kpoints": "unassessed"}
        except (SourceSnapshotError, ValueError, TypeError) as exc:
            if isinstance(exc, SourceSnapshotError):
                result["sources"].append(exc.record)
            check("preparation_record", False, str(exc))
    checks = result["checks"].values()
    result["valid"] = all(checks)
    if None in checks and False not in checks:
        result["valid"] = None
    return result


__all__ = ["inspect_execution", "inspect_execution_snapshot", "inspect_binding"]
