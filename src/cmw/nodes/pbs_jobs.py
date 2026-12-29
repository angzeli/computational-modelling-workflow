"""Release, reconciliation and cancel of CMW's own jobs on a PBS node (#81 S10-S14).

PBS runs these jobs and nothing observes it while no frontend is connected, so
the queue holds only what the endpoint committed: the intent to submit, the job
ID PBS returned, and the last facts PBS reported. Three rules keep them honest:

* The intent is committed before `qsub`, and no submission is ever repeated. A
  lost reply is resolved by the job's name and output path, or ends as Unknown.
* A transition needs a definite answer from a responsive server. A failed query,
  or a job that one does not mention, changes nothing.
* No queue transaction is held while a PBS client runs. Every result is applied
  only if the job is still in the state the question was asked about.

A released job is stored as ``Starting``: no local command can then hold, move
or cancel it in the queue alone. Its record under ``pbs`` belongs to this module.
"""
from __future__ import annotations

import math
from pathlib import Path
import re
import time

from cmw.jobs import anchor, guardian, manifest_state
from cmw.jobs.freshness import age_seconds, clock_stamp
from cmw.jobs.ownership import OwnershipContradiction, OwnershipStatus, identity, observe_owner
from cmw.jobs.store import JobsError, TERMINAL
from cmw.core.fsio import loads_strict

from . import pbs_job
from .control import _action, _previous, _require, _revisions, _selected, normalize_request, request_digest
from .protocol import NodeError, identifier
from .scheduler import (JOB_ID, NotLaunched, SchedulerError, _failure, _owned, _query, _records, _row, _text,
                        own_job_ids)
from .scheduler_report import space_text
from .storage import check_storage, free_space

ACTIONS = frozenset({'release', 'cancel'})
SUBMIT_TIMEOUT = 60
# A submission without a job ID is left alone for longer than its `qsub` can still be running.
GRACE = 2 * SUBMIT_TIMEOUT
LOCK_WAIT = 30
# Reconciliation delays the handshake or read it runs in, so it gives a PBS client less time than
# an explicit status does. A server that does not answer is reported; its jobs wait for the next pass.
RECONCILE_TIMEOUT = 10
# Looking for state.json files that are missing or behind the queue ends after this many seconds.
STATE_SECONDS = 2
RELEASED = frozenset({'Starting', 'Run', 'Cancelling'})
_UNKNOWN_ID = re.compile(r'Unknown Job Id (\S+)\n')


class EvidenceUnavailable(Exception):
    """The attempt's files cannot be read now; the answer may differ later."""


class Clients:
    """The enrolled PBS clients, for this user's jobs only."""

    def __init__(self, scheduler, user, run, timeout=None):
        self.scheduler, self.user = scheduler, user
        self.run = run if timeout is None else lambda argv, _: run(argv, timeout)

    def _path(self, name):
        return self.scheduler[name]['path']

    def submit(self, script):
        return _query(self._path('qsub'), ['-f', str(script)], self.run, SUBMIT_TIMEOUT)

    def delete(self, job_id):
        """Ask PBS to end one job; returns why it did not accept, or None."""
        try:
            completed = _query(self._path('qdel'), [job_id], self.run)
        except SchedulerError as exc:
            return str(exc)
        return str(_failure(completed, self._path('qdel'))) if completed.returncode else None

    def named(self, name):
        ids, _ = own_job_ids(self._path('qselect'), self.user, run=self.run, name=name)
        return ids

    def records(self, ids):
        """``(records, absent)``: this user's records, and the IDs a responsive server does not know.

        An ID in neither was not answered. PBS names each unknown ID on its own
        line; an unfinished line is ignored, because the helper bounds that output.
        """
        if not ids:
            return {}, set()
        completed, document, jobs = _records(self._path('qstat'), ids, self.run)
        unknown = set(_UNKNOWN_ID.findall(completed.stderr.decode('utf-8', errors='replace') + (
            '\n' if len(completed.stderr) < 4096 else '')))
        absent = {job_id for job_id in ids if job_id in unknown and job_id not in jobs}
        if completed.returncode and not document and not absent:
            raise _failure(completed, self._path('qstat'))
        return {job_id: jobs[job_id] for job_id in ids
                if isinstance(jobs.get(job_id), dict) and _owned(jobs[job_id], self.user)}, absent


def clients(backend, timeout=None):
    return Clients(backend.config['scheduler'], backend._user, backend._run, timeout)


# --- What a row shows -------------------------------------------------------

def scheduler_facts(job):
    """The scheduler facts of a released job's row, or None while PBS was never asked to run it."""
    record = job.get('pbs')
    if record is None:
        return None
    facts = record.get('facts') or {}
    return {'id': record['id'], 'name': record['name'], 'submission': record['number'],
            'directory': record['directory'],
            **{key: facts.get(key) for key in ('state', 'exit_status', 'comment', 'run_count', 'observed_at')},
            'used': facts.get('used') or {}}


def elapsed(job):
    """Seconds of walltime PBS last reported for this job."""
    return pbs_job.walltime_seconds((((job.get('pbs') or {}).get('facts') or {}).get('used') or {}).get('walltime'))


def submission(job):
    """The current outcome of a job's release, for replies that carry only a recorded receipt."""
    return {'status': job['status'], 'reason': job.get('reason') or '', 'scheduler': scheduler_facts(job)}


def started_at(job):
    """When the payload started, by the compute node's clock. A running job has it only in its PBS record.

    Setting it on the job itself while it runs would change the revision that an open
    cancel confirmation refers to.
    """
    return (job.get('pbs') or {}).get('started_at') if job.get('started_at') is None else job['started_at']


def _facts(record_row, observed_at):
    return {'state': record_row['state'], 'exit_status': record_row['exit_status'], 'comment': record_row['comment'],
            'used': record_row['used'], 'run_count': record_row['run_count'],
            'current': record_row['phase'] != 'finished', 'observed_at': observed_at}


# --- Release and cancel -----------------------------------------------------

def preview(backend, params, target):
    params = _action(params, target, preview=True)
    action = params['action']
    _supported(action)
    state = backend.store.snapshot()
    job = _selected(backend, state['jobs'], target)
    reasons, consequences = _release_terms(backend, job) if action == 'release' else _cancel_terms(job)
    return {'action': action, 'target': target, 'node_id': backend.config['node_id'],
            'queue_id': backend.queue['queue_id'], 'expected_clock_id': backend.clock_id,
            'expected_revision': _revisions(state['controller'], job), 'ready': not reasons, 'reasons': reasons,
            'confirmation_required': action == 'cancel', 'consequences': consequences, 'suspension': None}


def _supported(action):
    _require(action in ACTIONS, 'UNSUPPORTED_OPERATION',
             'PBS orders and runs the jobs of this node; only release and cancel are available')


def _chunk(backend, job):
    """What the job's enrolled profile adds to each PBS chunk; ``launch_blocker`` proves it unchanged."""
    profile = backend.config['profiles'].get((job.get('node_submission') or {}).get('profile'), {})
    return profile.get('chunk')


def _release_terms(backend, job):
    from .submission import launch_blocker
    if job['status'] != 'Hold':
        return ['Only a held job can be released to PBS'], []
    blocker = launch_blocker(job, final=True)
    if blocker:
        return [str(blocker)], []
    alias = job['node_submission']['storage_alias']
    return [], ['Release submits this job to PBS now: ' + pbs_job.request_text(job['resources'], _chunk(backend, job))
                + ', no queue named, not rerunnable.',
                'PBS decides when it runs. A lost reply is looked up, never submitted again.',
                'Storage ' + space_text(free_space(alias, backend.config['storages'][alias])) + '.']


def _cancel_terms(job):
    if job['status'] == 'Hold':
        return [], ['Cancel is permanent. This held job was never sent to PBS.']
    if job['status'] not in {'Starting', 'Run', 'Cancelling', 'Cancelled'}:
        return ['This status cannot be cancelled; no unverified PBS job will be deleted'], []
    return [], ['Cancel is permanent: PBS is asked to delete the job (qdel), and it never counts as Done.',
                'PBS sends TERM and later KILL. The time between them is the server\'s and is not confirmed here.']


def control(backend, params, target, request_id):
    """Commit one confirmed release or cancel, then act on it once."""
    identifier(request_id, 'request ID')
    params = normalize_request(target, params)
    action = params['action']
    _supported(action)
    digest = request_digest(backend.config['node_id'], backend.queue['queue_id'], target, params)
    previous = _previous(backend.store.request_lookup(request_id), digest)
    if previous is not None:
        return _with_submission(backend, previous)
    terms = preview(backend, {'action': action}, target)
    # The commit then requires the clock and job revision the caller confirmed, so a job that
    # changed since that preview, or since this one, is refused.
    _require(terms['ready'], 'CONTROL_UNAVAILABLE', '; '.join(terms['reasons']))
    _require(params['confirm'] or not terms['confirmation_required'], 'CONFIRMATION_REQUIRED',
             'Explicit confirmation of this node, queue and attempt is required')
    commit = _release if action == 'release' else _cancel
    return _with_submission(backend, commit(backend, params, target, digest, request_id))


def _with_submission(backend, receipt):
    return {**receipt, 'submission': submission(backend._job(receipt['target']))}


def _begin(backend, con, params, target, digest, request_id):
    """The job this confirmed request is about, or the receipt of the same request."""
    store = backend.store
    previous = _previous(store._request_record(con, request_id), digest)
    if previous is not None:
        return None, previous
    enrolled = store._queue_identity(con, store.control(con)['schema'])
    _require(enrolled is not None and all(enrolled[key] == backend.queue[key] for key in enrolled),
             'QUEUE_CHANGED', 'Enrolled queue identity changed before control')
    job = _selected(backend, store.rows(con), target)
    _require(params['expected_clock_id'] == backend.clock_id, 'STALE_PREVIEW',
             'Node boot/clock differs from the original confirmation; obtain a fresh preview')
    # Only this job's own revision matters. PBS orders the jobs, so progress of another one
    # does not change what was confirmed, unlike in a queue that CMW dispatches.
    _require(params['expected_revision']['job'] == store.node_revision(job), 'STALE_PREVIEW',
             'The job changed; obtain a fresh preview without reusing the confirmation')
    return job, None


def _record(backend, con, params, target, digest, request_id, job, status, message=None, **extra):
    store = backend.store
    store.normalize(con)
    if store.node_revision(store.control(con)) == params['expected_revision']['queue']:
        store.bump_control_revision(con)
    receipt = {'request_id': request_id, 'digest': digest, 'action': params['action'], 'target': target,
               'node_id': backend.config['node_id'], 'queue_id': backend.queue['queue_id'], 'status': status,
               'expected_clock_id': params['expected_clock_id'], 'expected_revision': params['expected_revision'],
               'result': {'status': job['status'], 'order': job['order']},
               'recorded_revision': _revisions(store.control(con), store.get(con, job['id'])), **extra}
    if message:
        receipt['message'] = message
    store.record_request(con, request_id, 'control', digest, receipt)
    return receipt


def _patient():
    """Wait for another writer within a bound; the PBS effect this transaction records is already done."""
    deadline = time.monotonic() + LOCK_WAIT

    def wait(delay):
        if time.monotonic() > deadline:
            raise JobsError('The queue stayed locked by another writer')
        time.sleep(delay)
    return wait


def _release(backend, params, target, digest, request_id):
    store = backend.store
    job = backend._job(target)
    refused = job.get('pbs_refusals') or []
    number, directory = pbs_job.prepare(job, 1 + max((item['number'] for item in refused), default=0),
                                        chunk=_chunk(backend, job))
    name = pbs_job.job_name(job['attempt_id'], number)
    committed = False
    try:
        with store.transaction(create=False) as con:
            job, previous = _begin(backend, con, params, target, digest, request_id)
            if previous is not None:
                return previous
            _require(job['status'] == 'Hold', 'STALE_PREVIEW', 'The job is no longer held')
            job.update(status='Starting', order=None, reason='Release committed; PBS has not confirmed a job ID',
                       logs={stream: str(directory / f'{stream}.log') for stream in ('stdout', 'stderr')},
                       pbs={'schema': 1, 'number': number, 'name': name, 'directory': str(directory), 'id': None,
                            'request_id': request_id, 'releaser': identity(), 'clock': clock_stamp(),
                            'submitted_at': backend.clock(), 'facts': None})
            store.save(con, job)
            store.event(con, job['id'], f'Release to PBS committed as {name}')
            receipt = _record(backend, con, params, target, digest, request_id, job, 'ACCEPTED',
                'Release intent recorded before qsub. Look this request up for the current outcome; it is never submitted again.',
                launch_status='UNCONFIRMED')
        committed = True
    finally:
        if not committed:
            _discard(directory)
    _submit(backend, job['id'], number, name, directory)
    return receipt


def _discard(directory):
    try:
        pbs_job.discard(directory)
    except OSError:
        pass  # It was never submitted. The next release skips its number.


def _submit(backend, job_id, number, name, directory):
    """The one `qsub` of a committed release, and what its result proves."""
    pbs = clients(backend)
    try:
        completed = pbs.submit(directory / pbs_job.SCRIPT)
    except NotLaunched as exc:
        return _refused(backend, job_id, number, str(exc))
    except SchedulerError as exc:
        return _unconfirmed(backend, job_id, number, str(exc))
    if completed.returncode == 0:
        answer = completed.stdout.decode('ascii', errors='replace').strip()
        if JOB_ID.fullmatch(answer) is None:
            return _unconfirmed(backend, job_id, number, 'qsub succeeded without a usable job ID')
        return _bind(backend, job_id, number, answer)
    reason = str(_failure(completed, pbs._path('qsub')))
    if completed.returncode < 0:
        # The helper was killed, not `qsub`, which may still be submitting.
        return _unconfirmed(backend, job_id, number, reason)
    try:
        found = pbs.named(name)
    except SchedulerError as exc:
        return _unconfirmed(backend, job_id, number, f'{reason}; PBS could not be asked whether the job exists: {exc}')
    if found:
        return _unconfirmed(backend, job_id, number, f'{reason}; PBS still lists a job of this name')
    return _refused(backend, job_id, number, reason)


def _update(backend, job_id, number, change):
    """Apply ``change`` to an unbound submission this endpoint made, unless another endpoint settled it."""
    store = backend.store
    try:
        with store.transaction(create=False, wait=_patient()) as con:
            job = store.get(con, job_id)
            record = job.get('pbs')
            if record is None or record['number'] != number or record['id'] is not None or job['status'] not in RELEASED:
                return job
            change(con, job, record)
            store.save(con, job)
            store.normalize(con)
            return job
    except (JobsError, OSError) as exc:
        raise NodeError('OUTCOME_UNKNOWN', 'The release was attempted, but its outcome could not be recorded; '
                        f'it will be looked up in PBS, never submitted again: {exc}') from exc


def _bind(backend, job_id, number, scheduler_id):
    def change(con, job, record):
        _bound(backend.store, con, job, record, scheduler_id)
    job = _update(backend, job_id, number, change)
    if job['cancel_requested'] and job['status'] == 'Cancelling' and job['pbs']['id'] == scheduler_id:
        clients(backend).delete(scheduler_id)  # Cancelled before its ID was known; every pass repeats this.


def _bound(store, con, job, record, scheduler_id):
    record.update(id=scheduler_id, releaser=None)
    job['reason'] = 'Waiting for PBS to delete the job' if job['cancel_requested'] else ''
    store.event(con, job['id'], f'PBS job ID confirmed: {scheduler_id}')


def _refused(backend, job_id, number, reason):
    """PBS holds no job: a definite refusal returns the job to Hold, or completes a pending cancel."""
    def change(con, job, record):
        job.pop('pbs')
        job.setdefault('pbs_refusals', []).append(
            {'number': number, 'name': record['name'], 'reason': reason, 'at': backend.clock()})
        if job['cancel_requested']:
            job.update(status='Cancelled', finished_at=backend.clock(), reason='Cancelled; PBS never accepted the job')
        else:
            job.update(status='Hold', order=1 + len(backend.store.rows(con)), reason=f'PBS refused the submission: {reason}')
        backend.store.event(con, job['id'], f"Submission {record['name']} refused: {reason}"[:1000])
    _update(backend, job_id, number, change)


def _unconfirmed(backend, job_id, number, reason):
    """The reply is lost. This endpoint is done with it, so reconciliation may now settle it."""
    def change(con, job, record):
        record.update(releaser=None, clock=clock_stamp())
        job['reason'] = f'PBS has not confirmed a job ID: {reason}'
        backend.store.event(con, job['id'], job['reason'][:1000])
    _update(backend, job_id, number, change)


def _cancel(backend, params, target, digest, request_id):
    store = backend.store
    with store.transaction(create=False) as con:
        job, previous = _begin(backend, con, params, target, digest, request_id)
        if previous is not None:
            return previous
        status, message = 'ACCEPTED', 'PBS is asked to delete the job; inspect current status for completion.'
        if job['status'] == 'Hold':
            job.update(status='Cancelled', cancel_requested=True, finished_at=backend.clock(), order=None,
                       reason='Cancelled before it was sent to PBS')
            status, message = 'COMPLETED', None
        elif job['status'] in {'Starting', 'Run'}:
            job.update(status='Cancelling', cancel_requested=True, reason='Waiting for PBS to delete the job')
        elif job['status'] == 'Cancelled':
            status, message = 'COMPLETED', None
        else:
            _require(job['status'] == 'Cancelling', 'STALE_PREVIEW', 'The job can no longer be cancelled')
        store.save(con, job)
        store.event(con, job['id'], 'Cancel requested')
        receipt = _record(backend, con, params, target, digest, request_id, job, status, message)
    scheduler_id = (job.get('pbs') or {}).get('id')
    if job['status'] == 'Cancelling' and scheduler_id:
        # A failure needs no answer here: every reconciliation repeats the request while PBS still has the job.
        clients(backend).delete(scheduler_id)
    return receipt


# --- Reconciliation ---------------------------------------------------------

def _evidence(config, job):
    """``(guardian, receipt)`` that the compute node left; each is None when it was never written."""
    record, binding = job['pbs'], job['node_submission']
    directory = Path(record['directory'])
    ready = check_storage(config['storages'][binding['storage_alias']], network=True)
    if not ready['ready']:
        raise EvidenceUnavailable(f"Storage is unavailable: {ready['error']}")

    def read(name, limit, parse):
        try:
            return parse(guardian.read_owned(directory / name, limit))
        except FileNotFoundError:
            return None
        except (ValueError, RecursionError) as exc:  # Contradictions and malformed JSON are both ValueErrors.
            raise OwnershipContradiction(f'{name} is not usable evidence: {exc}') from exc
        except OSError as exc:
            raise EvidenceUnavailable(f'{name} cannot be read: {exc}') from exc
    if read(guardian.SPEC, guardian.MAX_SPEC, bytes) is None:
        raise OwnershipContradiction('The submission directory is missing or incomplete')
    receipt = read(guardian.RECEIPT, 4096, anchor.parse_receipt)
    owner = read(guardian.EVIDENCE, guardian.MAX_EVIDENCE, loads_strict)
    if owner is not None and (not isinstance(owner, dict) or type(owner.get('schema')) is not int
            or (owner['schema'], owner.get('attempt_id'), owner.get('submission'))
            != (guardian.SCHEMA, job['attempt_id'], record['number'])):
        raise OwnershipContradiction('The guardian evidence belongs to another submission')
    return owner, None if receipt is None else receipt[0]


def decide(job, row, evidence):
    """The transition that PBS's answer proves, as job fields; {} when nothing changes.

    ``row`` is the current PBS record, or None when a responsive server no
    longer knows the job. ``evidence()`` reads the attempt's files; it is called
    only for a job PBS has finished with.
    """
    cancelled, facts = job['cancel_requested'], job['pbs'].get('facts') or {}
    runs = (row if row is not None else facts).get('run_count') or 0
    if row is not None and row['phase'] != 'finished':
        if cancelled:
            return {}
        if runs > 1:
            return _unknown(f'PBS started this job {runs} times; its files cannot be attributed to one run')
        status = {'queued': 'Starting', 'running': 'Run'}.get(row['phase'], job['status'])
        return {} if status == job['status'] else {'status': status, 'reason': ''}
    exit_status = (row if row is not None else facts).get('exit_status')
    ended = 'PBS finished the job' if row is not None else 'PBS no longer has a record of the job'
    if cancelled:
        # Whatever the payload managed to do, a cancelled attempt never becomes Done (D13).
        try:
            receipt = evidence()[1]
        except (EvidenceUnavailable, OwnershipContradiction):
            receipt = None
        return {'status': 'Cancelled', 'exit_code': receipt['exit_code'] if receipt else exit_status,
                'reason': f'Cancelled; {ended}'}
    if runs > 1:
        return _unknown(f'PBS started this job {runs} times; its files cannot be attributed to one run')
    try:
        owner, receipt = evidence()
    except OwnershipContradiction as exc:
        return _unknown(f'{ended}, but {exc}')
    if owner is not None and owner.get('pbs_jobid') != job['pbs']['id']:
        return _unknown(f"{ended}, but another PBS job ({_text(str(owner.get('pbs_jobid')), 64)}) ran this submission")
    if receipt is not None and owner is None:
        return _unknown(f'{ended} and left a payload receipt without its guardian evidence')
    limit = _walltime_note(job, row)
    if receipt is not None:
        code = receipt['exit_code']
        if code == 0:
            return {'status': 'Done', 'exit_code': 0,
                    'reason': 'Execution contract completed; scientific checks not evaluated'}
        return {'status': 'Fail', 'exit_code': code, 'reason': f'Exit code {code}{limit}'}
    if row is None:
        return _unknown(f'{ended} and it left no payload receipt')
    detail = 'no exit status' if exit_status is None else f'exit status {exit_status}'
    comment = f": {row['comment']}" if row['comment'] else ''
    return {'status': 'Fail', 'exit_code': exit_status,
            'reason': f'{ended} without a payload receipt ({detail}){limit}{comment}'}


def _unknown(reason):
    return {'status': 'Unknown', 'reason': reason}


def times(job, owner, receipt=None):
    """When the payload started and ended, as the compute node's own clock recorded it.

    Both were written on that node, so they may be compared with each other, but never
    with this endpoint's clock. What is missing or unusable is left out.
    """
    usable = lambda value: type(value) in (int, float) and math.isfinite(value) and value > 0
    if owner is None or owner.get('pbs_jobid') != job['pbs']['id'] or not usable(owner.get('recorded_at')):
        return {}
    start, end = owner['recorded_at'], (receipt or {}).get('recorded_at')
    return {'started_at': start, **({'ended_at': end} if usable(end) and end >= start else {})}


def _walltime_note(job, row):
    used = pbs_job.walltime_seconds((row or {}).get('used', {}).get('walltime')) if row is not None else None
    if used is None or used < job['resources']['walltime_seconds']:
        return ''
    return f"; it used its whole walltime ({row['used']['walltime']})"


def _releaser_gone(record):
    """Whether no `qsub` of this submission can still be reported by the endpoint that made it."""
    releaser = record['releaser']
    # An endpoint answers one request at a time, so it is not inside its own `qsub` here.
    return releaser is None or releaser == identity() or observe_owner(releaser).status is OwnershipStatus.GONE


def _grace_over(record):
    now = clock_stamp()
    if now is None or not isinstance(record['clock'], dict):
        return False
    if record['clock'].get('boot_session_id') != now['boot_session_id']:
        return True  # The login node restarted since, which outlasts any `qsub`.
    age = age_seconds(record['clock'], now)
    return age is not None and age > GRACE


def _matching(pbs, job):
    """IDs of PBS jobs that carry this submission's name and output path, with their records."""
    record = job['pbs']
    found = pbs.named(record['name'])
    records, absent = pbs.records(found)
    if set(found) - set(records) - absent:
        raise SchedulerError('SCHEDULER_UNAVAILABLE', f"PBS did not describe every job named {record['name']}")
    wanted = f"{record['directory']}/{pbs_job.OUTPUT}"
    return {job_id: item for job_id, item in records.items()
            if isinstance(item.get('Output_Path'), str) and item['Output_Path'].split(':', 1)[-1] == wanted}


def _due(job, handshake):
    if job.get('pbs') is None or job['status'] in TERMINAL or job['status'] == 'Hold':
        return False
    if job['status'] != 'Unknown':
        return True
    # An Unknown attempt never changes state again. Its PBS record is still shown, and still
    # blocks a runtime switch, until PBS has finished with it.
    facts = job['pbs'].get('facts')
    return handshake and (facts is None or facts['current'])


def reconcile(backend, *, handshake=False):
    """One bounded pass over the released jobs; returns why any of it could not be done.

    It never raises for an unavailable server, queue or storage: the reads that
    trigger it must still answer from what was last committed.
    """
    problems = []
    try:
        jobs = _rows(backend)
        due = [job for job in jobs if _due(job, handshake)]
        if due:
            problems += _pass(backend, due)
            jobs = _rows(backend)
        problems += _publish_state(backend, jobs)
    except Exception as exc:  # noqa: BLE001 - reported with the reply; nothing was inferred from it.
        problems.append(_text(f'{type(exc).__name__}: {exc}', 512))
    return problems


def _rows(backend):
    with backend.store.read_transaction() as con:
        return backend.store.rows(con)


def _publish_state(backend, jobs):
    """Bring one manifest job's `state.json` up to date, the newest first; returns what prevented it.

    Every commit publishes a job's state, except that a finished one is left to this step: its
    result is read from OUTCAR, and one such read is enough for one reply. A publication that
    failed or was interrupted is found here as well, because the file then lags behind the queue.
    """
    problems, deadline = [], time.monotonic() + STATE_SECONDS
    for job in reversed(jobs):
        entry = job['id'], job['status']
        if not job.get('manifest') or entry in backend.published:
            continue
        if time.monotonic() > deadline:
            break
        behind = not manifest_state.is_current(job)
        if behind:
            try:
                manifest_state.publish(backend.store, job['id'])
            except Exception as exc:  # noqa: BLE001 - never a queue outcome; every pass tries again.
                problems.append(_text(f"{job['display_id']}: state.json was not updated: {exc}", 512))
                continue
        backend.published.add(entry)
        if behind:
            break
    return problems


def _pass(backend, jobs):
    pbs, problems, changes, deletions = clients(backend, RECONCILE_TIMEOUT), [], {}, []
    observed_at, deadline = backend.clock(), time.monotonic() + RECONCILE_TIMEOUT
    bound = [job for job in jobs if job['pbs']['id'] is not None]
    records, absent = pbs.records([job['pbs']['id'] for job in bound])
    for job in bound:
        scheduler_id = job['pbs']['id']
        if scheduler_id not in records and scheduler_id not in absent:
            problems.append(f"{job['display_id']}: PBS did not answer for {scheduler_id}")
            continue
        row = _row(scheduler_id, records[scheduler_id]) if scheduler_id in records else None
        observed = {}

        def evidence(job=job, observed=observed):
            found = _evidence(backend.config, job)
            observed.update(times(job, *found))
            return found
        fields = {}
        try:
            if job['status'] != 'Unknown':
                fields = decide(job, row, evidence)
            if row is not None and row['phase'] == 'running' and 'started_at' not in job['pbs']:
                evidence()  # Until the guardian's start is known; its file never changes after that.
        except EvidenceUnavailable as exc:
            problems.append(f"{job['display_id']}: {exc}")
        except OwnershipContradiction:
            pass  # Files are judged only when PBS has finished with the job.
        facts = _facts(row, observed_at) if row is not None else {
            **(job['pbs'].get('facts') or dict.fromkeys(('state', 'exit_status', 'comment', 'used', 'run_count'))),
            'current': False, 'observed_at': observed_at}
        changes[job['id']] = {'fields': fields, 'facts': facts, 'times': observed}
        if job['cancel_requested'] and row is not None and row['phase'] != 'finished':
            deletions.append(scheduler_id)
    for job in jobs:
        if job['pbs']['id'] is not None or not _releaser_gone(job['pbs']):
            continue
        try:
            if time.monotonic() > deadline:
                raise SchedulerError('SCHEDULER_UNAVAILABLE', 'left for the next pass')
            changes[job['id']] = settled = _settle(job, _matching(pbs, job), observed_at)
        except SchedulerError as exc:
            problems.append(f"{job['display_id']}: {exc}")
            break  # The rest would only wait for the same server.
        if 'bind' in settled and job['cancel_requested'] and settled['facts']['current']:
            deletions.append(settled['bind'])
    _apply(backend, {job['id']: job for job in jobs}, changes, observed_at)
    for scheduler_id in deletions:
        # Each was already sent once when it was cancelled; this repeats a lost or refused one.
        problem = pbs.delete(scheduler_id)
        if problem:
            problems.append(f'{scheduler_id}: {problem}')
        if time.monotonic() > deadline:
            break
    return problems


def _settle(job, matches, observed_at):
    """What the PBS jobs of an unconfirmed submission's name and output path prove about it."""
    if len(matches) == 1:
        (scheduler_id, record), = matches.items()
        facts = _facts(_row(scheduler_id, record), observed_at)
        if job['status'] == 'Unknown':
            return {'found': [scheduler_id], 'facts': facts}  # Evidence for a review; never adopted (S11).
        return {'bind': scheduler_id, 'facts': facts}
    if job['status'] == 'Unknown':
        return {'found': sorted(matches)} if matches else {}
    if matches:
        return {'found': sorted(matches), 'fields': _unknown(
            f"The qsub reply was lost, and {len(matches)} PBS jobs carry this submission's name and output path")}
    if not _grace_over(job['pbs']):
        return {}
    return {'fields': _unknown('The qsub reply was lost and PBS has no job of this submission; it is not submitted again')}


def _apply(backend, seen, changes, observed_at):
    """Commit a pass in one transaction; a job that moved since it was read waits for the next pass."""
    changes = {job_id: change for job_id, change in changes.items() if change and _news(seen[job_id], change)}
    if not changes:
        return
    store = backend.store
    basis = lambda job: (job['status'], job['cancel_requested'], (job.get('pbs') or {}).get('number'),
                         (job.get('pbs') or {}).get('id'))
    with store.transaction(create=False) as con:
        for job_id, change in changes.items():
            job = store.get(con, job_id)
            if basis(job) != basis(seen[job_id]):
                continue
            record = job['pbs']
            if 'bind' in change:
                _bound(store, con, job, record, change['bind'])
            record.update({key: change[key] for key in ('facts', 'found') if key in change})
            record.update(change.get('times') or {})
            fields = change.get('fields') or {}
            if fields:
                job.update(fields)
                if fields['status'] in TERMINAL:
                    # Without a receipt the end is only known as the moment CMW first saw it.
                    job.update(started_at=started_at(job), finished_at=record.get('ended_at', observed_at), order=None)
                store.event(con, job_id, f"{fields['status']}: {fields['reason']}"[:1000] if fields['reason']
                            else f"PBS reports the job {'running' if fields['status'] == 'Run' else 'queued'}")
            store.save(con, job)


def _news(job, change):
    """Skip a write that would only refresh the observation time."""
    if change.get('fields') or 'bind' in change or change.get('found') != job['pbs'].get('found') and 'found' in change:
        return True
    if any(job['pbs'].get(key) != value for key, value in (change.get('times') or {}).items()):
        return True
    strip = lambda facts: {key: value for key, value in (facts or {}).items() if key != 'observed_at'}
    return 'facts' in change and strip(change['facts']) != strip(job['pbs'].get('facts'))


def still_in_pbs(config, jobs, *, user, run):
    """Labels of Unknown attempts that PBS still has, or cannot rule out; a runtime switch waits for these."""
    pbs, waiting = Clients(config['scheduler'], user, run), []
    for job in jobs:
        try:
            if job['pbs']['id'] is None:
                current = any(_row(key, item)['phase'] != 'finished' for key, item in _matching(pbs, job).items())
            else:
                records, absent = pbs.records([job['pbs']['id']])
                current = (job['pbs']['id'] not in absent if job['pbs']['id'] not in records else
                           _row(job['pbs']['id'], records[job['pbs']['id']])['phase'] != 'finished')
        except SchedulerError:
            current = True
        if current:
            waiting.append(str(job.get('display_id') or job['id']))
    return waiting
