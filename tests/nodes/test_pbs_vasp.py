"""The cluster VASP profile (#81 S16): enrollment, checks before upload and at registration, and one run on the fake PBS."""
from copy import deepcopy
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from cmw.jobs import guardian
from cmw.jobs.input_sources import resolve_vasp_input, staged_identities
from cmw.jobs.runner_assets import runner_path
from cmw.nodes import client
from cmw.nodes.codec import decode_typed
from cmw.nodes.identity import check_node, load_node
from cmw.nodes.protocol import NodeError, validate_envelope
from cmw.nodes.scheduler import SchedulerBackend
from cmw.nodes.transfer import prepare_local_bundle
from cmw.periodic.vasp import cluster_run
from cmw.periodic.vasp.result_runner import _CLUSTER_KEYS, _KEYS, _parse_record
from cmw.progress.models import HistoryPage, ProgressSnapshot
from cmw.progress.reader import READ_BUDGET
from tests.cluster_site import CONVERGES, MODULES, WAITS, InventedSite
from tests.nodes.test_pbs_jobs import PBSJobsCase
from tests.nodes.test_scheduler import SubmittingNodeCase
from tests.periodic.vasp.result_fixtures import native_texts
from tests.periodic.vasp.test_inputs import bundle
from tests.waiting import wait_for

INCAR = 'NSW = 5\nIBRION = 2\nISIF = 2\nENCUT = 400\nEDIFF = 1e-6\nNCORE = 2\nKPAR = 1\n'
GAMMA, MESH = b'point\n0\nGamma\n1 1 1\n0 0 0\n', b'mesh\n0\nGamma\n2 2 1\n0 0 0\n'


def add_vasp_profile(case, **changes):
    """Enroll the node of ``case`` with an invented site beside its probe."""
    case.site = InventedSite(case.root / 'site')
    case.runner = str(runner_path('pbs/run-vasp.sh'))
    case.spec['profiles']['vasp'] = {'engine': 'VASP', 'runner': case.runner, 'max_cpus': 16, 'max_nodes': 2,
                                     'chunk': {'cpu_kind': 'invented'}, **case.site.values(), **changes}


class VaspProfileTests(SubmittingNodeCase):
    def setUp(self):
        super().setUp()
        add_vasp_profile(self)

    def test_the_profile_pins_the_runner_the_module_init_file_and_the_binaries(self):
        config = self.enroll()
        self.assertEqual(load_node(self.config_root), config)
        self.assertTrue(check_node(config, **self.checked)['ready'])
        profile = config['profiles']['vasp']
        self.assertEqual((profile['max_cpus'], profile['max_ranks'], profile['max_nodes'], profile['chunk']),
                         (16, 16, 2, {'cpu_kind': 'invented'}))
        self.assertEqual(profile['vasp'], self.site.values())
        self.assertEqual({Path(item['path']).name for item in profile['dependencies']},
                         {'run-vasp.sh', 'runtime_python.sh', 'init.sh', 'vasp_std', 'vasp_gam'})
        for item in profile['dependencies']:
            self.assertEqual(item['identity'][0], os.statvfs(item['path']).f_fsid)
        self.site.tool('vasp_gam', '#!/bin/bash\nexit 1\n')  # A rebuilt binary is another one.
        refused = check_node(config, **self.checked)
        self.assertEqual((refused['ready'], refused['profiles']['vasp']['ready'], refused['profiles']['probe']['ready']),
                         (False, False, True))

    def test_unusable_profiles_are_refused_before_any_state(self):
        good, values = self.spec['profiles']['vasp'], self.site.values()
        plain = self.site.root / 'plain'
        plain.write_text('not executable\n')
        changes = {'another runner': {'runner': self.probe}, 'no version': {'version': None}, 'old version': {'version': '5.4.4'},
                   'no modules': {'modules': []}, 'option as module': {'modules': ['--force']},
                   'launcher path': {'launcher': '/usr/bin/mpirun'}, 'absent init': {'module_init': '/absent/init.sh'},
                   'no init': {'module_init': None},
                   'no binaries': {'binaries': {}}, 'other binary': {'binaries': {'ncl': values['binaries']['std']}},
                   'plain binary': {'binaries': {'std': str(plain)}}, 'ranks over cpus': {'max_ranks': 17},
                   'nodes over ranks': {'max_ranks': 1}, 'no nodes': {'max_nodes': 0}, 'boolean cpus': {'max_cpus': True},
                   'reserved chunk': {'chunk': {'ncpus': '4'}}, 'chunk syntax': {'chunk': {'cpu_kind': 'a:mem=1gb'}},
                   'unknown field': {'queue': 'fast'}}
        for name, change in changes.items():
            self.spec['profiles']['vasp'] = {**good, **change}
            with self.subTest(name), self.assertRaises((ValueError, OSError)):
                self.enroll()
        for name in ('version', 'module_init', 'modules', 'launcher', 'binaries'):
            self.spec['profiles']['vasp'] = {key: value for key, value in good.items() if key != name}
            with self.subTest(missing=name), self.assertRaises(ValueError):
                self.enroll()
        self.assertFalse(self.config_root.exists() or self.state.exists())

    def test_a_changed_pinned_record_is_refused(self):
        config = self.enroll()
        mutations = {'site value': lambda value: value['vasp'].update(modules=['a b']),
                     'unpinned binary': lambda value: value['vasp']['binaries'].update(std='/bin/ls'),
                     'missing site': lambda value: value.pop('vasp'), 'nodes': lambda value: value.update(max_nodes=17),
                     'chunk': lambda value: value.update(chunk={'mem': '1gb'})}
        for name, mutate in mutations.items():
            changed = deepcopy(config)
            mutate(changed['profiles']['vasp'])
            with self.subTest(name), self.assertRaises(ValueError):
                check_node(changed, **self.checked)
        changed = deepcopy(config)
        changed['profiles']['probe'].update(vasp=config['profiles']['vasp']['vasp'])
        with self.assertRaises(ValueError):
            check_node(changed, **self.checked)


class VaspJobsCase(PBSJobsCase):
    def enroll(self, spec=None, root=None):
        if 'vasp' not in self.spec['profiles']:
            add_vasp_profile(self)
        return super().enroll(spec, root)

    def selections(self, **files):
        files = {**bundle(INCAR), 'KPOINTS': GAMMA, **files}
        source = self.root / f'inputs-{uuid4().hex[:8]}'
        source.mkdir()
        for name, content in files.items():
            (source / name).write_bytes(content if isinstance(content, bytes) else content.encode())
        return [{'source': str(source / name), 'path': 'inputs/' + name, 'role': 'potcar' if name == 'POTCAR' else 'input'}
                for name in files]

    def vasp_request(self, manifest=None, vasp=None, **resources):
        spec = self.request(manifest, profile='vasp', engine='VASP', name='invented relaxation',
                            vasp={'binary': 'gam', 'ncore': 2, 'kpar': 1, 'stop_before': 0, **(vasp or {})})
        spec['resources'] = {'cpus': 4, 'mpi_ranks': 4, 'memory_gib': 1, 'walltime_seconds': 600, **resources}
        return spec

    def staged(self, selections=None, **changes):
        """A request whose verified bundle is already published on the node."""
        prepared = prepare_local_bundle(self.root / f'spool-{uuid4().hex[:8]}', selections or self.selections(),
                                        node_id=self.config['node_id'], queue_id=self.queue_id, potcar_authorized=True)
        spec = self.vasp_request(prepared['manifest'], **changes)
        self.publish(spec, prepared['spool'])
        return spec

    def register(self, spec):
        return self.mutate('submit', {'spec': spec}, spec['request_id'])['job']


class VaspSubmissionTests(VaspJobsCase):
    def test_the_preview_shows_the_exact_command_and_request(self):
        spec = self.staged(vasp={'stop_before': 120, 'abort_before': 60}, cpus=8, nodes=2)
        plan = self.backend.call('submit.preview', {'spec': spec})['result']
        self.assertEqual(plan['scheduler_request'], 'select=2:ncpus=4:mpiprocs=2:ompthreads=1:mem=512mb:cpu_kind=invented, '
                                                    'place=scatter, walltime 00:10:00')
        self.assertEqual(plan['argv'], [self.runner, '--input', plan['input_bundle'] + '/inputs', '--output', plan['native_output'],
            '--binary', 'gam', '--ranks', '4', '--ncore', '2', '--kpar', '1', '--mpi-mode', 'pbs', '--restart', 'none',
            '--timeout', '600', '--stop-before', '120', '--abort-before', '60', '--managed-foreground'])
        self.assertRegex(plan['free_space'], r'^(LOW SPACE )?home: [0-9.]+ [GT]iB free ')
        self.assertFalse(Path(plan['cwd']).exists())

    def test_settings_the_runner_would_refuse_are_refused_at_preview(self):
        cases = {'over the CPUs': {'cpus': 17}, 'over the nodes': {'cpus': 6, 'mpi_ranks': 3, 'nodes': 3},
                 'two threads': {'cpus': 8, 'threads_per_rank': 2}, 'no walltime left': {'vasp': {'stop_before': 600}},
                 'abort before stop': {'vasp': {'stop_before': 60, 'abort_before': 90}},
                 'fractional stop': {'vasp': {'stop_before': 1.5}}, 'uneven ranks': {'mpi_ranks': 3, 'cpus': 3},
                 'unknown binary': {'vasp': {'binary': 'ncl'}}, 'Mac setting': {'vasp': {'mpi_mode': 'native'}},
                 'own timeout': {'vasp': {'timeout': 60}}}
        manifest = self.staged()['manifest']
        for name, changes in cases.items():
            with self.subTest(name):
                spec = self.vasp_request(manifest, **changes)
                self.refused(lambda: self.backend.call('submit.preview', {'spec': spec}), 'INVALID_SUBMISSION')
        # The probe's profile does not run VASP, and the VASP profile runs nothing else.
        for changes in ({'profile': 'probe'}, {'engine': 'Probe', 'vasp': None}):
            spec = {key: value for key, value in {**self.vasp_request(manifest), **changes}.items() if value is not None}
            self.refused(lambda: self.backend.call('submit.preview', {'spec': spec}), 'INVALID_SUBMISSION')

    def unusable(self):
        """Inputs that are refused on the Mac and, for whoever skips that, on the node."""
        return {'NCORE in INCAR differs': (self.selections(INCAR=INCAR.replace('NCORE = 2', 'NCORE = 1')), {}),
                'Equivalent NCORE = 2': (self.selections(INCAR=INCAR.replace('NCORE = 2', 'NPAR = 2')), {}),
                'only the Gamma point': (self.selections(KPOINTS=MESH), {}),
                'applies only to a relaxation': (self.selections(INCAR='NSW = 0\nIBRION = -1\nENCUT = 400\nNCORE = 2\n'),
                                                 {'vasp': {'stop_before': 60, 'abort_before': 30}}),
                'restart': (self.selections(INCAR=INCAR + 'ISTART = 1\n'), {})}

    def test_unusable_inputs_never_leave_the_mac(self):
        frontend = SimpleNamespace(node_id=self.config['node_id'], queue_id=self.queue_id)
        root = self.root / 'frontend'
        for message, (selections, changes) in self.unusable().items():
            spec = {key: value for key, value in self.vasp_request(**changes).items() if key != 'manifest'}
            spec.update(files=selections, potcar_authorized=True)
            for step in (client.check, lambda *arguments: client.prepare_submission(*arguments, root=root)):
                with self.subTest(message), self.assertRaisesRegex(NodeError, message):
                    step(frontend, spec)
        self.assertEqual(list((root / 'requests').iterdir()), [])
        cell = INCAR.replace('ISIF = 2', 'ISIF = 3')  # A bulk run may relax its cell as well.
        spec.update(files=self.selections(KPOINTS=MESH, INCAR=cell), vasp={'binary': 'std', 'ncore': 2, 'kpar': 1, 'stop_before': 0})
        record, spool = client.prepare_submission(frontend, spec, root=root)
        self.assertEqual((record['spec']['vasp']['binary'], len(list(spool.glob('*.bin')))), ('std', 4))

    def test_the_node_repeats_the_checks_on_the_published_files(self):
        for message, (selections, changes) in self.unusable().items():
            with self.subTest(message):
                spec = self.staged(selections, **changes)
                refusal = self.refused(lambda: self.register(spec), 'INVALID_SUBMISSION')
                self.assertRegex(refusal, message if message != 'restart' else 'four-file checker')
        self.assertEqual(self.backend.call('status')['result']['job_count'], 0)

    def test_registration_freezes_the_site_and_the_prepared_structure(self):
        job = self.register(self.staged())
        self.assertEqual((job['status'], job['engine'], self.cluster.jobs()), ('Hold', 'VASP', {}))
        self.assertEqual(job['env'], {'PYTHON_BIN': sys.executable, cluster_run.SITE: json.dumps(self.site.document(), sort_keys=True)})
        binding = job['progress_sources']['vasp_input']
        structure = Path(job['argv'][2]) / 'POSCAR'
        info = structure.stat()
        self.assertEqual((binding['issue'], binding['identity'], binding['source_stat']),
                         (None, 'statfs-v1', [os.statvfs(structure).f_fsid, info.st_ino, info.st_size, info.st_mtime_ns]))
        self.assertEqual(binding['parent_identity'], [os.statvfs(job['cwd']).f_fsid, os.stat(job['cwd']).st_ino])
        self.assertIn('No such file or directory', resolve_vasp_input(job, 'VASP')[1][0])  # Nothing has staged it yet.

    def test_a_changed_binary_blocks_the_release(self):
        target = self.target(self.register(self.staged()))
        self.assertTrue(self.terms('release', target)['ready'])
        self.site.tool('vasp_gam', '#!/bin/bash\nexit 1\n')
        terms = self.terms('release', target)
        self.assertEqual((terms['ready'], self.cluster.jobs()), (False, {}))
        self.assertIn('Pinned runner/dependency identity changed', terms['reasons'][0])


class VaspRunTests(VaspJobsCase):
    def test_a_released_job_runs_vasp_on_two_nodes_and_ends_done(self):
        self.site.behave(WAITS)
        spec = self.staged(vasp={'stop_before': 597, 'abort_before': 594}, nodes=2)
        job = self.register(spec)
        target = self.target(job)
        terms = self.terms('release', target)
        request = self.backend.call('submit.preview', {'spec': spec})['result']['scheduler_request']
        self.assertIn(f'Release submits this job to PBS now: {request}, no queue named', terms['consequences'][0])
        self.act('release', target, terms=terms)
        (job_id, record), = self.cluster.jobs().items()
        self.assertEqual(record['Resource_List']['select'],
                         '2:ncpus=2:mpiprocs=2:ompthreads=1:mem=512mb:cpu_kind=invented')
        row = self.settled(target, 'Done', 'Fail')
        directory, output = Path(row['scheduler']['directory']), Path(job['cwd']) / 'native'
        self.assertEqual((row['status'], (directory / 'stderr.log').read_text()), ('Done', ''))
        values, _, staged = _parse_record((output / cluster_run.RECORD).read_text(), _KEYS | _CLUSTER_KEYS)
        expected = {'pbs_jobid': job_id, 'ranks_per_node': '2,2', 'modules': ':'.join(MODULES), 'observed_version': '6.4.3',
                    'advance_stop': 'LABORT', 'output_hashing': 'complete', 'launcher_status': '0'}
        self.assertEqual({key: values[key][0] for key in expected}, expected)
        # The runner staged exactly the structure that was registered, by the identity both hosts share.
        binding = self.stored(target)['progress_sources']['vasp_input']
        self.assertEqual(staged['POSCAR'], {'sha256': binding['sha256'], 'bytes': binding['bytes']})
        line = next(value for value in values['staged_file'] if value.startswith('POSCAR'))
        self.assertIn(f"source_stat=({', '.join(map(str, binding['source_stat']))})", line)
        self.assertEqual(json.loads((directory / guardian.RECEIPT).read_text())['exit_code'], 0)
        self.assert_staging_is_verified(self.stored(target), output, staged)

    def assert_staging_is_verified(self, job, output, staged):
        """The registered structure is recognised in the compute node's record, and only in this job's own."""
        self.assertEqual(staged_identities(job), staged)
        source, issues = resolve_vasp_input(job, 'VASP')
        self.assertEqual((source.path, source.expected_sha256, issues), (str(output / 'POSCAR'), staged['POSCAR']['sha256'], ()))
        # This endpoint's clock and the queue's own times are another host's, so they decide nothing.
        self.assertEqual(staged_identities({**job, 'started_at': None, 'finished_at': 1.}, now=2.), staged)
        pbs, record = job['pbs'], output / cluster_run.RECORD
        site = json.dumps({**self.site.document(), 'version': '6.6.1'})
        for reason, changed in {
                'another PBS job': {'pbs': {**pbs, 'id': '999.server1'}},
                'not recorded yet': {'pbs': {key: value for key, value in pbs.items() if key != 'started_at'}},
                'outside the recorded PBS job': {'pbs': {**pbs, 'started_at': pbs['ended_at']}},
                'outside the recorded PBS job ': {'pbs': {**pbs, 'ended_at': pbs['started_at']}},
                'mode differs': {'env': {**job['env'], cluster_run.SITE: site}}}.items():
            with self.subTest(reason), self.assertRaisesRegex(ValueError, reason.strip()):
                staged_identities({**job, **changed})
        text = record.read_text()
        for reason, old, new in (('protocol is unavailable', 'filesystem_identity: statfs-v1', 'filesystem_identity: device'),
                                 ('protocol is unavailable', 'vasp-run-metadata-cluster-v1', 'vasp-run-metadata-cluster-v2'),
                                 ('Unsupported runner metadata', 'threads: 1', 'runner_metadata_version: 2')):
            self.assertIn(old, text)
            record.write_text(text.replace(old, new))
            with self.subTest(new), self.assertRaisesRegex(ValueError, reason):
                staged_identities(job)
        record.write_text(text)
        (output / 'POSCAR').write_text('another structure\n')
        self.assertIn('differs from its immutable staged-input identity', resolve_vasp_input(job, 'VASP')[1][0])

    def test_a_refusal_on_the_compute_node_fails_the_job(self):
        self.site.tool('ldd.txt', '\tlibgone.so => not found\n')
        target = self.target(self.register(self.staged()))
        self.act('release', target)
        row = self.settled(target, 'Done', 'Fail')
        self.assertEqual((row['status'], row['exit_code']), ('Fail', 66))
        self.assertIn('VASP misses a library', self.backend.call('logs', {'stream': 'stderr'}, target)['result']['text'])


class VaspObservationTests(VaspJobsCase):
    """Progress, history and file locations, read from the job's own files on the shared filesystem."""

    def observe(self, target, operation='progress', backend=None, **params):
        reply = (backend or self.backend).call(operation, params, target)
        validate_envelope(reply, operation)
        result = reply['result']
        value = decode_typed(result['snapshot'], ProgressSnapshot) if operation == 'progress' else (
            decode_typed(result['page'], HistoryPage))
        return value, result.get('more', False)

    def files(self, target):
        reply = self.backend.call('locations', target=target)
        validate_envelope(reply, 'locations')
        for item in reply['result']['locations']:
            self.assertEqual((item['storage_alias'], item['storage_ready'], item['local_open_permitted']), ('home', True, False))
        return {item['role']: item['accessibility'] for item in reply['result']['locations']}

    def writes(self, then=''):
        """The invented VASP prints its electronic steps as the real one does."""
        self.site.tool('OSZICAR', native_texts(version='6.4.3')['OSZICAR'])
        self.site.behave(f'cat "{self.site.root}/OSZICAR" | tee OSZICAR\n{then}\n{CONVERGES}')

    def finished(self):
        self.writes()
        target = self.target(self.register(self.staged()))
        self.act('release', target)
        self.assertEqual(self.settled(target, 'Done', 'Fail')['status'], 'Done')
        return target

    def test_progress_and_files_follow_one_job_from_held_to_done(self):
        finish = self.root / 'finish'
        self.writes(f'until [[ -e "{finish}" ]]; do sleep .05; done')
        target = self.target(self.register(self.staged()))
        waiting = {'working-directory': 'AVAILABLE', 'inputs': 'AVAILABLE', 'operational-logs': 'NOT_CREATED_YET',
                   'output': 'NOT_CREATED_YET', 'vasp-stdout': 'NOT_CREATED_YET'}
        self.assertEqual(self.files(target), waiting)
        self.cluster.hold()
        self.act('release', target)  # Released and waiting in PBS: still nothing is missing.
        self.assertEqual(self.files(target), waiting)
        self.assertEqual(self.observe(target)[0].status, 'PENDING')
        self.cluster.hold(False)
        output = Path(self.stored(target)['argv'][4])
        wait_for(lambda: (output / 'stdout.log').is_file() and 'F=' in (output / 'stdout.log').read_text(), timeout=20,
                 what='the invented VASP wrote its first evaluation')
        self.settled(target, 'Run')
        running, more = self.observe(target)
        self.assertEqual((running.status, running.read_health, more), ('OBSERVED', 'OK', False))
        # The structure is recognised as the registered one while the job still runs.
        sources = {source.role: source.health for source in running.sources}
        self.assertEqual(sources, {name: 'OK' for name in ('outcar', 'oszicar', 'stdout', 'incar', 'poscar')})
        self.assertEqual(set(self.files(target).values()), {'AVAILABLE'})
        finish.touch()
        self.settled(target, 'Done')
        page, more = self.observe(target, 'history', limit=5, parent_id='*')
        self.assertEqual((page.status, more, page.context.attempt_id), ('READY', False, target['attempt_id']))
        self.assertTrue(page.entries)
        self.assertEqual(self.backend.call('history.release', target=target)['result'], {'released': True})
        for operation, params in (('progress', {'limit': 1}), ('history', {'limit': 201}), ('locations', {'path': '/'})):
            self.refused(lambda: self.backend.call(operation, params, target), 'INVALID_PARAMS')
        self.refused(lambda: self.backend.call('progress', target={**target, 'attempt_id': uuid4().hex}), 'ATTEMPT_CHANGED')

    def test_one_request_reads_a_large_output_to_its_end(self):
        target = self.finished()
        outcar = Path(self.stored(target)['argv'][4]) / 'OUTCAR'
        with outcar.open('a') as handle:
            handle.write((' an invented line of no interest' + ' ' * 90 + '\n') * 8000)
        self.assertGreater(outcar.stat().st_size, 15 * READ_BUDGET)
        with patch.object(SchedulerBackend, 'CATCH_UP_SECONDS', 1e-9):
            snapshot, more = self.observe(target)  # The time was over after one look, and the reply says so.
            self.assertEqual((snapshot.completeness, more), ('CATCHING_UP', True))
        snapshot, more = self.observe(target)
        self.assertEqual((snapshot.completeness == 'CATCHING_UP', more), (False, False))
        self.assertEqual(max(source.offset for source in snapshot.sources), outcar.stat().st_size)
        # A new session starts at the beginning, and its first history page is complete as well.
        page, more = self.observe(target, 'history', self.open(), parent_id='*')
        self.assertEqual((page.status, more, bool(page.entries)), ('READY', False, True))

    def test_a_job_selected_again_is_not_read_from_its_start_again(self):
        first, second = self.finished(), self.finished()
        for target in (first, second):
            self.assertGreater(sum(source.bytes_read for source in self.observe(target)[0].sources), 1000)
        # Only the short samples that recognise a rewritten file are read now.
        self.assertLess(sum(source.bytes_read for source in self.observe(first)[0].sources), 1000)
        observer = self.backend.observer
        self.backend.close()
        self.assertEqual(observer._contexts, {})
        self.refused(lambda: self.backend.call('progress', target=first), 'CLOSED')
