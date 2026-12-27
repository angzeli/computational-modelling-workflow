"""A commit qualifies only when one main run really passed every full-tier job."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / 'scripts/ci' / (name + '.py'))
    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    return module


planner, ci = load('plan'), load('qualification')
POLICY = json.loads(planner.POLICY.read_text())
MAC, UBUNTU = 'Tests / macos-15 / Python 3.14', 'Full ownership matrix / ubuntu-24.04 / Python 3.11'
SHA = 'a' * 40


def job(name, conclusion='success', *, status='completed', runner=7, steps=9):
    return {'name': name, 'status': status, 'conclusion': conclusion,
            'runner_id': runner, 'steps': [{}] * steps}


def jobs(**changes):
    """A green full run, with the named jobs replaced (None removes one)."""
    replaced = {MAC: changes.get('mac', job(MAC)), UBUNTU: changes.get('ubuntu', job(UBUNTU))}
    return [found for name in ci.FULL_RUN_JOBS if (found := replaced.get(name, job(name)))]


STARVED = job(MAC, 'cancelled', runner=0, steps=0)
SKIPPED_RUN = [job(ci.FULL_RUN_JOBS[0])] + [job(n, 'skipped', runner=0, steps=0) for n in ci.FULL_RUN_JOBS[1:]]


class VerdictTests(unittest.TestCase):
    def test_all_full_run_jobs_must_pass(self):
        self.assertEqual(ci.run_verdict(jobs())[0], 'QUALIFIED')
        self.assertEqual(ci.run_verdict(jobs(mac=None))[0], 'NOT_RUN')
        self.assertEqual(ci.run_verdict([])[0], 'NOT_RUN')

    def test_unassigned_runner_is_not_a_failure(self):
        verdict, each = ci.run_verdict(jobs(mac=STARVED))
        self.assertEqual((verdict, each[MAC]), ('NO_RUNNER', 'NO_RUNNER'))

    def test_time_limit_is_a_failure_even_beside_an_unassigned_runner(self):
        timed_out = job(UBUNTU, 'cancelled')
        self.assertEqual(ci.run_verdict(jobs(ubuntu=timed_out))[0], 'FAILED')
        self.assertEqual(ci.run_verdict(jobs(ubuntu=timed_out, mac=STARVED))[0], 'FAILED')

    def test_failed_pending_and_unlisted_jobs_prevent_qualification(self):
        self.assertEqual(ci.run_verdict(jobs(mac=job(MAC, 'failure')))[0], 'FAILED')
        self.assertEqual(ci.run_verdict(jobs(mac=job(MAC, None, status='queued', runner=0, steps=0)))[0], 'PENDING')
        self.assertEqual(ci.run_verdict(jobs() + [job('New job', 'failure')])[0], 'FAILED')

    def test_skipped_nightly_is_never_evidence(self):
        self.assertEqual(ci.run_verdict(SKIPPED_RUN)[0], 'NOT_RUN')
        self.assertEqual(ci.commit_verdict(['NOT_RUN', 'NOT_RUN']), 'NOT_RUN')

    def test_one_green_run_qualifies_and_partial_runs_are_not_combined(self):
        self.assertEqual(ci.commit_verdict(['NO_RUNNER', 'QUALIFIED']), 'QUALIFIED')
        self.assertEqual(ci.commit_verdict(['NO_RUNNER', 'FAILED']), 'FAILED')
        self.assertEqual(ci.commit_verdict(['NO_RUNNER', 'NO_RUNNER']), 'NO_RUNNER')
        self.assertEqual(ci.commit_verdict([]), 'NOT_RUN')


class LookupTests(unittest.TestCase):
    def invoke(self, runs, *argv):
        """runs: (event, conclusion, jobs), newest first as the API returns them."""
        listed = [{'id': n, 'event': event, 'conclusion': conclusion, 'created_at': 'T', 'html_url': f'run/{n}'}
                  for n, (event, conclusion, _) in enumerate(runs)]

        def api(path, key):
            if path.startswith('workflows/'):
                self.assertIn(f'head_sha={SHA}&branch=main', path)
                return listed
            return runs[int(path.split('/')[1])][2]
        text = io.StringIO()
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stdout(text), \
                contextlib.redirect_stderr(text), mock.patch.object(ci, 'api', side_effect=api), \
                mock.patch.dict(os.environ, {'GITHUB_OUTPUT': str(Path(directory) / 'output')}), \
                mock.patch('sys.argv', ['qualification.py', *argv]):
            code = ci.main()
            output = Path(directory, 'output')
            return code, text.getvalue(), output.read_text() if output.exists() else ''

    def test_nightly_skips_only_after_a_real_green_full_run(self):
        green, starved = ('push', 'success', jobs()), ('push', 'failure', jobs(mac=STARVED))
        skipped = ('schedule', 'success', SKIPPED_RUN)
        for runs, expected in (([green], 'true'), ([skipped, green], 'true'), ([starved], 'false'),
                               ([skipped, starved], 'false'), ([], 'false'),
                               ([('pull_request', 'success', jobs())], 'false')):
            with self.subTest(runs=[run[:2] for run in runs]):
                code, _, output = self.invoke(runs, '--nightly', SHA)
                self.assertEqual((code, output), (0, f'qualified={expected}\n'))

    def test_qualifying_run_on_a_later_page_is_found(self):
        def entry(number, event):
            return {'id': number, 'event': event, 'conclusion': 'success', 'created_at': 'T', 'html_url': f'run/{number}'}
        pages = [{'workflow_runs': [entry(n, 'schedule') for n in range(100)]},
                 {'workflow_runs': [entry(100, 'push')]}]

        def run(command, **_):
            self.assertEqual(command[:4], ['gh', 'api', '--paginate', '--slurp'])
            if '/workflows/' in command[4]:
                return mock.Mock(stdout=json.dumps(pages))
            found = jobs() if '/runs/100/' in command[4] else SKIPPED_RUN
            return mock.Mock(stdout=json.dumps([{'jobs': found}]))
        with mock.patch.object(ci.subprocess, 'run', side_effect=run):
            runs = ci.main_runs(SHA)
            self.assertEqual(len(runs), 101)
            self.assertEqual([r['id'] for r in runs if ci.run_verdict(ci.run_jobs(r))[0] == 'QUALIFIED'], [100])

    def test_nightly_runs_in_full_when_the_lookup_fails(self):
        for error in (OSError(), subprocess.TimeoutExpired('gh', 20), subprocess.CalledProcessError(1, 'gh'),
                      json.JSONDecodeError('x', '', 0), KeyError('workflow_runs')):
            with self.subTest(error=type(error).__name__), mock.patch.object(ci, 'main_runs', side_effect=error):
                code, text, output = self.invoke([], '--nightly', SHA)
                self.assertEqual((code, output), (0, 'qualified=false\n'))
                self.assertIn('::warning', text)

    def test_report_names_the_affected_jobs_and_exit_codes(self):
        with mock.patch.object(ci.subprocess, 'run', return_value=mock.Mock(stdout=SHA + '\n')):
            for run, code, word in ((jobs(), 0, 'QUALIFIED'), (jobs(mac=job(MAC, 'failure')), 1, 'FAILED'),
                                    (jobs(mac=STARVED), 75, 'NO_RUNNER'), (SKIPPED_RUN, 75, 'NOT_RUN')):
                with self.subTest(word=word):
                    actual, text, output = self.invoke([('push', 'x', run)], 'abc')
                    self.assertEqual((actual, output), (code, ''))
                    self.assertTrue(text.startswith(f'{word} {SHA}'))
                    self.assertEqual(MAC in text, word in {'FAILED', 'NO_RUNNER'})


class WiringTests(unittest.TestCase):
    def test_only_a_qualified_nightly_is_skipped(self):
        def select(event, qualified):
            return planner.plan(event, {}, [], POLICY, already_qualified=qualified)
        nightly = select('schedule', True)
        self.assertFalse(nightly['active'])
        for key in ('suites', 'sweep', 'artifacts'):
            self.assertEqual(nightly[key], [])
            self.assertEqual(select('schedule', False)[key], select('push', True)[key])
            self.assertTrue(select('push', True)[key])
        labelled = {'action': 'synchronize', 'pull_request': {'draft': True, 'labels': [{'name': 'ci:full'}]}}
        self.assertTrue(planner.plan('pull_request', labelled, [], POLICY, already_qualified=True)['full'])

    def test_job_list_and_steps_match_the_workflow(self):
        import yaml
        workflow = yaml.load((ROOT / '.github/workflows' / ci.WORKFLOW).read_text(), Loader=yaml.BaseLoader)
        selected = planner.plan('schedule', {}, [], POLICY)
        matrices = {'tests': 'suites', 'ownership-sweep': 'sweep', 'artifacts': 'artifacts'}
        names = []
        for key, value in workflow['jobs'].items():
            for row in selected[matrices[key]] if key in matrices else [{}]:
                name = value['name']
                for field, text in row.items():
                    name = name.replace('${{ matrix.' + field + ' }}', text)
                names.append(name)
        self.assertCountEqual(names, ci.FULL_RUN_JOBS)
        plan = workflow['jobs']['plan']
        self.assertEqual(plan['permissions'], {'contents': 'read', 'actions': 'read'})
        lookup = next(step for step in plan['steps'] if step.get('id') == 'earlier')
        self.assertEqual(lookup['if'], "github.event_name == 'schedule'")
        select = next(step for step in plan['steps'] if step.get('id') == 'plan')
        self.assertEqual(select['env']['CMW_ALREADY_QUALIFIED'], '${{ steps.earlier.outputs.qualified }}')


if __name__ == '__main__':
    unittest.main()
