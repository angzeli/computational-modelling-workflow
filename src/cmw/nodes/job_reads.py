"""Bounded reads of one enrolled queue's own jobs, shared by every node backend.

A backend supplies ``config``, ``queue``, ``store`` and its pinned identity
(``_pinned``) after its identity checks; nothing here checks the node itself.
"""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import stat
import time

from cmw.jobs.locations import _read_job
from cmw.jobs.store import JobsError
from .protocol import NodeError, identifier, target_identity

MAX_LOG_BYTES = 65536
REVIEW_CAPABILITY = {'schema': 1, 'async': True, 'model': 'ReviewRecord'}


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
    """Lookup, target checks, logs and scientific observation of the jobs in a backend's own queue.

    Observation also needs ``observer`` (an ``ObservationService``), ``_sessions``
    (validated source selections per attempt) and ``_storage_ready(alias, storage)``.
    A review opens ``_review_service`` with its first request; the backend closes it.
    """

    # How long one progress or history request may go on reading; zero is a single bounded look.
    CATCH_UP_SECONDS = 0
    _review_service = None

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

    def _key(self, job):
        return self.config['node_id'], self.queue['queue_id'], job['id'], job['attempt_id']

    def _context(self, job):
        from cmw.jobs.progress import resolve_context
        key = self._key(job)
        session = self._sessions.get(key)
        try:
            context = resolve_context(self.store, job['id'], expected_attempt_id=job['attempt_id'],
                                      session_selection=session)
        except JobsError:
            if session is not None:
                self._sessions.pop(key, None)
                raise BackendError('SOURCE_SESSION_INVALID', 'Session sources changed; validate again on the execution node') from None
            raise
        self._retain(context)
        return context

    def _locations(self, job):
        from cmw.jobs.locations import discover
        found = discover(self.store, job['id'], expected_attempt_id=job['attempt_id'])
        result = []
        storage_observations = {}
        for location in found.locations:
            candidates = []
            if location.path:
                for alias, storage in self.config.get('storages', {}).items():
                    try:
                        relative = Path(location.path).relative_to(storage['root']).as_posix()
                    except ValueError:
                        continue
                    candidates.append((len(storage['root']), alias, storage, relative))
            _, alias, storage, relative = max(candidates, key=lambda value: value[0]) if candidates else (0, None, {}, None)
            if alias and alias not in storage_observations:
                storage_observations[alias] = self._storage_ready(alias, storage)
            storage_ready = storage_observations.get(alias) if alias else None
            result.append({'node_id': self.config['node_id'], 'queue_id': self.queue['queue_id'],
                'job_id': job['id'], 'attempt_id': job['attempt_id'], 'location_id': location.key,
                'storage_alias': alias, 'storage_id': storage.get('storage_id'), 'registered_root': storage.get('root'),
                'relative_path': relative, 'node_path': location.path, 'declared_path': location.declared_path,
                'target_identity': location.target_identity, 'directory_identity': location.directory_identity,
                'role': location.role, 'kind': location.kind, 'stage': location.stage,
                'origin': location.origin, 'accessibility': ('STORAGE_UNAVAILABLE' if alias and storage_ready is not True else location.accessibility),
                'storage_ready': storage_ready,
                'qualification': location.qualification, 'detail': location.detail,
                'scientific_validation': 'not-assessed', 'local_open_permitted': False})
        return {'target': self.target(job), 'status': found.status, 'locations': result,
                'preferred_id': found.preferred_key, 'diagnostics': list(found.diagnostics)}

    def _retain(self, context):
        """Release every other attempt's readers; only the selected one is observed."""
        self.observer.retain((context,))

    def _caught_up(self, read, unfinished):
        """Repeat one bounded read until nothing is left or this backend's time for it is used.

        Returns the last result, and whether it was the time that ended the reading.
        """
        deadline = time.monotonic() + self.CATCH_UP_SECONDS
        value = read()
        while unfinished(value) and time.monotonic() < deadline:
            value = read()
        return value, bool(self.CATCH_UP_SECONDS) and unfinished(value)

    def _observed(self, operation, params, job):
        """Scientific progress, history and declared file locations of one attempt; nothing is written."""
        from .codec import encode_typed
        if operation == 'locations':
            _params(params)
            return self._locations(job)
        context = self._context(job)
        if operation == 'history.release':
            _params(params)
            self.observer.release_history(context)
            return {'released': True}
        if operation == 'progress':
            _params(params)
            snapshot, more = self._caught_up(lambda: self.observer.poll(context),
                                             lambda value: value.completeness == 'CATCHING_UP')
            return {'snapshot': encode_typed(snapshot), **({'more': True} if more else {})}
        _params(params, ('cursor', 'limit', 'parent_id', 'stage', 'segment'))
        options = dict(params)
        options['limit'] = _integer(options.get('limit', 50), 'limit', 1, 200)
        for name in ('cursor', 'parent_id', 'stage'):
            if options.get(name) is not None and (type(options[name]) is not str or len(options[name]) > 16384):
                raise BackendError('INVALID_PARAMS', f'History {name} must be bounded text or null')
        if options.get('segment') is not None:
            _integer(options['segment'], 'segment', 1, 1000000000)
        page, more = self._caught_up(lambda: self.observer.history_page(context, **options),
                                     lambda value: value.status == 'LOADING')
        snapshot = self.observer.snapshot(context)
        return {'page': encode_typed(page), 'snapshot': encode_typed(snapshot) if snapshot is not None else None,
                **({'more': True} if more else {})}

    def _review(self, operation, params, job, request_id):
        """Review one attempt's result in a bounded child process, which ends with this session."""
        from .codec import encode_typed
        if self._review_service is None:
            from cmw.jobs.review import ReviewService
            self._review_service = ReviewService(self.store, origin={
                'node_id': self.config['node_id'], 'queue_id': self.queue['queue_id'],
                'host_id': self.config['host_id'], 'runtime_id': self.config['runtime']['fingerprint']})
        options = {'expected_attempt_id': job['attempt_id']}
        if operation == 'review.preview':
            _params(params)
            review = self._review_service.preview(job['id'], **options)
        elif operation == 'review.start':
            _params(params, ('options',), ('options',))
            if type(params['options']) is not dict:
                raise BackendError('INVALID_PARAMS', 'Review options must be an object')
            identifier(request_id, 'review request ID')
            review = self._review_service.start(job['id'], params['options'], request_id, **options)
        else:
            _params(params, ('review_id',), ('review_id',))
            identifier(params['review_id'], 'review handle')
            method = self._review_service.poll if operation == 'review.poll' else self._review_service.cancel
            review = method(job['id'], params['review_id'], **options)
        if (review.node_id, review.queue_id, review.job_id, review.attempt_id) != self._key(job):
            raise BackendError('WRONG_TARGET', 'Review result belongs to another selected attempt')
        return {'review': encode_typed(review)}

    def _guarded(self, params, request_id):
        """A mutation's parameters once its request ID and exact endpoint/boot guard are verified."""
        identifier(request_id, 'request ID')
        expected = {'node_id': self.config['node_id'], 'queue_id': self.queue['queue_id'],
                    'host_id': self.config['host_id'], 'runtime_id': self.config['runtime']['fingerprint'],
                    'clock_id': self.clock_id}
        if params.get('_endpoint') != expected:
            raise BackendError('ENDPOINT_CHANGED', 'Mutation lacks the exact verified endpoint/boot guard')
        return {key: value for key, value in params.items() if key != '_endpoint'}
