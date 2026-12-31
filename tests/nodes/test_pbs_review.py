"""Reviewing what a cluster job left behind, on the fake PBS (#81 Phase 3)."""
import json
from pathlib import Path
import unittest
from unittest.mock import patch
from uuid import uuid4

from cmw.jobs import guardian, review
from cmw.jobs.review_models import ReviewRecord
from cmw.jobs.store import JobsError
from cmw.nodes.codec import decode_typed
from cmw.nodes.protocol import validate_envelope
from cmw.periodic.vasp import cluster_run
from tests.cluster_site import CONVERGES, WAITS
from tests.nodes.test_pbs_vasp import VaspJobsCase
from tests.periodic.vasp.result_fixtures import native_texts, structure_text
from tests.periodic.vasp.test_inputs import potential
from tests.waiting import wait_for


class ClusterReviewCase(VaspJobsCase):
    def finished(self, status='Done', behaviour=CONVERGES, **changes):
        """A job whose invented VASP leaves a complete, converged single point."""
        texts = native_texts(version='6.4.3', settings={'NCORE': '2', 'KPAR': '1'})
        for name in ('OUTCAR', 'OSZICAR'):
            self.site.tool(name, texts[name])
        self.site.behave(f'cp "{self.site.root}/OSZICAR" OSZICAR\n{behaviour}')
        files = self.selections(POSCAR=structure_text(), POTCAR=potential(('H', 'He')), INCAR=texts['INCAR'])
        target = self.target(self.register(self.staged(files, **changes)))
        self.act('release', target)
        self.assertEqual(self.settled(target, 'Done', 'Fail')['status'], status)
        return target

    def call(self, operation, target, params=None, request_id=None):
        reply = self.backend.call(operation, params, target, request_id=request_id)
        validate_envelope(reply, operation)
        return decode_typed(reply['result']['review'], ReviewRecord)

    def review(self, target, _endpoint=None, **options):
        params = {'options': {'timeout_seconds': 60, **options}, **({'_endpoint': _endpoint} if _endpoint else {})}
        first = self.call('review.start', target, params, uuid4().hex)

        def ended():
            record = self.call('review.poll', target, {'review_id': first.review_id})
            return record if record.status != 'PENDING' else None
        return first if first.status != 'PENDING' else wait_for(ended, timeout=60, what='a finished review')

    @staticmethod
    def domains(record):
        return {item.name: (item.status, item.summary) for item in record.domains}


class ClusterReviewTests(ClusterReviewCase):
    def test_a_job_stopped_by_its_timer_is_reviewed_where_it_ran(self):
        target = self.finished(behaviour=WAITS, vasp={'stop_before': 597})
        job, queue = self.stored(target), self.backend.store.path.read_bytes()
        self.assertEqual(self.call('review.preview', target).status, 'PREVIEW')
        record = self.review(target)
        domains = self.domains(record)
        self.assertEqual((record.status, domains['operational'][0], domains['electronic'][0]), ('COMPLETE', 'PASS', 'PASS'), domains)
        self.assertIn('stop before the time limit (LABORT)', domains['operational'][1])
        sources = {item['role']: Path(item['path']) for item in json.loads(record.sources_json)}
        directory, output = Path(job['pbs']['directory']), Path(job['cwd']) / 'native'
        self.assertEqual(sources, {'jobs_receipt': directory / guardian.RECEIPT, 'runner_record': output / cluster_run.RECORD,
                                   **{name: output / name for name in ('OUTCAR', 'OSZICAR', 'POSCAR', 'CONTCAR', 'INCAR')}})
        # A review writes one file at most, where nothing of the job or the queue is.
        for inside in (directory, Path(job['attempt_directory']), output, Path(job['argv'][2]), self.backend.store.root):
            with self.subTest(inside):
                self.assertIn('must be outside', self.export(target, inside / 'review.json').message)
                self.assertFalse((inside / 'review.json').exists())
        exported = self.export(target, self.root / 'review.json')
        self.assertEqual(json.loads((self.root / 'review.json').read_text())['attempt_id'], target['attempt_id'], exported)
        self.assertEqual(self.backend.store.path.read_bytes(), queue)
        # The saved answer goes stale with any file it rests on, the runner's record included.
        (output / cluster_run.RECORD).touch()
        self.assertEqual(self.call('review.preview', target).status, 'STALE')

    def export(self, target, path):
        guard = {'node_id': self.config['node_id'], 'queue_id': self.queue_id, 'host_id': self.config['host_id'],
                 'runtime_id': self.config['runtime']['fingerprint'], 'clock_id': self.backend.call('capabilities')['clock_id']}
        return self.review(target, _endpoint=guard, export_path=str(path))

    def test_files_that_prove_nothing_leave_the_verdict_open(self):
        target = self.finished()
        job = self.stored(target)
        output, receipt = Path(job['cwd']) / 'native', Path(job['pbs']['directory']) / guardian.RECEIPT
        changes = {'POSCAR changed after this run': (output / 'POSCAR', lambda text: text.replace('synthetic', 'other', 1) + '\n'),
                   'INCAR changed after this run': (output / 'INCAR', lambda text: text + 'LWAVE = F\n'),
                   'must complete successfully': (output / cluster_run.RECORD,
                                                  lambda text: text.replace('reason: completed', 'reason: child failure')),
                   'does not prove': (output / cluster_run.RECORD, lambda text: text.replace(job['pbs']['id'], '999.server1')),
                   'not in order': (receipt, lambda text: json.dumps({**json.loads(text), 'recorded_at': job['pbs']['started_at']}))}
        for reason, (path, change) in changes.items():
            text = path.read_text()
            self.assertNotEqual(change(text), text)
            path.write_text(change(text))
            with self.subTest(reason):
                status, summary = self.domains(self.review(target))['operational']
                self.assertEqual(status, 'UNKNOWN', summary)
                self.assertIn(reason, summary)
            path.write_text(text)
        self.assertEqual(self.domains(self.review(target))['operational'][0], 'PASS')
        receipt.unlink()
        record = self.review(target)
        self.assertEqual((record.status, self.domains(record)['operational'][0]), ('COMPLETE', 'UNKNOWN'), self.domains(record))

    def test_a_failed_job_keeps_its_output_readable(self):
        target = self.finished('Fail', behaviour='cp POSCAR CONTCAR; exit 3')
        domains = self.domains(self.review(target))
        self.assertEqual((domains['operational'][0], domains['electronic'][0]), ('FAIL', 'PASS'), domains)
        self.assertIn('did not exit successfully', domains['operational'][1])

    def test_finalization_is_not_offered(self):
        target = self.target(self.register(self.staged()))
        with self.assertRaisesRegex(JobsError, 'not supported for cluster jobs'):
            self.review(target, policy_path='/policy.json', spec_path='/spec.json')

    def test_closing_the_endpoint_ends_the_review_process(self):
        target = self.target(self.register(self.staged()))
        with patch.object(review.sys, 'executable', str(self.root / 'slow')):
            (self.root / 'slow').write_text('#!/bin/bash\nexec sleep 60\n')
            (self.root / 'slow').chmod(0o755)
            first = self.call('review.start', target, {'options': {}}, uuid4().hex)
            task = self.backend._review_service._tasks[first.review_id]
            process = wait_for(lambda: task['process'], timeout=10, what='a review process')
        self.assertIsNone(process.poll())
        self.backend.close()
        self.assertIsNotNone(process.poll())
        self.assertEqual(self.stored(target)['status'], 'Hold')


if __name__ == '__main__':
    unittest.main()
