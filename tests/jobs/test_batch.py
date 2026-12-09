"""Reviewed ORCA workflow batches: derived submissions, digest approval, held registration, resume."""
from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import UUID, uuid4, uuid5

from cmw.cli import main
from cmw.jobs import batch, molecular
from cmw.jobs.runner_assets import file_identity
from cmw.jobs.store import JobsError, Store


class BatchTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='cmw-batch-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        (self.root / 'runs').mkdir()
        self.store = Store(self.root / 'state')
        self.structures = []
        for name in ('phenol', 'anisole'):
            path = self.root / f'{name}.xyz'
            path.write_text(f'1\n{name}\nH 0 0 0\n')
            self.structures.append({'name': name, 'path': str(path),
                                    'sha256': hashlib.sha256(path.read_bytes()).hexdigest()})
        self.config = self.root / 'config.json'
        self.config.write_text('{"reviewed": 1}\n')
        self.batch = {'schema': 1, 'batch_id': str(uuid4()), 'engine': 'ORCA', 'name': 'aromatics', 'intent': 'held',
                      'resources': {'cpus': 1, 'memory_gib': 1, 'mpi_ranks': 1, 'threads_per_rank': 1},
                      'runtime': {}, 'batch_root': str(self.root / 'runs'),
                      'scientific': {'workflow': True, 'profile': 'opt+freq', 'config': str(self.root / 'config.json')},
                      'structures': self.structures}
        self.spec_path = self.root / 'batch.json'
        self.write()
        self.checked_specs, self.fail_prepare, self.edit_config_while_preparing = [], set(), False
        engine = SimpleNamespace(check=self.checked, prepare=self.prepared)
        patcher = patch.object(molecular, '_engine', return_value=engine)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write(self):
        self.spec_path.write_text(json.dumps(self.batch))

    def checked(self, spec):
        self.checked_specs.append(spec)
        return {'status': 'READY', 'findings': [], 'plan': {
            'argv': [sys.executable, '-c', "print('harmless')"], 'env': {}, 'cwd': spec['workdir'],
            'progress_sources': [], 'dependencies': self.identities(spec)}}

    def identities(self, spec):
        return [file_identity(Path(spec['scientific']['structure'])), file_identity(self.config)]

    def prepared(self, spec, checked):
        name = Path(spec['workdir']).name
        if name in self.fail_prepare:
            raise JobsError(f'synthetic preparation failure for {name}')
        if self.edit_config_while_preparing:
            # As ORCA's prepare re-reads the configuration: an edit after the approved check
            # yields a self-consistent plan with different identities.
            self.config.write_text('{"reviewed": 2}\n')
            return {**checked['plan'], 'dependencies': self.identities(spec)}
        return checked['plan']

    def cli(self, *args):
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(out):
            code = main(['jobs', '--state', str(self.store.root), 'batch', *args])
        return code, out.getvalue()

    def test_plan_derives_one_submission_per_structure_and_writes_nothing(self):
        result = batch.plan(self.store, self.spec_path)
        self.assertEqual((result['status'], result['counts']), ('READY', {'READY': 2}))
        namespace = UUID(self.batch['batch_id'])
        self.assertEqual([row['request_id'] for row in result['rows']],
                         [str(uuid5(namespace, 'phenol')), str(uuid5(namespace, 'anisole'))])
        self.assertEqual([row['job_name'] for row in result['rows']], ['aromatics/phenol', 'aromatics/anisole'])
        # Exactly the scientific fields ORCA accepts for a workflow profile.
        self.assertEqual(set(self.checked_specs[0]['scientific']), {'workflow', 'profile', 'config', 'structure'})
        self.assertEqual(list((self.root / 'runs').iterdir()), [])
        self.assertEqual(batch.plan(self.store, self.spec_path)['digest'], result['digest'])
        self.batch['scientific'] = {**self.batch['scientific'], 'profile': 'opt+freq+sp'}
        self.write()
        self.assertNotEqual(batch.plan(self.store, self.spec_path)['digest'], result['digest'])

    def test_register_needs_the_approved_digest_then_replays(self):
        digest = batch.plan(self.store, self.spec_path)['digest']
        refused = batch.register(self.store, self.spec_path, 'f' * 64)
        self.assertEqual(refused['status'], 'DIGEST_MISMATCH')
        self.assertEqual(self.store.snapshot()['jobs'], [])
        code, output = self.cli('register', '--spec', str(self.spec_path), '--approve-digest', digest, '--json')
        result = json.loads(output)
        self.assertEqual((code, result['status'], result['counts']), (0, 'REGISTERED', {'REGISTERED': 2}))
        jobs = self.store.snapshot()['jobs']
        self.assertEqual([(job['name'], job['status']) for job in jobs],
                         [('aromatics/phenol', 'Hold'), ('aromatics/anisole', 'Hold')])
        again = batch.register(self.store, self.spec_path, digest)
        self.assertEqual((again['status'], again['counts']), ('REGISTERED', {'REPLAYED': 2}))
        self.assertEqual(len(self.store.snapshot()['jobs']), 2)

    def test_partial_batch_resumes_and_changed_structures_block(self):
        digest = batch.plan(self.store, self.spec_path)['digest']
        self.fail_prepare = {'anisole'}
        partial = batch.register(self.store, self.spec_path, digest)
        self.assertEqual((partial['status'], [row['status'] for row in partial['rows']]),
                         ('PARTIAL', ['REGISTERED', 'FAILED']))
        self.fail_prepare = set()
        resumed = batch.register(self.store, self.spec_path, digest)
        self.assertEqual([row['status'] for row in resumed['rows']], ['REPLAYED', 'REGISTERED'])
        Path(self.structures[0]['path']).write_text('1\nedited\nH 0 0 1\n')
        self.batch['structures'] = [*self.structures, {**self.structures[0], 'name': 'phenol2'}]
        self.write()
        blocked = batch.plan(self.store, self.spec_path)
        self.assertEqual(blocked['status'], 'BLOCKED')
        self.assertEqual({row['name']: row['status'] for row in blocked['rows']},
                         {'phenol': 'REGISTERED', 'anisole': 'REGISTERED', 'phenol2': 'ERROR'})
        self.assertEqual(batch.register(self.store, self.spec_path, blocked['digest'])['status'], 'BLOCKED')

    def test_approval_binds_configuration_contents(self):
        digest = batch.plan(self.store, self.spec_path)['digest']
        self.config.write_text('{"reviewed": 2}\n')
        refused = batch.register(self.store, self.spec_path, digest)
        self.assertEqual(refused['status'], 'DIGEST_MISMATCH')
        self.assertEqual(self.store.snapshot()['jobs'], [])
        self.config.write_text('{"reviewed": 1}\n')
        self.edit_config_while_preparing = True
        raced = batch.register(self.store, self.spec_path, digest)
        self.assertEqual(raced['status'], 'PARTIAL')
        self.assertIn('approved review', raced['rows'][0]['findings'][0]['message'])
        self.assertEqual(raced['counts'], {'FAILED': 2})
        self.assertEqual(self.store.snapshot()['jobs'], [])

    def test_registered_rows_must_match_the_declared_structure_and_configuration(self):
        digest = batch.plan(self.store, self.spec_path)['digest']
        self.assertEqual(batch.register(self.store, self.spec_path, digest)['status'], 'REGISTERED')
        phenol = Path(self.structures[0]['path'])
        phenol.write_text('1\nreplaced\nH 0 0 2\n')
        self.batch['structures'] = [{**self.structures[0], 'sha256': hashlib.sha256(phenol.read_bytes()).hexdigest()},
                                    self.structures[1]]
        self.write()
        replaced = batch.plan(self.store, self.spec_path)
        self.assertEqual([row['status'] for row in replaced['rows']], ['CONFLICT', 'REGISTERED'])
        self.assertEqual(batch.register(self.store, self.spec_path, replaced['digest'])['status'], 'BLOCKED')
        self.batch['structures'] = self.structures
        self.write()
        self.config.write_text('{"reviewed": 2}\n')
        edited = batch.plan(self.store, self.spec_path)
        self.assertEqual(edited['counts'], {'CONFLICT': 2})
        self.assertIn('configuration changed', edited['rows'][1]['findings'][0]['message'])
        self.assertEqual(len(self.store.snapshot()['jobs']), 2)

    def test_invalid_batches_and_remote_selection_are_refused(self):
        variants = [
            {'engine': 'Multiwfn'}, {'intent': 'run'}, {'batch_id': 'x'},
            {'scientific': {'workflow': True, 'profile': 'sp', 'config': '/c.json'}},
            {'scientific': {'workflow': False, 'profile': 'opt', 'input': '/i.inp'}},
            {'structures': []}, {'structures': [self.structures[0]] * 2},
            {'structures': [{**self.structures[0], 'name': f's{index}'} for index in range(65)]},
            {'structures': [{**self.structures[0], 'sha256': 'A' * 64}]},
            {'structures': [{**self.structures[0], 'name': '../escape'}]},
            {'batch_root': str(self.root / 'absent')},
        ]
        for change in variants:
            with self.subTest(change=list(change)):
                self.spec_path.write_text(json.dumps({**self.batch, **change}))
                code, output = self.cli('plan', '--spec', str(self.spec_path))
                self.assertEqual((code, json.loads(output)['status']), (2, 'ERROR'))
        self.write()
        out = io.StringIO()
        with redirect_stdout(out):
            code = main(['jobs', '--node', 'n1', 'batch', 'plan', '--spec', str(self.spec_path)])
        self.assertEqual(code, 2)
        self.assertIn('local queue only', out.getvalue())

    def test_text_plan_prints_the_register_command(self):
        code, output = self.cli('plan', '--spec', str(self.spec_path))
        digest = batch.plan(self.store, self.spec_path)['digest']
        self.assertEqual(code, 0)
        self.assertIn(f'--approve-digest {digest}', output)
        self.assertIn('aromatics', output.splitlines()[0])


if __name__ == '__main__':
    unittest.main()
