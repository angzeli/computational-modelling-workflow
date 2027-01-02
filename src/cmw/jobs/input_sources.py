"""Attempt-scoped prepared identities verified against declared VASP staging.

Registration never launches or stages inputs. Observation checks local runner
records, not authenticated execution or scientific acceptance, and never writes.
"""
from __future__ import annotations

import math
from pathlib import Path
import stat
import time

from cmw.core.fs_identity import DEVICE, STATFS, filesystem_id, pin
from cmw.periodic.vasp.result_runner import (
    _CLUSTER_KEYS, _CONTROLLED_KEYS, _DIGEST, _INPUTS, _KEYS, _OUTPUT, _STAGED, CLUSTER_DIALECT, RESTART_FILES,
    _parse_record, _timestamp, completed,
)
from cmw.periodic.vasp.result_sources import SnapshotReader
from cmw.progress.models import SourceDescriptor
from .location_resolvers import vasp_runner_arguments

MAX_POSCAR_BYTES = 1024 * 1024
ORIGIN = 'attempt-staged-input'


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _snapshot(path, role, limit, *, text=False):
    reader = SnapshotReader(path, role, max_bytes=limit)
    with reader:
        content = ''.join(line.text for line in reader) if text else None
        if not text:
            for _ in reader:
                pass
    _require(reader.record['stable'] and reader.record['coverage'] == 'complete',
             f'{role} was not completely and stably observed within {limit} bytes')
    return content, reader.record


def _identity_kind(options):
    return STATFS if options.get('--mpi-mode') == 'pbs' else DEVICE


def prepare_vasp_input(job):
    """Freeze optional prepared identity at add; missing evidence cannot veto add."""
    if str(job['engine']).upper() != 'VASP':
        return None
    binding = {'schema': 1, 'attempt_id': job['attempt_id'], 'argv': job['argv'], 'issue': None}
    try:
        route = vasp_runner_arguments(job)
        if route is None:
            return None  # Opaque wrappers/layouts have no declared staging contract.
        options, source, output = route
        if '--managed-foreground' not in options or '--dry-run' in options:
            return None  # Preserve existing unverified path-only observation.
        binding.update(input=str(source), output=str(output))
        _require(source == source.resolve() and output == output.resolve(),
                 'Staging paths must be canonical without symlink traversal')
        # The cluster runner stages on another host, where the device number differs (#81 S09).
        kind = _identity_kind(options)
        if kind != DEVICE:
            binding['identity'] = kind
        binding['parent_identity'] = pin(output.parent, kind, info=output.parent.stat())
        try:
            output.lstat()
        except FileNotFoundError:
            pass
        else:
            raise ValueError('Runner output already exists at registration; original attempt staging is unproven')
        _, observed = _snapshot(source / 'POSCAR', 'prepared POSCAR', MAX_POSCAR_BYTES)
        before = observed['stat_before']
        filesystem = before['device'] if kind == DEVICE else filesystem_id(source / 'POSCAR')
        binding.update(sha256=observed['sha256'], bytes=observed['bytes_read'],
                       source_stat=[filesystem, *(before[key] for key in ('inode', 'size', 'mtime_ns'))])
        restart = options.get('--restart', 'none')
        donor = options.get('--restart-from')
        # On a cluster they come from the finished job that this one continues (#81).
        _require(restart in RESTART_FILES and (donor is None or kind != DEVICE),
                 'Restart checkpoints must come from the registered --input')
        donor = source if donor is None else Path(donor)
        if RESTART_FILES[restart]:
            # Stat identity only: the runner hashes its copy while staging, and
            # multi-GiB checkpoints are not re-read at registration.
            restart_sources = {}
            for name in RESTART_FILES[restart]:
                info = (donor / name).lstat()
                _require(stat.S_ISREG(info.st_mode) and info.st_size > 0,
                         f'Restart {name} must be a nonempty regular file in {"--input" if donor == source else donor}')
                restart_sources[name] = [info.st_dev if kind == DEVICE else filesystem_id(donor / name),
                                         info.st_ino, info.st_size, info.st_mtime_ns]
            binding['restart_sources'] = restart_sources
    except (OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
        binding['issue'] = str(exc)
    return binding


def _enrolled_version(job):
    """The VASP version of the site values this job was registered with."""
    from cmw.periodic.vasp.cluster_run import SITE, site_settings
    return site_settings(job['env'][SITE])['version']


def _require_pbs_run(scalar, job, staged_at):
    """The record is the one this attempt's PBS job wrote, within the times its compute node recorded.

    ``now`` and the queue's own times come from another host's clock, so they prove nothing here.
    """
    pbs = job.get('pbs') or {}
    _require(scalar.get('runner_dialect') == CLUSTER_DIALECT and scalar.get('filesystem_identity') == STATFS,
             'Cluster runner staging protocol is unavailable')
    _require(pbs.get('id') is not None and scalar.get('pbs_jobid') == pbs['id'],
             'Runner staging belongs to another PBS job')
    start, end = pbs.get('started_at'), pbs.get('ended_at')
    _require(start is not None, 'The start of this PBS job is not recorded yet')
    _require(start <= staged_at and (end is None or staged_at <= end),
             'Runner staging timestamp is outside the recorded PBS job')


def _staging_evidence(content, binding, job, options, now):
    # Terminal failures do not invalidate a completed staging step. Only the
    # ordered prefix before launch is relevant; finalization still checks all
    # terminal fields using the same record parser and its stricter contract.
    lines = content.splitlines()
    _require('state: RUNNING' in lines, 'Runner staging has not reached its RUNNING boundary')
    prefix = '\n'.join(lines[:lines.index('state: RUNNING') + 1])
    cluster = _identity_kind(options) == STATFS
    values, positions, staged = _parse_record(prefix, _KEYS | (_CLUSTER_KEYS if cluster else _CONTROLLED_KEYS))
    _require(values.get('state') == ['STAGING', 'RUNNING'] and positions['state'][0] == 0,
             'Runner staging lifecycle is ambiguous')
    restart = options.get('--restart', 'none')
    _require(restart in RESTART_FILES, 'Unsupported runner restart mode')
    _require(values.get('child_status') == ['NOT STARTED']
             and set(staged) == set(_INPUTS) | set(RESTART_FILES[restart]),
             'Runner staging must identify all four inputs and requested restart files before launch')
    scalar = {key: entries[0] for key, entries in values.items() if len(entries) == 1}
    _require(scalar.get('source') == binding['input'] and scalar.get('output') == binding['output'],
             'Runner staging paths differ from the registered attempt')
    _require(scalar.get('managed_foreground') == 'True'
             and scalar.get('requested_version') == (_enrolled_version(job) if cluster else '6.6.1')
             and scalar.get('restart_requested') == options.get('--restart', 'none'),
             'Runner staging mode differs from the declared contract')
    if '--controlled-suspension' in options:
        _require(scalar.get('runner_metadata_version') == '2'
                 and scalar.get('controlled_suspension_protocol') == 'cmw-suspension-v1',
                 'Controlled runner staging protocol is unavailable')
    staged_at = _timestamp(scalar.get('staging_start_utc'))
    if cluster:
        _require_pbs_run(scalar, job, staged_at)
    else:
        start, end = job.get('started_at'), job.get('finished_at')
        end = now if end is None else end
        _require(all(type(value) in (int, float) and math.isfinite(value) for value in (start, end))
                 and 0 <= start <= staged_at <= end <= now,
                 'Runner staging timestamp is outside the recorded Jobs attempt')
    identity = staged['POSCAR']
    _require(identity == {'sha256': binding['sha256'], 'bytes': binding['bytes']},
             'Staged POSCAR byte identity differs from the prepared attempt snapshot')
    match = next(_STAGED.fullmatch(value) for value in values['staged_file'] if value.startswith('POSCAR;'))
    _require([int(value) for value in match.groups()[2:6]] == binding['source_stat'],
             'Staged POSCAR source identity differs from the registered prepared input')
    for name in RESTART_FILES[restart]:
        match = next(_STAGED.fullmatch(value) for value in values['staged_file'] if value.startswith(name + ';'))
        _require([int(value) for value in match.groups()[2:6]] == binding.get('restart_sources', {}).get(name),
                 f'Staged {name} source identity differs from the registered restart input')
    return staged


def _verified_staging(job, engine, now):
    """The registration binding, output directory identity, staged identities and record of this attempt.

    The record comes as its text and as the observation of the file it was read from.
    """
    binding = job['progress_sources']['vasp_input']
    _require(isinstance(binding, dict) and type(binding.get('schema')) is int and binding['schema'] == 1
             and binding.get('attempt_id') == job['attempt_id']
             and binding.get('argv') == job['argv']
             and engine == str(job['engine']).upper() == 'VASP',
             'POSCAR registration belongs to a different attempt, engine or invocation')
    _require(not binding.get('issue'), binding.get('issue'))
    _require(isinstance(binding.get('sha256'), str) and _DIGEST.fullmatch(binding['sha256'])
             and type(binding.get('bytes')) is int and 0 < binding['bytes'] <= MAX_POSCAR_BYTES,
             'Registered POSCAR identity is invalid')
    route = vasp_runner_arguments(job)
    _require(route is not None, 'Registered staging route is unavailable')
    options, source, output = route
    _require(str(source) == binding['input'] and str(output) == binding['output']
             and source == source.resolve() and output == output.resolve(),
             'Registered staging paths changed or traverse a symlink')
    _require(binding.get('identity', DEVICE) == _identity_kind(options),
             'Registered filesystem identity kind differs from the declared runner')
    _require(_parent_identity(binding, output) == binding['parent_identity'],
             'Registered output parent identity changed')
    directory = output.stat()
    directory_identity = (directory.st_dev, directory.st_ino)
    content, observed = _snapshot(output / 'RUN_METADATA.txt', 'runner_record', 64 * 1024, text=True)
    staged = _staging_evidence(content, binding, job, options, time.time() if now is None else now)
    return binding, output, directory_identity, staged, content, observed


def _parent_identity(binding, output):
    return pin(output.parent, binding.get('identity', DEVICE), info=output.parent.stat())


def _unchanged(binding, output, directory_identity):
    # The directory is observed by this process only, so its device number is stable here on any filesystem.
    after = output.stat()
    _require((after.st_dev, after.st_ino) == directory_identity
             and _parent_identity(binding, output) == binding['parent_identity']
             and output == output.resolve(), 'Staging directory identity changed during verification')


def _verified_record(job, now=None):
    """The staged identities, text and file observation of this attempt's own runner record; else ValueError."""
    try:
        binding, output, directory_identity, staged, content, observed = _verified_staging(job, 'VASP', now)
        _unchanged(binding, output, directory_identity)
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, StopIteration, AttributeError) as exc:
        raise ValueError(str(exc)) from exc
    return staged, content, observed


def staged_identities(job, *, now=None):
    """The runner-recorded ``{name: {'sha256', 'bytes'}}`` of a VASP attempt's verified staging.

    Accepted only when the staging record matches the registration binding; nothing
    is hashed or re-read. Raises ValueError otherwise.
    """
    return _verified_record(job, now)[0]


def cluster_outputs(job):
    """``(outputs, hashing)`` of a finished cluster attempt, from its verified runner record (#81).

    ``outputs`` is ``{name: {'sha256', 'bytes'}}`` for each file hashed on the compute node after
    VASP had ended. ``hashing`` is what the runner said about it, or None if it never got that
    far. No output is read here. Raises ValueError unless the record is this attempt's own.
    """
    content, outputs = _verified_record(job)[1], {}
    try:
        values, _, _ = _parse_record(content, _KEYS | _CLUSTER_KEYS)
        for line in values.get('output_file', ()):
            match = _OUTPUT.fullmatch(line)
            _require(match is not None and match[1] not in outputs, 'Malformed or repeated output identity')
            outputs[match[1]] = {'sha256': match[3], 'bytes': int(match[2])}
    except ValueError as exc:  # The job may have been killed while it wrote; its staging is still proven.
        return {}, f'unreadable, {exc}'
    return outputs, values.get('output_hashing', [None])[0]


def finished_run(job, run_directory, receipt, native_sources=()):
    """What this attempt's own runner record proves about the run a review reads; None for any other command.

    A node's job runs in one folder and its runner writes to another, so the folders alone
    connect nothing. The record must pass the check of the staged structure. After a successful
    exit it must also be complete, have ended before the receipt, and name the POSCAR and INCAR
    that the review read. A stop requested by the runner's timer and a verified restart are
    ordinary runs here; finalization (``result_runner.inspect_runner``) refuses both.
    Raises ValueError for anything unproven.
    """
    try:
        route = vasp_runner_arguments(job)
    except (KeyError, TypeError) as exc:
        raise ValueError(f'Unresolved runner command: {exc}') from exc
    if route is None or '--managed-foreground' not in route[0]:
        return None
    options, source, output = route
    _require(output == Path(run_directory), 'The reviewed folder is not the output folder of this command')
    _require((job.get('progress_sources') or {}).get('vasp_input') is not None,
             'No staging evidence was recorded when this job was registered')
    staged, content, observed = _verified_record(job)
    facts = {'source': observed, 'input': str(source), 'output': str(output), 'staged_input_identities': staged,
             'restart': options.get('--restart', 'none'), 'advance_stop': None}
    if receipt['exit_code'] != 0:
        return facts
    keys = _KEYS | (_CLUSTER_KEYS if _identity_kind(options) == STATFS else _CONTROLLED_KEYS)
    values, positions, _ = _parse_record(content, keys)
    scalar, _ = completed(values, positions, len(content.splitlines()))
    times = [*(_timestamp(scalar.get(key)) for key in ('staging_start_utc', 'start_utc', 'end_utc')), receipt['recorded_at']]
    _require(times == sorted(times), 'The runner record and the receipt are not in order')
    used = {'POSCAR': staged['POSCAR']['sha256'], 'INCAR': scalar.get('effective_incar_sha256')}
    for item in native_sources:
        _require(item.get('sha256') == used.get(item.get('role'), item.get('sha256')),
                 f"{item.get('role')} changed after this run had read it")
    return {**facts, 'advance_stop': scalar['advance_stop'][:200]}


def resolve_vasp_input(job, engine, *, now=None):
    """Return a pinned staged source or a qualified absence, never a substitute."""
    try:
        binding, output, directory_identity, *_ = _verified_staging(job, engine, now)
        # Digest verification happens again over the exact bytes consumed by the
        # bounded reader, closing the resolve/read gap without reading outputs.
        _, observed = _snapshot(output / 'POSCAR', 'staged POSCAR', MAX_POSCAR_BYTES)
        _require(observed['sha256'] == binding['sha256'] and observed['bytes_read'] == binding['bytes'],
                 'Runtime POSCAR differs from its immutable staged-input identity')
        _unchanged(binding, output, directory_identity)
        return SourceDescriptor('poscar', str(output / 'POSCAR'),
            qualification='attempt-staged-input; local staging byte identity verified; scientific lineage unassessed',
            optional=True, root_path=str(output), root_identity=directory_identity,
            origins=(ORIGIN,), expected_sha256=binding['sha256'], expected_size=binding['bytes']), ()
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, StopIteration, AttributeError) as exc:
        return None, ('Attempt POSCAR unavailable: ' + str(exc),)
