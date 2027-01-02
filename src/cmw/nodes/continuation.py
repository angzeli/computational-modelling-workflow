"""Start a cluster VASP job from a finished one (#81 Phase 3).

The frontend names the parent by its queue number. The node describes that attempt from its
queue record and from the hashes that the parent's own runner took on the compute node. Both
sides build the request from this one description, and the node compares it again before it
registers anything.

Nothing of the parent passes through the frontend. The node copies CONTCAR into the published
inputs as POSCAR (``transfer.publish_transfer``), and the new job's runner copies WAVECAR and
CHGCAR on its compute node (``cluster_run.stage``). Each copy must have the recorded hash.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re

from cmw.periodic.vasp.result_runner import RESTART_FILES
from .protocol import NodeError

CAPABILITY = {'schema': 1, 'engines': ['VASP']}
STRUCTURE = 'CONTCAR'
MAX_STRUCTURE_BYTES = 64 * 1024**2
_FIELDS = {'job_id', 'attempt_id', 'native', 'binary', 'files'}
_ORIGIN = re.compile(r'attempt:([0-9a-f]{32})/CONTCAR\Z')
_DIGEST = re.compile(r'[0-9a-f]{64}\Z')


def _require(condition, message, code='INVALID_PARENT'):
    if not condition:
        raise NodeError(code, message)


def _run(job):
    """``(options, output folder)`` of a finished job of the cluster VASP runner."""
    from cmw.jobs.location_resolvers import vasp_runner_arguments
    name = job['display_id']
    _require(job['engine'] == 'VASP' and job.get('pbs') is not None, f'{name} is not a VASP job that PBS has run')
    _require(job['status'] == 'Done', f"{name} is {job['status']}; only a job that ended as Done can be continued")
    try:
        options, _, output = vasp_runner_arguments(job)
    except (KeyError, TypeError, ValueError) as exc:
        raise NodeError('INVALID_PARENT', f'The command of {name} is not the cluster VASP runner: {exc}') from exc
    return options, output


def _structure(path, recorded, name):
    """What the input checks need to know about the parent's last structure."""
    from cmw.periodic.vasp.inputs import parse_poscar
    with path.open('rb') as handle:
        data = handle.read(MAX_STRUCTURE_BYTES + 1)
    _require(len(data) == recorded['bytes'] and hashlib.sha256(data).hexdigest() == recorded['sha256'],
             f'{STRUCTURE} of {name} is no longer the file its runner recorded')
    parsed = parse_poscar(data)
    _require(parsed['status'] == 'valid', f'{STRUCTURE} of {name} cannot be a POSCAR: '
             + '; '.join(item['message'] for item in parsed['findings'] if item['severity'] in ('error', 'unsupported')))
    return {key: parsed[key] for key in ('species', 'counts', 'atom_count')}


def describe(job):
    """What a new job may start from, read on the node. WAVECAR and CHGCAR are not read here, only looked up."""
    from cmw.jobs.input_sources import cluster_outputs
    name, (options, output) = job['display_id'], _run(job)
    try:
        recorded, hashing = cluster_outputs(job)
    except ValueError as exc:
        raise NodeError('INVALID_PARENT', f"{name}'s own runner record does not prove what it wrote: {exc}") from exc
    files, missing = {}, {}
    for file in (STRUCTURE, *RESTART_FILES['both']):
        path = output / file
        try:
            size = path.stat().st_size if path.is_file() and not path.is_symlink() else None
        except OSError:
            size = None
        if size is None:
            missing[file] = 'the file is not there'
        elif file not in recorded:
            missing[file] = f'its runner recorded no hash (output hashing: {hashing})' if size else 'the file is empty'
        elif size != recorded[file]['bytes']:
            missing[file] = 'its size differs from the one its runner recorded'
        else:
            files[file] = recorded[file]
    _require(STRUCTURE in files, f'{name} has no usable {STRUCTURE}: {missing.get(STRUCTURE)}')
    manifest = job.get('manifest')
    return {'job_id': job['id'], 'attempt_id': job['attempt_id'], 'display_id': name, 'name': job['name'],
            'status': job['status'], 'binary': options['--binary'],
            'native': None if manifest is None else {'project': manifest['project'], 'id': manifest['id']},
            'files': files, 'missing': missing, 'structure': _structure(output / STRUCTURE, files[STRUCTURE], name)}


def reference(parent, restart):
    """The part of a description that the request keeps: who the parent is, and exactly the files it gives."""
    _require(restart in RESTART_FILES, 'vasp.restart must say what to carry over: ' + ', '.join(RESTART_FILES),
             'INVALID_SUBMISSION')
    for name in RESTART_FILES[restart]:
        _require(name in parent['files'],
                 f"{name} of {parent['display_id']} cannot be carried over: {parent['missing'].get(name)}")
    return {'job_id': parent['job_id'], 'attempt_id': parent['attempt_id'], 'native': parent['native'],
            'binary': parent['binary'],
            'files': {name: dict(parent['files'][name]) for name in (STRUCTURE, *RESTART_FILES[restart])}}


def structure_file(source):
    """The transfer manifest's entry for POSCAR, which the node copies itself."""
    return {'path': 'inputs/POSCAR', 'role': 'parent', 'mode': 0o600, **source['files'][STRUCTURE],
            'origin': f"attempt:{source['attempt_id']}/{STRUCTURE}"}


def normalize(source, manifest, options):
    """A portable request's parent must agree with its manifest and its VASP settings; nothing is read."""
    restart = options.get('restart')
    given = [item for item in manifest['files'] if item['role'] == 'parent']
    if source is None:
        _require(not given and restart is None,
                 'vasp.restart needs a finished job to start from: submit with --continue-from', 'INVALID_SUBMISSION')
        return
    malformed = 'Malformed reference to the job this one continues from'
    _require(isinstance(source, dict) and set(source) == _FIELDS and restart in RESTART_FILES
             and type(source['job_id']) is int and source['job_id'] > 0 and source['binary'] in ('std', 'gam')
             and isinstance(source['attempt_id'], str) and re.fullmatch(r'[0-9a-f]{32}', source['attempt_id'])
             and isinstance(source['files'], dict) and set(source['files']) == {STRUCTURE, *RESTART_FILES[restart]}
             and all(isinstance(item, dict) and set(item) == {'sha256', 'bytes'} and type(item['bytes']) is int
                     and item['bytes'] > 0 and isinstance(item['sha256'], str) and _DIGEST.match(item['sha256'])
                     for item in source['files'].values()), malformed, 'INVALID_SUBMISSION')
    if source['native'] is not None:
        from cmw.jobs.manifests import KEY, NATIVE_ID
        native = source['native']
        _require(isinstance(native, dict) and set(native) == {'project', 'id'}
                 and all(isinstance(value, str) for value in native.values())
                 and KEY.fullmatch(native['project']) and NATIVE_ID.fullmatch(native['id']), malformed, 'INVALID_SUBMISSION')
    _require(given == [structure_file(source)], malformed, 'INVALID_SUBMISSION')
    _require('WAVECAR' not in source['files'] or options.get('binary') == source['binary'],
             f"WAVECAR was written by the {source['binary']} binary; use the same one, or carry only CHGCAR",
             'INVALID_SUBMISSION')


def _attempt(backend, attempt_id):
    with backend.store.read_transaction() as con:
        for job in backend.store.rows(con):
            if job['attempt_id'] == attempt_id:
                return job
    raise NodeError('INVALID_PARENT', 'The job to continue from is not in this queue')


def structure_source(backend, item):
    """The parent's CONTCAR for a manifest entry; the copy is checked against the entry's hash."""
    return _run(_attempt(backend, _ORIGIN.match(item['origin'])[1]))[1] / STRUCTURE


def verify(backend, spec):
    """Compare a reviewed request with its parent as it is now; returns the parent's output folder, or None."""
    source = spec.get('continue_from')
    if source is None:
        return None
    _require(backend.config.get('kind') == 'pbs', 'Only a PBS node can continue from a finished job', 'INVALID_SUBMISSION')
    job = _attempt(backend, source['attempt_id'])
    _require(reference(describe(job), spec['vasp']['restart']) == source,
             f"{job['display_id']} differs from the job that was reviewed; preview the submission again", 'PARENT_CHANGED')
    return _run(job)[1]


def launch_blocker(job):
    """Why the parent's large files can no longer be the registered ones; they are looked up, not read."""
    from cmw.core.fs_identity import filesystem_id
    from cmw.jobs.location_resolvers import vasp_runner_arguments
    options, _, _ = vasp_runner_arguments(job)
    registered = (job['progress_sources'].get('vasp_input') or {}).get('restart_sources', {})
    for name in RESTART_FILES[options['--restart']]:
        path = Path(options['--restart-from']) / name
        try:
            info = os.lstat(path)
            current = [filesystem_id(path), info.st_ino, info.st_size, info.st_mtime_ns]
        except OSError as exc:
            return f'{name} of the job this one continues from is unavailable: {exc.strerror}'
        if registered.get(name) != current:
            return f'{name} of the job this one continues from has changed since registration'
    return None


# On the frontend ----------------------------------------------------------------

def _size(count):
    return f'{count / 1024**3:.1f} GiB' if count >= 1024**3 / 10 else f'{count / 1024**2:.1f} MiB'


def summary(parent, restart):
    """One line that lets the author recognise the parent."""
    native = parent['native']
    carried = [f"{name} ({_size(parent['files'][name]['bytes'])})" for name in RESTART_FILES[restart]]
    return (f"{parent['display_id']} is {parent['name']!r}, "
            + (f"manifest {native['project']}:{native['id']}" if native else 'without a manifest')
            + f", {parent['status']}, {parent['binary']} binary, {parent['structure']['atom_count']} atoms. "
            'The new job gets its last structure' + (f" and {' and '.join(carried)}" if carried else ' only') + '.')


def resolve(backend, specification, name, *, confirmed):
    """``(specification with its parent, description)``; refuses until the author has seen which job it is."""
    if not isinstance(specification, dict) or 'continue_from' in specification or specification.get('engine') != 'VASP':
        raise NodeError('INVALID_SUBMISSION', '--continue-from adds the parent to a VASP specification that names none')
    capability = backend.call('capabilities')['result'].get('continuation')
    if not isinstance(capability, dict) or capability.get('schema') != 1 or 'VASP' not in capability.get('engines', ()):
        raise NodeError('UNSUPPORTED_CONTINUATION', 'The selected endpoint cannot continue from a finished job')
    files = specification.get('files')
    if isinstance(files, list) and any(isinstance(item, dict) and item.get('path') == 'inputs/POSCAR' for item in files):
        raise NodeError('INVALID_SUBMISSION', f'POSCAR is the last structure of {name}; remove inputs/POSCAR from files')
    options = specification.get('vasp')
    restart = options.get('restart') if isinstance(options, dict) else None
    target = backend.call('lookup', {'id': name})['result']['target']
    parent = backend.call('submit.parent', {}, target)['result']['parent']
    source = reference(parent, restart)
    _require(source['attempt_id'] == target['attempt_id'], 'The node described another job', 'INVALID_RESPONSE')
    if not confirmed:
        raise NodeError('CONFIRMATION_REQUIRED', summary(parent, restart)
                        + ' Repeat with --yes if this is the right job; --preview shows the whole request')
    return {**specification, 'continue_from': source}, parent
