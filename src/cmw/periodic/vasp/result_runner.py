"""Bounded interpretation of an external run-vasp.sh text record.

The dialect name versions CMW's interpretation of an unversioned local record;
it does not authenticate the runner, or turn its scientific summaries into facts.
Only the observed single-image, managed-foreground invocation is supported.
Warm restart (``--restart wavecar|chgcar|both``) is accepted only with its
checkpoint files taken from ``--input``; result finalization still refuses it.
Relocated output trees and archived copies are intentionally excluded.
The experimental ``--binary-manifest NAME`` selection adds backend keys to the
same record (backend_evidence.py); they are accepted only for that argv.

CMW's own cluster runner (scripts/pbs/run-vasp.sh, #81) writes the same record
with more keys. ``--mpi-mode pbs`` marks its invocation, whose options have
their own validator. Its results can be reviewed, not finalized.
"""
from __future__ import annotations

from datetime import datetime, timezone
import math
import json
from pathlib import Path
import re

from . import backend_evidence
from .result_sources import SnapshotReader, SourceSnapshotError


MAX_MPI_RANKS = 16

DIALECT = "vasp-run-metadata-text-v1"
CONTROLLED_DIALECT = "vasp-run-metadata-text-v2"
CLUSTER_DIALECT = "vasp-run-metadata-cluster-v1"
_INPUTS = ("INCAR", "POSCAR", "POTCAR", "KPOINTS")
# Mirrors the port runner's RESTARTS table: files copied from --input per mode.
RESTART_FILES = {"none": (), "wavecar": ("WAVECAR",), "chgcar": ("CHGCAR",), "both": ("WAVECAR", "CHGCAR")}
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_STAGED = re.compile(
    r"(INCAR|POSCAR|POTCAR|KPOINTS|WAVECAR|CHGCAR); bytes=([0-9]+); "
    r"source_stat=\(([0-9]+), ([0-9]+), ([0-9]+), ([0-9]+)\); SHA256=([0-9a-f]{64})\Z")
# What the cluster runner hashed on the compute node after VASP had ended.
_OUTPUT = re.compile(r"(CONTCAR|CHGCAR|WAVECAR); bytes=([1-9][0-9]*); SHA256=([0-9a-f]{64})\Z")
_KEYS = frozenset({
    "state", "child_status", "staging_start_utc", "source", "output", "donor", "binary", "sha",
    "toolchain", "parallel", "origins", "active_opt", "istart", "icharg", "variant", "requested_version",
    "launcher_repository", "input_repository", "mpi", "command", "threads", "hard_budget_seconds",
    "stop_before_seconds", "managed_foreground", "restart_requested", "restart_preflight", "warnings",
    "incar_overrides", "staged_file", "original_incar_sha256", "effective_incar_sha256", "status",
    "reason", "start_utc", "hard_deadline_utc", "end_utc", "elapsed_s", "pid", "advance_stop",
    "observed_version", "normal_footer", "scientific_convergence", "restart_observed", "energy_eV",
    "nelect", "finite_observables", "checkpoint", "launcher_status",
})
_CONTROLLED_KEYS = frozenset({"runner_metadata_version", "controlled_suspension_protocol",
    "deadline_policy", "execution_budget_seconds", "deadline_clock", "power_assertion",
    "suspension_intervals", "confirmed_suspended_seconds", "unsuspended_elapsed_seconds"})
# The cluster runner's own facts; its record is read with _KEYS | _CLUSTER_KEYS.
_CLUSTER_KEYS = frozenset({"runner_dialect", "pbs_jobid", "job_started_utc", "ranks_per_node", "filesystem_identity",
    "abort_before_seconds", "launch_utc", "modules", "launcher_path", "launcher_version", "stop_request",
    "output_file", "output_hashing", "failure"})
_REPEATED = {"state", "child_status", "staged_file", "checkpoint", "stop_request", "output_file"}


def validate_declaration(value):
    if (not isinstance(value, dict) or set(value) != {"dialect", "path", "sha256"}
            or value.get("dialect") not in {DIALECT, CONTROLLED_DIALECT}
            or not isinstance(value.get("path"), str) or not value["path"].strip()
            or "\0" in value["path"] or not isinstance(value.get("sha256"), str)
            or _DIGEST.fullmatch(value["sha256"]) is None):
        raise ValueError("runner_record requires the supported dialect, explicit path and lowercase SHA-256")
    return value


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _absolute(value):
    _require(isinstance(value, str) and bool(value) and not any(ord(c) < 32 for c in value),
             "Runner path must be a nonempty absolute path without control characters")
    path = Path(value)
    _require(path.is_absolute() and ".." not in path.parts, "Runner paths must be absolute without traversal")
    _require(path == path.resolve(), "Runner paths must retain their original canonical location")
    return path


def _timestamp(value):
    _require(isinstance(value, str), "Runner UTC timestamp is missing")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    _require(parsed.tzinfo is not None and parsed.utcoffset() == timezone.utc.utcoffset(parsed),
             "Runner timestamps must explicitly record UTC")
    result = parsed.timestamp()
    _require(math.isfinite(result) and result >= 0, "Runner timestamp must be finite and nonnegative")
    return result


def _runner_command(argv):
    _require(isinstance(argv, list) and argv and all(isinstance(a, str) and "\0" not in a for a in argv),
             "Expected an explicit runner argv list")
    _require(_absolute(argv[0]).name == "run-vasp.sh", "Only the explicit run-vasp.sh invocation is supported")


def _runner_options(argv, pairs, flags):
    options = {}
    index = 1
    while index < len(argv):
        name = argv[index]
        _require(name not in options, "Repeated runner arguments are ambiguous")
        if name in flags:
            options[name] = True
            index += 1
        else:
            _require(name in pairs and index + 1 < len(argv), "Unsupported runner argument format")
            options[name] = argv[index + 1]
            index += 2
    return options


def validate_cluster_argv(argv):
    """The cluster runner's explicit invocation: ``(options, input, output)``, numbers converted.

    ``--timeout`` is the job's whole walltime. ``--stop-before`` and
    ``--abort-before`` count back from its end, and zero disables either.
    ``--restart-from`` names the folder of a finished job, and is there
    exactly when ``--restart`` takes files from it.
    """
    _runner_command(argv)
    numbers = {"--ranks", "--ncore", "--kpar"}
    seconds = {"--timeout", "--stop-before", "--abort-before"}
    pairs = numbers | seconds | {"--input", "--output", "--binary", "--mpi-mode", "--restart"}
    options = _runner_options(argv, pairs | {"--restart-from"}, {"--managed-foreground"})
    carries = {"--restart-from"} if options.get("--restart", "none") != "none" else set()
    _require(set(options) == pairs | carries | {"--managed-foreground"}, "Runner invocation must explicitly record supported options")
    _require(options["--mpi-mode"] == "pbs" and options["--restart"] in RESTART_FILES and options["--binary"] in {"std", "gam"},
             "Unsupported cluster runner mode")
    if carries:
        options["--restart-from"] = _absolute(options["--restart-from"])
    for key in numbers:
        _require(re.fullmatch(r"[1-9][0-9]{0,5}", options[key]) is not None, "Invalid runner parallel count")
        options[key] = int(options[key])
    _require(options["--ranks"] % options["--kpar"] == 0
             and options["--ranks"] // options["--kpar"] % options["--ncore"] == 0,
             "Unsupported runner parallel decomposition")
    for key in seconds:
        _require(re.fullmatch(r"0|[1-9][0-9]{0,8}", options[key]) is not None, "Runner budgets must be whole seconds")
        options[key] = int(options[key])
    abort, stop, timeout = (options[key] for key in ("--abort-before", "--stop-before", "--timeout"))
    _require(stop < timeout and (abort == 0 or abort < stop), "Runner budgets must be ordered: abort, stop, timeout")
    return options, _absolute(options["--input"]), _absolute(options["--output"])


def validate_runner_argv(argv):
    """Validate the shared managed-port invocation contract without execution."""
    _runner_command(argv)
    pairs = {"--input", "--output", "--binary", "--ranks", "--ncore", "--kpar", "--mpi-mode",
             "--restart", "--timeout", "--stop-before"}
    controlled = "--controlled-suspension" in argv
    if controlled:
        pairs = pairs | {"--execution-budget"}
    manifest = backend_evidence.manifest_name(argv)
    _require(manifest is None or not controlled,
             "The binary-manifest route is not qualified for controlled suspension")
    if manifest is not None:
        pairs = pairs | {"--binary-manifest"}
    options = _runner_options(argv, pairs, {"--managed-foreground", "--controlled-suspension"})
    _require(set(options) == pairs | {"--managed-foreground"} | ({"--controlled-suspension"} if controlled else set()), "Runner invocation must explicitly record supported options")
    _require(options["--restart"] in RESTART_FILES and options["--binary"] == "std"
             and options["--mpi-mode"] in {"synthetic", "native"}, "Unsupported runner mode")
    # Restart is qualified only for ordinary execution with its donor equal to --input.
    _require(options["--restart"] == "none" or not (controlled or manifest is not None),
             "Restart is not qualified with controlled suspension or binary-manifest selection")
    for key in ("--ranks", "--ncore", "--kpar"):
        _require(re.fullmatch(r"[1-9][0-9]*", options[key]) is not None, "Invalid runner parallel count")
    ranks, ncore, kpar = (int(options[k]) for k in ("--ranks", "--ncore", "--kpar"))
    # Ordinary execution and controlled suspension have separate qualifications.
    _require(ranks <= (8 if controlled else MAX_MPI_RANKS) and ranks % kpar == 0 and ranks // kpar % ncore == 0,
             "Unsupported runner parallel decomposition")
    timeout, stop = float(options["--timeout"]), float(options["--stop-before"])
    _require(math.isfinite(timeout) and math.isfinite(stop) and 0 <= stop < timeout,
             "Runner budgets must be finite and ordered")
    if controlled:
        budget = float(options["--execution-budget"])
        _require(math.isfinite(budget) and budget > 0 and stop == 0,
                 "Controlled runner requires a positive execution budget and disabled advance stop")
    return _absolute(options["--input"]), _absolute(options["--output"])


def _validate_controlled_metadata(scalar, positions, running, finished, argv):
    """Require the coordinated record without relaxing native result evidence."""
    _require(_CONTROLLED_KEYS <= scalar.keys(), "Incomplete controlled runner metadata")
    _require(scalar["runner_metadata_version"] == "2"
             and scalar["controlled_suspension_protocol"] == "cmw-suspension-v1"
             and scalar["deadline_policy"] == "pause-aware-execution-v1"
             and scalar["power_assertion"] == "none" and scalar.get("advance_stop") == "disabled",
             "Unsupported controlled runner contract")
    terminal = {"suspension_intervals", "confirmed_suspended_seconds", "unsuspended_elapsed_seconds"}
    _require(all(0 < positions[key][0] < running for key in _CONTROLLED_KEYS - terminal)
             and all(running < positions[key][0] < finished for key in terminal),
             "Controlled runner metadata must occupy its staging or terminal block")
    budget = float(scalar["execution_budget_seconds"])
    hard = float(scalar["hard_budget_seconds"])
    suspended = float(scalar["confirmed_suspended_seconds"])
    unsuspended = float(scalar["unsuspended_elapsed_seconds"])
    elapsed = float(scalar["elapsed_s"])
    _require(all(math.isfinite(v) and v >= 0 for v in (budget, hard, suspended, unsuspended, elapsed))
             and budget == float(argv[argv.index("--execution-budget") + 1])
             and hard == float(argv[argv.index("--timeout") + 1])
             and abs(elapsed - suspended - unsuspended) <= .05,
             "Controlled runner deadline/accounting evidence is inconsistent")
    clock = json.loads(scalar["deadline_clock"])
    intervals = json.loads(scalar["suspension_intervals"])
    _require(isinstance(clock, dict) and clock.get("kind") in {"mach_continuous_time", "CLOCK_BOOTTIME"},
             "Controlled runner clock is unsupported")
    if set(clock) == {"kind", "boot"}:
        # Historical immutable records used a positive wall-clock boot time.
        boot = clock["boot"]
        complete = type(boot) in (int, float) and math.isfinite(boot) and boot > 0
    else:
        session = clock.get("boot_session_id")
        complete = (set(clock) == {"kind", "boot_session_id"} and isinstance(session, str)
                    and re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", session))
    _require(complete and isinstance(intervals, list), "Controlled runner requires explicit clock and interval records")
    previous_end, previous_revision, total, seen = 0.0, 0, 0.0, set()
    for interval in intervals:
        _require(isinstance(interval, dict) and set(interval) == {"start", "end", "request_id", "revision"},
                 "Malformed controlled suspension interval")
        start, end = interval["start"], interval["end"]
        revision, request = interval["revision"], interval["request_id"]
        _require(all(type(v) in (int, float) and math.isfinite(v) and v >= 0 for v in (start, end))
                 and previous_end <= start <= end and type(revision) is int and revision > previous_revision
                 and isinstance(request, str) and bool(request) and request not in seen,
                 "Controlled suspension intervals must be closed, ordered and nonduplicated")
        previous_end, previous_revision = end, revision
        seen.add(request)
        total += end - start
    _require(abs(total - suspended) <= .05, "Controlled suspension total differs from its intervals")


def _validate_backend_metadata(scalar, positions, running, finished, job, manifest, output):
    """Selection keys precede the payload; evidence keys occupy the terminal block."""
    _require(backend_evidence.STAGING_KEYS | backend_evidence.TERMINAL_KEYS <= scalar.keys(),
             "Incomplete binary-manifest runner metadata")
    _require(all(0 < positions[key][0] < running for key in backend_evidence.STAGING_KEYS)
             and all(running < positions[key][0] < finished for key in backend_evidence.TERMINAL_KEYS),
             "Backend metadata must occupy its staging or terminal block")
    path, _, rest = scalar["binary_manifest"].partition("; sha256=")
    digest, _, name = rest.partition("; name=")
    _require(name == manifest and _DIGEST.fullmatch(digest) is not None
             and scalar["binary_selection"] == "manifest", "Runner metadata names a different binary manifest")
    attempt, _, origin = scalar["backend_attempt_id"].partition("; origin=")
    _require(origin == "cmw" and attempt == job.get("attempt_id"),
             "Backend reports are not bound to this Jobs attempt")
    _require(scalar["backend_report_dir"] == str(output / "vmb-reports"), "Backend report directory moved")
    _require(scalar["backend_mode"] in ("off", "auto", "force") and scalar["backend_check"] in ("True", "False"),
             "Malformed backend mode/check metadata")
    # Integrity failures (moved, missing, altered or contradictory evidence) refuse
    # the association; honest INCOMPLETE/INVALID/AGGREGATION_FAILED evidence is
    # retained as a fact and is never GPU-qualified.
    facts = backend_evidence.verify_record(
        scalar, output, attempt_id=attempt, world_size=int(job["argv"][job["argv"].index("--ranks") + 1]),
        mode=scalar["backend_mode"], check=scalar["backend_check"] == "True")
    return {"manifest": name, "manifest_sha256": digest, "mode": scalar["backend_mode"],
            "shadow_check": scalar["backend_check"] == "True", "attempt_id": attempt, **facts,
            "qualification": "verified backend evidence; operational association only, not "
                             "scientific acceptance or speed"}


def _parse_record(content, allowed_keys):
    values, positions, staged = {}, {}, {}
    lines = content.splitlines()
    for index, line in enumerate(lines):
        key, separator, value = line.partition(": ")
        _require(separator and key in allowed_keys, "Unsupported runner metadata line or key")
        _require(key in _REPEATED or key not in values, "Repeated runner metadata identity or terminal key")
        values.setdefault(key, []).append(value)
        positions.setdefault(key, []).append(index)
        if key == "toolchain":
            source, separator, versions = value.partition('; ')
            expected = ('PORT_GCC_VERSION', 'PORT_OPENMPI_VERSION', 'PORT_PRRTE_VERSION',
                        'PORT_OPENBLAS_VERSION', 'PORT_SCALAPACK_VERSION', 'PORT_FFTW_VERSION')
            fields = versions.split(', ')
            _require(separator and source in {'config/toolchain-defaults.txt', 'private/toolchain.env'}
                     and len(fields) == len(expected)
                     and all(re.fullmatch(name + r'=[0-9][0-9A-Za-z._-]*', field)
                             for name, field in zip(expected, fields)), 'Malformed runner toolchain declaration')
        if key == "staged_file":
            match = _STAGED.fullmatch(value)
            _require(match is not None, "Malformed staged-file identity")
            name, size, _device, _inode, stat_size, _mtime, digest = match.groups()
            _require(name not in staged and int(size) == int(stat_size) and int(size) > 0,
                     "Duplicate, empty or inconsistent staged-file identity")
            staged[name] = {"sha256": digest, "bytes": int(size)}
    return values, positions, staged


def completed(values, positions, line_count):
    """``(scalar, (start, running, finished))`` of a record whose payload and launcher both ended successfully."""
    scalar = {key: entries[0] for key, entries in values.items() if key not in _REPEATED}
    _require(values.get("state") == ["STAGING", "RUNNING", "FINISHED"]
             and positions["state"][0] == 0 and positions["state"][-1] == line_count - 1,
             "Expected one complete ordered STAGING/RUNNING/FINISHED lifecycle")
    start, running, finished = positions["state"]
    _require(values.get("child_status") == ["NOT STARTED", "0"]
             and start < positions["child_status"][0] < running
             and running < positions["child_status"][1] < finished,
             "Expected one not-started then successful child status")
    for key in ("start_utc", "end_utc"):
        _require(key in positions and running < positions[key][0] < finished,
                 "Runner completion times must occur in the terminal record block")
    for key, expected in (("status", "0"), ("launcher_status", "0"), ("reason", "completed"),
                          ("advance_stop", scalar.get("advance_stop"))):
        _require(key in positions and scalar[key] == expected and running < positions[key][0] < finished,
                 "Runner must complete successfully without a stop or timeout")
    return scalar, (start, running, finished)


def inspect_runner(declaration, job, receipt, run_directory, native_sources=()):
    """Read metadata and four runtime input identities; never retain their text."""
    result = {"valid": False, "facts": None, "sources": [], "error": None}

    def consume(path, role, *, text=False, max_bytes=64 * 1024 * 1024):
        reader = SnapshotReader(path, role, max_bytes=max_bytes)
        result["sources"].append(reader.record)
        with reader:
            if text:
                content = "".join(line.text for line in reader)
            else:
                for _line in reader:
                    pass
                content = None
        _require(reader.record["stable"] and reader.record["coverage"] == "complete",
                 "Runner source changed or was incompletely observed")
        return content, reader.record

    try:
        validate_declaration(declaration)
        source, output = validate_runner_argv(job.get("argv"))
        _require(job["argv"][job["argv"].index("--restart") + 1] == "none",
                 "Restart runs are not finalizable: their staged checkpoint inputs are not reverified")
        controlled = "--controlled-suspension" in job["argv"]
        _require((declaration["dialect"] == CONTROLLED_DIALECT) == controlled,
                 "Runner metadata dialect must match the explicit invocation contract")
        manifest = backend_evidence.manifest_name(job["argv"])
        allowed_keys = (_KEYS | (_CONTROLLED_KEYS if controlled else frozenset())
                        | (backend_evidence.STAGING_KEYS | backend_evidence.TERMINAL_KEYS if manifest else frozenset()))
        _require(_absolute(job.get("cwd")) == source, "Jobs wrapper cwd must equal the runner's explicit input")
        _require(_absolute(str(run_directory)) == output, "Native run must occupy the exact recorded runner output")
        path = _absolute(declaration["path"])
        _require(path == output / "RUN_METADATA.txt", "Runner record must occupy its original runtime location")
        content, record = consume(path, "runner_record", text=True, max_bytes=64 * 1024)
        _require(record["sha256"] == declaration["sha256"], "Runner record differs from its declared identity")
        values, positions, staged = _parse_record(content, allowed_keys)
        scalar, (start, running, finished) = completed(values, positions, len(content.splitlines()))
        _require(set(staged) == set(_INPUTS), "Exactly four staged input identities are required")
        _require(all(start < index < running for index in positions["staged_file"]),
                 "Input staging must precede payload execution")
        for key in ("staging_start_utc", "source", "output", "managed_foreground", "restart_requested",
                    "requested_version", "original_incar_sha256", "effective_incar_sha256"):
            _require(key in positions and start < positions[key][0] < running,
                     "Runner staging identities must precede payload execution")
        _require(scalar.get("source") == str(source) and scalar.get("output") == str(output),
                 "Metadata source/output must match the exact Jobs argv paths")
        _require(scalar.get("managed_foreground") == "True" and scalar.get("restart_requested") == "none"
                 and scalar.get("requested_version") == "6.6.1", "Unsupported runner metadata mode")
        stop_budget = float(job["argv"][job["argv"].index("--stop-before") + 1])
        advance_stop = scalar.get("advance_stop")
        _require(advance_stop == "not reached" or (advance_stop == "disabled" and stop_budget == 0),
                 "Runner advance stop must be unreached, or disabled by explicit zero budget")
        times = {key: _timestamp(scalar.get(key)) for key in ("staging_start_utc", "start_utc", "end_utc")}
        chain = [job.get("started_at"), times["staging_start_utc"], times["start_utc"],
                 times["end_utc"], receipt.get("recorded_at"), job.get("finished_at")]
        _require(all(type(t) in (int, float) and math.isfinite(t) and t >= 0 for t in chain)
                 and chain == sorted(chain), "Runner lifecycle must lie within the exact Jobs attempt and receipt")
        if controlled:
            _validate_controlled_metadata(scalar, positions, running, finished, job["argv"])
        backend = None
        if manifest:
            backend = _validate_backend_metadata(scalar, positions, running, finished, job, manifest, output)
        effective = scalar.get("effective_incar_sha256")
        _require(isinstance(effective, str) and _DIGEST.fullmatch(effective) is not None
                 and scalar.get("original_incar_sha256") == staged["INCAR"]["sha256"],
                 "Original and effective INCAR identities must be explicit and consistent")
        identities = {}
        for name in _INPUTS:
            _content, observed = consume(output / name, "runner_input:" + name)
            expected_hash = effective if name == "INCAR" else staged[name]["sha256"]
            _require(observed["sha256"] == expected_hash, "Runtime " + name + " differs from the runner's input identity")
            if name != "INCAR":
                _require(observed["bytes_read"] == staged[name]["bytes"], "Runtime input size differs from staging")
            identities[name] = {"sha256": observed["sha256"], "bytes": observed["bytes_read"]}
        _require(isinstance(native_sources, (list, tuple))
                 and all(isinstance(item, dict) for item in native_sources), "Malformed native input source observations")
        for name in ("POSCAR", "INCAR"):
            native = [s for s in native_sources if s.get("role") == name]
            if native_sources:
                _require(len(native) == 1 and native[0].get("stable") is True
                         and native[0].get("coverage") == "complete"
                         and native[0].get("resolved_path") == str(output / name)
                         and native[0].get("sha256") == identities[name]["sha256"]
                         and native[0].get("bytes_read") == identities[name]["bytes"],
                         "Runner input identity differs from consumed native " + name)
        result["facts"] = {
            "dialect": declaration["dialect"], "metadata_sha256": record["sha256"], "wrapper_cwd": str(source),
            "payload_cwd": str(output), "input_identities": identities,
            "original_incar_sha256": scalar["original_incar_sha256"], "staged_input_identities": staged,
            "lifecycle": values["state"], "times": times,
            "launcher_repository": scalar.get("launcher_repository"), "backend": backend,
            "limitations": ["Local runner text and retrospective declarations are not authenticated.",
                            "Runner code at execution, including dirty changes, is not authenticated by a current source checkout.",
                            "Input byte identity does not validate potentials, k-point adequacy or scientific convergence."],
        }
        result["valid"] = True
    except (SourceSnapshotError, ValueError, TypeError, KeyError, OverflowError, OSError) as exc:
        result["error"] = str(exc)
    return result
