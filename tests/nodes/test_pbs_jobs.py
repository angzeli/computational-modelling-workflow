"""Release, reconciliation and cancel on a PBS node (#81 S10-S14), against an executing fake PBS."""
from itertools import chain, repeat
import json
import os
from pathlib import Path
import subprocess
import threading
import time
import unittest
from contextlib import ExitStack
from unittest.mock import patch
from uuid import uuid4

from cmw.jobs import guardian
from cmw.jobs.ownership import identity
from cmw.jobs.store import Store
from cmw.nodes import pbs_jobs, runtime_switch, scheduler
from cmw.nodes.protocol import NodeError, validate_envelope
from tests.fixture_processes import register_process
from tests.nodes.fake_pbs import Cluster
from tests.nodes.test_scheduler import HeldSubmissionCase, USER
from tests.waiting import wait_for


class PBSJobsCase(HeldSubmissionCase):
    def setUp(self):
        super().setUp()
        self.cluster = Cluster(self.root / 'cluster', self.root / 'opt-pbs' / 'bin_enabled', USER)
        self.addCleanup(self.cluster.close)
        self.pbs = scheduler.run_helper
        self.backend = self.open()

    def held(self, body=None, walltime=60, **resources):
        """A held job. The packaged probe sleeps two minutes, so most tests register a shorter payload."""
        spec = self.request()
        spec['resources']['walltime_seconds'] = walltime
        job = self.submit(spec)
        if body is not None:
            with self.backend.store.transaction() as con:
                stored = Store.get(con, job['id'])
                stored['argv'] = ['/bin/bash', '-c', body]
                stored['resources'].update(resources)  # Beyond what the probe's own profile allows.
                Store.save(con, stored)
        return self.target(job)

    def target(self, job):
        return {'node_id': self.config['node_id'], 'queue_id': self.queue_id,
                'job_id': job['id'], 'attempt_id': job['attempt_id']}

    def terms(self, action, target, backend=None):
        return (backend or self.backend).call('control.preview', {'action': action}, target)['result']

    def act(self, action, target, *, terms=None, request_id=None, backend=None, confirm=True):
        backend = backend or self.backend
        verified = backend.call('capabilities')  # The handshake may move the job, so it comes before the preview.
        terms = terms or self.terms(action, target, backend)
        guard = {'node_id': self.config['node_id'], 'queue_id': self.queue_id, 'host_id': self.config['host_id'],
                 'runtime_id': self.config['runtime']['fingerprint'], 'clock_id': verified['clock_id']}
        params = {key: terms[key] for key in ('action', 'expected_clock_id', 'expected_revision')}
        return backend.call('control', {**params, 'confirm': confirm, '_endpoint': guard}, target,
                            request_id=request_id or uuid4().hex)['result']

    def show(self, target, backend=None):
        """The row after a fresh question to PBS; a real session asks once per poll interval."""
        backend = backend or self.backend
        backend._reconcile_now = True
        return backend.call('show', target=target)['result']['job']

    def settled(self, target, *statuses):
        def reached():
            row = self.show(target)
            return row if row['status'] in statuses else None
        return wait_for(reached, timeout=25, what=f'status {statuses}',
                        detail=lambda: f"{self.show(target)}, {self.backend.reconciliation}, {self.cluster.jobs()}")

    def stored(self, target):
        with self.backend.store.read_transaction() as con:
            return Store.get(con, target['job_id'])

    def refused(self, call, code):
        with self.assertRaises(NodeError) as caught:
            call()
        self.assertEqual(caught.exception.code, code, caught.exception)
        return str(caught.exception)


class ReleaseTests(PBSJobsCase):
    def test_release_runs_the_payload_once_and_ends_done(self):
        target = self.held('echo "$PBS_JOBID"; echo oops >&2; sleep .5')
        terms = self.terms('release', target)
        self.assertEqual((terms['ready'], terms['confirmation_required']), (True, False))
        self.assertIn('select=1:ncpus=1:mpiprocs=1:ompthreads=1:mem=512mb, walltime 00:01:00', terms['consequences'][0])
        self.assertRegex(terms['consequences'][-1], r'^Storage (LOW SPACE )?home: [0-9.]+ [GT]iB free ')
        self.assertEqual(self.cluster.jobs(), {})
        request_id = uuid4().hex
        reply = self.act('release', target, terms=terms, request_id=request_id)
        (job_id, record), = self.cluster.jobs().items()
        self.assertEqual((reply['status'], reply['launch_status'], reply['submission']['scheduler']['id']),
                         ('ACCEPTED', 'UNCONFIRMED', job_id))
        self.assertEqual((record['Job_Name'], record['Rerunable']), (f"cmw-{target['attempt_id'][:8]}-1", 'False'))
        self.assertEqual({key: record['Resource_List'][key] for key in ('select', 'walltime')},
                         {'select': '1:ncpus=1:mpiprocs=1:ompthreads=1:mem=512mb', 'walltime': '00:01:00'})
        row = self.settled(target, 'Done')
        self.assertEqual((row['exit_code'], row['scheduler']['exit_status'], row['scheduler']['state'], row['order']),
                         (0, 0, 'F', None))
        self.assertIsInstance(row['elapsed'], int)
        self.assertEqual(Path(row['logs']['stdout']).read_text(), job_id + '\n')
        self.assertEqual(self.backend.call('logs', {'stream': 'stderr'}, target)['result']['text'], 'oops\n')
        directory = Path(row['scheduler']['directory'])
        self.assertEqual(directory, self.namespace / 'attempts' / target['attempt_id'] / 'pbs-1')
        self.assertEqual(json.loads((directory / guardian.EVIDENCE).read_text())['pbs_jobid'], job_id)
        self.assertEqual((directory / 'pbs.err').read_text(), '')
        # The receipt keeps what was accepted; the lookup adds what became of it. Neither submits again.
        found = self.backend.call('request', {'request_id': request_id})['result']
        self.assertEqual((found['request']['result']['launch_status'], found['current']['status']), ('UNCONFIRMED', 'Done'))
        self.assertEqual(self.act('release', target, terms=terms, request_id=request_id)['submission']['status'], 'Done')
        self.assertEqual(len(self.cluster.jobs()), 1)
        status = self.backend.call('status')
        validate_envelope(status, 'status')
        self.assertEqual(status['result']['state']['jobs'][0]['scheduler']['id'], job_id)
        self.assertEqual([path.name for path in self.state.iterdir()], ['queue.sqlite3'])

    def test_a_job_on_two_nodes_gets_every_rank_in_its_node_file(self):
        target = self.held('sort "$PBS_NODEFILE" | uniq -c | xargs; echo "threads $OMP_NUM_THREADS"',
                           cpus=12, mpi_ranks=6, threads_per_rank=2, memory_gib=3, nodes=2)
        terms = self.terms('release', target)
        self.assertIn('select=2:ncpus=6:mpiprocs=3:ompthreads=2:mem=1536mb, place=scatter, walltime 00:01:00',
                      terms['consequences'][0])
        self.act('release', target, terms=terms)
        row = self.settled(target, 'Done')
        self.assertEqual((row['status'], row['resources']['nodes']), ('Done', 2))
        self.assertEqual(self.backend.call('logs', {}, target)['result']['text'], '3 node1 3 node2\nthreads 2\n')

    def test_failure_walltime_and_a_job_that_never_ran(self):
        target = self.held('exit 3')
        self.act('release', target)
        row = self.settled(target, 'Fail')
        self.assertEqual((row['exit_code'], row['reason'], row['scheduler']['exit_status']), (3, 'Exit code 3', 3))
        # The payload ignores TERM, so PBS's KILL ends it and no receipt can be written.
        self.cluster.fault(kill_delay=.2)
        target = self.held("trap '' TERM; while :; do sleep .1; done", walltime=1)
        self.act('release', target)
        row = self.settled(target, 'Fail')
        self.assertEqual((row['exit_code'], row['scheduler']['exit_status']), (-29, -29))
        self.assertIn('without a payload receipt (exit status -29); it used its whole walltime', row['reason'])
        self.assertIn('exceeded walltime', row['reason'])
        # A payload that stops on TERM still leaves its receipt.
        self.cluster.fault()
        target = self.held('sleep 30', walltime=1)
        self.act('release', target)
        row = self.settled(target, 'Fail')
        self.assertEqual((row['exit_code'], row['reason']), (143, 'Exit code 143; it used its whole walltime (00:00:01)'))
        self.cluster.hold()
        target = self.held('exit 0')
        job_id = self.act('release', target)['submission']['scheduler']['id']
        self.assertEqual(self.show(target)['status'], 'Starting')
        self.cluster.alter(job_id, job_state='F', substate=91, comment='Not Running: PBS Error and terminated')
        row = self.settled(target, 'Fail')
        self.assertEqual((row['exit_code'], row['started_at'], row['finished_at']), (None, None, 100.))
        self.assertIn('(no exit status): Not Running: PBS Error and terminated', row['reason'])

    def test_a_refused_qsub_returns_the_job_to_hold_and_a_new_release_takes_the_next_number(self):
        target = self.held('exit 0')
        self.cluster.fault(qsub='refuse')
        reply = self.act('release', target)
        self.assertEqual((reply['submission']['status'], reply['submission']['scheduler']), ('Hold', None))
        self.assertIn('resource limits', reply['submission']['reason'])
        row = self.show(target)
        self.assertEqual((row['status'], 'scheduler' in row, row['order'], len(row['pbs_refusals'])), ('Hold', False, 1, 1))
        self.cluster.fault()
        self.act('release', target)
        row = self.settled(target, 'Done')
        self.assertEqual((row['scheduler']['name'][-2:], Path(row['logs']['stdout']).parent.name), ('-2', 'pbs-2'))

    def test_only_a_definite_refusal_returns_a_job_to_hold(self):
        # qsub fails, and PBS cannot be asked whether it kept the job: nothing may be concluded.
        target = self.held('exit 0')
        self.cluster.fault(qsub='refuse', unavailable=['qselect'])
        self.assertEqual(self.act('release', target)['submission']['status'], 'Starting')
        self.cluster.fault()
        self.assertEqual(self.show(target)['status'], 'Starting')  # Within the grace.
        with patch.object(pbs_jobs, 'GRACE', 0):
            row = self.show(target)
        self.assertEqual(row['status'], 'Unknown')
        self.assertIn('not submitted again', row['reason'])
        self.assertEqual(self.cluster.jobs(), {})
        self.assertFalse(self.terms('release', target)['ready'])
        self.assertFalse(self.terms('cancel', target)['ready'])

    def test_only_a_qsub_that_never_started_counts_as_not_launched(self):
        killed = subprocess.CompletedProcess([], -9, b'', b'')
        for name, outcome, status in (('not started', scheduler.HelperNotStarted('no process'), 'Hold'),
                                      ('lost while running', OSError('read failed'), 'Starting'),
                                      ('helper killed', killed, 'Starting')):
            with self.subTest(name):
                def run(argv, timeout, outcome=outcome):
                    if os.path.basename(argv[3]) != 'qsub':
                        return scheduler.run_helper(argv, timeout)
                    if isinstance(outcome, Exception):
                        raise outcome
                    return outcome
                target = self.held('exit 0')
                self.pbs = run
                reply = self.act('release', target, backend=self.open())
                self.assertEqual((reply['submission']['status'], self.cluster.jobs()), (status, {}))
        with self.assertRaises(scheduler.HelperNotStarted):
            scheduler.run_helper([str(self.root / 'absent')], 5)

    def test_a_lost_reply_is_found_by_name_and_output_path_and_never_repeated(self):
        for fault in ('silent', 'fail-after-accepting', 'hang'):
            with self.subTest(fault), patch.object(pbs_jobs, 'SUBMIT_TIMEOUT', 4):
                target = self.held('exit 0')
                before = set(self.cluster.jobs())
                self.cluster.fault(qsub=fault)
                self.assertIsNone(self.act('release', target)['submission']['scheduler']['id'])
                self.cluster.fault()
                row = self.settled(target, 'Done')
                self.assertEqual({row['scheduler']['id']}, set(self.cluster.jobs()) - before)

    def test_a_job_of_the_same_name_elsewhere_is_not_adopted(self):
        target = self.held('exit 0')
        self.cluster.hold()
        self.cluster.fault(qsub='silent')
        self.act('release', target)
        job_id, = self.cluster.jobs()
        self.cluster.alter(job_id, Output_Path='login1:/elsewhere/pbs.out')
        self.assertIsNone(self.show(target)['scheduler']['id'])
        with patch.object(pbs_jobs, 'GRACE', 0):
            self.assertEqual(self.show(target)['status'], 'Unknown')
        # The real one appears after the verdict: it is recorded as evidence, and the state stays.
        directory = self.show(target)['scheduler']['directory']
        self.cluster.alter(job_id, Output_Path=f'login1:{directory}/pbs.out')
        later = self.open()
        later.call('capabilities')
        row = later.call('show', target=target)['result']['job']
        self.assertEqual((row['status'], row['scheduler']['id'], row['scheduler']['state']), ('Unknown', None, 'Q'))
        self.assertEqual(self.cluster.deletions(), [])

    def test_an_endpoint_that_dies_leaves_a_release_that_reconciliation_settles(self):
        for moment, final in (('_submit', 'Unknown'), ('_bind', 'Done')):  # Before qsub, and after it.
            with self.subTest(moment):
                target = self.held('exit 0')
                with patch.object(pbs_jobs, moment, side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
                    self.act('release', target)
                self.assertEqual(self.stored(target)['status'], 'Starting')
                with patch.object(pbs_jobs, 'GRACE', 0):
                    self.settled(target, final)
        self.assertEqual(len(self.cluster.jobs()), 1)

    def test_a_reconnect_during_a_slow_qsub_leaves_the_release_alone(self):
        target, results = self.held('exit 0'), []
        owner = subprocess.Popen(['/bin/sleep', '60'], stdin=subprocess.DEVNULL)  # Stands in for the first endpoint's process.
        register_process(owner, role='releasing endpoint')
        self.addCleanup(lambda: (owner.kill(), owner.wait()))
        self.cluster.fault(qsub='slow')
        with patch.object(pbs_jobs, 'identity', side_effect=chain([identity(owner.pid)], repeat(identity()))), \
                patch.object(pbs_jobs, 'GRACE', 0):
            release = threading.Thread(target=lambda: results.append(self.act('release', target)))
            release.start()
            wait_for(lambda: self.stored(target)['status'] == 'Starting', timeout=10, what='committed release')
            other = self.open()
            for _ in range(3):  # PBS has no such job yet and the grace is over, but its releaser is alive.
                self.assertEqual(self.show(target, other)['status'], 'Starting')
            release.join(timeout=20)
        self.assertIsNotNone(results[0]['submission']['scheduler']['id'])
        self.settled(target, 'Done')

    def test_a_stale_or_unready_release_submits_nothing(self):
        target = self.held('exit 0')
        terms = self.terms('release', target)
        other = self.held('exit 0')
        self.act('release', other)
        self.settled(other, 'Done')
        self.act('release', target, terms=terms)  # Another job's progress does not make a confirmation stale.
        self.settled(target, 'Done')
        self.assertIn('Only a held job', self.refused(lambda: self.act('release', target), 'CONTROL_UNAVAILABLE'))
        target = self.held('exit 0')
        terms = self.terms('release', target)
        with self.backend.store.transaction() as con:
            job = Store.get(con, target['job_id'])
            job['order'] = 9
            Store.save(con, job)
        self.refused(lambda: self.act('release', target, terms=terms), 'STALE_PREVIEW')
        attempt = self.namespace / 'attempts' / target['attempt_id']
        self.assertEqual(list(attempt.iterdir()), [])  # What was prepared for it is gone.
        work = Path(self.stored(target)['cwd'])
        work.rename(work.with_name('moved'))
        work.mkdir()
        self.assertIn('working directory identity changed', ' '.join(self.terms('release', target)['reasons']))
        self.refused(lambda: self.act('release', target), 'CONTROL_UNAVAILABLE')
        for action in ('hold', 'move', 'suspend', 'continue'):
            with self.subTest(action):
                params = {'action': action, **({'position': 1} if action == 'move' else {})}
                self.refused(lambda: self.backend.call('control.preview', params, target), 'UNSUPPORTED_OPERATION')
        self.refused(lambda: self.backend.call('control.preview', {'action': 'dispatch.pause'}), 'UNSUPPORTED_OPERATION')
        self.assertEqual(len(self.cluster.jobs()), 2)


class CancelTests(PBSJobsCase):
    def test_a_held_job_is_cancelled_without_asking_pbs(self):
        target = self.held()
        self.refused(lambda: self.act('cancel', target, confirm=False), 'CONFIRMATION_REQUIRED')
        reply = self.act('cancel', target)
        self.assertEqual((reply['status'], reply['submission']['status']), ('COMPLETED', 'Cancelled'))
        self.assertEqual((self.cluster.jobs(), self.cluster.deletions()), ({}, []))

    def test_the_running_probe_is_deleted_by_pbs(self):
        target = self.held()  # The packaged probe itself, in the middle of its sleep.
        self.act('release', target)
        log = Path(self.stored(target)['logs']['stdout'])
        wait_for(lambda: log.exists() and 'cgroup=' in log.read_text(), timeout=20, what='probe output')
        reply = self.act('cancel', target)
        self.assertEqual((reply['status'], reply['submission']['status']), ('ACCEPTED', 'Cancelling'))
        row = self.settled(target, 'Cancelled')
        self.assertEqual((row['exit_code'], row['scheduler']['state']), (143, 'F'))
        self.assertIn('attempt_id=' + target['attempt_id'], Path(row['logs']['stdout']).read_text())
        self.assertEqual(self.act('cancel', target)['status'], 'COMPLETED')  # Already so.

    def test_a_cancelled_attempt_never_becomes_done(self):
        target = self.held("trap 'exit 0' TERM; echo ready; while :; do sleep .05; done")
        self.act('release', target)
        log = Path(self.stored(target)['logs']['stdout'])
        wait_for(lambda: log.exists() and log.read_text(), timeout=20, what='payload start')
        self.act('cancel', target)
        row = self.settled(target, 'Cancelled')
        self.assertEqual((row['exit_code'], row['status']), (0, 'Cancelled'))

    def test_qdel_is_repeated_until_pbs_has_ended_the_job(self):
        target = self.held('sleep 20')
        self.cluster.hold()
        job_id = self.act('release', target)['submission']['scheduler']['id']
        self.cluster.fault(qdel='refuse')
        self.act('cancel', target)
        self.assertEqual(self.show(target)['status'], 'Cancelling')
        self.assertIn('could not connect to MOM', ' '.join(self.backend.reconciliation['problems']))
        self.cluster.fault()
        row = self.settled(target, 'Cancelled')
        self.assertGreaterEqual(self.cluster.deletions().count(job_id), 3)
        self.assertEqual((row['exit_code'], row['scheduler']['exit_status']), (None, None))  # It never started.

    def test_a_cancel_before_the_job_id_is_known_follows_the_job(self):
        target = self.held('sleep 20')
        self.cluster.fault(qsub='silent')
        self.act('release', target)
        self.assertEqual(self.act('cancel', target)['submission']['status'], 'Cancelling')
        self.cluster.fault()
        self.assertEqual(self.settled(target, 'Cancelled')['scheduler']['id'], self.cluster.deletions()[0])


class ReconciliationTests(PBSJobsCase):
    def released(self, body='exit 0'):
        target = self.held(body)
        job_id = self.act('release', target)['submission']['scheduler']['id']
        return target, job_id

    def finished(self, job_id):
        wait_for(lambda: self.cluster.jobs()[job_id]['job_state'] == 'F', timeout=25, what='finished PBS job')

    def test_expired_history_is_classified_by_the_receipt_alone(self):
        for body, status, code in (('exit 0', 'Done', 0), ('exit 5', 'Fail', 5)):
            with self.subTest(body):
                target, job_id = self.released(body)
                self.finished(job_id)
                self.cluster.expire(job_id)
                row = self.show(target)
                self.assertEqual((row['status'], row['exit_code']), (status, code))
        target, job_id = self.released()
        self.finished(job_id)
        self.cluster.expire(job_id)
        (Path(self.stored(target)['pbs']['directory']) / guardian.RECEIPT).unlink()
        row = self.show(target)
        self.assertEqual((row['status'], row['reason']),
                         ('Unknown', 'PBS no longer has a record of the job and it left no payload receipt'))

    def recorded(self, target):
        """What the compute node wrote: the guardian's start and the receipt's end, if any."""
        directory = Path(self.stored(target)['pbs']['directory'])
        return tuple(json.loads((directory / name).read_text())['recorded_at'] if (directory / name).exists() else None
                     for name in (guardian.EVIDENCE, guardian.RECEIPT))

    def test_times_come_from_the_compute_node_even_for_a_job_nobody_saw_running(self):
        target, job_id = self.released()
        self.finished(job_id)
        row = self.show(target)  # The first look since the release.
        start, end = self.recorded(target)
        self.assertEqual((row['status'], row['started_at'], row['finished_at']), ('Done', start, end))
        self.assertLessEqual(start, end)
        self.assertNotEqual(end, 100.)  # This endpoint's own clock.
        stored = self.stored(target)
        self.assertEqual((stored['started_at'], stored['finished_at']), (start, end))

    def test_a_start_found_while_the_job_runs_keeps_an_open_cancel_confirmation(self):
        target, _ = self.released('sleep 20')
        with patch.object(pbs_jobs, 'check_storage', return_value={'ready': False, 'error': 'not mounted'}):
            row = self.settled(target, 'Run')
            self.assertIsNone(row['started_at'])  # PBS's answer counts without the storage.
            self.assertIn('not mounted', ' '.join(self.backend.reconciliation['problems']))
            self.backend._reconcile_now = False
            terms = self.terms('cancel', target)
        row = wait_for(lambda: (row := self.show(target))['started_at'] and row, timeout=20, what='recorded start')
        self.assertEqual((row['status'], row['started_at'], self.stored(target)['started_at']),
                         ('Run', self.recorded(target)[0], None))
        with patch.object(pbs_jobs, '_evidence', side_effect=AssertionError('The start is already known')):
            self.assertEqual(self.show(target)['started_at'], row['started_at'])
        self.assertEqual(self.backend.reconciliation['problems'], [])
        self.act('cancel', target, terms=terms)
        row = self.settled(target, 'Cancelled')
        self.assertEqual((row['started_at'], row['finished_at']), self.recorded(target))

    def test_unusable_times_are_left_out_and_never_change_the_verdict(self):
        cases = {'malformed start': (guardian.EVIDENCE, 'soon', lambda start, end: (None, 100.)),
                 'an end before the start': (guardian.RECEIPT, 1., lambda start, end: (start, 100.)),
                 'an infinite end': (guardian.RECEIPT, float('inf'), lambda start, end: (start, 100.)),
                 'no end': (guardian.RECEIPT, None, lambda start, end: (start, 100.))}
        for name, (file, value, expected) in cases.items():
            with self.subTest(name):
                target, job_id = self.released()
                self.finished(job_id)
                times = self.recorded(target)
                path = Path(self.stored(target)['pbs']['directory']) / file
                path.write_text(json.dumps({**json.loads(path.read_text()), 'recorded_at': value}))
                row = self.show(target)
                self.assertEqual((row['status'], (row['started_at'], row['finished_at'])), ('Done', expected(*times)))

    def test_an_unavailable_server_changes_nothing(self):
        target, job_id = self.released()
        self.finished(job_id)
        self.cluster.fault(down=True)
        capabilities = self.backend.call('capabilities')['result']
        self.assertEqual(self.show(target)['status'], 'Starting')
        self.assertIn('qstat exited 111', ' '.join(self.backend.reconciliation['problems']))
        self.assertEqual(capabilities['mutations_supported'], True)
        self.refused(lambda: self.backend.call('status'), 'SCHEDULER_UNAVAILABLE')
        self.cluster.fault()
        self.assertEqual(self.show(target)['status'], 'Done')

    def test_a_job_that_ran_twice_is_unknown(self):
        self.cluster.fault(runs=2)
        target, job_id = self.released('exit 0')
        self.finished(job_id)
        row = self.settled(target, 'Unknown')
        self.assertIn('started this job 2 times', row['reason'])
        errors = (Path(row['scheduler']['directory']) / 'pbs.err').read_text()
        self.assertIn('the payload is not started again', errors)

    def test_contradictory_files_are_never_a_result(self):
        def foreign(directory):
            path = directory / guardian.EVIDENCE
            path.write_text(json.dumps({**json.loads(path.read_text()), 'pbs_jobid': '999.server1'}))
        cases = {'another PBS job (999.server1)': foreign,
                 'without its guardian evidence': lambda directory: (directory / guardian.EVIDENCE).unlink(),
                 'payload-exit.json is not usable': lambda directory: (directory / guardian.RECEIPT).write_text('{}'),
                 'not a regular file that only its owner': lambda directory: (directory / guardian.RECEIPT).chmod(0o666),
                 'missing or incomplete': lambda directory: (directory / guardian.SPEC).unlink()}
        for reason, change in cases.items():
            with self.subTest(reason):
                target, job_id = self.released()
                self.finished(job_id)
                change(Path(self.stored(target)['pbs']['directory']))
                row = self.show(target)
                self.assertEqual(row['status'], 'Unknown')
                self.assertIn(reason, row['reason'])

    def test_unavailable_storage_postpones_the_verdict(self):
        target, job_id = self.released()
        self.finished(job_id)
        with patch.object(pbs_jobs, 'check_storage', return_value={'ready': False, 'error': 'not mounted'}):
            self.assertEqual(self.show(target)['status'], 'Starting')
        self.assertIn('not mounted', ' '.join(self.backend.reconciliation['problems']))
        self.assertEqual(self.show(target)['status'], 'Done')

    def test_pbs_is_asked_at_the_handshake_and_then_once_per_interval(self):
        target, job_id = self.released('sleep 20')
        calls = []

        def counted(argv, timeout):
            calls.append([os.path.basename(argv[3]), *argv[4:]])
            return scheduler.run_helper(argv, timeout)
        self.pbs = counted
        session = self.open()
        for _ in range(3):
            session.call('capabilities')
            session.call('lookup', {'id': target['job_id']})
        self.assertEqual(calls, [['qstat', '-x', '-f', '-F', 'json', job_id]])
        with patch.object(scheduler, 'poll_interval', return_value=0):
            session.call('show', target=target)
        self.assertEqual(len(calls), 2)
        self.act('cancel', target)
        self.settled(target, 'Cancelled')
        calls.clear()
        self.open().call('capabilities')  # Nothing released is open, so PBS is not asked at all.
        self.assertEqual(calls, [])

    def test_a_server_that_hangs_does_not_hold_up_the_handshake(self):
        target, _ = self.released('sleep 20')
        hung = self.root / 'opt-pbs' / 'bin_enabled' / 'qstat'
        answering = hung.read_text()
        hung.write_text('#!/bin/bash\nexec sleep 60\n')
        session = self.open()
        started = time.monotonic()
        with patch.object(pbs_jobs, 'RECONCILE_TIMEOUT', 1):
            result = session.call('capabilities')['result']
        self.assertLess(time.monotonic() - started, 8)
        self.assertIn('qstat timed out', ' '.join(result['reconciliation']['problems']))
        self.assertTrue(result['readiness']['ready'])
        hung.write_text(answering)
        self.assertEqual(self.settled(target, 'Run')['status'], 'Run')

    def blockers(self):
        """What the runtime switch would refuse for, as it computes it."""
        ended = runtime_switch._ended_in_pbs(self.config, Store, scheduler.run_helper, USER)
        with ExitStack() as stack:
            return ' '.join(runtime_switch._queues(self.config, Store, gate=False, stack=stack, ended=ended)[1])

    def test_a_runtime_switch_waits_for_everything_pbs_may_still_run(self):
        self.cluster.hold()
        target, job_id = self.released()
        self.assertIn('non-terminal jobs J1.1', self.blockers())
        self.cluster.alter(job_id, run_count=2, job_state='R')
        self.assertEqual(self.show(target)['status'], 'Unknown')
        self.assertIn('non-terminal jobs J1.1', self.blockers())
        self.cluster.fault(down=True)
        self.assertIn('non-terminal jobs J1.1', self.blockers())  # PBS cannot rule it out.
        self.cluster.fault()
        self.cluster.alter(job_id, job_state='F')
        self.assertEqual(self.blockers(), '')  # Nothing could ever retire it, and nothing of it is left.
        self.held()
        self.assertIn('non-terminal jobs J2.1', self.blockers())

    def test_concurrent_passes_settle_a_job_once(self):
        target, job_id = self.released()
        self.finished(job_id)
        sessions = [self.open() for _ in range(4)]
        threads = [threading.Thread(target=session.call, args=('capabilities',)) for session in sessions]
        [thread.start() for thread in threads]
        [thread.join(timeout=30) for thread in threads]
        self.assertEqual(self.show(target)['status'], 'Done')
        with self.backend.store.read_transaction() as con:
            events = [row[0] for row in con.execute('SELECT message FROM events WHERE message LIKE ?', ('Done:%',))]
        self.assertEqual(len(events), 1)


if __name__ == '__main__':
    unittest.main()
