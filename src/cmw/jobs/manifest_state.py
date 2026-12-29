"""Executing-node state.json publisher for native manifests (#41 Phase 2b, #65).

``state.json`` is a projection of the existing queue record, never a second
lifecycle decision: the queue database stays the operational authority and
nothing here releases resources, unblocks dispatch or gates completion. The
Store publishes it after a committed transaction that saved a manifest job, so
every status transition is covered from one place. Writes are serialized by a
per-job lock, fenced to the registered attempt, revisioned, and atomic inside
``.cmw-manifest/``. The SCF classifier runs once, when the attempt first
reaches a terminal status; it is diagnostic only.

A PBS node's endpoint (#81) runs on a shared login node and leaves nothing
running there. Its Store publishes every status but the finished ones, whose
output must be read; ``cmw.nodes.pbs_jobs`` publishes those one at a time. No
output is hashed there either: the digests are the runner's own, taken on the
compute node.
"""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat

from cmw.core.fsio import atomic_write_bytes, utc_z
from .manifests import MANIFEST_DIR, NODE_UUID, SCHEMA_VERSION, ManifestError, canonical

STATUS = {'Queue': 'queued', 'Hold': 'queued', 'Starting': 'queued', 'Run': 'running', 'Cancelling': 'running',
          'Done': 'done', 'Fail': 'failed', 'Cancelled': 'cancelled', 'Unknown': None}
TERMINAL = {'Done', 'Fail', 'Cancelled'}
RESTART_ROLES = ('WAVECAR', 'CHGCAR')
# A login node reads no larger OUTCAR or stdout for a classification, which takes about 0.1 s per MB on a Mac.
LOGIN_NODE_MAX_BYTES = 32 * 1024**2
SCF_FIELDS = ('scf_result', 'last_step', 'ionic_step', 'energy_ev', 'delta_energy_ev',
              'total_magnetisation_mu_b', 'restart_outputs', 'hashes_pending', 'evidence')


def _utc(epoch):
    if not isinstance(epoch, (int, float)):
        return None
    return utc_z(epoch)


def _sidecar(job):
    """The job's own manifest directory, verified against the registered job.json digest."""
    manifest = job['manifest']
    sidecar = Path(job['cwd']) / MANIFEST_DIR
    if not stat.S_ISDIR(sidecar.lstat().st_mode) or sidecar.resolve(strict=True) != sidecar:
        raise ManifestError(f'{sidecar} must be a real directory inside the job')
    if hashlib.sha256((sidecar / 'job.json').read_bytes()).hexdigest() != manifest['job_sha256']:
        raise ManifestError(f'{sidecar / "job.json"} differs from the registered manifest')
    return sidecar


@contextmanager
def _locked(sidecar, name='state.lock'):
    fd = os.open(sidecar / name, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _recorded_digest(role, size, outputs, hashing):
    """``(digest, reason)`` for one restart file, from what the cluster runner recorded about it."""
    if role not in outputs:
        return None, f'has no digest, the runner recorded its hashing as: {hashing or "not reached"}'
    if outputs[role]['bytes'] != size:
        return None, f'has {size} bytes, but the runner hashed {outputs[role]["bytes"]}; digest left null'
    return outputs[role]['sha256'], None


def _scf(job, *, scheduled=False):
    """Classify the managed VASP run directory once the attempt has terminated."""
    from cmw.periodic.vasp.scf_classifier import classify_run
    from .location_resolvers import vasp_runner_arguments
    fields = {'scf_result': 'unknown', 'last_step': None, 'ionic_step': None, 'energy_ev': None,
              'delta_energy_ev': None, 'total_magnetisation_mu_b': None, 'restart_outputs': {},
              'hashes_pending': False, 'evidence': []}
    if str(job['engine']).upper() != 'VASP':
        return fields
    try:
        route = vasp_runner_arguments(job)
    except (KeyError, TypeError, ValueError):
        route = None
    if route is None:
        fields['evidence'].append({'source': 'queue', 'marker': 'no managed VASP output directory', 'line': None})
        return fields
    output = route[2]
    outcar, stdout = output / 'OUTCAR', output / 'stdout.log'
    binding = (job.get('progress_sources') or {}).get('vasp_input') or {}
    # Bound only when registration proved this attempt's output absent and the attempt actually started.
    if (job.get('started_at') is None or binding.get('issue') is not None
            or binding.get('attempt_id') != job['attempt_id'] or binding.get('output') != str(output)):
        fields['evidence'].append({'source': 'queue', 'marker': 'run output is not bound to a started attempt '
                                   'with registration staging evidence', 'line': None})
        return fields
    recorded = None
    if scheduled:
        from .input_sources import cluster_outputs
        try:
            recorded = cluster_outputs(job)
        except ValueError as exc:
            fields['evidence'].append({'source': 'queue', 'line': None, 'marker':
                                       f'run output is not attributed to this attempt: {exc}'[:512]})
            return fields
    for role in RESTART_ROLES:
        try:
            info = (output / role).lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_size <= 0:
            continue
        if recorded is None:
            # Evidenced output: its digest is computed later, never on the completion path.
            fields['restart_outputs'][role] = None
            fields['hashes_pending'] = True
        else:
            fields['restart_outputs'][role], reason = _recorded_digest(role, info.st_size, *recorded)
            if reason:
                fields['evidence'].append({'source': 'queue', 'marker': f'{role} {reason}'[:512], 'line': None})
    if not outcar.is_file():
        fields['evidence'].append({'source': 'OUTCAR', 'marker': 'OUTCAR is absent', 'line': None})
        return fields
    for source, path in (('OUTCAR', outcar), ('stdout', stdout)) if scheduled else ():
        size = path.stat().st_size if path.is_file() else 0
        if size > LOGIN_NODE_MAX_BYTES:
            fields['evidence'].append({'source': source, 'line': None, 'marker':
                f'not classified: {path.name} has {size} bytes, over the {LOGIN_NODE_MAX_BYTES} read on a login node'})
            return fields
    try:
        result = classify_run(outcar, stdout if stdout.is_file() else None, invocation_bound=True)
    except (OSError, ValueError) as exc:
        fields['evidence'].append({'source': 'OUTCAR', 'marker': f'unreadable: {str(exc)[:400]}', 'line': None})
        return fields
    return {**fields, **result, 'evidence': [*fields['evidence'], *result['evidence']]}


def project(job, identity, previous=None):
    """The state.json document for this queue record (revision assigned by publish)."""
    native = job['status']
    if previous is not None and previous['native_status'] in TERMINAL and native == previous['native_status']:
        scf = {key: previous[key] for key in SCF_FIELDS}  # Classified once per terminal status.
    elif native in TERMINAL:
        scf = _scf(job, scheduled=identity.get('scheduler') is not None)
    else:
        scf = {'scf_result': 'unknown', 'last_step': None, 'ionic_step': None, 'energy_ev': None,
               'delta_energy_ev': None, 'total_magnetisation_mu_b': None, 'restart_outputs': {},
               'hashes_pending': False, 'evidence': []}
    return {
        'schema_version': SCHEMA_VERSION, 'id': job['manifest']['id'], 'project': job['manifest']['project'],
        'provenance': 'native', 'revision': 0, 'writer_node': identity['node_id'],
        'status': STATUS.get(native), 'native_status': native if native in STATUS else None,
        'started_at': _utc(job.get('started_at')), 'ended_at': _utc(job.get('finished_at')),
        'exit_code': job.get('exit_code') if type(job.get('exit_code')) is int else None,
        # Only a recorded supported cancellation mode may be named; none is recorded yet.
        'cancel_mode': None,
        **scf,
        'binding': {'node_id': identity['node_id'], 'queue_id': identity['queue_id'],
                    'job_id': job['id'], 'attempt_id': job['attempt_id']},
    }


def _write(path, value):
    atomic_write_bytes(path, canonical(value), mode=0o644)


@contextmanager
def _current(store, job_id):
    """Lock the job's sidecar, then read the committed record and the fenced previous state."""
    with store.read_transaction() as con:
        located = store.get(con, job_id)
    if not located.get('manifest'):
        yield None
        return
    identity = store.queue_identity() or {}
    if not isinstance(identity.get('node_id'), str) or not NODE_UUID.fullmatch(identity['node_id']):
        raise ManifestError('state.json needs a queue enrolled to a node UUID')
    sidecar = _sidecar(located)
    path = sidecar / 'state.json'
    with _locked(sidecar):
        # Read the committed record under the lock so publication order matches snapshot order.
        with store.read_transaction() as con:
            job = store.get(con, job_id)
        if job['attempt_id'] != located['attempt_id'] or job['cwd'] != located['cwd']:
            raise ManifestError('Job attempt changed while publishing state.json')
        previous = None
        if path.exists():
            previous = json.loads(path.read_text(encoding='utf-8'))
            if previous.get('binding') != {'node_id': identity['node_id'], 'queue_id': identity['queue_id'],
                                           'job_id': job['id'], 'attempt_id': job['attempt_id']}:
                raise ManifestError(f'{path} belongs to another attempt or writer; refusing to overwrite')
        yield job, identity, path, previous


def is_current(job):
    """Whether the published file already names this attempt's status; only that small file is read."""
    try:
        state = json.loads((Path(job['cwd']) / MANIFEST_DIR / 'state.json').read_text(encoding='utf-8'))
        return state['native_status'] == job['status'] and state['binding']['attempt_id'] == job['attempt_id']
    except (OSError, ValueError, KeyError, TypeError):
        return False


def publish(store, job_id, *, launch_hashing=True, classify=True):
    """Project the committed queue record into state.json; unchanged projections are not rewritten.

    Without ``classify`` a newly finished job is left as it is, for a later call that may read its output.
    """
    with _current(store, job_id) as current:
        if current is None:
            return None
        job, identity, path, previous = current
        if not classify and job['status'] in TERMINAL and (previous or {}).get('native_status') != job['status']:
            return previous
        state = project(job, identity, previous)
        if previous is not None:
            if {**previous, 'revision': 0} == state:
                return previous
            state['revision'] = previous['revision'] + 1
        else:
            state['revision'] = 1
        _write(path, state)
    if launch_hashing and state['hashes_pending'] and not (previous or {}).get('hashes_pending'):
        from .manifest_hashing import launch
        launch(store, job_id)  # Detached: never blocks drainage, Done or resource release.
    return state


def record_output_hashes(store, job_id, digests, findings=()):
    """Single-writer update of restart_outputs once asynchronous hashing finishes or fails."""
    with _current(store, job_id) as current:
        if current is None:
            raise ManifestError('Not a native manifest job')
        job, _, path, previous = current
        if previous is None or previous['native_status'] not in TERMINAL or previous['native_status'] != job['status']:
            raise ManifestError('Output hashes apply only to the current terminal state')
        outputs = dict(previous['restart_outputs'])
        for role, digest in digests.items():
            if role in outputs and outputs[role] is None:
                outputs[role] = digest
        state = {**previous, 'restart_outputs': outputs, 'hashes_pending': False,
                 'evidence': [*previous['evidence'], *findings], 'revision': previous['revision'] + 1}
        _write(path, state)
        return state
