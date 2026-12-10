"""Explicit frontend enrollment; aliases never silently resolve to localhost."""
from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
import json
import math
import os
from pathlib import Path
import re
import stat

from cmw.core.fsio import atomic_write_bytes
from cmw.core.provenance import stable_hash
from .protocol import NodeError, identifier, validate_envelope
from .contracts import POLL_INTERVAL_SECONDS, scheduler_poll_interval
from .transport import SessionTransport, SSHTransport, ssh_command
from .transport_events import compatible_capabilities


def _observed_usage(envelope, value, received_at, now, *, connected=True, transport_age=0.):
    """Combine the node's sample age and the receiver's elapsed time."""
    from cmw.jobs.telemetry import MAX_AGE
    from cmw.jobs.thermal import age_thermal
    if not isinstance(value, dict):
        return None
    result = deepcopy(value)
    def valid_seconds(v):
        return type(v) in (int, float) and math.isfinite(v) and v >= 0
    receipt_valid = valid_seconds(now) and valid_seconds(received_at) and received_at <= now and valid_seconds(transport_age)
    elapsed = now - received_at + transport_age if receipt_valid else 0.
    host = envelope.get('host') or {}
    stamp = value.get('observed_clock') or {}
    session = stamp.get('boot_session_id') if isinstance(stamp, dict) else None
    host_id = str(host.get('platform')) + ':' + str(host.get('hardware_id'))
    # Never subtract a remote monotonic reading from the portal's clock. The
    # endpoint already computed the age; its clock_id binds the sample's boot.
    same_boot = (isinstance(session, str) and bool(session) and valid_seconds(stamp.get('monotonic'))
                 and stable_hash({'host': host_id, 'boot': session}) == envelope.get('clock_id'))
    qualified = receipt_valid and same_boot and valid_seconds(value.get('age_seconds'))
    age = value['age_seconds'] + elapsed if qualified else None
    result['age_seconds'] = age
    result['stale'] = bool(result.get('stale') or not connected or age is None or age > MAX_AGE)
    node_now = envelope.get('observed_at')
    if 'thermal' in result:
        result['thermal'] = age_thermal(result['thermal'], now=node_now if valid_seconds(node_now) else 0.,
            elapsed=elapsed, unavailable=not connected or not receipt_valid or not same_boot)
    return result


def observed_machine_usage(envelope, received_at, now, **options):
    state = (envelope or {}).get('result', {}).get('state', {})
    return _observed_usage(envelope, state.get('machine_usage'), received_at, now, **options)


def observed_status_usage(envelope, received_at, now, **options):
    """Qualify every reported usage in a frontend status snapshot for display."""
    state = deepcopy(envelope['result']['state'])
    def age(value):
        return _observed_usage(envelope, value, received_at, now, **options)
    if 'machine_usage' in state:
        state['machine_usage'] = age(state['machine_usage'])
    for row in (*state.get('jobs', ()), *state.get('external_activity', {}).get('observations', ())):
        if row.get('usage') is not None:
            row['usage'] = age(row['usage'])
    if 'job_usage' in state:
        state['job_usage'] = {key: age(value) for key, value in state['job_usage'].items()}
    return state


def default_config():
    return Path.home() / '.config/cmw/nodes'


def _private(path, *, directory=False):
    info = path.lstat()
    wanted = stat.S_ISDIR if directory else stat.S_ISREG
    if not wanted(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise NodeError('UNSAFE_CONFIGURATION', f'Private owned configuration required: {path}')


def read_connections(root=None):
    root = Path(root) if root is not None else default_config()
    if not root.exists():
        return {}
    _private(root, directory=True)
    path = root / 'connections.json'
    if not path.exists():
        return {}
    _private(path)
    if path.stat().st_size > 128 * 1024:
        raise NodeError('INVALID_CONNECTION', 'Connection registry is too large')
    record = json.loads(path.read_text())
    if not isinstance(record, dict) or set(record) != {'schema', 'nodes'} or record['schema'] != 1:
        raise NodeError('INVALID_CONNECTION', 'Unsupported frontend registry')
    if not isinstance(record['nodes'], dict) or len(record['nodes']) > 8:
        raise NodeError('INVALID_CONNECTION', 'At most eight explicitly configured nodes are supported')
    for alias, entry in record['nodes'].items():
        validate_connection(alias, entry)
    return record['nodes']


def validate_connection(alias, entry):
    if not isinstance(alias, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,31}', alias):
        raise NodeError('INVALID_CONNECTION', 'Invalid display alias')
    required = {'transport', 'config_root', 'node_id', 'host_id', 'runtime_id', 'queues', 'default_queue', 'read_only'}
    if not isinstance(entry, dict) or not required <= set(entry):
        raise NodeError('INVALID_CONNECTION', 'Missing explicit endpoint enrollment fields')
    allowed = required | {'ssh_alias', 'ssh_host_key', 'executable', 'timeout', 'share_mappings',
                          'auth', 'control_path', 'poll_interval_seconds'}
    if set(entry) - allowed or entry['transport'] not in {'ssh', 'local'}:
        raise NodeError('INVALID_CONNECTION', 'Unsupported connection fields or transport')
    if entry.get('auth', 'key') not in {'key', 'session'}:
        raise NodeError('INVALID_CONNECTION', 'Connection auth must be key or session')
    if 'poll_interval_seconds' in entry:
        try:
            scheduler_poll_interval(entry['poll_interval_seconds'])
        except NodeError as exc:
            raise NodeError('INVALID_CONNECTION', str(exc)) from exc
    identifier(entry['node_id'], 'node identity')
    if not isinstance(entry['host_id'], str) or not entry['host_id'] or not isinstance(entry['runtime_id'], str) or not entry['runtime_id']:
        raise NodeError('INVALID_CONNECTION', 'Pinned host and runtime identities are required')
    if type(entry['read_only']) is not bool:
        raise NodeError('INVALID_CONNECTION', 'read_only must be boolean')
    if not isinstance(entry['config_root'], str) or not entry['config_root'].startswith('/'):
        raise NodeError('INVALID_CONNECTION', 'Endpoint configuration root must be absolute')
    queues = entry['queues']
    if not isinstance(queues, dict) or not 1 <= len(queues) <= 16 or entry['default_queue'] not in queues:
        raise NodeError('INVALID_CONNECTION', 'Enrolled queue identities and a default queue are required')
    for alias, identity in queues.items():
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}', alias):
            raise NodeError('INVALID_CONNECTION', 'Invalid queue alias')
        identifier(identity, 'queue identity')
    if entry['transport'] == 'ssh':
        connection = {**entry, 'queue': entry['default_queue']}
        if entry.get('auth') == 'session':
            SessionTransport(connection)  # Validates without checking or attaching to the master.
        elif 'control_path' in entry:
            raise NodeError('INVALID_CONNECTION', 'A control socket requires auth session')
        else:
            SSHTransport(connection)  # Validates without creating a process/connection.
    elif any(key in entry for key in ('ssh_alias', 'ssh_host_key', 'executable', 'auth', 'control_path')):
        raise NodeError('INVALID_CONNECTION', 'Local node cannot carry SSH authority')
    if entry.get('share_mappings'):
        raise NodeError('UNSUPPORTED_MAPPING', 'Share mappings require separate endpoint/share identity qualification; use Fetch or Copy Location')
    return entry


def save_connection(root, alias, entry, *, replace_runtime=False):
    """Register a verified endpoint; ``replace_runtime`` re-pins only its runtime evidence."""
    validate_connection(alias, entry)
    root = Path(root)
    entries = read_connections(root)
    if replace_runtime:
        if alias not in entries:
            raise NodeError('UNKNOWN_NODE', 'Runtime replacement updates an existing alias only')
        changed = {key for key in set(entries[alias]) | set(entry) if entries[alias].get(key) != entry.get(key)}
        if changed - {'executable', 'runtime_id'}:
            raise NodeError('ENROLLMENT_CONFLICT', 'Runtime replacement may change only executable and runtime_id; '
                            'also changed: ' + ', '.join(sorted(changed - {'executable', 'runtime_id'})))
        if changed:
            from .runtime_switch import archive_previous
            archive_previous(root, 'connections', (root / 'connections.json').read_bytes())
    elif alias in entries and entries[alias] != entry:
        raise NodeError('ENROLLMENT_CONFLICT', 'Alias is already enrolled with different endpoint evidence')
    for other_alias, other in entries.items():
        if other_alias != alias and other['node_id'] == entry['node_id']:
            raise NodeError('CLONED_NODE', 'Persistent node identity is already enrolled under another alias')
    entries[alias] = entry
    if len(entries) > 8:
        raise NodeError('INVALID_CONNECTION', 'At most eight nodes are supported')
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    _private(root, directory=True)
    atomic_write_bytes(root / 'connections.json',
                       (json.dumps({'schema': 1, 'nodes': entries}, indent=2) + '\n').encode())
    return entry


def pinned_cadence(entry, envelope):
    """A scheduler-backed endpoint's enrolled poll interval must equal the connection's pin.

    The frontend learns its cadence before any contact, so the very first
    attempt already keeps S05's bound; the endpoint's idle exit rests on it.
    """
    scheduler = envelope['result'].get('scheduler')
    advertised = scheduler.get('poll_interval_seconds') if isinstance(scheduler, dict) else None
    if advertised != entry.get('poll_interval_seconds'):
        wanted = 'no poll_interval_seconds' if advertised is None else f'poll_interval_seconds {advertised}'
        raise NodeError('INCOMPATIBLE_CAPABILITIES', f'The endpoint is enrolled with {wanted}; '
                        'the connection must pin the same value')


class ConnectedBackend:
    """Narrow frontend boundary: local services and SSH share structured calls."""
    def __init__(self, alias, entry, queue=None, *, transport=None):
        validate_connection(alias, entry)
        self.alias, self.connection = alias, entry
        self.queue = queue or entry['default_queue']
        if self.queue not in entry['queues']:
            raise NodeError('UNKNOWN_QUEUE', 'Queue is not explicitly enrolled for this node')
        self.node_id, self.queue_id = entry['node_id'], entry['queues'][self.queue]
        if transport is not None:
            self.backend, self.transport = None, transport
        elif entry['transport'] == 'local':
            from .backend import LocalBackend
            self.backend, self.transport = LocalBackend(entry['config_root'], self.queue, defer_check=True), None
        elif entry.get('auth') == 'session':
            self.backend, self.transport = None, SessionTransport({**entry, 'queue': self.queue})
        else:
            self.backend, self.transport = None, SSHTransport({**entry, 'queue': self.queue})
        self.last_envelope = None
        self._capabilities = None  # This endpoint session's last verified handshake.

    @property
    def poll_interval(self):
        """The lane's status cadence: D11's 5 s, or the pinned scheduler interval (S05)."""
        return self.connection.get('poll_interval_seconds', POLL_INTERVAL_SECONDS)

    def _read_capabilities(self):
        """The handshake a read-only call checks its contract against.

        Reads reuse this endpoint session's last verified ``capabilities`` reply;
        mutations and explicit ``capabilities`` calls always fetch a fresh one.
        Every reply is still checked against the pinned host and runtime, and
        the node verifies its runtime on every request, so the reuse grants no
        trust across sessions: close() and reconnect() drop it.
        """
        cached = self._capabilities
        if (cached is not None and self.last_envelope is not None
                and cached['session_id'] == self.last_envelope['session_id']):
            return cached
        return self.call('capabilities')

    def call(self, operation, params=None, target=None, *, request_id=None):
        from .protocol import is_mutation
        mutation = is_mutation(operation, params)
        if mutation and self.connection['read_only']:
            raise NodeError('READ_ONLY', 'This node connection is enrolled for observation only')
        if mutation:
            if request_id is None:
                from uuid import uuid4
                request_id = uuid4().hex
            verified = self.call('capabilities')
            if not verified['result'].get('mutations_supported'):
                raise NodeError('READ_ONLY', 'Endpoint does not support mutations')
            if params is not None and '_endpoint' in params:
                raise NodeError('INVALID_REQUEST', 'Endpoint guard is generated from the verified connection')
            params = {**(params or {}), '_endpoint': {
                'node_id': self.node_id, 'queue_id': self.queue_id,
                'host_id': self.connection['host_id'], 'runtime_id': self.connection['runtime_id'],
                'clock_id': verified['clock_id']}}
        if operation.startswith('study.'):
            from .study import CAPABILITY
            capability = (verified if mutation else self._read_capabilities())['result'].get('convergence_study')
            if (type(capability) is not dict or capability != CAPABILITY or
                    type(capability.get('schema')) is not int or type(capability.get('max_cases')) is not int):
                raise NodeError('UNSUPPORTED_STUDY', 'Endpoint does not advertise the supported convergence-study contract')
        if operation.startswith('successor.'):
            from .successor import CAPABILITY
            capability = (verified if mutation else self._read_capabilities())['result'].get('successor_planner')
            if (type(capability) is not dict or capability != CAPABILITY or
                    type(capability.get('schema')) is not int or type(capability.get('geometry_only')) is not bool):
                raise NodeError('UNSUPPORTED_SUCCESSOR', 'Endpoint does not advertise the supported successor planning contract')
        if operation.startswith('catalogue.'):
            from .catalogue import CAPABILITY
            capability = (verified if mutation else self._read_capabilities())['result'].get('research_catalogue')
            if type(capability) is not dict or capability != CAPABILITY or type(capability.get('schema')) is not int:
                raise NodeError('UNSUPPORTED_CATALOGUE', 'Endpoint does not advertise the supported research catalogue contract')
        if operation in {'review.preview', 'review.start', 'review.poll', 'review.cancel'}:
            capability = (verified if mutation else self._read_capabilities())['result'].get('result_review')
            expected = {'schema': 1, 'async': True, 'model': 'ReviewRecord'}
            if (type(capability) is not dict or capability != expected or
                    type(capability.get('schema')) is not int or type(capability.get('async')) is not bool):
                raise NodeError('UNSUPPORTED_REVIEW', 'Endpoint does not advertise the supported result review contract')
            if operation == 'review.start' and request_id is None:
                from uuid import uuid4
                request_id = uuid4().hex
        if target is not None and (target.get('node_id') != self.node_id or target.get('queue_id') != self.queue_id):
            raise NodeError('WRONG_NODE', 'Selected target belongs to another node or queue')
        if self.transport:
            value = self.transport.exchange(operation, params, target, request_id=request_id)
        else:
            value = self.backend.call(operation, params, target, request_id=request_id)
        try:
            validate_envelope(value, operation)
            if operation == 'capabilities':
                compatible_capabilities(value)
                pinned_cadence(self.connection, value)
            if operation in {'review.preview', 'review.start', 'review.poll', 'review.cancel'} and target is not None:
                record = value['result']['review']['value']
                if any(record.get(key) != expected for key, expected in target.items()):
                    raise NodeError('INVALID_RESPONSE', 'Review response differs from the selected immutable target')
            if operation.startswith('study.'):
                from .study import validate_result
                validate_result(value, operation, target,
                    approved_digest=(params or {}).get('approved_digest'), request_id=request_id)
            if operation.startswith('successor.'):
                from .successor import validate_result
                validate_result(value, operation, target)
            if operation.startswith('catalogue.') and target is not None:
                from .catalogue import validate_selected_result
                validate_selected_result(value, operation, target)
            previous = self.last_envelope
            if previous and value['session_id'] == previous['session_id'] and value['sequence'] <= previous['sequence']:
                raise NodeError('INVALID_RESPONSE', 'Observation sequence did not advance')
        except (NodeError, ValueError, TypeError):
            self.close()
            raise
        if value.get('node_id') != self.node_id or value.get('queue_id') != self.queue_id:
            self.close()
            raise NodeError('ENDPOINT_CHANGED', 'Endpoint node or queue identity changed')
        host = value.get('host') or {}
        runtime = value.get('runtime') or {}
        if str(host.get('platform')) + ':' + str(host.get('hardware_id')) != self.connection['host_id']:
            self.close()
            raise NodeError('ENDPOINT_CHANGED', 'Pinned host identity changed; inspect enrollment before any reconnect')
        if runtime.get('fingerprint') != self.connection['runtime_id']:
            self.close()
            raise NodeError('RUNTIME_MISMATCH', 'Pinned endpoint runtime differs; inspect compatibility before any runtime switch')
        self.last_envelope = value
        if operation == 'capabilities':
            self._capabilities = value
        return value

    def reconnect(self):
        """Fresh observer/handshake only; never retain or replay an operation."""
        self.close()
        self.last_envelope = None
        if self.backend is not None:
            from .backend import LocalBackend
            self.backend = LocalBackend(self.connection['config_root'], self.queue, defer_check=True)

    def close(self):
        self._capabilities = None
        if self.transport:
            self.transport.close()
        elif self.backend:
            self.backend.close()


def connect(alias, *, root=None, queue=None):
    entries = read_connections(root)
    if alias not in entries:
        raise NodeError('UNKNOWN_NODE', f'No explicitly enrolled node named {alias!r}')
    return ConnectedBackend(alias, entries[alias], queue)


class UnavailableBackend:
    """An enrolled node whose connection could not be constructed; every call raises that error."""

    def __init__(self, alias, entry, error):
        self.alias, self.queue, self.node_id = alias, entry['default_queue'], entry['node_id']
        self.queue_id, self.error = entry['queues'][self.queue], error

    def call(self, *args, **kwargs):
        raise self.error

    def close(self):
        pass


@contextmanager
def connect_all(entries):
    """One backend per enrolled node's default queue, closed on exit.

    A node that fails to connect stays in the result as an UnavailableBackend,
    so callers report it rather than drop it.
    """
    backends = {}
    try:
        for alias, entry in entries.items():
            try:
                backends[alias] = ConnectedBackend(alias, entry)
            except (NodeError, OSError, ValueError) as exc:
                backends[alias] = UnavailableBackend(alias, entry, exc)
        yield backends
    finally:
        for backend in backends.values():
            backend.close()

