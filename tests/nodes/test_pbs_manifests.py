"""Native manifests of cluster VASP jobs (#81 Phase 3): registration, `state.json` and `scf_result` on the fake PBS."""
import hashlib
import json
from pathlib import Path
import shutil
from unittest.mock import patch
from uuid import uuid4

from cmw.jobs import manifest_hashing, manifest_state, manifests
from cmw.jobs.manifests import ManifestError
from cmw.jobs.store import Store
from cmw.nodes.client import submit
from cmw.nodes.codec import decode_typed
from cmw.nodes.protocol import NodeError, is_mutation, validate_envelope
from cmw.periodic.vasp import cluster_run
from cmw.progress.models import ProgressSnapshot
from tests.cluster_site import CONVERGES
from tests.jobs.test_manifests import Draft202012Validator, schema_errors
from tests.nodes.test_pbs_vasp import INCAR, VaspJobsCase
from tests.periodic.vasp.result_fixtures import native_texts

PROJECT = 'demo'


class Frontend:
    """The Mac's side of one SSH connection: replies are validated, and a mutation carries the endpoint guard."""

    connection = {'transport': 'ssh'}

    def __init__(self, case):
        self.case, self.node_id, self.queue_id = case, case.config['node_id'], case.queue_id

    def call(self, operation, params=None, target=None, *, request_id=None):
        backend = self.case.backend
        if is_mutation(operation, params):
            verified = backend.call('capabilities')
            params = {**params, '_endpoint': {
                'node_id': self.node_id, 'queue_id': self.queue_id, 'host_id': self.case.config['host_id'],
                'runtime_id': self.case.config['runtime']['fingerprint'], 'clock_id': verified['clock_id']}}
        reply = backend.call(operation, params, target, request_id=request_id or uuid4().hex)
        validate_envelope(reply, operation)
        return reply


def uploaded(connection, spool, transfer):
    """What SFTP leaves on the cluster."""
    for path in spool.glob('*.bin'):
        shutil.copy(path, Path(transfer['incoming_path']) / path.name)


class ManifestJobsCase(VaspJobsCase):
    def setUp(self):
        super().setUp()
        sftp = patch('cmw.nodes.client.upload_sftp', uploaded)
        sftp.start()
        self.addCleanup(sftp.stop)
        self.owner = Store(self.root / 'owner-state')
        self.owner_node = self.owner.enroll_queue(uuid4().hex, 'linux:synthetic-only')['node_id']
        self.project = self.root / 'project'
        self.project.mkdir()
        manifests.init_project(self.owner, self.project, PROJECT, no_legacy=True)

    def specification(self, **changes):
        spec = {key: value for key, value in self.vasp_request(**changes).items() if key != 'manifest'}
        return {**spec, 'files': self.selections(), 'potcar_authorized': True}

    def native(self, specification=None, **options):
        return submit(Frontend(self), specification or self.specification(), root=self.root / 'frontend',
                      manifest_project=self.project, local_store=self.owner, **options)['result']

    def sidecar(self, name):
        return self.storage / PROJECT / 'jobs' / name / manifests.MANIFEST_DIR

    def published(self, name):
        value = json.loads((self.sidecar(name) / 'state.json').read_text())
        if Draft202012Validator is not None:
            self.assertEqual(schema_errors('state.v1.json', value), [])
        return value

    def pass_(self, backend=None):
        """One more reconciliation, as the next poll of a lane causes it; returns the problems it reported."""
        backend = backend or self.backend
        backend._reconcile_now = True
        backend.call('status')
        return backend.reconciliation['problems']

    def finished(self, then=CONVERGES):
        """One manifest job whose invented VASP printed its electronic steps as the real one does."""
        self.site.tool('OSZICAR', native_texts(version='6.4.3')['OSZICAR'])
        self.site.behave(f'cat "{self.site.root}/OSZICAR" | tee OSZICAR\n{then}')
        target = self.target(self.native()['job'])
        self.act('release', target)
        self.settled(target, 'Done', 'Fail')
        return target


class NativeRegistrationTests(ManifestJobsCase):
    def test_the_owner_freezes_the_manifest_and_the_cluster_registers_the_same_bytes(self):
        specification = self.specification()
        job = self.native(specification)['job']
        work = self.storage / PROJECT / 'jobs' / 'J1'
        self.assertEqual((job['status'], job['cwd'], job['manifest']['id']), ('Hold', str(work), 'J1'))
        self.assertEqual(job['argv'][job['argv'].index('--output') + 1], str(work / 'run'))
        raw = (self.sidecar('J1') / 'job.json').read_bytes()
        self.assertEqual(raw, (self.project / 'jobs' / 'J1' / manifests.MANIFEST_DIR / 'job.json').read_bytes())
        manifest = json.loads(raw)
        self.assertEqual((manifest['target_node'], manifest['id_owner_node'], manifest['launch']['argv']),
                         (self.config['node_id'], self.owner_node, job['argv']))
        self.assertEqual(manifest['inputs']['INCAR'], hashlib.sha256(INCAR.encode()).hexdigest())
        # The site's modules and paths belong to the private enrollment and are not copied into it.
        self.assertEqual((manifest['launch']['environment'], cluster_run.SITE in raw.decode()), ({}, False))
        if Draft202012Validator is not None:
            self.assertEqual(schema_errors('job.v1.json', manifest), [])
        self.assertFalse((self.storage / PROJECT / '.cmw').exists())  # The cluster holds no ID ledger.
        self.assertEqual([event['event'] for event in manifests.read_journal(self.project)], ['manifest', 'registration'])
        state = self.published('J1')
        self.assertEqual((state['revision'], state['native_status'], state['writer_node']), (1, 'Hold', self.config['node_id']))
        self.assertEqual(state['binding'], {key: self.target(job)[key] for key in ('node_id', 'queue_id', 'job_id', 'attempt_id')})
        # A lost reply is retried with the same request: the same ID and attempt.
        again = self.native(specification)
        self.assertEqual((again['replayed'], again['job']['attempt_id']), (True, job['attempt_id']))
        self.assertEqual(self.native()['job']['manifest']['id'], 'J2')

    def test_only_the_typed_engines_of_the_node_take_a_manifest(self):
        offered = self.backend.call('capabilities')['result']['native_manifests']
        self.assertEqual((offered['schema'], offered['engines']), (1, ['VASP']))
        probe = {key: value for key, value in self.request().items() if key != 'manifest'}
        with self.assertRaisesRegex(NodeError, 'no ID was reserved'):
            self.native({**probe, 'files': []})
        with self.assertRaisesRegex(NodeError, 'no preview'):
            self.native(preview=True)
        self.assertEqual(manifests.reserve(self.owner, self.project)['id'], 'J1')


class FinishedStateTests(ManifestJobsCase):
    def test_a_finished_job_gets_its_result_and_the_digests_of_the_compute_node(self):
        with patch.object(manifest_hashing, 'launch', side_effect=AssertionError('hashing started on the login node')):
            target = self.finished()
        job, run, state = self.stored(target), self.sidecar('J1').parent / 'run', self.published('J1')
        self.assertEqual((state['status'], state['exit_code'], state['scf_result']), ('done', 0, 'converged'))
        self.assertEqual((state['last_step'], state['ionic_step'], state['energy_ev']), (3, 1, -2.10000005))
        self.assertEqual((state['started_at'], state['ended_at']),
                         tuple(manifest_state._utc(job[key]) for key in ('started_at', 'finished_at')))
        self.assertEqual((state['restart_outputs'], state['hashes_pending']),
                         ({name: hashlib.sha256((run / name).read_bytes()).hexdigest() for name in ('WAVECAR', 'CHGCAR')}, False))
        self.assertFalse((self.backend.store.root / 'manifest-hashes.log').exists())
        # Progress and files are found in the project's layout as well.
        snapshot = decode_typed(self.backend.call('progress', target=target)['result']['snapshot'], ProgressSnapshot)
        self.assertEqual((snapshot.status, snapshot.read_health), ('OBSERVED', 'OK'))
        files = self.backend.call('locations', target=target)['result']['locations']
        self.assertEqual({item['accessibility'] for item in files}, {'AVAILABLE'})
        # It is classified once: later passes and sessions find the file and leave it alone.
        with patch.object(manifest_state, '_scf', side_effect=AssertionError('classified again')):
            self.assertEqual((self.pass_(), self.pass_(self.open())), ([], []))
        self.assertEqual(self.published('J1')['revision'], state['revision'])

    def test_missing_digests_and_large_outputs_are_noted_not_awaited(self):
        job = self.stored(self.finished())
        run = self.sidecar('J1').parent / 'run'
        record = run / cluster_run.RECORD
        text = record.read_text()

        def read(changed=text, limit=manifest_state.LOGIN_NODE_MAX_BYTES):
            record.write_text(changed)
            with patch.object(manifest_state, 'LOGIN_NODE_MAX_BYTES', limit):
                value = manifest_state._scf(job, scheduled=True)
            self.assertFalse(value['hashes_pending'])
            return value, ' '.join(item['marker'] for item in value['evidence'])
        kept = ''.join(line for line in text.splitlines(True) if not line.startswith('output_file'))
        skipped = kept.replace('output_hashing: complete', 'output_hashing: skipped, too little time left')
        killed = text[:text.index('\nstatus: ') + 1]
        for name, changed, reason in (('skipped', skipped, 'WAVECAR has no digest.*skipped, too little time left'),
                                      ('killed', killed, 'WAVECAR has no digest.*not reached'),
                                      ('torn', killed + 'stat', 'WAVECAR has no digest.*unreadable')):
            with self.subTest(name):
                value, markers = read(changed)
                self.assertRegex(markers, reason)
                self.assertEqual((value['scf_result'], value['restart_outputs']),
                                 ('converged', {'WAVECAR': None, 'CHGCAR': None}))
        with self.subTest('another PBS job'):  # Nothing of an output that is not this attempt's own is used.
            value, markers = read(text.replace(f"pbs_jobid: {job['pbs']['id']}", 'pbs_jobid: 999.server1'))
            self.assertEqual((value['scf_result'], value['restart_outputs']), ('unknown', {}))
            self.assertIn('not attributed to this attempt', markers)
        with self.subTest('large output'):
            value, markers = read(limit=100)
            self.assertEqual((value['scf_result'], value['energy_ev']), ('unknown', None))
            self.assertIn('OUTCAR has', markers)
            self.assertNotIn(None, value['restart_outputs'].values())  # Its digests are the runner's all the same.
        with self.subTest('changed file'):
            (run / 'WAVECAR').write_text('waves of something else\n')
            value, markers = read()
            self.assertEqual([name for name, digest in value['restart_outputs'].items() if digest is None], ['WAVECAR'])
            self.assertIn('but the runner hashed', markers)

    def test_a_refused_launch_ends_failed_without_a_result(self):
        self.site.tool('ldd.txt', '\tlibgone.so => not found\n')
        self.finished()
        state = self.published('J1')
        self.assertEqual((state['status'], state['exit_code'], state['scf_result'], state['restart_outputs']),
                         ('failed', 66, 'unknown', {}))
        self.assertIn('OUTCAR is absent', [item['marker'] for item in state['evidence']])


class PublicationTests(ManifestJobsCase):
    def statuses(self, *names):
        return [self.published(name)['native_status'] for name in names]

    def test_one_finished_job_is_published_per_pass_the_newest_first(self):
        names = ('J1', 'J2', 'J3')
        targets = [self.target(self.native()['job']) for _ in names]
        self.cluster.hold()
        self.act('release', targets[0])
        self.assertEqual(self.statuses(*names), ['Starting', 'Hold', 'Hold'])  # Every other commit is published at once.
        with self.backend.store.transaction() as con:
            for target in targets:
                job = Store.get(con, target['job_id'])
                job.update(status='Cancelled', finished_at=100., order=None)
                Store.save(con, job)
        self.assertNotIn('Cancelled', self.statuses(*names))
        for expected in (['J3'], ['J2', 'J3'], ['J1', 'J2', 'J3']):
            self.assertEqual(self.pass_(), [])
            self.assertEqual([name for name in names if self.published(name)['native_status'] == 'Cancelled'], expected)

    def test_a_missed_publication_is_repaired_by_a_later_session(self):
        target = self.target(self.native()['job'])
        self.pass_()
        with patch.object(manifest_state, '_write', side_effect=OSError('no space left')):
            self.act('cancel', target)
            self.assertIn('J1.1: state.json was not updated: no space left', self.pass_())  # Reported with every reply.
            self.assertEqual(len(self.pass_()), 1)
        self.assertEqual((self.stored(target)['status'], self.statuses('J1')), ('Cancelled', ['Hold']))
        self.open().call('capabilities')  # The handshake of the next connection.
        self.assertEqual(self.statuses('J1'), ['Cancelled'])
        (self.sidecar('J1') / 'state.json').unlink()
        self.open().call('capabilities')
        self.assertEqual(self.statuses('J1'), ['Cancelled'])

    def test_a_changed_manifest_is_reported_and_holds_up_no_other_job(self):
        first, second = (self.target(self.native()['job']) for _ in range(2))
        changed = self.sidecar('J2') / 'job.json'
        changed.chmod(0o644)
        changed.write_text(changed.read_text() + ' ')
        for target in (first, second):
            self.act('cancel', target)
        problems = self.pass_()
        self.assertEqual((len(problems), self.statuses('J1', 'J2')), (1, ['Cancelled', 'Hold']))
        self.assertIn('differs from the registered manifest', problems[0])
        with self.assertRaises(ManifestError):
            manifest_state.publish(self.backend.store, second['job_id'])
