"""Scheduler-backed nodes (issue #81 S07): one backend, one adapter per scheduler.

The scheduler, not CMW, owns admission, placement and dispatch on these nodes.
An observing node (configuration schema 3) answers only ``capabilities`` and
``status``. Its status carries a scheduler-neutral, schema-1 ``scheduler_report``
that the frontend lane and portal read without knowing which scheduler produced
it. The enrolled ``scheduler.kind`` selects the adapter that fills the report;
PBS Pro is the only one. Every site fact comes from the enrollment or from what
the scheduler reports.

A submitting node (schema 4) also stages and registers CMW's own jobs on Hold in
its PBS-owned queue, and reads them back as managed rows. A held job is inert
until it is released. Release, cancel and the reconciliation of released jobs
are in `pbs_jobs`; jobs CMW did not submit are only ever listed.
"""
from __future__ import annotations

from copy import deepcopy
import json
import os
from pathlib import Path
import pwd
import re
import signal
import sqlite3
import subprocess
import threading
import time
from uuid import uuid4

from cmw.jobs.store import JobsError, Store, TERMINAL
from .contracts import SCHEDULER_POLL_BOUNDS, scheduler_poll_interval
from .job_reads import REVIEW_CAPABILITY, JobReads, _digest, _params, queue_revision
from .protocol import NodeError, is_mutation
from .scheduler_report import PHASES, QUALIFICATION

OPERATIONS = ('capabilities', 'status')
# What a submitting node adds. `control` takes only release and cancel; controller,
# dispatch, order and suspension belong to PBS and are never offered (S07).
SUBMISSION = ('request', 'submit.parent', 'submit.check', 'submit.preview', 'submit',
              'transfer.begin', 'transfer.publish', 'transfer.lookup')
CONTROLS = ('control.preview', 'control')
# Read from the job's own files on the shared filesystem; PBS is not asked (#81 Phase 3).
OBSERVED = ('progress', 'history', 'history.release', 'locations')
FETCH = ('fetch.prepare', 'fetch.complete')
REVIEW = ('review.preview', 'review.start', 'review.poll', 'review.cancel')
SUBMIT_OPERATIONS = (*OPERATIONS, 'lookup', 'show', 'logs', *OBSERVED, *REVIEW, *FETCH, *SUBMISSION, *CONTROLS)
# Reads that first bring released jobs up to date with PBS, at most once per poll interval (S13).
RECONCILED = frozenset({'capabilities', 'status', 'lookup', 'show'})
DEFAULT_POLL_INTERVAL = SCHEDULER_POLL_BOUNDS[0]
# The endpoint outlives the frontend's three-interval staleness threshold by one
# interval, then exits: a lane that silent is already shown as stale.
IDLE_INTERVALS = 4
DEFAULT_IDLE_EXIT_SECONDS = IDLE_INTERVALS * DEFAULT_POLL_INTERVAL
MAX_JOBS = 1000
MAX_OUTPUT = 16 * 1024 * 1024
QUERY_TIMEOUT = 30
# Rows per status page stay well inside protocol.MAX_FRAME (2 MiB) with the envelope.
# CMW's own rows may take half of the budget, and the report takes what they leave.
MAX_PAGE_BYTES = 1536 * 1024
MAX_MANAGED_BYTES = MAX_PAGE_BYTES // 2
# A job ID is an opaque token. It is checked only so that it can never be read
# as an option or carry whitespace or control bytes between the two calls.
JOB_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.@\[\]+-]{0,254}')
HELPER = Path(__file__).with_name('pbs_client.sh')
HELPER_REFUSED = b'cmw-pbs-client refused: '
# PBS Pro job_state letters, grouped for counts. Rows keep the verbatim letter.
PBS_PHASES = {'Q': 'queued', 'H': 'queued', 'W': 'queued', 'T': 'queued', 'M': 'queued',
              'R': 'running', 'E': 'running', 'B': 'running', 'S': 'running', 'U': 'running',
              'F': 'finished', 'X': 'finished'}
REQUESTED = ('select', 'ncpus', 'mpiprocs', 'mem', 'walltime', 'nodect', 'place')
USED = ('walltime', 'cput', 'mem', 'ncpus', 'cpupercent')


def poll_interval(scheduler):
    """The enrolled poll interval of a scheduler configuration (S05 bounds)."""
    return scheduler_poll_interval(scheduler.get('poll_interval_seconds', DEFAULT_POLL_INTERVAL))


def idle_exit_seconds(config):
    return IDLE_INTERVALS * poll_interval(config['scheduler'])


class SchedulerError(NodeError):
    def __init__(self, code, message):
        super().__init__(code, message)


def _text(value, limit):
    from cmw.jobs.cli import name_text  # One literal line: no control, format or line-break characters.
    return None if value is None else name_text(value)[:limit]


def _scalar(value, limit=64):
    if type(value) is int and abs(value) <= 2**53:
        return value
    return _text(value, limit) if isinstance(value, str) else None


def _integer(value):
    """An integer field some servers print as a decimal string; anything else is absent."""
    if isinstance(value, str) and re.fullmatch(r'-?[0-9]{1,15}', value.strip()):
        value = int(value)
    return value if type(value) is int and abs(value) <= 2**53 else None


class HelperNotStarted(OSError):
    """The shell helper process itself could not be created."""


def run_helper(argv, timeout):
    """Start the fixed shell helper in its own session; a timeout stops its whole group."""
    try:
        process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, start_new_session=True, close_fds=True)
    except OSError as exc:
        raise HelperNotStarted(str(exc)) from exc
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.communicate()
        raise
    return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)


class NotLaunched(SchedulerError):
    """The shell helper did not start the client at all, so the client changed nothing."""

    def __init__(self, message):
        super().__init__('SCHEDULER_UNAVAILABLE', message)


def _query(client, arguments, run, timeout=None):
    """One PBS client call through the shell helper; output is bounded there."""
    name = os.path.basename(client)
    argv = ['/bin/bash', str(HELPER), str(MAX_OUTPUT), client, *arguments]
    try:
        completed = run(argv, QUERY_TIMEOUT if timeout is None else timeout)
    except subprocess.TimeoutExpired as exc:
        raise SchedulerError('SCHEDULER_UNAVAILABLE', f'{name} timed out') from exc
    except HelperNotStarted as exc:
        raise NotLaunched(f'{name} could not run: {exc}') from exc
    except OSError as exc:  # Later than the start, so the client may have acted.
        raise SchedulerError('SCHEDULER_UNAVAILABLE', f'{name} could not be followed: {exc}') from exc
    if len(completed.stdout) > MAX_OUTPUT:
        raise SchedulerError('SCHEDULER_UNAVAILABLE', f'{name} output exceeds its bound')
    if completed.returncode == 125 and completed.stderr.startswith(HELPER_REFUSED):
        # Nothing was launched; a client's own exit 125 carries no marker.
        reason = _text(completed.stderr[len(HELPER_REFUSED):512].decode('utf-8', errors='replace').strip(), 256)
        raise NotLaunched(f'The PBS client helper refused {name}: {reason}')
    return completed


def _failure(completed, client):
    reason = _text(completed.stderr[:4096].decode('utf-8', errors='replace').strip(), 512) or 'no diagnostic'
    return SchedulerError('SCHEDULER_UNAVAILABLE',
                          f'{os.path.basename(client)} exited {completed.returncode}: {reason}')


def own_job_ids(qselect, user, *, run=run_helper, name=None):
    """One user's current and history-retained job IDs in the order qselect lists them.

    IDs are opaque: neither their sequence part nor a server suffix is parsed.
    At most the last MAX_JOBS listed are kept. ``name`` keeps only jobs of that name.
    """
    completed = _query(qselect, ['-x', '-u', user, *([] if name is None else ['-N', name])], run)
    if completed.returncode != 0:
        raise _failure(completed, qselect)
    ids = []
    for line in completed.stdout.decode('ascii', errors='replace').splitlines():
        line = line.strip()
        if not line:
            continue
        if JOB_ID.fullmatch(line) is None:
            raise SchedulerError('SCHEDULER_UNAVAILABLE', 'qselect returned a malformed job ID')
        if line not in ids:
            ids.append(line)
    return ids[-MAX_JOBS:], len(ids) > MAX_JOBS


def _row(job_id, record):
    state = record.get('job_state')
    state = state if isinstance(state, str) and len(state) == 1 else None
    requested = record.get('Resource_List') if isinstance(record.get('Resource_List'), dict) else {}
    used = record.get('resources_used') if isinstance(record.get('resources_used'), dict) else {}
    return {'id': job_id, 'name': _text(record.get('Job_Name'), 256), 'state': state,
            'phase': PBS_PHASES.get(state, 'other'), 'substate': _scalar(record.get('substate')),
            'queue': _text(record.get('queue'), 64), 'server': _text(record.get('server'), 64),
            'requested': {key: _scalar(requested[key]) for key in REQUESTED if key in requested},
            'used': {key: _scalar(used[key]) for key in USED if key in used},
            'elapsed': _text(used.get('walltime'), 64) if isinstance(used.get('walltime'), str) else None,
            'exit_status': _integer(record.get('Exit_status')),
            'comment': _text(record.get('comment'), 512),
            'queued_at': _text(record.get('qtime'), 64), 'started_at': _text(record.get('stime'), 64),
            'finished_at': _text(record.get('obittime'), 64), 'run_count': _integer(record.get('run_count'))}


def report(kind, rows, *, version=None, servers=None, reported_at=None, truncated=False, missing=0,
           foreign_skipped=0):
    """The scheduler-neutral schema-1 report a lane reads; rows are newest first."""
    counts = dict.fromkeys(PHASES, 0)
    for row in rows:
        counts[row['phase']] += 1
    return {'schema': 1, 'kind': kind, 'version': version, 'servers': servers, 'reported_at': reported_at,
            'jobs': rows, 'counts': counts, 'truncated': truncated, 'missing': missing,
            'foreign_skipped': foreign_skipped, 'qualification': QUALIFICATION}


def _records(qstat, ids, run):
    """``(completed, document, jobs)`` of one bounded `qstat` call for exactly these IDs."""
    completed = _query(qstat, ['-x', '-f', '-F', 'json', *ids], run)
    try:
        document = json.loads(completed.stdout) if completed.stdout.strip() else {}
    except ValueError:
        document = None
    if not isinstance(document, dict):
        raise (_failure(completed, qstat) if completed.returncode else
               SchedulerError('SCHEDULER_UNAVAILABLE', 'qstat JSON is malformed'))
    jobs = document.get('Jobs', {})  # PBS omits the mapping when no job matched.
    if not isinstance(jobs, dict):
        raise SchedulerError('SCHEDULER_UNAVAILABLE', 'qstat JSON lacks a job mapping')
    return completed, document, jobs


def _owned(record, user):
    owner = record.get('Job_Owner')
    return isinstance(owner, str) and owner.split('@', 1)[0] == user


def pbs_status(qselect, qstat, user, *, run=run_helper):
    """The user's PBS jobs as a scheduler report, last listed first; values are verbatim.

    Two bounded calls (S05): `qselect -x -u` for the IDs, then `qstat -x -f -F
    json` for those IDs. The pair works on every server, including one where a
    single `qstat -f -F json -u` call would also have answered.
    """
    ids, truncated = own_job_ids(qselect, user, run=run)
    document, jobs = {}, {}
    if ids:
        completed, document, jobs = _records(qstat, ids, run)
        if not document and completed.returncode:
            raise _failure(completed, qstat)
    rows, foreign = [], 0
    for job_id in reversed(ids):
        record = jobs.get(job_id)
        if not isinstance(record, dict):
            continue  # Left history between the two calls; nothing is inferred.
        if not _owned(record, user):
            foreign += 1  # Never show another user's job, or one whose owner is unreported (#81 S15).
            continue
        rows.append(_row(job_id, record))
    return report('pbs', rows, version=_text(document.get('pbs_version'), 64),
                  servers=_text(document.get('pbs_server'), 128), reported_at=_integer(document.get('timestamp')),
                  truncated=truncated, missing=len(ids) - len(rows) - foreign, foreign_skipped=foreign)


def _pbs(scheduler, user, run):
    return pbs_status(scheduler['qselect']['path'], scheduler['qstat']['path'], user, run=run)


# The S07 adapter boundary: enrolled scheduler kind -> report(scheduler config, user, run).
ADAPTERS = {'pbs': _pbs}


def _encoded(row):
    return len(json.dumps(row, ensure_ascii=True, allow_nan=False, separators=(',', ':'))) + 1


def page(rows, offset, limit, *, budget=None):
    """One page of rows that fits the frame budget; a short page reports where to resume."""
    budget = MAX_PAGE_BYTES if budget is None else budget
    selected = rows[offset:offset + limit]
    size = 2  # The enclosing JSON array.
    for index, row in enumerate(selected):
        size += _encoded(row)
        if size > budget:
            selected = selected[:index]
            break
    end = offset + len(selected)
    return {'jobs': selected, 'total': len(rows), 'offset': offset,
            'next_offset': end if end < len(rows) else None,
            'size_limited': len(selected) < len(rows[offset:offset + limit])}


class SchedulerBackend(JobReads):
    """One scheduler-backed queue per session: identity checks around each bounded request."""

    # A lane asks at most once per poll interval, so one reply must cover far more than a single
    # look of 64 KiB per file. Real OUTCARs of up to 10 MB need about 4 s of reading.
    CATCH_UP_SECONDS = 5

    def __init__(self, config_root, queue_alias, *, clock=time.time, identity_loader=None,
                 identity_checker=None, boot_provider=None, run=run_helper, user=None, defer_check=False):
        from .identity import load_node, check_node
        if type(queue_alias) is not str or not queue_alias or len(queue_alias) > 128:
            raise SchedulerError('UNKNOWN_QUEUE', 'Select an explicitly enrolled queue alias')
        self.config_root, self.queue_alias = config_root, queue_alias
        self._load_identity = identity_loader or load_node
        self._check_identity = identity_checker or check_node
        self._custom_identity_checker = identity_checker is not None
        if boot_provider is None:
            from cmw.core.process_identity import boot_session_id
            boot_provider = boot_session_id
        self._boot_provider = boot_provider
        self._run = run
        self._user = user or pwd.getpwuid(os.getuid()).pw_name
        self.clock = clock
        self.session_id = uuid4().hex
        self.sequence = 0
        self.clock_id = None
        self._pinned = None
        self._runtime_verifier = None
        self._runtime_request = None
        self._closed = False
        self._lock = threading.Lock()
        self.store = None
        self._sessions = {}  # Source selection is not offered here, so there is never one.
        self._observer = None
        self._reconciled_at = None  # Monotonic time of this session's last pass; the first is its handshake.
        self._reconcile_now = False
        self.published = set()  # (job, status) pairs whose state.json this session found or made current.
        self.reconciliation = {'at': None, 'problems': []}
        if not defer_check:
            self._check()

    @property
    def submitting(self):
        return self.config['schema'] == 4

    def _check(self, operation=None, *, phase='initial', mutation=False):
        config = self._load_identity(self.config_root)
        if config.get('kind') != 'pbs' or config.get('scheduler', {}).get('kind') not in ADAPTERS:
            raise SchedulerError('INVALID_QUEUE', 'Node configuration is not a scheduler-backed enrollment')
        if self._custom_identity_checker:
            readiness = self._check_identity(config)
        else:
            from .runtime_observation import RuntimeVerifier
            if self._runtime_verifier is None:
                self._runtime_verifier = RuntimeVerifier(config['runtime'], config.get('runtime_observation'))
            readiness = self._check_identity(config, operation=operation or 'capabilities',
                queue_alias=self.queue_alias, runtime_verifier=self._runtime_verifier,
                runtime_request=self._runtime_request, runtime_response=phase == 'after')
        if readiness.get('queue_read_unavailable') and readiness.get('runtime_ready'):
            # Another session's commit can hold the database briefly; the identity itself did not change.
            if mutation and phase == 'after':
                raise SchedulerError('OUTCOME_UNKNOWN', 'The queue became unreadable after this request ran; '
                                     'look up its original request ID before any retry')
            raise self._unreadable('; '.join(readiness['identity_errors']))
        if not readiness.get('identity_ready', False):
            raise SchedulerError('IDENTITY_CHANGED', '; '.join(readiness.get('identity_errors') or ['Node identity is unavailable']))
        if not readiness.get('runtime_ready', False):
            raise SchedulerError('RUNTIME_MISMATCH', '; '.join(readiness.get('runtime_errors') or ['Pinned endpoint runtime differs'])[:2048])
        queue = config['queues'].get(self.queue_alias)
        if not isinstance(queue, dict):
            raise SchedulerError('UNKNOWN_QUEUE', f'Queue is not enrolled: {self.queue_alias}')
        try:
            boot = self._boot_provider()
        except OSError as exc:
            raise SchedulerError('IDENTITY_CHANGED', 'Cannot verify endpoint boot session') from exc
        clock_id = _digest({'host': config['host_id'], 'boot': boot})
        pinned = (config['node_id'], queue['queue_id'], config['host_id'], config['runtime']['fingerprint'], clock_id)
        if self._pinned is not None and pinned != self._pinned:
            raise SchedulerError('IDENTITY_CHANGED', 'Endpoint identity changed during this observation session')
        self._pinned, self.clock_id = pinned, clock_id
        self.config, self.readiness, self.queue = config, readiness, queue
        self.store = Store(queue['state'], scheduler=config['kind']) if self.submitting else None
        return readiness

    @staticmethod
    def _unreadable(reason):
        return SchedulerError('QUEUE_UNAVAILABLE', f'Owner queue temporarily unreadable; retry: {reason}')

    def _reconcile(self):
        """Bring released jobs up to date with PBS, unless this session did so within one poll interval."""
        now = time.monotonic()
        handshake = self._reconciled_at is None
        if not (handshake or self._reconcile_now
                or now - self._reconciled_at >= poll_interval(self.config['scheduler'])):
            return
        self._reconciled_at, self._reconcile_now = now, False
        from .pbs_jobs import reconcile
        self.reconciliation = {'at': self.clock(), 'problems': reconcile(self, handshake=handshake)}

    def _row(self, job):
        """A CMW row; one that was released also carries what PBS reported about it (S15)."""
        from .pbs_jobs import elapsed, scheduler_facts, started_at
        row, facts = super()._row(job), scheduler_facts(job)
        row.pop('pbs', None)
        row.update(elapsed=elapsed(job), started_at=started_at(job))
        return row if facts is None else {**row, 'scheduler': facts}

    def _managed(self):
        """CMW's own jobs with the queue revision: open jobs first, and the newest first within each group."""
        if self.store is None:
            return [], None
        try:
            with self.store.read_transaction() as con:
                control, jobs = Store.control(con), Store.rows(con)
        except (OSError, sqlite3.Error, JobsError) as exc:
            from cmw.jobs.lifecycle import queue_read_unavailable
            if queue_read_unavailable(exc):
                raise self._unreadable(exc) from exc
            if isinstance(exc, sqlite3.Error):
                raise JobsError(f'Queue database unavailable: {exc}') from exc
            raise
        jobs.sort(key=lambda job: (job['status'] in TERMINAL, -job['id']))
        return jobs, queue_revision(control)

    @property
    def observer(self):
        """The bounded file readers of this session, loaded with the first request that needs them."""
        if self._observer is None:
            from cmw.progress.service import ObservationService
            self._observer = ObservationService(clock=self.clock, max_contexts=4, max_inflight=1)
        return self._observer

    def _retain(self, context):
        """Keep the last few attempts' readers, so that one selected again is not read from its start again."""

    def _storage_ready(self, alias, storage):
        from .storage import check_storage
        return check_storage(storage, network=True)['ready']

    def _status(self, params):
        _params(params, ('offset', 'limit'))
        offset, limit = params.get('offset', 0), params.get('limit', MAX_JOBS)
        # The report is bounded; CMW's own job history is not.
        last = 10**9 if self.submitting else MAX_JOBS
        if type(offset) is not int or not 0 <= offset <= last:
            raise SchedulerError('INVALID_PARAMS', f'offset must be an integer between 0 and {last}')
        if type(limit) is not int or not 1 <= limit <= MAX_JOBS:
            raise SchedulerError('INVALID_PARAMS', f'limit must be an integer between 1 and {MAX_JOBS}')
        if self.readiness.get('scheduler_ready') is not True:
            raise SchedulerError('NODE_NOT_READY', '; '.join(self.readiness.get('errors') or ['Scheduler clients are not ready']))
        scheduler = self.config['scheduler']
        observed = ADAPTERS[scheduler['kind']](scheduler, self._user, self._run)
        jobs, revision = self._managed()
        counts = {}
        for job in jobs:
            counts[job['status']] = counts.get(job['status'], 0) + 1
        rows = [self._row(job) for job in jobs[offset:offset + limit]]
        managed = page(rows, 0, limit, budget=MAX_MANAGED_BYTES)['jobs']
        observed.update(page(observed.pop('jobs'), offset, limit,
                             budget=MAX_PAGE_BYTES - sum(_encoded(row) for row in managed)))
        controller = {'schema': 1, 'kind': 'scheduler', 'online': False, 'dispatch': 'scheduler-owned'}
        state = {'jobs': managed, 'controller': controller, 'scheduler_report': observed}
        if self.submitting:
            from .storage import free_space
            (alias, storage), = self.config['storages'].items()  # A PBS node enrolls exactly one.
            state['free_space'] = free_space(alias, storage)
        return {'state': state,
                'queue_revision': revision or _digest(controller), 'job_count': len(jobs), 'status_counts': counts,
                'offset': offset, 'has_more': offset + len(managed) < len(jobs),
                **({'reconciliation': deepcopy(self.reconciliation)} if self.submitting else {})}

    def _capabilities(self):
        scheduler = self.config['scheduler']
        capability = {'schema': 1, 'kind': scheduler['kind'], 'read_only': not self.submitting,
                      'poll_interval_seconds': poll_interval(scheduler),
                      'idle_exit_seconds': idle_exit_seconds(self.config)}
        if self.submitting:
            from .pbs_jobs import ACTIONS
            capability['max_walltime_seconds'] = scheduler['max_walltime_seconds']
            capability['controls'] = sorted(ACTIONS)
            from cmw.jobs.manifests import NATIVE_CAPABILITY
            typed = {profile['engine'] for profile in self.config['profiles'].values()}
            native = {**NATIVE_CAPABILITY, 'engines': sorted(typed.intersection(NATIVE_CAPABILITY['engines']))}
            from .continuation import CAPABILITY as CONTINUATION
            continuation = {**CONTINUATION, 'engines': sorted(typed.intersection(CONTINUATION['engines']))}
        return {'queue': deepcopy(self.queue), 'readiness': deepcopy(self.readiness),
                'operations': list(SUBMIT_OPERATIONS if self.submitting else OPERATIONS), 'scheduler': capability,
                'mutations_supported': self.submitting, 'observer_session': self.session_id,
                **({'reconciliation': deepcopy(self.reconciliation), 'native_manifests': native,
                    'continuation': continuation, 'result_review': dict(REVIEW_CAPABILITY)} if self.submitting else {})}

    def _dispatch(self, operation, params, target, request_id):
        if operation in ('show', 'logs'):
            job = self._job(target)
            if operation == 'show':
                _params(params)
                return {'job': self._row(job)}
            return self._logs(params, job)
        if operation in OBSERVED:
            result = self._observed(operation, params, self._job(target))
            self._job(target)
            return result
        if operation in REVIEW:
            result = self._review(operation, params, self._job(target), request_id)
            self._job(target)
            return result
        if operation == 'submit.parent':
            _params(params)
            from .continuation import describe
            return {'parent': describe(self._job(target))}
        if operation in FETCH:
            from .fetch import dispatch
            result = dispatch(self, operation, params, self._job(target), request_id)
            self._job(target)
            return result
        if operation in CONTROLS:
            from . import pbs_jobs
            if operation == 'control.preview':
                return pbs_jobs.preview(self, params, target)
            self._reconcile_now = True  # The next read asks PBS again, whatever this did.
            return pbs_jobs.control(self, params, target, request_id)
        if target is not None:
            raise SchedulerError('INVALID_TARGET', 'This operation does not accept an attempt target')
        if operation == 'capabilities':
            _params(params)
            return self._capabilities()
        if operation == 'status':
            return self._status(params)
        if operation == 'lookup':
            return self._lookup(params)
        from .submission import dispatch
        result = dispatch(self, operation, params, request_id=request_id)
        if operation == 'request' and (result['request'] or {}).get('operation') == 'control':
            # The receipt never changes; what became of its job does.
            from .pbs_jobs import submission
            result['current'] = submission(self._job(result['request']['result']['target']))
        return result

    def call(self, operation, params=None, target=None, *, request_id=None):
        """Execute one operation this node offers; every other negotiated operation is refused."""
        if not self._lock.acquire(blocking=False):
            raise SchedulerError('BUSY', 'This bounded observation session already has an in-flight request')
        try:
            if self._closed:
                raise SchedulerError('CLOSED', 'Observation session has closed')
            unsupported = SchedulerError('UNSUPPORTED_OPERATION', 'A scheduler-backed node does not support this '
                                         'operation; its capabilities list the ones it offers')
            if type(operation) is not str or operation not in SUBMIT_OPERATIONS:
                raise unsupported
            params = {} if params is None else params
            if type(params) is not dict:
                raise SchedulerError('INVALID_PARAMS', 'Operation parameters must be an object')
            mutation = is_mutation(operation, params)
            self._runtime_request = {} if operation == 'status' else None
            self._check(operation, phase='before')
            if not self.submitting and operation not in OPERATIONS:
                raise unsupported
            if mutation:
                params = self._guarded(params, request_id)
            if self.submitting and operation in RECONCILED and self.readiness.get('scheduler_ready') is True:
                self._reconcile()
            result = self._dispatch(operation, params, target, request_id)
            self._check(operation, phase='after', mutation=mutation)
            self.sequence += 1
            envelope = {'schema': 1, 'node_id': self.config['node_id'], 'queue_id': self.queue['queue_id'],
                        'queue_alias': self.queue_alias, 'session_id': self.session_id, 'sequence': self.sequence,
                        'observed_at': self.clock(), 'clock_id': self.clock_id,
                        'runtime': deepcopy(self.readiness.get('runtime') or self.config['runtime']),
                        'host': deepcopy(self.readiness.get('host') or self.config['host']), 'result': result}
            return json.loads(json.dumps(envelope, ensure_ascii=True, allow_nan=False))
        finally:
            self._runtime_request = None
            self._lock.release()

    def close(self):
        self._closed = True
        if self._observer is not None:
            self._observer.close()
        if self._review_service is not None:
            self._review_service.close()
