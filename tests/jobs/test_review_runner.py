"""A job whose runner writes to another folder than its own, and the review process itself."""
import json
import subprocess
import sys
import unittest
from uuid import uuid4

from cmw.jobs.review import ReviewService
from tests.jobs import test_jobs as lifecycle
from tests.periodic.vasp.handoff_case import prepare_case
from tests.waiting import wait_for


class RunnerReviewTests(unittest.TestCase):
    setUp = lifecycle.QueueTests.setUp
    tearDown = lifecycle.QueueTests.tearDown
    jobs = lifecycle.QueueTests.jobs
    run_queue = lifecycle.QueueTests.run_queue
    completed = lifecycle.QueueTests.completed

    def ran(self, advance_stop=None, **options):
        case = prepare_case(self.root / 'case', **options)
        if advance_stop is not None:
            payload = self.root / 'case' / 'payload.json'
            payload.write_text(json.dumps({**json.loads(payload.read_text()), 'advance_stop': advance_stop}))
        (self.root / 'work').mkdir()
        self.store.add(argv=case['argv'], cwd=self.root / 'work', name='benign handoff', engine='VASP')
        self.run_queue()
        self.completed(1)
        return case

    def review(self):
        service, (job,) = ReviewService(self.store), self.jobs()
        self.addCleanup(service.close)
        first = service.start(job['id'], {'timeout_seconds': 60}, uuid4().hex)

        def ended():
            record = service.poll(job['id'], first.review_id)
            return record if record.status != 'PENDING' else None
        record = wait_for(ended, timeout=60, what='a finished review')
        self.assertEqual(record.status, 'COMPLETE', record.message)
        return {item.name: (item.status, item.summary) for item in record.domains}, json.loads(record.sources_json)

    def test_a_run_in_another_folder_is_tied_to_its_job_by_the_runner_record(self):
        case = self.ran(advance_stop='LSTOP written')
        domains, sources = self.review()
        self.assertEqual((domains['operational'][0], domains['electronic'][0]), ('PASS', 'PASS'), domains)
        self.assertIn('stop before the time limit (LSTOP written)', domains['operational'][1])
        self.assertIn(str(case['run'] / 'RUN_METADATA.txt'), [item['path'] for item in sources if item['role'] == 'runner_record'])
        # A record or an input that was changed later proves nothing about this job; it is not a failure either.
        for name, reason in (('INCAR', 'INCAR changed after this run'), ('RUN_METADATA.txt', 'does not prove')):
            path = case['run'] / name
            original = path.read_text()
            path.write_text(original + 'LWAVE = F\n')
            with self.subTest(name):
                status, summary = self.review()[0]['operational']
                self.assertEqual(status, 'UNKNOWN', summary)
                self.assertIn(reason, summary)
            path.write_text(original)

    def test_a_failed_run_stays_failed(self):
        self.ran(exit_code=7)
        status, summary = self.review()[0]['operational']
        self.assertEqual(status, 'FAIL')
        self.assertIn('did not exit successfully', summary)


class ReviewProcessTests(unittest.TestCase):
    def start(self, body):
        process = subprocess.Popen([sys.executable, '-c', f'from cmw.jobs import review_worker as worker\n{body}\nworker.main()'],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(process.communicate)
        self.addCleanup(process.kill)
        process.stdin.write(b'{}\n')
        process.stdin.flush()
        return process

    def test_it_ends_when_its_parent_has_gone(self):
        process = self.start('import time; worker.inspect = lambda request: (print("reading", flush=True), time.sleep(60))')
        self.assertEqual(process.stdout.readline(), b'reading\n')
        self.assertIsNone(process.poll())
        process.stdin.close()  # What the operating system does for a parent that was killed.
        self.assertEqual(process.wait(timeout=20), 1)
        process.stdin = None

    def test_a_missing_package_is_named(self):
        process = self.start('import sys; sys.modules["ase"] = None\n'
                             'def inspect(request):\n    from ase.io import read\nworker.inspect = inspect')
        self.assertEqual(process.wait(timeout=20), 1)
        self.assertEqual(process.stderr.read().decode().strip(), "This node's CMW runtime cannot review a result: "
                                                                 'the Python package ase is not installed')


if __name__ == '__main__':
    unittest.main()
