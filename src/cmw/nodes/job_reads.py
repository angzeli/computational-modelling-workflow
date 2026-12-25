"""Bounded reads of one enrolled queue's own jobs, shared by every node backend.

A backend supplies ``config``, ``queue``, ``store`` and its pinned identity
(``_pinned``) after its identity checks; nothing here checks the node itself.
"""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import os
import stat

from cmw.jobs.locations import _read_job
from cmw.jobs.store import JobsError
from .protocol import NodeError, identifier, target_identity

MAX_LOG_BYTES = 65536


class BackendError(NodeError):
    def __init__(self, code, message):
        super().__init__(code, message)


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True,
                                    allow_nan=False, separators=(',', ':')).encode()).hexdigest()


def job_revision(job):
    """Revision of control-relevant persisted fields; observation clocks do not churn it."""
    keys = ('id', 'attempt_id', 'status', 'order', 'claim', 'claimed_at', 'worker',
            'group', 'started_at', 'finished_at', 'cancel_requested', 'termination_requested',
            'scheduling', 'sharing_anchor', 'note_revision', 'node_control_revision')
    record = {key: job.get(key) for key in keys}
    suspension = job.get('suspension') or {}
    record['suspension'] = {key: suspension.get(key) for key in
        ('backend', 'protocol', 'phase', 'desired', 'revision', 'request', 'inhibited')}
    return _digest(record)


def queue_revision(control):
    return _digest({key: control.get(key) for key in ('schema', 'dispatch', 'stop', 'owner', 'scheduler', 'node_control_revision')})


def validate_target(target):
    return deepcopy(target_identity(target))


def _params(params, allowed=(), required=()):
    if type(params) is not dict or set(params) - set(allowed) or set(required) - set(params):
        raise BackendError('INVALID_PARAMS', 'Operation parameters differ from the negotiated schema')


def _integer(value, name, minimum, maximum):
    if type(value) is not int or not minimum <= value <= maximum:
        raise BackendError('INVALID_PARAMS', f'{name} must be an integer between {minimum} and {maximum}')
    return value


def _log_tail(path, limit):
    """A bounded regular-file read; never wait on a FIFO named like an operational log."""
    try:
        flags = os.O_RDONLY | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_NOFOLLOW', 0)
        fd = os.open(path, flags)
    except FileNotFoundError:
        return {'status': 'NOT_CREATED', 'text': '', 'bytes': 0, 'changing': False}
    with os.fdopen(fd, 'rb') as handle:
        before = os.fstat(handle.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise BackendError('LOG_UNAVAILABLE', 'Declared operational log is not a regular file')
        handle.seek(max(0, before.st_size - limit))
        raw = handle.read(limit)
        after = os.fstat(handle.fileno())
    from cmw.jobs.cli import safe_text
    return {'status': 'OBSERVATIONAL', 'text': safe_text(raw.decode('utf-8', errors='replace')),
            'bytes': len(raw), 'changing': (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns),
            'qualification': 'Bounded node-local log capture; not a stable archive or execution proof'}


class JobReads:
    """Lookup, target checks and operational logs of the jobs in a backend's own queue."""

    def target(self, job):
        return {'node_id': self.config['node_id'], 'queue_id': self.queue['queue_id'],
                'job_id': job['id'], 'attempt_id': job['attempt_id']}

    def _job(self, target):
        target = validate_target(target)
        if (target['node_id'], target['queue_id']) != self._pinned[:2]:
            raise BackendError('WRONG_TARGET', 'Selected target belongs to another node or queue')
        from cmw.jobs.lifecycle import read_job
        job, _ = read_job(self.store, target['job_id'])
        if job['attempt_id'] != target['attempt_id']:
            raise BackendError('ATTEMPT_CHANGED', 'Selected immutable attempt differs; select the current target again')
        return job

    def _row(self, job):
        return {**deepcopy(job), 'target': self.target(job), 'revision': job_revision(job)}

    def _lookup(self, params):
        _params(params, ('id',), ('id',))
        if type(params['id']) not in (str, int) or len(str(params['id'])) > 128:
            raise BackendError('INVALID_PARAMS', 'Lookup requires a bounded local job identifier')
        try:
            job, _ = _read_job(self.store, params['id'])
        except (OSError, JobsError) as exc:
            from cmw.jobs.lifecycle import queue_read_unavailable
            if queue_read_unavailable(exc):
                raise BackendError('QUEUE_UNAVAILABLE', f'Owner queue temporarily unreadable; retry: {exc}') from exc
            raise
        return {'target': self.target(job), 'job': self._row(job)}

    def _logs(self, params, job):
        _params(params, ('stream', 'bytes'))
        stream = params.get('stream', 'stdout')
        if stream not in ('stdout', 'stderr'):
            raise BackendError('INVALID_PARAMS', 'Log stream must be stdout or stderr')
        limit = _integer(params.get('bytes', 16384), 'bytes', 1, MAX_LOG_BYTES)
        path = job.get('logs', {}).get(stream)
        if not path:
            raise BackendError('LOG_UNAVAILABLE', 'No declared log for this attempt')
        return {'target': self.target(job), 'stream': stream, 'node_path': path, **_log_tail(path, limit)}

    def _guarded(self, params, request_id):
        """A mutation's parameters once its request ID and exact endpoint/boot guard are verified."""
        identifier(request_id, 'request ID')
        expected = {'node_id': self.config['node_id'], 'queue_id': self.queue['queue_id'],
                    'host_id': self.config['host_id'], 'runtime_id': self.config['runtime']['fingerprint'],
                    'clock_id': self.clock_id}
        if params.get('_endpoint') != expected:
            raise BackendError('ENDPOINT_CHANGED', 'Mutation lacks the exact verified endpoint/boot guard')
        return {key: value for key, value in params.items() if key != '_endpoint'}
