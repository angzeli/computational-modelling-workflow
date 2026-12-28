"""The job-side guardian of a PBS payload (#81 S12), with real processes in this test's own session."""
import io
import json
import os
from contextlib import redirect_stderr
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import psutil

from cmw.jobs import anchor, guardian
from cmw.jobs.runner_assets import runner_path
from tests.fixture_processes import register_process
from tests.waiting import wait_for

ATTEMPT = 'ab' * 16
JOB_ID = '41.server1'


class GuardianTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='cmw-guardian-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.directory = self.root / 'pbs-1'
        self.directory.mkdir(mode=0o700)
        self.starts = self.root / 'starts'

    def spec(self, body, **changes):
        """A launch specification whose payload records each start before running ``body``."""
        script = f'echo started >> {json.dumps(str(self.starts))}\n' + body
        value = {'schema': 1, 'attempt_id': ATTEMPT, 'submission': 1, 'directory': str(self.directory),
                 'argv': ['/bin/bash', '-c', script], 'cwd': str(self.root), 'env': {'FIXTURE': 'value'},
                 'stdout': str(self.directory / 'stdout.log'), 'stderr': str(self.directory / 'stderr.log'), **changes}
        path = self.directory / guardian.SPEC
        path.write_text(json.dumps(value))
        path.chmod(0o600)
        return path

    def start(self, spec, job_id=JOB_ID):
        """The guardian as a job script execs it: leading its own session, with PBS's job ID."""
        env = {**os.environ, 'PYTHONPATH': os.pathsep.join(filter(None, sys.path)), 'PBS_JOBID': job_id}
        process = subprocess.Popen([sys.executable, '-B', '-P', '-m', 'cmw.jobs.guardian', str(spec)], env=env,
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                   start_new_session=True)
        register_process(process, role='guardian')
        self.addCleanup(self.stop, process)
        return process

    def stop(self, process):
        for pid in anchor.members(process.pid, session=True):  # This fixture's own session only.
            os.kill(pid, signal.SIGKILL)
        process.communicate(timeout=10)

    def finish(self, process):
        _, errors = process.communicate(timeout=30)
        return process.returncode, errors.decode()

    def read(self, name):
        return json.loads((self.directory / name).read_text())

    def runs(self):
        return len(self.starts.read_text().splitlines()) if self.starts.exists() else 0

    def test_exit_code_receipt_and_evidence_of_one_run(self):
        for code in (0, 7):
            with self.subTest(code=code):
                body = f'ps -o pgid= -p $$ | tr -d " "; echo "$FIXTURE $CMW_JOBS_ATTEMPT_ID $PBS_JOBID $PWD"; echo oops >&2; exit {code}'
                spec = self.spec(body)
                process = self.start(spec)
                self.assertEqual(self.finish(process), (code, ''))
                self.assertEqual(self.read(guardian.RECEIPT)['exit_code'], code)
                evidence = self.read(guardian.EVIDENCE)
                self.assertEqual((evidence['attempt_id'], evidence['submission'], evidence['pbs_jobid']), (ATTEMPT, 1, JOB_ID))
                # The payload has its own group inside the PBS job's session, so PBS still finds it.
                self.assertEqual((evidence['guardian']['pid'], evidence['session']), (process.pid, process.pid))
                self.assertNotEqual(evidence['anchor']['pid'], process.pid)
                group, facts = (self.directory / 'stdout.log').read_text().splitlines()
                self.assertEqual(int(group), evidence['anchor']['pid'])
                self.assertEqual(facts, f'value {ATTEMPT} {JOB_ID} {self.root}')
                self.assertEqual((self.directory / 'stderr.log').read_text(), 'oops\n')
                self.assertEqual(sorted(path.name for path in self.directory.iterdir()),
                                 ['guardian.json', 'payload-exit.json', 'spec.json', 'stderr.log', 'stdout.log'])
                self.assertEqual(anchor.members(process.pid, session=True), [])
                for name in (guardian.EVIDENCE, guardian.RECEIPT, 'stdout.log', 'stderr.log'):
                    (self.directory / name).unlink()

    def test_the_payload_learns_when_its_job_began_not_when_its_guardian_did(self):
        # The job script's shell leads the session; a slow start must count against the walltime.
        spec = self.spec('echo "$CMW_PBS_JOB_STARTED_AT"')
        env = {**os.environ, 'PYTHONPATH': os.pathsep.join(filter(None, sys.path)), 'PBS_JOBID': JOB_ID}
        shell = subprocess.Popen(['/bin/bash', '-c', 'sleep 1.5; "$@"; exit $?', 'job', sys.executable, '-B', '-P', '-m',
                                  'cmw.jobs.guardian', str(spec)], env=env, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, start_new_session=True)
        register_process(shell, role='guardian')
        self.addCleanup(self.stop, shell)
        began = psutil.Process(shell.pid).create_time()
        self.assertEqual(self.finish(shell), (0, ''))
        self.assertAlmostEqual(float((self.directory / 'stdout.log').read_text()), began, delta=.1)
        self.assertGreater(self.read(guardian.EVIDENCE)['recorded_at'] - began, 1.4)

    def test_termination_reaches_the_payload_group_once(self):
        # Only the guardian is signalled, so each TERM the payload counts was forwarded.
        body = f'''trap 'echo term >> {json.dumps(str(self.root / "terms"))}' TERM
touch {json.dumps(str(self.root / "ready"))}
for i in $(seq 200); do sleep .05; [[ -e {json.dumps(str(self.root / "stop"))} ]] && exit 9; done'''
        process = self.start(self.spec(body))
        wait_for((self.root / 'ready').exists, timeout=20, what='payload start')
        process.send_signal(signal.SIGTERM)
        wait_for((self.root / 'terms').exists, timeout=10, what='forwarded TERM')
        process.send_signal(signal.SIGTERM)
        with self.assertRaises(subprocess.TimeoutExpired):
            process.wait(timeout=4 * guardian.INTERVAL)
        (self.root / 'stop').touch()
        self.assertEqual(self.finish(process)[0], 9)
        self.assertEqual((self.root / 'terms').read_text(), 'term\n')
        self.assertEqual(self.read(guardian.RECEIPT)['exit_code'], 9)

    def test_the_probe_records_the_stop_that_ends_it(self):
        process = self.start(self.spec('', argv=['/bin/bash', str(runner_path('pbs/probe.sh'))]))
        output = self.directory / 'stdout.log'
        wait_for(lambda: output.exists() and 'cgroup=' in output.read_text(), timeout=20, what='probe facts')
        for pid in anchor.members(process.pid, session=True):  # As PBS: TERM to every process of the job's session.
            os.kill(pid, signal.SIGTERM)
        self.assertEqual(self.finish(process)[0], 128 + signal.SIGTERM)
        self.assertEqual(self.read(guardian.RECEIPT)['exit_code'], 128 + signal.SIGTERM)
        self.assertRegex(output.read_text().splitlines()[-1], r'^term_received_at=\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$')

    def test_release_waits_for_the_payloads_descendants(self):
        body = f'(until [[ -e {json.dumps(str(self.root / "stop"))} ]]; do sleep .05; done) & exit 0'
        process = self.start(self.spec(body))
        wait_for((self.directory / guardian.RECEIPT).exists, timeout=20, what='payload receipt')
        with self.assertRaises(subprocess.TimeoutExpired):
            process.wait(timeout=4 * guardian.INTERVAL)
        (self.root / 'stop').touch()
        self.assertEqual(self.finish(process)[0], 0)

    def refused(self, spec, message, *, job_id=JOB_ID, **patches):
        """Run in this process, so that one step can be made to happen at an exact moment."""
        errors, handlers = io.StringIO(), {item: signal.getsignal(item) for item in (signal.SIGTERM, signal.SIGHUP)}
        try:
            with patch.dict(os.environ, {'PBS_JOBID': job_id}), patch.multiple('cmw.jobs.guardian', INTERVAL=guardian.INTERVAL, **patches), \
                    redirect_stderr(errors):
                self.assertEqual(guardian.main([str(spec)]), guardian.REFUSED)
        finally:
            for item, handler in handlers.items():
                signal.signal(item, handler)
        self.assertIn(message, errors.getvalue())

    def test_termination_before_go_starts_nothing(self):
        def write_then_terminate(*arguments, **options):
            write(*arguments, **options)
            os.kill(os.getpid(), signal.SIGTERM)
        write = guardian.atomic_write_bytes
        self.refused(self.spec('exit 0'), 'before its payload started', atomic_write_bytes=write_then_terminate)
        self.assertEqual((self.runs(), (self.directory / guardian.RECEIPT).exists()), (0, False))
        self.assertTrue((self.directory / guardian.EVIDENCE).exists())

    def test_one_submission_never_starts_its_payload_twice(self):
        spec = self.spec('exit 0')
        self.assertEqual(self.finish(self.start(spec))[0], 0)
        first = (self.directory / guardian.EVIDENCE).read_bytes()
        for job_id in (JOB_ID, '42.server1'):  # The same job rerun, and another job with this script.
            with self.subTest(job_id=job_id):
                self.refused(spec, 'already started', job_id=job_id)
        (self.directory / guardian.RECEIPT).unlink()
        # Two starts can pass the first look together; the exclusive creation still admits only one.
        blind = type('Blind', (), {'__getattr__': lambda self, name: getattr(os, name)})()
        blind.path = type('Path', (), {'lexists': staticmethod(lambda path: False)})
        self.refused(spec, 'won the start', os=blind)
        self.assertEqual((self.runs(), (self.directory / guardian.EVIDENCE).read_bytes()), (1, first))

    def test_unusable_specifications_start_nothing(self):
        good = json.loads(self.spec('exit 0').read_text())
        path = self.directory / guardian.SPEC
        cases = {'schema': 2, 'submission': 0, 'attempt_id': 'x', 'argv': [], 'cwd': 'relative', 'env': {'A': 1},
                 'directory': str(self.root)}
        for key, value in cases.items():
            with self.subTest(key=key):
                path.write_text(json.dumps({**good, key: value}))
                self.refused(path, 'launch specification')
        path.write_text(json.dumps(good))
        self.refused(path, 'PBS_JOBID', job_id='')
        self.refused(path, 'PBS_JOBID', job_id='1 2')
        path.chmod(0o666)
        self.refused(path, 'only its owner can write')
        path.rename(self.root / 'moved')
        path.symlink_to(self.root / 'moved')
        self.refused(path, 'unreadable')
        self.assertEqual((self.runs(), sorted(item.name for item in self.directory.iterdir())), (0, ['spec.json']))


class AnchorTests(unittest.TestCase):
    """`payload.sh` itself, as both the local worker and the guardian launch it."""

    def test_a_signal_racing_the_payloads_exit_keeps_its_real_code(self):
        for signum in (signal.SIGTERM, signal.SIGINT):
            for code in (0, 7):
                with self.subTest(signal=signum.name, code=code):
                    self.assertEqual(self.receipt_of_race(signum, code), code)

    def receipt_of_race(self, signum, code):
        """The receipt's exit code when the anchor sees ``signum`` and its payload's exit together."""
        with tempfile.TemporaryDirectory(prefix='cmw-anchor-') as temporary:
            root = Path(temporary).resolve()
            stdout, receipt = root / 'stdout.log', root / 'payload-exit.json'
            body = f"trap 'exit {code}' TERM; echo $$; while :; do sleep .05; done"
            leader = anchor.launch(receipt, str(stdout), str(root / 'stderr.log'), ['/bin/bash', '-c', body],
                                   import_path=os.pathsep.join(filter(None, sys.path)), cwd=root, env=dict(os.environ))
            register_process(leader, role='anchor')
            try:
                anchor.go(leader)
                payload = int(wait_for(lambda: stdout.exists() and stdout.read_text().strip(),
                                       timeout=20, what='payload start'))
                leader.send_signal(signal.SIGSTOP)
                wait_for(lambda: psutil.Process(leader.pid).status() == psutil.STATUS_STOPPED,
                         timeout=10, what='stopped anchor')
                os.kill(payload, signal.SIGTERM)
                wait_for(lambda: self.exited(payload), timeout=10, what='payload exit')
                leader.send_signal(signum)
                leader.send_signal(signal.SIGCONT)
                value, _ = wait_for(lambda: anchor.read_receipt(receipt), timeout=20, what='payload receipt')
                anchor.release(leader)
                self.assertEqual(leader.wait(timeout=10), 0)
                return value['exit_code']
            finally:
                if leader.poll() is None:
                    os.killpg(leader.pid, signal.SIGKILL)  # The unreaped anchor pins its own group.
                leader.communicate(timeout=10)

    def exited(self, pid):
        # macOS completes the stopped anchor's blocked waitpid, so the zombie may already be gone.
        try:
            return psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
        except psutil.NoSuchProcess:
            return True


if __name__ == '__main__':
    unittest.main()
