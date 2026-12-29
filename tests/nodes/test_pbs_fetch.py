"""Fetch of cluster VASP results (#81 Phase 3): the client's whole route against the fake PBS and a local SFTP server."""
import json
import os
from pathlib import Path
import shutil
from unittest.mock import patch
from uuid import uuid4

from cmw.nodes import fetch
from cmw.nodes.client import fetch as fetched
from cmw.nodes.protocol import NodeError
from cmw.nodes.transfer import run_sftp
from cmw.periodic.vasp import cluster_run
from tests.cluster_site import CONVERGES
from tests.nodes.sftp_case import local_sftp_command
from tests.nodes.test_pbs_manifests import Frontend
from tests.nodes.test_pbs_vasp import VaspJobsCase
from tests.waiting import wait_for


class FetchCase(VaspJobsCase):
    def setUp(self):
        super().setUp()
        argv = local_sftp_command(self)
        self.batches = []

        def session(connection, batch, *, cwd, timeout):
            self.batches.append(timeout)
            return run_sftp(argv, batch, cwd=cwd, host_key=None, timeout=timeout)
        sftp = patch.object(fetch, 'sftp_batch', session)
        sftp.start()
        self.addCleanup(sftp.stop)
        self.frontend = Frontend(self)
        self.replicas = self.root / 'mac'
        self.replicas.mkdir()

    def released(self):
        target = self.target(self.register(self.staged()))
        self.act('release', target)
        return target

    def finished(self):
        target = self.released()
        self.assertEqual(self.settled(target, 'Done', 'Fail')['status'], 'Done')
        return target

    def output(self, target):
        return Path(self.stored(target)['argv'][4])

    def selection(self, target, *names, role='output', **changes):
        locations = self.backend.call('locations', target=target)['result']['locations']
        location, = (item['location_id'] for item in locations if item['role'] == role)
        return {'schema': 1, 'storage': 'home', 'purpose': 'summaries', 'capture': 'stable', 'large_files': False,
                'files': [{'location_id': location, 'relative': name, 'path': name} for name in names], **changes}

    def fetch(self, target, spec, name='replica', request_id=None):
        return fetched(self.frontend, target, spec, self.replicas / name, root=self.root / 'frontend',
                       request_id=request_id)['result']

    def refusal(self, target, spec, code, request_id=None):
        with self.assertRaises(NodeError) as caught:
            self.fetch(target, spec, 'refused', request_id)
        self.assertEqual(caught.exception.code, code, caught.exception)
        self.assertFalse((self.replicas / 'refused').exists())
        return str(caught.exception)

    def copies(self):
        """What fetches have left on the cluster's storage."""
        exports = self.namespace / 'exports'
        return sorted(path.name for path in exports.iterdir()) if exports.exists() else []

    def record(self, request_id):
        return json.loads((self.config_root / 'fetches' / f'{request_id}.json').read_text())


class FetchTests(FetchCase):
    def test_results_arrive_verified_and_the_copy_on_the_cluster_is_removed(self):
        target = self.finished()
        output, request_id = self.output(target), uuid4().hex
        names = ('OUTCAR', 'CONTCAR', cluster_run.RECORD, 'stdout.log')
        before = {path.name: path.read_bytes() for path in output.iterdir() if path.is_file()}
        result = self.fetch(target, self.selection(target, *names), request_id=request_id)
        self.assertEqual((result['status'], result['qualification'], result['acknowledgment_pending']),
                         ('FETCHED', 'STABLE_REPLICA', False))
        for name in names:
            self.assertEqual((self.replicas / 'replica' / name).read_bytes(), before[name])
        self.assertEqual((self.copies(), self.record(request_id)['status'], self.batches), ([], 'ACKNOWLEDGED', [120]))
        self.assertEqual({path.name: path.read_bytes() for path in output.iterdir() if path.is_file()}, before)
        # Paths kept between sessions are pinned by the identity that survives a reboot of the login node.
        storage, = (self.config_root / 'fetches').glob('storage-*.json')
        exports = self.namespace / 'exports'
        pinned = json.loads(storage.read_text())
        self.assertEqual((pinned['schema'], pinned['filesystem_identity'], pinned['identity']),
                         (2, 'statfs-v1', [os.statvfs(exports).f_fsid, exports.stat().st_ino]))
        # The same command again verifies the replica and copies nothing; a finished ID starts no other copy.
        again = self.fetch(target, self.selection(target, *names), request_id=request_id)
        self.assertEqual((again['status'], len(self.batches), self.copies()), ('FETCHED', 1, []))
        with self.assertRaisesRegex(NodeError, 'use a new fetch ID'):
            self.frontend.call('fetch.prepare', {'spec': self.selection(target, *names)}, target, request_id=request_id)

    def test_potcar_and_wavecar_stay_and_chgcar_comes_only_when_asked_for(self):
        target = self.finished()
        restart = {'purpose': 'restart', 'large_files': True}
        self.assertTrue((self.output(target) / 'POTCAR').is_file())
        for name, role in (('POTCAR', 'output'), ('POTCAR', 'inputs'), ('WAVECAR', 'output')):
            with self.subTest(name, role=role):
                self.assertIn('stay on the cluster',
                              self.refusal(target, self.selection(target, 'OUTCAR' if role == 'output' else 'INCAR', name, role=role,
                                                             **restart), 'INVALID_FETCH'))
        self.assertIn('explicit restart purpose', self.refusal(target, self.selection(target, 'CHGCAR'), 'INVALID_FETCH'))
        self.assertEqual(self.copies(), [])
        self.fetch(target, self.selection(target, 'CHGCAR', **restart))
        self.assertEqual((self.replicas / 'replica' / 'CHGCAR').read_text(), 'density\n')
        self.assertEqual(self.copies(), [])

    def test_size_and_time_on_the_login_node_are_limited(self):
        target = self.finished()
        spec = self.selection(target, 'OUTCAR', 'CONTCAR', purpose='archive', large_files=True)
        size = (self.output(target) / 'OUTCAR').stat().st_size
        with patch.object(fetch, 'CLUSTER_TOTAL_BYTES', size):
            self.assertIn('Selected set exceeds', self.refusal(target, spec, 'FETCH_LIMIT'))
        with patch.object(fetch, 'CLUSTER_SECONDS', 0):
            self.assertIn('Copying took longer than', self.refusal(target, spec, 'FETCH_LIMIT'))
        self.assertEqual((self.copies(), self.batches), ([], []))

    def test_a_running_job_gives_observations_only(self):
        finish = self.root / 'finish'
        self.site.behave(f'until [[ -e "{finish}" ]]; do sleep .05; done\n{CONVERGES}')
        target = self.released()
        wait_for(lambda: self.output(target).is_dir() and (self.output(target) / 'OUTCAR').is_file(), timeout=20,
                 what='the invented VASP wrote its OUTCAR')
        self.settled(target, 'Run')
        self.assertIn('requires a terminal job', self.refusal(target, self.selection(target, 'OUTCAR'), 'INVALID_FETCH'))
        result = self.fetch(target, self.selection(target, 'OUTCAR', capture='observation'))
        self.assertEqual((result['qualification'], self.copies()), ('INCOMPLETE_OBSERVATIONAL', []))
        finish.touch()
        self.settled(target, 'Done')


class InterruptedFetchTests(FetchCase):
    def test_a_failed_capture_leaves_no_copy_and_an_interrupted_one_is_made_again(self):
        target = self.finished()
        spec, request_id = self.selection(target, 'OUTCAR', 'CONTCAR'), uuid4().hex
        capture, seen = fetch._capture, []

        def fails(path, destination, before, **options):
            seen.append(path.name)
            if len(seen) == 2:
                raise OSError('no space left')
            return capture(path, destination, before, **options)
        with patch.object(fetch, '_capture', fails):
            self.assertIn('no space left', self.refusal(target, spec, 'FETCH_IO_ERROR', request_id))
        self.assertEqual((self.copies(), (self.config_root / 'fetches' / f'{request_id}.json').exists()), ([], False))
        # An endpoint that is killed while copying cleans nothing up.
        seen.clear()
        with patch.object(fetch, '_capture', fails), patch.object(fetch, '_discard_export', side_effect=OSError('killed')):
            self.refusal(target, spec, 'FETCH_IO_ERROR', request_id)
        self.assertEqual((self.copies(), self.record(request_id)['status']), ([request_id], 'CAPTURING'))
        self.backend = self.open()
        self.assertEqual(self.fetch(target, spec, 'refused', request_id)['acknowledgment_pending'], False)
        self.assertEqual(self.copies(), [])

    def test_a_failed_download_keeps_the_copy_for_the_same_request(self):
        target = self.finished()
        spec, request_id = self.selection(target, 'OUTCAR'), uuid4().hex
        with patch.object(fetch, 'sftp_batch', side_effect=NodeError('TRANSFER_INTERRUPTED', 'link lost')):
            self.assertIn('Retry only this same fetch ID', self.refusal(target, spec, 'TRANSFER_INTERRUPTED', request_id))
        self.assertEqual(self.copies(), [request_id])
        self.assertEqual(self.fetch(target, spec, 'refused', request_id)['status'], 'FETCHED')
        self.assertEqual((self.copies(), len(self.batches)), ([], 1))

    def test_an_interrupted_removal_is_finished_by_the_same_request(self):
        target = self.finished()
        spec, request_id = self.selection(target, 'OUTCAR'), uuid4().hex

        def partly(root):
            (root / 'files' / '0000.bin').unlink()
            raise OSError('interrupted')
        with patch.object(fetch.shutil, 'rmtree', partly):
            pending = self.fetch(target, spec, request_id=request_id)
        self.assertEqual((pending['status'], pending['acknowledgment_pending'], self.copies()), ('FETCHED', True, [request_id]))
        self.assertFalse(self.fetch(target, spec, request_id=request_id)['acknowledgment_pending'])
        self.assertEqual((self.copies(), len(self.batches)), ([], 1))

    def test_only_the_copy_of_the_fetch_is_ever_removed(self):
        target = self.finished()
        spec = self.selection(target, 'OUTCAR')

        def replaced(export):
            shutil.move(export, export.with_name('moved'))
            shutil.copytree(export.with_name('moved'), export)

        for reason, change in (('replaced', replaced), ('Unexpected files', lambda export: (export / 'notes').write_text('mine'))):
            request_id, download = uuid4().hex, fetch.download_fetch

            def changed(connection, receipt, *arguments, **options):
                result = download(connection, receipt, *arguments, **options)
                change(Path(receipt['export_path']))
                return result
            with self.subTest(reason), patch.object(fetch, 'download_fetch', changed):
                result = self.fetch(target, spec, reason, request_id)
                self.assertTrue(result['acknowledgment_pending'])
                self.assertIn(reason, result['acknowledgment_error']['message'])
                self.assertTrue((self.namespace / 'exports' / request_id / 'files' / '0000.bin').is_file())
