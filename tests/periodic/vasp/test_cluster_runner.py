"""The cluster VASP runner (#81 Phase 3) under its real guardian, with invented modules, MPI and VASP."""
from contextlib import redirect_stderr
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from cmw.jobs import anchor, guardian
from cmw.jobs.runner_assets import file_identity, runner_path
from cmw.periodic.vasp import cluster_run
from cmw.periodic.vasp.result_runner import _CLUSTER_KEYS, _KEYS, _parse_record, validate_cluster_argv, validate_runner_argv
from tests.cluster_site import CONVERGES, MODULES, WAITS, InventedSite
from tests.fixture_processes import register_process
from tests.waiting import wait_for

RANKS = 4


class ClusterRunnerCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='cmw-cluster-runner-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.directory, self.inputs, self.site_root = (self.root / name for name in ('pbs-1', 'inputs', 'site'))
        self.output = self.root / 'work' / 'run'
        for path in (self.directory, self.inputs, self.output.parent):
            path.mkdir(mode=0o700)
        self.invented = InventedSite(self.site_root)
        self.tool, self.behave = self.invented.tool, self.invented.behave
        self.write_outcar = self.invented.write_outcar
        self.nodes = self.root / 'nodes'
        self.nodes.write_text('node-a\nnode-a\nnode-b\nnode-b\n')
        for name, text in {'INCAR': 'NCORE = 2\nNSW = 5\nIBRION = 2\nISIF = 2\n', 'POSCAR': 'invented structure\n',
                           'KPOINTS': 'one point\n0\nGamma\n1 1 1\n0 0 0\n', 'POTCAR': 'invented, no potential data\n'}.items():
            (self.inputs / name).write_text(text)
        self.site = self.invented.document()

    def argv(self, **changes):
        values = {'input': self.inputs, 'output': self.output, 'binary': 'gam', 'ranks': RANKS, 'ncore': 2, 'kpar': 1,
                  'mpi_mode': 'pbs', 'restart': 'none', 'timeout': 600, 'stop_before': 0, 'abort_before': 0, **changes}
        options = [item for name, value in values.items() for item in ('--' + name.replace('_', '-'), str(value))]
        return [str(runner_path('pbs/run-vasp.sh')), *options, '--managed-foreground']

    def record(self):
        return _parse_record((self.output / cluster_run.RECORD).read_text(), _KEYS | _CLUSTER_KEYS)


class ClusterRunTests(ClusterRunnerCase):
    def start(self, **changes):
        """The job as PBS starts it: the guardian leads the session, and PBS supplies the node file."""
        spec = {'schema': 1, 'attempt_id': 'ab' * 16, 'submission': 1, 'directory': str(self.directory),
                'argv': self.argv(**changes), 'cwd': str(self.output.parent),
                'env': {'PYTHON_BIN': sys.executable, cluster_run.SITE: json.dumps(self.site)},
                'stdout': str(self.directory / 'stdout.log'), 'stderr': str(self.directory / 'stderr.log')}
        path = self.directory / guardian.SPEC
        path.write_text(json.dumps(spec))
        path.chmod(0o600)
        env = {**os.environ, 'PYTHONPATH': os.pathsep.join(filter(None, sys.path)), 'PBS_JOBID': '41.server1',
               'PBS_NODEFILE': str(self.nodes)}
        process = subprocess.Popen([sys.executable, '-B', '-P', '-m', 'cmw.jobs.guardian', str(path)], env=env,
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                   start_new_session=True)
        register_process(process, role='guardian')
        self.addCleanup(self.stop, process)
        return process

    def stop(self, process):
        for pid in anchor.members(process.pid, session=True):  # This fixture's own session only.
            os.kill(pid, signal.SIGKILL)
        process.communicate(timeout=10)

    def finish(self, process, code, timeout=40):
        _, errors = process.communicate(timeout=timeout)
        log = (self.directory / 'stderr.log').read_text()
        self.assertEqual((process.returncode, errors.decode()), (code, ''), log)
        self.assertEqual(json.loads((self.directory / guardian.RECEIPT).read_text())['exit_code'], code)
        self.assertEqual(anchor.members(process.pid, session=True), [])
        return log

    def run_job(self, code, **changes):
        return self.finish(self.start(**changes), code)

    def test_a_run_is_staged_launched_and_recorded(self):
        incar = (self.inputs / 'INCAR').read_bytes()
        # The timer would sleep for minutes; it must not hold the nodes once VASP has finished.
        self.run_job(0, stop_before=300, abort_before=120)
        values, _, staged = self.record()
        self.assertEqual(values['state'], ['STAGING', 'RUNNING', 'FINISHED'])
        expected = {'status': '0', 'launcher_status': '0', 'reason': 'completed', 'advance_stop': 'not reached',
                    'requested_version': '6.4.3', 'observed_version': '6.4.3', 'normal_footer': 'True',
                    'ranks_per_node': '2,2', 'modules': ':'.join(MODULES), 'launcher_version': 'Invented MPI 1.0',
                    'pbs_jobid': '41.server1', 'output_hashing': 'complete', 'filesystem_identity': 'statfs-v1',
                    'original_incar_sha256': hashlib.sha256(incar).hexdigest(),
                    'effective_incar_sha256': hashlib.sha256(incar).hexdigest()}
        self.assertEqual({key: values[key][0] for key in expected}, expected)
        self.assertEqual((self.output / 'INCAR').read_bytes(), incar)
        self.assertEqual({name: item['sha256'] for name, item in staged.items()},
                         {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in self.inputs.iterdir()})
        for name, line in zip(('CONTCAR', 'CHGCAR', 'WAVECAR'), values['output_file'], strict=True):
            payload = (self.output / name).read_bytes()
            self.assertEqual(line, f'{name}; bytes={len(payload)}; SHA256={hashlib.sha256(payload).hexdigest()}')
        self.assertNotIn('node-a', (self.output / cluster_run.RECORD).read_text())
        self.assertEqual((self.site_root / 'np').read_text(), f'{RANKS}\n')
        self.assertEqual((self.site_root / 'ulimit').read_text(), '-s unlimited\n')
        self.assertEqual((self.output / 'stdout.log').read_text(), f'running {RANKS} mpi-ranks\n')
        self.assertEqual((self.output / 'stderr.log').read_text(), 'a warning\n')
        seen = dict(line.partition('=')[::2] for line in (self.output / 'seen.env').read_text().splitlines())
        self.assertEqual((seen['OMP_NUM_THREADS'], seen['MKL_NUM_THREADS']), ('1', '1'))
        self.assertFalse({'PYTHONPATH', 'PYTHON_BIN', cluster_run.SITE} & set(seen))

    def test_a_vasp_error_and_an_unexpected_version_fail_the_job(self):
        self.behave('exit 7')
        self.run_job(7)
        values = self.record()[0]
        self.assertEqual((values['child_status'], values['reason'], values['launcher_status']),
                         (['NOT STARTED', '7'], ['child failure'], ['7']))
        self.assertNotIn('output_file', values)
        self.again()
        self.behave(CONVERGES)
        self.write_outcar('6.6.1')
        self.run_job(cluster_run.REFUSED)
        values = self.record()[0]
        self.assertEqual((values['status'], values['launcher_status']), (['0'], ['65']))
        self.assertIn('OUTCAR names VASP 6.6.1, not the enrolled 6.4.3', values['failure'])

    def again(self):
        for name in (guardian.EVIDENCE, guardian.RECEIPT, 'stdout.log', 'stderr.log'):
            (self.directory / name).unlink()
        shutil.rmtree(self.output)

    def test_an_unusable_environment_never_starts_vasp(self):
        cases = {'module system could not be initialized': lambda: self.site.update(module_init='/absent/init.sh'),
                 'could not be loaded': lambda: self.site.update(module_init=str(self.site_root / 'init.sh'),
                                                                 modules=[*MODULES, 'absent/1']),
                 'Module absent/1 is not loaded': lambda: self.tool('load-status', '0'),
                 'VASP misses a library: \tlibgone.so => not found': lambda: (
                     self.site.update(modules=MODULES), self.tool('ldd.txt', '\tlibgone.so => not found\n')),
                 'launcher absent was not found': lambda: self.site.update(launcher='absent')}
        for message, change in cases.items():
            with self.subTest(message):
                change()
                self.assertIn(message, self.run_job(66))
                values = self.record()[0]
                self.assertIn(message, values['failure'][0])
                self.assertEqual((values['state'][-1], values['child_status'], values['reason']),
                                 ('FINISHED', ['NOT STARTED'], ['refused before launch']))
                self.assertFalse((self.output / 'OUTCAR').exists())
                self.again()

    def test_a_relaxation_is_asked_to_stop_and_then_to_abort(self):
        self.behave(WAITS)
        self.run_job(0, timeout=600, stop_before=597, abort_before=594)
        values = self.record()[0]
        self.assertEqual([line.split('; ')[::2] for line in values['stop_request']],
                         [['LSTOP', 'written'], ['LABORT', 'written']])
        self.assertEqual((values['advance_stop'], values['output_hashing']), (['LABORT'], ['complete']))

    def test_a_single_point_is_aborted_at_once(self):
        (self.inputs / 'INCAR').write_text('NCORE = 2\nNSW = 0\n')
        self.behave(WAITS)
        self.run_job(0, binary='std', stop_before=597)
        self.assertEqual(self.record()[0]['advance_stop'], ['LABORT'])

    def test_the_end_of_the_job_is_recorded_without_another_python(self):
        self.behave('touch started; while :; do sleep .1; done')
        process = self.start(stop_before=300)
        wait_for((self.output / 'started').exists, timeout=30, what='VASP start')
        for pid in anchor.members(process.pid, session=True):  # As PBS: TERM to every process of the job's session.
            os.kill(pid, signal.SIGTERM)
        self.finish(process, 143, timeout=15)
        values = self.record()[0]
        self.assertEqual((values['state'], values['launcher_status']), (['STAGING', 'RUNNING', 'TERMINATED'], ['143']))
        self.assertNotIn('status', values)

    def test_refused_inputs_leave_no_run_directory(self):
        self.nodes.write_text('node-a\n' * 3)
        self.assertIn('PBS allocated 3 ranks, but this job was submitted with 4', self.run_job(cluster_run.REFUSED))
        self.assertFalse(self.output.exists())


class ClusterStepTests(ClusterRunnerCase):
    """The checks and time rules of the Python steps, called directly."""

    def environment(self):
        return {cluster_run.SITE: json.dumps(self.site), guardian.STARTED_AT: str(time.time()), 'PBS_JOBID': '1.s',
                'PBS_NODEFILE': str(self.nodes)}

    def test_everything_a_module_cannot_change_is_checked_before_staging(self):
        incar, points = self.inputs / 'INCAR', self.inputs / 'KPOINTS'
        good = {path: path.read_text() for path in (incar, points)}
        site = json.dumps(self.site)
        gam = self.site_root / 'vasp_gam'
        cases = {
            'NCORE in INCAR': (lambda: None, {'ncore': 4}), 'KPAR in INCAR': (lambda: incar.write_text('NCORE = 2\nKPAR = 2\n'), {}),
            'NPAR is not supported': (lambda: incar.write_text('NCORE = 2\nNPAR = 2\n'), {}),
            'only to a relaxation': (lambda: incar.write_text('NCORE = 2\nNSW = 0\n'), {'stop_before': 60, 'abort_before': 30}),
            'only the Gamma point': (lambda: points.write_text('mesh\n0\nGamma\n2 1 1\n0 0 0\n'), {}),
            'the Gamma point': (lambda: points.write_text('mesh\n0\nGamma\n1 1 1\n0.5 0 0\n'), {}),
            'has no gam binary': (lambda: self.site['binaries'].pop('gam'), {}),
            'differs from the enrolled': (lambda: self.site['binaries']['gam'].update(sha256='0' * 64), {}),
            'VASP version is unsupported': (lambda: self.site.update(version='5.4.4'), {}),
            'Unusable module names': (lambda: self.site.update(modules=['--flag']), {}),
            'Unusable module init': (lambda: self.site.update(module_init='/a b/init.sh'), {}),
            'site settings': (lambda: self.site.update(extra=1), {}),
        }
        self.assertTrue(gam.exists())
        for message, (change, options) in cases.items():
            with self.subTest(message):
                change()
                with self.assertRaisesRegex(ValueError, message):
                    cluster_run.stage(self.argv(**options), self.environment())
                self.assertFalse(self.output.exists())
                self.site = json.loads(site)
                for path, text in good.items():
                    path.write_text(text)
        without = self.environment()
        del without[guardian.STARTED_AT]
        with self.assertRaisesRegex(ValueError, 'start time is missing'):
            cluster_run.stage(self.argv(), without)
        # A mesh the gam binary cannot use is fine for std, and an existing run is never reused.
        points.write_text('mesh\n0\nGamma\n2 1 1\n0 0 0\n')
        plan = cluster_run.stage(self.argv(binary='std'), self.environment())
        self.assertEqual(plan['binary'], self.site['binaries']['std']['path'])
        with self.assertRaisesRegex(ValueError, 'already exists'):
            cluster_run.stage(self.argv(binary='std'), self.environment())

    def test_an_input_replaced_after_its_check_is_refused(self):
        def replace(path):  # Hashing the binary leaves time for this between the check and the copy.
            (self.inputs / 'INCAR').write_text('NCORE = 4\nNSW = 0\n')
            return file_identity(path)
        with patch.object(cluster_run, 'file_identity', replace), \
                self.assertRaisesRegex(ValueError, 'INCAR changed after it was checked'):
            cluster_run.stage(self.argv(), self.environment())
        self.assertEqual(self.record()[0]['state'], ['STAGING'])

    def test_restart_files_are_exact_copies_of_what_the_earlier_job_recorded(self):
        donor = self.root / 'earlier'
        donor.mkdir()
        contents = {'WAVECAR': b'waves' * 400_000, 'CHGCAR': b'density\n'}  # The first needs more than one read.
        recorded = {}
        for name, content in contents.items():
            (donor / name).write_bytes(content)
            recorded[name] = {'sha256': hashlib.sha256(content).hexdigest(), 'bytes': len(content)}
        (self.inputs / 'INCAR').write_text('NCORE = 2\nNSW = 0\nISTART = 1\nICHARG = 1\n')
        carry = self.argv(restart='both', restart_from=donor)

        def stage(files=recorded, argv=carry):
            shutil.rmtree(self.output, ignore_errors=True)
            return cluster_run.stage(argv, {**self.environment(), cluster_run.PARENT: json.dumps({'schema': 1, 'files': files})})
        stage()
        values, _, staged = self.record()
        self.assertEqual({name: (self.output / name).read_bytes() for name in contents}, contents)
        self.assertEqual({name: staged[name] for name in contents}, recorded)
        self.assertEqual((values['donor'], values['restart_requested'], values['state']), ([str(donor)], ['both'], ['STAGING', 'RUNNING']))
        for message, change in (('not the file', {'sha256': '0' * 64}), ('at most 7 bytes', {'bytes': 7}), ('not the file', {'bytes': 9})):
            with self.subTest(change), self.assertRaisesRegex(ValueError, message):
                stage({**recorded, 'CHGCAR': {**recorded['CHGCAR'], **change}})
            self.assertFalse((self.output / 'CHGCAR').exists())  # A copy that proves nothing takes no space.
            self.assertEqual(self.record()[0]['state'], ['STAGING'])
        for files in ({}, {'WAVECAR': recorded['WAVECAR']}, {**recorded, 'CHGCAR': {'bytes': 8}}):
            with self.subTest(files=sorted(files)), self.assertRaisesRegex(ValueError, 'malformed or incomplete'):
                stage(files)
            self.assertFalse(self.output.exists())
        (self.inputs / 'INCAR').write_text('NCORE = 2\nNSW = 0\nISTART = 0\nICHARG = 1\n')
        with self.assertRaisesRegex(ValueError, 'INCAR has ISTART = 0; with a carried WAVECAR'):
            stage()
        self.assertEqual({name: (donor / name).read_bytes() for name in contents}, contents)
        for changes in ({'restart': 'both'}, {'restart_from': donor}, {'restart': 'both', 'restart_from': 'relative'},
                        {'restart': 'all', 'restart_from': donor}):
            with self.subTest(changes), self.assertRaises(ValueError):
                validate_cluster_argv(self.argv(**changes))

    def test_the_command_form_is_explicit_and_separate_from_the_mac_runners(self):
        options, source, output = validate_cluster_argv(self.argv(ranks=128, ncore=16, kpar=2, stop_before=60, abort_before=30))
        self.assertEqual((options['--ranks'], options['--stop-before'], source, output), (128, 60, self.inputs, self.output))
        with self.assertRaises(ValueError):
            validate_runner_argv(self.argv())
        for changes in ({'mpi_mode': 'native'}, {'binary': 'ncl'}, {'restart': 'wavecar'}, {'ranks': 0}, {'ncore': 3},
                        {'kpar': 3}, {'stop_before': 600}, {'abort_before': 5}, {'stop_before': 60, 'abort_before': 60},
                        {'timeout': 60.5}, {'input': 'relative'}):
            with self.subTest(changes), self.assertRaises(ValueError):
                validate_cluster_argv(self.argv(**changes))
        for argv in (self.argv()[:-1], [*self.argv(), '--dry-run'], [*self.argv(), '--ranks', '4']):
            with self.subTest(argv[-2:]), self.assertRaises(ValueError):
                validate_cluster_argv(argv)

    def test_a_stop_request_never_replaces_another_ones(self):
        self.output.mkdir()
        stopcar, now = self.output / 'STOPCAR', time.time()
        outcomes = lambda: [line.split('; ')[-1] for line in self.record()[0].get('stop_request', ())]
        stopcar.write_text('LSTOP = .TRUE. ! by hand\n')
        cluster_run.timer(self.output, 'LSTOP', now, now)  # Someone was first, so neither request is made.
        self.assertEqual((stopcar.read_text(), outcomes()), ('LSTOP = .TRUE. ! by hand\n', [cluster_run.FOREIGN]))
        stopcar.unlink()
        cluster_run.timer(self.output, 'LSTOP', now, 0)
        self.assertEqual(stopcar.read_text(), 'LSTOP = .TRUE.\n')
        stopcar.unlink()
        real = cluster_run._request

        def request(output, tag, own):
            if tag == 'LABORT':
                stopcar.unlink()  # As VASP can, once it is ending.
            return real(output, tag, own)
        with patch.object(cluster_run, '_request', request):
            cluster_run.timer(self.output, 'LSTOP', now, now)
        self.assertFalse(stopcar.exists())
        self.assertEqual(outcomes()[1:], ['written', 'written', 'not made, the first request is gone'])
        with patch.object(cluster_run, 'atomic_write_bytes', side_effect=OSError(28, 'No space left on device')):
            cluster_run.timer(self.output, 'LSTOP', now, now)
        self.assertEqual(outcomes()[4:], ['failed: No space left on device'] * 2)

    def test_hashing_stops_before_the_walltime(self):
        self.output.mkdir()
        (self.output / 'CONTCAR').write_text('x')
        (self.output / 'WAVECAR').write_text('y')
        (self.output / 'CHGCAR').touch()  # Empty: VASP wrote no density.
        self.assertIn('skipped', cluster_run._hash_outputs(self.output, time.time() + cluster_run.RESERVED_SECONDS - 1))
        self.assertFalse((self.output / cluster_run.RECORD).exists())
        clock = iter([0, 0, 1000])  # Before the first file, after it, and after the second.
        with patch.object(cluster_run.time, 'time', lambda: next(clock)):
            self.assertEqual(cluster_run._hash_outputs(self.output, 500),
                             'stopped at WAVECAR, too little time left before the walltime')
        self.assertEqual([line.split(';')[0] for line in self.record()[0]['output_file']], ['CONTCAR'])

    def test_a_step_reports_a_refusal_as_one_line(self):
        errors = io.StringIO()
        with redirect_stderr(errors):
            self.assertEqual(cluster_run.main(['stage', *self.argv(ranks=0)]), cluster_run.REFUSED)
        self.assertEqual(errors.getvalue(), 'cmw-vasp stage: Invalid runner parallel count\n')


if __name__ == '__main__':
    unittest.main()
