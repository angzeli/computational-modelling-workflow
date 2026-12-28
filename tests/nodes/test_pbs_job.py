"""The generated PBS job script, launch specification and submission directories (#81 S10, S11)."""
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest

from cmw.jobs import guardian
from cmw.nodes import pbs_job

RESOURCES = {'cpus': 8, 'memory_gib': 1.5, 'mpi_ranks': 4, 'threads_per_rank': 2, 'walltime_seconds': 90061}


class PBSJobTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='cmw-pbs-job-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.job = {'attempt_id': '0123abcd' * 4, 'attempt_directory': str(self.root / 'attempts' / ('0123abcd' * 4)),
                    'resources': RESOURCES, 'argv': ['/opt/run; rm -rf "$HOME"', "it's"], 'cwd': str(self.root),
                    'env': {'KEY': '$(value)'}, 'name': 'Name\n#PBS -q other'}

    def test_script_has_every_directive_and_no_user_text(self):
        number, directory = pbs_job.prepare(self.job, 1, python='/opt/py thon/bin/python3', import_path="/opt/it's/src")
        self.assertEqual((number, directory), (1, self.root / 'attempts' / self.job['attempt_id'] / 'pbs-1'))
        text = (directory / 'job.sh').read_text()
        self.assertEqual([line for line in text.splitlines() if line.startswith('#PBS')], [
            '#PBS -N cmw-0123abcd-1', '#PBS -S /bin/bash', '#PBS -r n', '#PBS -m n',
            f'#PBS -o {directory}/pbs.out', f'#PBS -e {directory}/pbs.err',
            '#PBS -l select=1:ncpus=8:mpiprocs=4:ompthreads=2:mem=1536mb', '#PBS -l walltime=25:01:01'])
        for private in ('rm -rf', 'KEY', 'Name', "it's\"", '#PBS -q'):
            self.assertNotIn(private, text)
        self.assertEqual(subprocess.run(['/bin/bash', '-n', directory / 'job.sh'], capture_output=True).stderr, b'')
        # The quoted runtime survives the shell exactly.
        echo = text.replace('exec /usr/bin/env', "exec /usr/bin/printf '%s\\n'")
        shown = subprocess.run(['/bin/bash', '-c', echo], capture_output=True, text=True).stdout.splitlines()
        self.assertEqual(shown, ['-u', 'PYTHONHOME', "PYTHONPATH=/opt/it's/src", '/opt/py thon/bin/python3', '-B', '-P',
                                 '-m', 'cmw.jobs.guardian', f'{directory}/spec.json'])
        spec = guardian.read_spec(directory / 'spec.json')
        self.assertEqual((spec['argv'], spec['env'], spec['submission']), (self.job['argv'], self.job['env'], 1))
        self.assertEqual({stat.S_IMODE(path.stat().st_mode) for path in (directory, *directory.iterdir())}, {0o700, 0o600})

    def test_several_nodes_share_the_totals_equally_on_separate_hosts(self):
        text = lambda **changes: pbs_job.script_text('cmw-0123abcd-1', '/a/pbs-1', {**RESOURCES, **changes},
                                                     python='/py', import_path='/src')
        self.assertEqual(text(nodes=1), text())
        self.assertEqual([line for line in text(nodes=2).splitlines() if line.startswith('#PBS -l')], [
            '#PBS -l select=2:ncpus=4:mpiprocs=2:ompthreads=2:mem=768mb', '#PBS -l place=scatter',
            '#PBS -l walltime=25:01:01'])
        for name, changes in {'cpus': {'cpus': 9, 'nodes': 2}, 'ranks': {'mpi_ranks': 3, 'nodes': 2},
                              'memory': {'memory_gib': 1, 'nodes': 3, 'cpus': 9, 'mpi_ranks': 3},
                              'zero': {'nodes': 0}, 'fraction': {'nodes': 1.5}, 'bool': {'nodes': True}}.items():
            with self.subTest(name), self.assertRaises(ValueError):
                text(**changes)

    def test_submission_numbers_are_never_reused(self):
        first = pbs_job.prepare(self.job, 1)[1]
        self.assertEqual(pbs_job.prepare(self.job, 1)[0], 2)  # Left by a release that did not commit.
        self.assertEqual(pbs_job.prepare(self.job, 7)[0], 7)
        pbs_job.discard(first)
        self.assertFalse(first.exists())
        with self.assertRaisesRegex(ValueError, 'submission numbers'):
            pbs_job.prepare(self.job, 100)
        self.assertEqual(len(pbs_job.job_name(self.job['attempt_id'], 99)), 15)

    def test_values_that_cannot_be_rendered_exactly_are_refused(self):
        render = lambda directory='/a/pbs-1', python='/py', **changes: pbs_job.script_text(
            'cmw-0123abcd-1', directory, {**RESOURCES, **changes}, python=python, import_path='/src')
        render()
        for name, call in {'cpus': lambda: render(cpus=1.5), 'bool': lambda: render(cpus=True),
                           'memory': lambda: render(memory_gib=.1), 'walltime': lambda: render(walltime_seconds=0),
                           'space': lambda: render('/a b/pbs-1'), 'newline': lambda: render('/a/pbs-1\n#PBS -q x'),
                           'python': lambda: render(python='/py\nrm')}.items():
            with self.subTest(name), self.assertRaises(ValueError):
                call()
        self.assertEqual([pbs_job.walltime_seconds(text) for text in ('00:01:05', '1:00:00', '59', 'x', None, '1:2:3:4')],
                         [65, 3600, 59, None, None, None])

    def test_unsafe_attempt_directories_are_refused(self):
        attempts = self.root / 'attempts'
        attempts.mkdir(mode=0o755)
        with self.assertRaisesRegex(ValueError, 'private directory'):
            pbs_job.prepare(self.job, 1)
        attempts.rmdir()
        (self.root / 'elsewhere').mkdir(mode=0o700)
        attempts.symlink_to(self.root / 'elsewhere')
        with self.assertRaisesRegex(ValueError, 'private directory'):
            pbs_job.prepare(self.job, 1)
        self.assertEqual(list((self.root / 'elsewhere').iterdir()), [])


if __name__ == '__main__':
    unittest.main()
