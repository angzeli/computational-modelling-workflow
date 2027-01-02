"""Durable reviewed submission intent; transfers never authorize execution."""
from __future__ import annotations

import json
import os
from pathlib import Path

from cmw.core.provenance import stable_hash
from .connections import _private, default_config
from .protocol import NodeError, decode, encode, identifier
from .submission import normalize_spec, submission_digest
from .transfer import prepare_local_bundle, upload_local_bundle, upload_sftp


def _record_path(root, request_id):
    root = Path(root) if root is not None else default_config()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    _private(root, directory=True)
    requests = root / 'requests'
    requests.mkdir(mode=0o700, exist_ok=True)
    _private(requests, directory=True)
    return requests / identifier(request_id, 'request ID')


def _write_new(path, value):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    with os.fdopen(fd, 'wb') as handle:
        handle.write(encode(value))
        handle.flush()
        os.fsync(handle.fileno())
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def _molecular_capability(backend, specification):
    if not isinstance(specification, dict):
        raise NodeError('INVALID_SUBMISSION', 'Frontend specification must be an object')
    if specification.get('engine') not in {'ORCA', 'Multiwfn'}:
        return
    capabilities = backend.call('capabilities')['result'].get('molecular_submission')
    if (not isinstance(capabilities, dict) or capabilities.get('schema') != 1
            or not isinstance(capabilities.get('engines'), list)
            or specification['engine'] not in capabilities['engines']
            or capabilities.get('target_local_artifacts') != 1):
        raise NodeError('INCOMPATIBLE_ENGINE_SUBMISSION', 'The selected endpoint does not support the required molecular submission/source schema')


def _require_cluster_inputs(specification, structure=None):
    """Refuse VASP inputs that a PBS node would refuse, before anything is spooled or uploaded (#81).

    The node repeats this on the published files. A selection too malformed to
    read here is left to the transfer's own checks. ``structure`` describes the
    last structure of the job this one continues, which stays on the node.
    """
    from .pbs_vasp import is_cluster_form, require_inputs
    options, resources = specification.get('vasp'), specification.get('resources')
    if specification.get('engine') != 'VASP' or not is_cluster_form(options) \
            or not isinstance(resources, dict) or 'cpus' not in resources:
        return
    from .transfer import inspect_selected
    files = inspect_selected(specification['files'], 'inputs/', node_id=specification['node_id'],
                             queue_id=specification['queue_id'], potcar_authorized=specification.get('potcar_authorized', False))
    require_inputs(files, resources, options, structure=structure)


def check(backend, specification):
    """Pure pretransfer check: no local spool, registration or destination writes."""
    if not isinstance(specification, dict) or 'manifest' in specification or 'files' not in specification:
        raise NodeError('INVALID_SUBMISSION', 'Frontend specification requires explicit selected files')
    if specification.get('node_id') != backend.node_id or specification.get('queue_id') != backend.queue_id:
        raise NodeError('WRONG_NODE', 'Check differs from the explicitly selected node and queue')
    _molecular_capability(backend, specification)
    _require_cluster_inputs(specification)
    from .transfer import inspect_local_bundle
    manifest = inspect_local_bundle(specification['files'], node_id=backend.node_id, queue_id=backend.queue_id,
                                    potcar_authorized=specification.get('potcar_authorized', False))
    portable = {key: value for key, value in specification.items() if key not in {'files', 'potcar_authorized'}}
    portable['manifest'] = manifest
    return backend.call('submit.check', {'spec': normalize_spec(portable)})


def prepare_submission(backend, specification, *, root=None, parent=None):
    """Persist ID, immutable local spool and semantic digest before any mutation.

    The frontend document selects individual source files. Only its normalized
    manifest and portable references cross the endpoint boundary. ``parent`` is the
    node's description of the finished job this one continues.
    """
    if not isinstance(specification, dict) or 'manifest' in specification or 'files' not in specification:
        raise NodeError('INVALID_SUBMISSION', 'Frontend specification requires explicit files selections, not a supplied manifest')
    identifier(specification.get('request_id'), 'request ID')
    if specification.get('node_id') != backend.node_id or specification.get('queue_id') != backend.queue_id:
        raise NodeError('WRONG_NODE', 'Submission differs from the explicitly selected node and queue')
    local_digest = stable_hash(specification)
    directory = _record_path(root, specification['request_id'])
    if directory.exists():
        _private(directory, directory=True)
        record_path = directory / 'request.json'
        if not record_path.exists():
            raise NodeError('INCOMPLETE_CLIENT_PREPARATION', 'Local preparation was interrupted before sending; retain evidence and use a new reviewed request ID')
        _private(record_path)
        with record_path.open('rb') as handle:
            record = decode(handle.read(256 * 1024 + 1))
        if (set(record) != {'schema', 'local_digest', 'digest', 'spec'} or record['schema'] != 1
                or record['local_digest'] != local_digest or record['digest'] != submission_digest(record['spec'])
                or record['spec']['request_id'] != specification['request_id']):
            raise NodeError('REQUEST_CONFLICT', 'Persisted request ID belongs to a different reviewed specification')
        return record, directory / 'spool'
    _require_cluster_inputs(specification, None if parent is None else parent['structure'])
    from .continuation import structure_file
    parent_files = () if parent is None else (structure_file(specification['continue_from']),)
    directory.mkdir(mode=0o700)
    portable = {key: value for key, value in specification.items() if key not in {'files', 'potcar_authorized'}}
    prepared = prepare_local_bundle(directory / 'spool', specification['files'], node_id=backend.node_id,
                                    queue_id=backend.queue_id, potcar_authorized=specification.get('potcar_authorized', False),
                                    parent_files=parent_files)
    portable['manifest'] = prepared['manifest']
    portable = normalize_spec(portable)
    record = {'schema': 1, 'local_digest': local_digest, 'digest': submission_digest(portable), 'spec': portable}
    _write_new(directory / 'request.json', record)
    return record, directory / 'spool'


def _native_owner(backend, specification, manifest_project, local_store):
    """Owner-only: confirm the endpoint can verify job.json, then reserve the ID."""
    if not isinstance(specification, dict) or 'native' in specification:
        raise NodeError('INVALID_SUBMISSION', 'The native block is added by --manifest-project, not the specification')
    capability = backend.call('capabilities')['result'].get('native_manifests')
    if (not isinstance(capability, dict) or capability.get('schema') != 1
            or specification.get('engine') not in capability.get('engines', ())):
        raise NodeError('INCOMPATIBLE_NATIVE_SUBMISSION',
                        'The selected endpoint cannot verify native job manifests for this engine; no ID was reserved')
    from cmw.jobs.manifests import begin_remote
    return begin_remote(local_store, manifest_project, identifier(specification.get('request_id'), 'request ID'))


def submit(backend, specification, *, root=None, preview=False, manifest_project=None, local_store=None,
           continue_from=None, confirmed=False):
    _molecular_capability(backend, specification)
    owner, parent = None, None
    if continue_from is not None:
        from .continuation import resolve
        specification, parent = resolve(backend, specification, continue_from, confirmed=confirmed or preview)
    elif isinstance(specification, dict) and 'continue_from' in specification:
        raise NodeError('INVALID_SUBMISSION', 'The job to continue from is added by --continue-from, not the specification')
    if manifest_project is not None:
        if preview:
            raise NodeError('INVALID_SUBMISSION', 'Native submission has no preview: it would reserve a permanent ID')
        owner = _native_owner(backend, specification, manifest_project, local_store)
        specification = {**specification, 'native': owner['native']}
    record, spool = prepare_submission(backend, specification, root=root, parent=parent)
    spec = record['spec']
    request_id = spec['request_id']
    if not preview:
        previous = backend.call('request', {'request_id': request_id})
        prior = previous['result']['request']
        if prior is not None:
            if prior['operation'] != 'submit' or prior['digest'] != record['digest']:
                raise NodeError('REQUEST_CONFLICT', 'Endpoint recorded different semantics for this request identity')
            if owner is not None:
                from cmw.jobs.manifests import anchored_job, record_remote_registration
                record_remote_registration(owner, request=request_id, raw=anchored_job(owner, request_id),
                                           job=prior['result'], spec=spec)
            return {**previous, 'result': {'status': 'REGISTERED', 'replayed': True,
                                         'request_id': request_id, 'job': prior['result']}}
    planned = backend.call('submit.preview', {'spec': spec})
    if preview:
        dispatch = backend.call('status')['result']['state']['controller']['dispatch']
        planned['result']['dispatch_intent'] = dispatch
        planned['result']['client_request_record'] = str(spool.parent / 'request.json')
        if parent is not None:
            from .continuation import summary
            planned['result']['continues_from'] = summary(parent, spec['vasp']['restart'])
        return planned
    params = {'spec': spec}
    if owner is not None:
        # Anchored before any destination mutation; a later refusal burns the ID.
        from cmw.jobs.manifests import anchor_remote
        params['job_manifest'], raw = anchor_remote(owner, request=request_id, spec=spec,
                                                    plan=planned['result'], spool=spool,
                                                    species=None if parent is None else parent['structure']['species'])
    transfer = backend.call('transfer.begin', {'storage': spec['storage'], 'request_id': request_id,
                                              'manifest': spec['manifest']})['result']
    if transfer['status'] != 'PUBLISHED':
        if backend.connection['transport'] == 'ssh':
            upload_sftp(backend.connection, spool, transfer)
        else:
            upload_local_bundle(spool, transfer)
        backend.call('transfer.publish', {'storage': spec['storage'], 'request_id': request_id,
                                         'manifest_digest': transfer['manifest_digest']})
    # Lost reply is deliberately not an automatic new request. The durable ID
    # above supports explicit lookup/retry, including after client termination.
    envelope = backend.call('submit', params, request_id=request_id)
    if owner is not None:
        from cmw.jobs.manifests import record_remote_registration
        record_remote_registration(owner, request=request_id, raw=raw, job=envelope['result']['job'], spec=spec)
    return envelope


def _operation_record(root, request_id, operation, target, params, digest):
    """A retry retains the original reviewed target, clock and revisions."""
    directory = _record_path(root, request_id)
    value = {'schema': 1, 'request_id': request_id, 'operation': operation,
             'target': target, 'params': params, 'digest': digest}
    if directory.exists():
        _private(directory, directory=True)
        path = directory / 'request.json'
        _private(path)
        with path.open('rb') as handle:
            previous = decode(handle.read(256 * 1024 + 1))
        if previous != value:
            raise NodeError('REQUEST_CONFLICT', 'This client request ID has different persisted intent; inspect the original request')
    else:
        directory.mkdir(mode=0o700)
        _write_new(directory / 'request.json', value)
    return value


def apply_control(backend, preview_result, *, root=None, confirm=False, reason='', request_id=None):
    """Submit the exact displayed preview; never substitute a fresh revision."""
    from uuid import uuid4
    from .control import request_digest
    if (not isinstance(preview_result, dict) or preview_result.get('node_id') != backend.node_id
            or preview_result.get('queue_id') != backend.queue_id):
        raise NodeError('WRONG_NODE', 'Control preview belongs to another node or queue')
    target = preview_result['target']
    params = {key: preview_result[key] for key in ('action', 'expected_clock_id', 'expected_revision')}
    params.update(confirm=confirm, reason=reason)
    if preview_result.get('position') is not None:
        params['position'] = preview_result['position']
    request_id = identifier(request_id or uuid4().hex, 'request ID')
    digest = request_digest(backend.node_id, backend.queue_id, target, params)
    _operation_record(root, request_id, 'control', target, params, digest)
    try:
        previous = backend.call('request', {'request_id': request_id})
        prior = previous['result']['request']
        if prior is not None:
            if prior['operation'] != 'control' or prior['digest'] != digest:
                raise NodeError('REQUEST_CONFLICT', 'Endpoint request identity names different control intent')
            return {**previous, 'result': {**prior['result'], 'replayed': True}}
        return backend.call('control', params, target, request_id=request_id)
    except NodeError as exc:
        raise NodeError(exc.code, f'{exc}; control request {request_id}. '
                        'Inspect that request on the same node and queue before issuing new intent.') from exc


def _fetch_receipt(receipt, target, spec, request_id):
    from .fetch import _validated_receipt, normalize_fetch_spec
    manifest = _validated_receipt(receipt)
    if receipt['target'] != target or receipt['fetch_id'] != request_id:
        raise NodeError('INVALID_RESPONSE', 'Fetch receipt belongs to another immutable target or request')
    selected = normalize_fetch_spec({'schema': 1, 'storage': receipt['storage'],
        'purpose': manifest['purpose'], 'capture': manifest['capture'], 'large_files': manifest['large_files'],
        'files': [{'location_id': item['source']['location_id'], 'relative': item['source']['relative'],
                   'path': item['path']} for item in manifest['files']]})
    if selected != spec:
        raise NodeError('INVALID_RESPONSE', 'Fetch receipt differs from the reviewed normalized selection')
    return receipt


def _fetch_state(path, target, spec, destination, request_id):
    _private(path)
    with path.open('rb') as handle:
        raw = handle.read(512 * 1024 + 1)
    if len(raw) > 512 * 1024:
        raise NodeError('INVALID_FETCH_STATE', 'Local fetch recovery record exceeds 512 KiB')
    value = decode(raw.rstrip(b'\n') + b'\n')
    fields = {'schema', 'request_id', 'destination', 'receipt', 'publication', 'result', 'acknowledged'}
    if (set(value) != fields or type(value['schema']) is not int or value['schema'] != 1
            or value['request_id'] != request_id or value['destination'] != str(destination)
            or type(value['acknowledged']) is not bool):
        raise NodeError('INVALID_FETCH_STATE', 'Local fetch recovery record differs from this request')
    _fetch_receipt(value['receipt'], target, spec, request_id)
    if value['acknowledged'] and (value['publication'] is None or value['result'] is None):
        raise NodeError('INVALID_FETCH_STATE', 'Acknowledged fetch lacks its local publication identity')
    return value


def _fetch_response(backend, result, target, request_id, *, pending, envelope=None, error=None):
    envelope = envelope or getattr(backend, 'last_envelope', None) or {
        'schema': 1, 'node_id': backend.node_id, 'queue_id': backend.queue_id}
    value = {**result, 'target': target, 'fetch_id': request_id, 'acknowledgment_pending': pending}
    if error is not None:
        value['acknowledgment_error'] = {'code': error.code,
            'message': f'Fetch {request_id}: replica is published; retry this same ID, specification and destination to acknowledge it. {error}'}
    return {**envelope, 'result': value}


def fetch(backend, target, spec, destination, *, root=None, request_id=None):
    """Persist capture/publication identity so acknowledgment retries never copy twice."""
    from uuid import uuid4
    from .fetch import download_fetch, download_local_fetch, normalize_fetch_spec, verify_replica
    from .protocol import target_identity
    from .transfer import _direct, _write_json
    request_id = identifier(request_id or uuid4().hex, 'fetch request ID')
    intent_recorded = False
    try:
        target = dict(target_identity(target))
        if target['node_id'] != backend.node_id or target['queue_id'] != backend.queue_id:
            raise NodeError('WRONG_NODE', 'Fetch target belongs to another node or queue')
        spec = normalize_fetch_spec(spec)
        destination = Path(destination).absolute()
        if destination != destination.resolve():
            raise NodeError('INVALID_FETCH_DESTINATION', 'Destination must be canonical without symlink traversal')
        _direct(destination.parent, directory=True)
        directory = _record_path(root, request_id)
        state_path = directory / 'fetch.json'
        existing = os.path.lexists(destination)
        if existing and not state_path.is_file():
            raise NodeError('INVALID_FETCH_DESTINATION', 'Fetch requires a new destination; existing work is never adopted')
        _operation_record(root, request_id, 'fetch', target, {'spec': spec, 'destination': str(destination)},
                          stable_hash({'target': target, 'spec': spec, 'destination': str(destination)}))
        intent_recorded = True
        state = _fetch_state(state_path, target, spec, destination, request_id) if state_path.exists() else None
        envelope = None
        if existing:
            result = verify_replica(state['receipt'], destination, state['publication'])
            state['result'] = result
            _write_json(state_path, state)
        else:
            if state is not None and state['result'] is not None:
                raise NodeError('UNVERIFIED_REPLICA', 'Previously published replica is missing; it will not be silently replaced')
            if state is None:
                envelope = backend.call('fetch.prepare', {'spec': spec}, target, request_id=request_id)
                receipt = _fetch_receipt(envelope['result'], target, spec, request_id)
                state = {'schema': 1, 'request_id': request_id, 'destination': str(destination),
                         'receipt': receipt, 'publication': None, 'result': None, 'acknowledged': False}
                _write_json(state_path, state)  # Durable capture identity precedes every download.
            else:
                # A cached capture still requires the current pinned endpoint before SFTP.
                envelope = backend.call('capabilities')
            def before_publish(publication):
                state['publication'] = publication
                _write_json(state_path, state)  # Same-volume rename will preserve this directory inode.
            if backend.connection['transport'] == 'ssh':
                result = download_fetch(backend.connection, state['receipt'], destination, _before_publish=before_publish)
            else:
                result = download_local_fetch(state['receipt'], destination, _before_publish=before_publish)
            state['result'] = result
            _write_json(state_path, state)
        if state['acknowledged']:
            return _fetch_response(backend, result, target, request_id, pending=False, envelope=envelope)
        acknowledgment = {'fetch_id': request_id, 'manifest_digest': state['receipt']['manifest_digest']}
        try:
            try:
                acknowledged = backend.call('fetch.complete', acknowledgment, target)
            except NodeError as exc:
                # A cluster's endpoint exits when it is idle, as it is during a long download. These two
                # codes come from the handshake before the acknowledgment, so nothing was sent yet.
                if exc.code not in {'DISCONNECTED', 'UNREACHABLE'}:
                    raise
                backend.reconnect()
                acknowledged = backend.call('fetch.complete', acknowledgment, target)
            reply = acknowledged['result']
            if (reply.get('status') != 'ACKNOWLEDGED' or reply.get('fetch_id') != request_id
                    or reply.get('manifest_digest') != state['receipt']['manifest_digest']):
                raise NodeError('INVALID_RESPONSE', 'Acknowledgment differs from the captured request')
        except (NodeError, OSError) as exc:
            error = exc if isinstance(exc, NodeError) else NodeError('FETCH_ACK_IO_ERROR', str(exc))
            return _fetch_response(backend, result, target, request_id, pending=True, envelope=envelope, error=error)
        state['acknowledged'] = True
        _write_json(state_path, state)
        return _fetch_response(backend, result, target, request_id, pending=False, envelope=acknowledged)
    except (NodeError, OSError) as exc:
        guidance = (' Retry only this same fetch ID, normalized specification and destination; '
                    'fetch captures are separate from Jobs request lookup.') if intent_recorded else ''
        raise NodeError(getattr(exc, 'code', 'FETCH_IO_ERROR'), f'Fetch {request_id}: {exc}.{guidance}') from exc
