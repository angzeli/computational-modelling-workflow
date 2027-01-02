"""Continuing a cluster VASP job from a finished one (#81 Phase 3), on the fake PBS."""
from contextlib import redirect_stdout
import hashlib
import io
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from cmw.cli import main
from cmw.jobs import manifest_check, manifests
from cmw.nodes import client, continuation
from cmw.nodes.protocol import NodeError
from cmw.periodic.vasp import cluster_run
from cmw.periodic.vasp.result_runner import _CLUSTER_KEYS, _KEYS, _parse_record
from tests.cluster_site import CONVERGES, WAITS
from tests.jobs.test_manifests import Draft202012Validator, schema_errors
from tests.nodes.test_pbs_manifests import PROJECT, Frontend, ManifestJobsCase
from tests.nodes.test_pbs_vasp import INCAR

# The structure a run leaves differs from the one it was given, so that a mix-up would show.
RELAXES = CONVERGES.replace('cp POSCAR CONTCAR', "sed '1s/.*/relaxed/' POSCAR >CONTCAR")
BOTH = INCAR + 'ISTART = 1\nICHARG = 1\n'


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class ContinueCase(ManifestJobsCase):
    def parent(self, behaviour=RELAXES, native=True, status='Done', **changes):
        """A finished job and the folder its VASP ran in."""
        self.site.behave(behaviour)
        specification = self.specification(**changes)
        envelope = (self.native(specification) if native else
                    client.submit(Frontend(self), specification, root=self.root / 'frontend')['result'])
        target = self.target(envelope['job'])
        self.act('release', target)
        self.assertEqual(self.settled(target, 'Done', 'Fail')['status'], status)
        return target, self.run_folder(target)

    def run_folder(self, target):
        argv = self.stored(target)['argv']
        return Path(argv[argv.index('--output') + 1])

    def following(self, restart='both', incar=BOTH, **vasp):
        """A specification for the next job. It brings no POSCAR."""
        spec = self.specification(vasp={**({} if restart is None else {'restart': restart}), **vasp})
        files = [item for item in self.selections(INCAR=incar) if item['path'] != 'inputs/POSCAR']
        return {**spec, 'name': 'invented continuation', 'files': files}

    def proceed(self, specification, name='J1', native=True, **options):
        options = {'confirmed': True, **options}
        if native:
            options.update(manifest_project=self.project, local_store=self.owner)
        return client.submit(Frontend(self), specification, root=self.root / 'frontend', continue_from=name, **options)['result']

    def requests(self):
        return sorted(path.name for path in (self.root / 'frontend' / 'requests').iterdir())


class ContinuedJobTests(ContinueCase):
    def test_a_job_starts_from_the_structure_and_restart_files_of_another(self):
        target, old = self.parent()
        specification, earlier = self.following(), self.requests()
        message = self.refused(lambda: self.proceed(specification, confirmed=False), 'CONFIRMATION_REQUIRED')
        for part in ("J1.1 is 'invented relaxation'", f'manifest {PROJECT}:J1', 'Done', 'gam binary', '3 atoms',
                     'WAVECAR (0.0 MiB) and CHGCAR (0.0 MiB)', '--yes'):
            self.assertIn(part, message)
        self.assertEqual(self.requests(), earlier)  # Nothing is prepared before the author has seen the parent.
        job = self.proceed(specification)['job']

        # The Mac never had the structure, and the node took it from the parent.
        spool = self.root / 'frontend' / 'requests' / specification['request_id'] / 'spool'
        self.assertEqual(len(list(spool.glob('*.bin'))), 3)
        inputs = Path(job['argv'][job['argv'].index('--input') + 1])
        self.assertEqual((inputs / 'POSCAR').read_bytes(), (old / 'CONTCAR').read_bytes())
        self.assertNotEqual((inputs / 'POSCAR').read_bytes(), (old / 'POSCAR').read_bytes())
        self.assertEqual(job['argv'][-5:], ['--abort-before', '0', '--restart-from', str(old), '--managed-foreground'])
        self.assertEqual(job['argv'][job['argv'].index('--restart') + 1], 'both')
        source = job['node_submission']['continued_from']
        self.assertEqual((source['attempt_id'], source['native'], source['binary']),
                         (target['attempt_id'], {'project': PROJECT, 'id': 'J1'}, 'gam'))
        carried = {name: digest(old / name) for name in ('WAVECAR', 'CHGCAR')}
        manifest = json.loads((self.sidecar('J2') / 'job.json').read_text())
        self.assertEqual((manifest['parent'], manifest['parent_inferred'], manifest['restart_inputs']), ('J1', False, carried))
        self.assertEqual(manifest['inputs']['POSCAR'], digest(old / 'CONTCAR'))
        if Draft202012Validator is not None:
            self.assertEqual(schema_errors('job.v1.json', manifest), [])

        self.site.behave('cp WAVECAR waves-at-start; cp CHGCAR density-at-start\n'
                         + RELAXES.replace('echo waves', 'echo more waves'))
        following = self.target(job)
        self.act('release', following)
        self.assertEqual(self.settled(following, 'Done', 'Fail')['status'], 'Done')
        new = self.run_folder(following)
        self.assertEqual({'WAVECAR': digest(new / 'waves-at-start'), 'CHGCAR': digest(new / 'density-at-start')}, carried)
        self.assertEqual({name: digest(old / name) for name in carried}, carried)  # The parent's files stay as they were.
        self.assertNotIn(cluster_run.PARENT, (new / 'seen.env').read_text())
        values, _, staged = _parse_record((new / cluster_run.RECORD).read_text(), _KEYS | _CLUSTER_KEYS)
        self.assertEqual((values['restart_requested'], values['donor']), (['both'], [str(old)]))
        self.assertEqual({name: staged[name]['sha256'] for name in carried}, carried)
        # Its own results are proven like any other job's, so a third job can continue from it.
        state = self.published('J2')
        self.assertEqual((state['status'], state['restart_outputs']['WAVECAR']), ('done', digest(new / 'WAVECAR')))
        described = self.backend.call('submit.parent', {}, following)['result']['parent']
        self.assertEqual(set(described['files']), {'CONTCAR', 'WAVECAR', 'CHGCAR'})
        report = manifest_check.check(self.owner, self.project)
        self.assertEqual((report['status'], report['jobs'][1]['parent']), ('VERIFIED', 'J1'), report)

    def test_only_the_structure_of_a_job_stopped_by_its_timer(self):
        target, old = self.parent(WAITS.replace('LABORT', 'LSTOP'), native=False, vasp={'stop_before': 597})
        job = self.proceed(self.following('none', INCAR))['job']
        self.assertNotIn('--restart-from', job['argv'])
        self.assertNotIn(cluster_run.PARENT, job['env'])
        self.assertEqual(set(job['node_submission']['continued_from']['files']), {'CONTCAR'})
        self.assertEqual(job['node_submission']['continued_from']['attempt_id'], target['attempt_id'])
        manifest = json.loads((self.sidecar('J1') / 'job.json').read_text())
        # The manifest contract needs a restart file behind a parent; the queue record names it all the same.
        self.assertEqual((manifest['parent'], manifest['restart_inputs']), (None, {}))
        # A parent without a manifest has no permanent ID, but what was carried is still recorded.
        self.proceed(self.following('wavecar', INCAR))
        manifest = json.loads((self.sidecar('J2') / 'job.json').read_text())
        self.assertEqual((manifest['parent'], manifest['restart_inputs']), (None, {'WAVECAR': digest(old / 'WAVECAR')}))
        if Draft202012Validator is not None:
            self.assertEqual(schema_errors('job.v1.json', manifest), [])

    def test_a_parent_in_another_project_is_named_with_it(self):
        source = {'native': {'project': 'other', 'id': 'J7'}, 'files': {'CONTCAR': {'sha256': 'a'}, 'WAVECAR': {'sha256': 'b'}}}
        self.assertEqual(manifests._continued({'project': {'project_key': PROJECT}}, source),
                         {'parent': 'other:J7', 'parent_inferred': False, 'restart_inputs': {'WAVECAR': 'b'}})


class RefusedParentTests(ContinueCase):
    def test_what_does_not_fit_is_refused_before_anything_is_copied(self):
        _, old = self.parent()
        plain = self.following()
        cases = {
            'vasp.restart must say what to carry over': self.following(None),
            'must say what to carry': self.following('everything'),
            'written by the gam binary': self.following(binary='std'),
            'INCAR has ISTART = 0; with a carried WAVECAR it must be 1 or 2': self.following(incar=INCAR + 'ISTART = 0\nICHARG = 1\n'),
            'INCAR has no ICHARG line; with a carried CHGCAR it must be 1': self.following(incar=INCAR),
            'INCAR has ISTART = 1; without a carried WAVECAR it must be 0': self.following('none', INCAR + 'ISTART = 1\n'),
            'remove inputs/POSCAR': {**plain, 'files': self.selections(INCAR=BOTH)},
            'adds the parent': {**plain, 'continue_from': {}},
            'POTCAR: Required input is missing': {**plain, 'files': [item for item in plain['files'] if item['role'] != 'potcar']},
        }
        earlier = self.requests()
        for message, specification in cases.items():
            with self.subTest(message), self.assertRaisesRegex(NodeError, message):
                self.proceed(specification)
        for specification in (plain, {**plain, 'continue_from': {}}, {**self.specification(vasp={'restart': 'both'})}):
            with self.assertRaises(NodeError):  # Without --continue-from nothing names a parent.
                client.submit(Frontend(self), specification, root=self.root / 'frontend')
        self.assertEqual([name for name in self.requests() if name not in earlier
                          and (self.root / 'frontend' / 'requests' / name / 'request.json').exists()], [])
        self.assertEqual(self.backend.call('status')['result']['job_count'], 1)
        self.assertEqual(len(manifests.read_journal(self.project)), 2)  # No ID was used up.

    def test_an_endpoint_that_cannot_describe_a_parent_is_not_asked(self):
        calls = []
        backend = SimpleNamespace(call=lambda operation, *_, **__: calls.append(operation) or {'result': {}})
        with self.assertRaises(NodeError) as caught:
            continuation.resolve(backend, self.following(), 'J1', confirmed=True)
        self.assertEqual((caught.exception.code, calls), ('UNSUPPORTED_CONTINUATION', ['capabilities']))

    def test_only_a_finished_vasp_job_with_proven_files_qualifies(self):
        probe = self.target(self.submit())
        self.assertIn('not a VASP job', self.describe_refused(probe))
        held = self.target(self.native()['job'])
        self.assertRegex(self.describe_refused(held), 'not a VASP job that PBS has run')
        failed, _ = self.parent('cp POSCAR CONTCAR; echo waves >WAVECAR; exit 3', status='Fail')
        self.assertIn('only a job that ended as Done', self.describe_refused(failed))

        target, old = self.parent('cp POSCAR CONTCAR; : >CHGCAR; echo waves >WAVECAR; exit 0')
        described = self.backend.call('submit.parent', {}, target)['result']['parent']
        self.assertEqual((set(described['files']), described['missing']), ({'CONTCAR', 'WAVECAR'}, {'CHGCAR': 'the file is empty'}))
        name = described['display_id']
        with self.assertRaisesRegex(NodeError, f'CHGCAR of {name} cannot be carried over: the file is empty'):
            self.proceed(self.following(), name)
        record, text = old / cluster_run.RECORD, (old / cluster_run.RECORD).read_text()
        waves = next(line for line in text.splitlines() if line.startswith('output_file: WAVECAR'))
        record.write_text(text.replace(waves + '\n', '').replace('output_hashing: complete', 'output_hashing: skipped, no time'))
        with self.assertRaisesRegex(NodeError, r'recorded no hash \(output hashing: skipped, no time\)'):
            self.proceed(self.following('wavecar', INCAR), name)
        record.write_text(text)
        structure = (old / 'CONTCAR').read_bytes()
        for content, message in ((structure.replace(b'0', b'1', 1), 'no longer the file'), (structure + b'\n', 'size differs')):
            (old / 'CONTCAR').write_bytes(content)
            self.assertIn(message, self.describe_refused(target))
        (old / 'CONTCAR').unlink()
        self.assertIn('the file is not there', self.describe_refused(target))

    def describe_refused(self, target):
        return self.refused(lambda: self.backend.call('submit.parent', {}, target), 'INVALID_PARENT')


class ChangedParentTests(ContinueCase):
    def test_a_parent_that_changed_after_the_review_is_refused_at_every_step(self):
        _, old = self.parent()
        structure, waves = (old / 'CONTCAR').read_bytes(), (old / 'WAVECAR').read_bytes()
        frontend, root = Frontend(self), self.root / 'frontend'
        specification, parent = continuation.resolve(frontend, self.following(), 'J1', confirmed=True)
        record, spool = client.prepare_submission(frontend, specification, root=root, parent=parent)
        spec = record['spec']
        preview = lambda: self.backend.call('submit.preview', {'spec': spec})  # noqa: E731
        self.assertIn('--restart-from', preview()['result']['argv'])
        (old / 'WAVECAR').write_bytes(waves + b'more')
        self.assertIn('cannot be carried over', self.refused(preview, 'INVALID_PARENT'))
        (old / 'WAVECAR').write_bytes(waves)
        # A request that was altered to name other hashes is not the reviewed one.
        altered = json.loads(json.dumps(spec))
        altered['continue_from']['files']['WAVECAR']['sha256'] = '0' * 64
        self.refused(lambda: self.backend.call('submit.preview', {'spec': altered}), 'PARENT_CHANGED')
        altered['manifest']['files'] = [item for item in altered['manifest']['files'] if item['role'] != 'parent']
        self.refused(lambda: self.backend.call('submit.preview', {'spec': altered}), 'INVALID_SUBMISSION')
        # The structure is copied when the upload is published, and only if it is still the same.
        (old / 'CONTCAR').write_bytes(structure.replace(b'0', b'1', 1))
        self.refused(lambda: self.publish(spec, spool), 'DIGEST_MISMATCH')
        (old / 'CONTCAR').write_bytes(structure)
        self.publish(spec, spool)
        job = self.register(spec)
        # Released later, the large files must still be the registered ones.
        target = self.target(job)
        self.assertTrue(self.terms('release', target)['ready'])
        (old / 'WAVECAR').write_bytes(waves[::-1])
        self.assertIn('WAVECAR of the job this one continues from has changed', self.terms('release', target)['reasons'][0])
        (old / 'WAVECAR').unlink()
        terms = self.terms('release', target)
        self.assertEqual((terms['ready'], self.stored(target)['status']), (False, 'Hold'))
        self.assertIn('unavailable', terms['reasons'][0])


class CommandLineTests(ContinueCase):
    def command(self, *arguments):
        output = io.StringIO()
        with patch('cmw.nodes.jobs_cli.connect', return_value=SimpleNamespace(**vars(Frontend(self)), call=Frontend(self).call,
                                                                             connection=Frontend.connection, close=lambda: None)), \
                redirect_stdout(output):
            code = main(['jobs', '--state', str(self.owner.root), *arguments])
        return code, output.getvalue()

    def test_the_author_confirms_the_parent(self):
        self.parent()
        path = self.root / 'next.json'
        path.write_text(json.dumps(self.following()))
        submit = ('--node', 'cluster', '--nodes-config', str(self.root / 'frontend'), 'submit', '--spec', str(path),
                  '--manifest-project', str(self.project), '--continue-from', 'J1')
        code, text = self.command(*submit)
        self.assertEqual((code, 'CONFIRMATION_REQUIRED' in text, "J1.1 is 'invented relaxation'" in text), (2, True, True), text)
        code, text = self.command(*submit, '--yes')
        self.assertEqual((code, json.loads(text)['result']['job']['manifest']['id']), (0, 'J2'), text)
        code, text = self.command(*submit[4:])
        self.assertEqual((code, 'needs an explicit --node' in text), (2, True), text)

    def test_a_preview_names_the_parent_and_needs_no_confirmation(self):
        self.parent(native=False)
        result = self.proceed(self.following(), native=False, preview=True, confirmed=False)
        self.assertIn('without a manifest', result['continues_from'])
        self.assertIn('--restart-from', result['argv'])
        self.assertEqual(self.backend.call('status')['result']['job_count'], 1)
