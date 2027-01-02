"""PBS-backed nodes (#81): enrollment, readiness, status and held submission.

PBS output here is synthetic. Its shape follows the probe summarized in
docs/architecture/scheduler-nodes.md section 6; every name is invented.
"""
from copy import deepcopy
import errno
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from cmw.jobs.runner_assets import runner_path
from cmw.jobs.store import JobsError, Store
from cmw.nodes.endpoint import default_backend, serve
from cmw.nodes.identity import check_node, enroll, load_node
from cmw.nodes import identity, runtime_observation
from cmw.nodes import scheduler
from cmw.nodes.protocol import MAX_FRAME, NodeError, encode, validate_envelope
from cmw.nodes.scheduler_report import managed_text
from cmw.nodes.scheduler import HELPER, MAX_JOBS, MAX_OUTPUT, QUERY_TIMEOUT, SchedulerBackend, pbs_status
from cmw.nodes.storage import check_storage, identify_storage
from cmw.nodes.transfer import prepare_local_bundle
from cmw.nodes.transport_events import compatible_capabilities
from tests.nodes.test_identity import RUNTIME
from tests.nodes.test_storage import gpfs_volume

HOST = {'platform': 'linux', 'hardware_id': 'ab' * 16}
USER = 'tester'
JOBS = {
    '97.server1': {'Job_Name': 'other-user', 'Job_Owner': 'someone@login1', 'job_state': 'R'},
    '98.server1': {'Job_Name': 'never-ran', 'Job_Owner': 'tester@login1', 'job_state': 'F', 'substate': 91,
                 'queue': 'large', 'server': 'server1',
                 'Resource_List': {'ncpus': 96, 'mem': '256gb', 'walltime': '72:00:00'},
                 'comment': 'Not Running: Placement set is too small and terminated', 'run_count': 0},
    '99.server1': {'Job_Name': 'relax-b', 'Job_Owner': 'tester@login1', 'job_state': 'F', 'substate': 92,
                 'queue': 'workq', 'server': 'server1', 'Exit_status': 0,
                 'Resource_List': {'ncpus': 64, 'mem': '128gb', 'mpiprocs': 64, 'walltime': '48:00:00',
                                   'select': '2:ncpus=32:mpiprocs=32:mem=64gb', 'nodect': 2, 'place': 'free'},
                 'resources_used': {'walltime': '37:26:00', 'cput': '2396:00:00', 'mem': '61gb',
                                    'ncpus': 64, 'cpupercent': 6390, 'vmem': '70gb'},
                 'comment': 'Job run at Tue Nov 17 at 16:34 and finished', 'stime': 'Tue Nov 17 16:34:25 2026',
                 'obittime': 'Thu Nov 19 06:01:27 2026', 'qtime': 'Tue Nov 17 16:30:01 2026', 'run_count': 1},
    '101.server1': {'Job_Name': 'relax-c\x1b[31m', 'Job_Owner': 'tester@login1', 'job_state': 'R', 'substate': 42,
                  'queue': 'workq', 'server': 'server1',
                  'Resource_List': {'ncpus': 64, 'mem': '128gb', 'walltime': '48:00:00'},
                  'resources_used': {'walltime': '07:02:00', 'ncpus': 64},
                  'stime': 'Fri Nov 20 10:09:28 2026', 'run_count': 1},
}
QSELECT = '97.server1\n98.server1\n99.server1\n101.server1\n100.server1\n'


def document(ids):
    return {'timestamp': 1795194770, 'pbs_version': '2026.1.0', 'pbs_server': 'server1,server2',
            'Jobs': {job_id: JOBS[job_id] for job_id in ids if job_id in JOBS}}


LISTING = ['-x', '-f', '-F', 'json', '1.server1']  # The one shape of a `qstat` call.


class FakePBS:
    def __init__(self, qselect=QSELECT, qstat=None, qselect_code=0, qstat_code=0, timeout=False,
                 qselect_error=b'qselect: refused'):
        self.qselect, self.qstat, self.calls = qselect, qstat, []
        self.qselect_error = qselect_error
        self.qselect_code, self.qstat_code, self.timeout = qselect_code, qstat_code, timeout

    def __call__(self, argv, timeout):
        # argv is the helper's: /bin/bash HELPER LIMIT CLIENT ARG...
        self.calls.append((list(argv), timeout))
        if self.timeout:
            raise subprocess.TimeoutExpired(argv, timeout)
        if os.path.basename(argv[3]) == 'qselect':
            return subprocess.CompletedProcess(argv, self.qselect_code, self.qselect.encode(), self.qselect_error)
        output = (json.dumps(document(argv[8:])).encode() if self.qstat is None else self.qstat)
        return subprocess.CompletedProcess(argv, self.qstat_code, output, b'qstat: Unknown Job Id 100.server1')


def install_tools(root, names):
    """Stand-ins for the PBS clients behind a symlinked bin directory, as on a cluster."""
    tools = root / 'opt-pbs' / 'bin_enabled'
    tools.mkdir(parents=True)
    (root / 'opt-pbs' / 'bin').symlink_to(tools)
    for name in names:
        path = tools / name
        path.write_text('#!/bin/sh\nexit 0\n')
        path.chmod(0o755)
    return root / 'opt-pbs' / 'bin'


class PBSNodeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.bin = install_tools(self.root, ('qselect', 'qstat'))
        self.config_root = self.root / 'node'
        self.spec = {'kind': 'pbs', 'queue': 'main',
                     'scheduler': {'qselect': str(self.bin / 'qselect'), 'qstat': str(self.bin / 'qstat')}}
        self.providers = {'host_provider': lambda: dict(HOST), 'runtime_provider': lambda: dict(RUNTIME)}

    def enrolled(self):
        return enroll(self.config_root, self.spec, **self.providers)

    def test_enrollment_records_identities_and_pinned_clients_without_a_store(self):
        config = self.enrolled()
        self.assertEqual((config['schema'], config['kind']), (3, 'pbs'))
        self.assertEqual(load_node(self.config_root), config)
        self.assertEqual(stat.S_IMODE((self.config_root / 'node.json').stat().st_mode), 0o600)
        self.assertEqual(sorted(path.name for path in self.config_root.iterdir()), ['node.json'])
        queue = config['queues']['main']
        self.assertEqual((queue['node_id'], queue['host_id'], queue['kind']), (config['node_id'], 'linux:' + 'ab' * 16, 'pbs'))
        self.assertEqual(config['scheduler']['qstat'], {
            'path': str(self.bin / 'qstat'), 'resolved_path': str(self.root / 'opt-pbs' / 'bin_enabled' / 'qstat')})
        self.assertNotIn('storages', config)
        with self.assertRaisesRegex(ValueError, 'never overwritten'):
            self.enrolled()

    def test_enrollment_and_validation_refuse_extra_authority(self):
        with self.assertRaises(ValueError):
            enroll(self.root / 'darwin', self.spec, host_provider=lambda: {
                'platform': 'darwin', 'hardware_id': '12345678-1234-1234-1234-123456789abc'},
                runtime_provider=lambda: dict(RUNTIME))
        for change in ({'storages': {}}, {'queue': 'bad alias'}, {'scheduler': {'qstat': 'qstat'}},
                       {'scheduler': {'qselect': str(self.bin / 'qselect'), 'qstat': 'qstat'}},
                       {'scheduler': {'qselect': str(self.bin / 'qselect'), 'qstat': str(self.root / 'missing')}}):
            with self.subTest(change=change), self.assertRaises((ValueError, OSError)):
                enroll(self.root / 'refused', {**self.spec, **change}, **self.providers)
        config = self.enrolled()
        for mutate in (lambda value: value.update(storages={}),
                       lambda value: value['queues'].update(extra=deepcopy(value['queues']['main'])),
                       lambda value: value['queues']['main'].update(schema=True),
                       lambda value: value['queues']['main'].update(node_id='cd' * 16),
                       lambda value: value['scheduler']['qstat'].update(path='qstat'),
                       lambda value: value.update(kind='slurm')):
            changed = deepcopy(config)
            mutate(changed)
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                check_node(changed, **self.providers)

    def test_enrolled_runtime_check_bound_is_validated_and_recorded(self):
        # #191: a runtime on a network filesystem may need more than the local 10 s.
        self.assertNotIn('runtime_observation_seconds', self.enrolled())
        config = enroll(self.root / 'slow', {**self.spec, 'runtime_observation_seconds': 30}, **self.providers)
        self.assertEqual(config['runtime_observation_seconds'], 30)
        self.assertEqual(load_node(self.root / 'slow'), config)
        self.assertTrue(check_node(config, **self.providers)['ready'])
        for value in (9, 61, 30.0, True, '30', None):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, 'runtime_observation_seconds'):
                    enroll(self.root / 'refused', {**self.spec, 'runtime_observation_seconds': value}, **self.providers)
                with self.assertRaisesRegex(ValueError, 'runtime_observation_seconds'):
                    check_node({**config, 'runtime_observation_seconds': value}, **self.providers)
        self.assertFalse((self.root / 'refused').exists())

    def test_enrolled_bound_reaches_both_runtime_scans(self):
        config = enroll(self.config_root, {**self.spec, 'runtime_observation_seconds': 45}, **self.providers)
        calls = []

        class Verifier:
            def verify(self, provider):
                return provider()

            def verify_request(self, provider, boundary_provider, request, *, response=False):
                boundary_provider({'record': None})
                return provider(request_boundary={})

        def observed(**kwargs):
            calls.append(('scan', kwargs.get('observation_seconds')))
            return dict(RUNTIME)

        def boundary(snapshot, **kwargs):
            calls.append(('boundary', kwargs.get('observation_seconds')))

        host = {'host_provider': self.providers['host_provider']}
        default = {key: value for key, value in config.items() if key != 'runtime_observation_seconds'}
        with patch.object(identity, 'runtime_observed', observed), \
                patch.object(identity, 'runtime_boundary_observed', boundary):
            self.assertTrue(check_node(config, runtime_verifier=Verifier(), **host)['ready'])
            self.assertTrue(check_node(config, runtime_verifier=Verifier(), operation='status', queue_alias='main',
                                       runtime_request={}, **host)['ready'])
            self.assertTrue(check_node(default, runtime_verifier=Verifier(), **host)['ready'])
        self.assertEqual(calls, [('scan', 45), ('boundary', 45), ('scan', 45), ('scan', None)])

    def test_enrolled_bound_replaces_the_local_deadline_in_a_real_scan(self):
        package = self.root / 'package'
        package.mkdir()
        (package / '__init__.py').write_text('value = 1\n')
        with patch('cmw.__file__', str(package / '__init__.py')), \
                patch.object(runtime_observation, 'MAX_OBSERVATION_SECONDS', -1):
            with self.assertRaisesRegex(runtime_observation.RuntimeRefusal, 'observation_deadline'):
                identity.runtime_observed()
            record, _ = identity.runtime_observed(observation_seconds=60)
        self.assertEqual(record['algorithm'], 'cmw-runtime-sha256-v1')

    def test_readiness_pins_clients_host_and_refuses_execution(self):
        config = self.enrolled()
        ready = check_node(config, **self.providers)
        self.assertTrue(ready['ready'], ready)
        self.assertEqual(ready['queues'], config['queues'])
        self.assertFalse(check_node(config, operation='execution', queue_alias='main', **self.providers)['ready'])
        moved = check_node(config, **{**self.providers, 'host_provider': lambda: {**HOST, 'hardware_id': 'cd' * 16}})
        self.assertFalse(moved['identity_ready'])
        replacement = self.root / 'opt-pbs' / 'bin_disabled'
        replacement.mkdir()
        for name in ('qselect', 'qstat'):
            (replacement / name).write_text('#!/bin/sh\nexit 0\n')
            (replacement / name).chmod(0o755)
        (self.root / 'opt-pbs' / 'bin').unlink()
        (self.root / 'opt-pbs' / 'bin').symlink_to(replacement)
        retargeted = check_node(config, **self.providers)
        self.assertEqual((retargeted['identity_ready'], retargeted['scheduler_ready'], retargeted['ready']), (True, False, False))

    def test_status_lists_own_jobs_verbatim(self):
        fake = FakePBS()
        pbs = pbs_status('/pbs/qselect', '/pbs/qstat', USER, run=fake)
        helper = ['/bin/bash', str(HELPER), str(MAX_OUTPUT)]
        self.assertEqual(fake.calls[0], (helper + ['/pbs/qselect', '-x', '-u', USER], QUERY_TIMEOUT))
        # IDs stay opaque and in the order qselect listed them; rows are that order reversed.
        self.assertEqual(fake.calls[1][0], helper + ['/pbs/qstat', '-x', '-f', '-F', 'json',
                                            '97.server1', '98.server1', '99.server1', '101.server1', '100.server1'])
        self.assertEqual([row['id'] for row in pbs['jobs']], ['101.server1', '99.server1', '98.server1'])
        self.assertEqual((pbs['foreign_skipped'], pbs['missing'], pbs['truncated']), (1, 1, False))
        self.assertEqual(pbs['counts'], {'queued': 0, 'running': 1, 'finished': 2, 'other': 0})
        running, finished, never = pbs['jobs']
        self.assertIsNone(never['exit_status'])
        self.assertEqual((never['substate'], never['phase']), (91, 'finished'))
        self.assertEqual(finished['exit_status'], 0)
        self.assertEqual(finished['requested']['select'], '2:ncpus=32:mpiprocs=32:mem=64gb')
        self.assertNotIn('vmem', finished['used'])
        self.assertEqual(running['name'], 'relax-c')
        self.assertEqual((running['elapsed'], never['elapsed']), ('07:02:00', None))
        self.assertEqual((pbs['kind'], pbs['version'], pbs['schema']), ('pbs', '2026.1.0', 1))
        self.assertEqual((pbs['reported_at'], pbs['servers']), (1795194770, 'server1,server2'))

    def test_status_fails_closed_on_scheduler_evidence(self):
        cases = {'malformed id': FakePBS(qselect='98.server1\n; rm -rf /\n'),
                 'qselect refused': FakePBS(qselect_code=1),
                 'qstat not json': FakePBS(qstat=b'Job Id: 98.server1\n'),
                 'qstat refused': FakePBS(qstat=b'', qstat_code=153),
                 'qstat jobs not a mapping': FakePBS(qstat=b'{"Jobs": []}'),
                 'helper refused': FakePBS(qselect_code=125, qselect_error=scheduler.HELPER_REFUSED + b'a reason\n'),
                 'client exited 125': FakePBS(qselect_code=125),
                 'timeout': FakePBS(timeout=True)}
        for name, fake in cases.items():
            with self.subTest(name), self.assertRaises(NodeError) as caught:
                pbs_status('/pbs/qselect', '/pbs/qstat', USER, run=fake)
            self.assertEqual(caught.exception.code, 'SCHEDULER_UNAVAILABLE')
            wanted = {'helper refused': 'helper refused qselect: a reason', 'client exited 125': 'qselect exited 125'}
            self.assertIn(wanted.get(name, ''), str(caught.exception))
        partial = FakePBS(qstat_code=153)
        self.assertEqual(len(pbs_status('/pbs/qselect', '/pbs/qstat', USER, run=partial)['jobs']), 3)
        empty = FakePBS(qselect='')
        self.assertEqual(pbs_status('/pbs/qselect', '/pbs/qstat', USER, run=empty)['jobs'], [])
        self.assertEqual(len(empty.calls), 1)
        many = FakePBS(qselect=''.join(f'{number}.server1\n' for number in range(1, MAX_JOBS + 6)))
        result = pbs_status('/pbs/qselect', '/pbs/qstat', USER, run=many)
        self.assertTrue(result['truncated'])
        self.assertEqual(many.calls[1][0][8], '6.server1')
        self.assertEqual(len(many.calls[1][0]) - 8, MAX_JOBS)

    def backend(self, config, readiness=None, **options):
        readiness = readiness or check_node(config, **self.providers)
        return SchedulerBackend(self.config_root, 'main', clock=lambda: 100.,
            identity_loader=lambda _: deepcopy(config), identity_checker=lambda _: deepcopy(readiness),
            boot_provider=lambda: 'boot-1', run=options.pop('run', FakePBS()), user=USER, **options)

    def test_backend_envelopes_are_compatible_and_read_only(self):
        config = self.enrolled()
        backend = self.backend(config)
        capabilities = backend.call('capabilities')
        validate_envelope(capabilities, 'capabilities')
        compatible_capabilities(capabilities)
        self.assertEqual(capabilities['result']['operations'], ['capabilities', 'status'])
        self.assertFalse(capabilities['result']['mutations_supported'])
        self.assertEqual(capabilities['result']['scheduler'], {
            'schema': 1, 'kind': 'pbs', 'read_only': True, 'poll_interval_seconds': 30, 'idle_exit_seconds': 120})
        status = backend.call('status')
        validate_envelope(status, 'status')
        self.assertEqual((status['node_id'], status['queue_id'], status['sequence']),
                         (config['node_id'], config['queues']['main']['queue_id'], 2))
        self.assertEqual(status['result']['state']['jobs'], [])
        self.assertEqual(status['result']['state']['controller']['kind'], 'scheduler')
        pbs = status['result']['state']['scheduler_report']
        self.assertEqual((len(pbs['jobs']), pbs['total'], pbs['next_offset'], pbs['size_limited']), (3, 3, None, False))
        second = backend.call('status', {'offset': 1, 'limit': 1})['result']['state']['scheduler_report']
        self.assertEqual(([row['id'] for row in second['jobs']], second['next_offset']), (['99.server1'], 2))
        for bad in ({'offset': -1}, {'offset': MAX_JOBS + 1}, {'limit': 0}, {'limit': True}, {'offset': '1'}):
            with self.subTest(params=bad), self.assertRaises(NodeError) as caught:
                backend.call('status', bad)
            self.assertEqual(caught.exception.code, 'INVALID_PARAMS')
        for operation, options, code in (('submit', {}, 'UNSUPPORTED_OPERATION'),
                                         ('lookup', {'params': {'id': 1}}, 'UNSUPPORTED_OPERATION'),
                                         ('control', {}, 'UNSUPPORTED_OPERATION'),
                                         ('not-an-operation', {}, 'UNSUPPORTED_OPERATION'),
                                         ('status', {'target': {'node_id': 'a' * 32}}, 'INVALID_TARGET'),
                                         ('status', {'params': {'unexpected': 1}}, 'INVALID_PARAMS')):
            with self.subTest(operation=operation, options=options), self.assertRaises(NodeError) as caught:
                backend.call(operation, **options)
            self.assertEqual(caught.exception.code, code)

    def test_full_status_page_fits_one_protocol_frame(self):
        config = self.enrolled()
        records = {f'{number}.server1': {'Job_Name': 'n' * 256, 'Job_Owner': 'tester@login1', 'job_state': 'F',
                                          'comment': 'c' * 512, 'queue': 'q' * 64, 'server': 's' * 64,
                                          'Resource_List': {key: 'r' * 64 for key in scheduler.REQUESTED},
                                          'resources_used': {key: 'u' * 64 for key in scheduler.USED},
                                          'qtime': 't' * 64, 'stime': 't' * 64, 'obittime': 't' * 64}
                   for number in range(1, MAX_JOBS + 1)}
        ids = ''.join(f'{job_id}\n' for job_id in records)
        fake = FakePBS(qselect=ids, qstat=json.dumps({'timestamp': 1, 'Jobs': records}).encode())
        backend = self.backend(config, run=fake)
        first = backend.call('status')
        self.assertLessEqual(len(encode(first)), MAX_FRAME)
        validate_envelope(first, 'status')
        pbs = first['result']['state']['scheduler_report']
        self.assertTrue(pbs['size_limited'])
        self.assertEqual((pbs['total'], pbs['next_offset']), (MAX_JOBS, len(pbs['jobs'])))
        self.assertEqual(pbs['jobs'][0]['id'], f'{MAX_JOBS}.server1')
        rest = backend.call('status', {'offset': pbs['next_offset']})['result']['state']['scheduler_report']
        self.assertEqual(rest['jobs'][0]['id'], f'{MAX_JOBS - len(pbs["jobs"])}.server1')

    def test_backend_refuses_unready_or_changed_identity(self):
        config = self.enrolled()
        ready = check_node(config, **self.providers)
        unready = {**ready, 'scheduler_ready': False, 'ready': False, 'errors': ['qstat: missing']}
        backend = self.backend(config, unready)
        self.assertFalse(backend.call('capabilities')['result']['readiness']['ready'])
        with self.assertRaises(NodeError) as caught:
            backend.call('status')
        self.assertEqual(caught.exception.code, 'NODE_NOT_READY')
        for readiness, code in (({**ready, 'identity_ready': False, 'identity_errors': ['moved']}, 'IDENTITY_CHANGED'),
                                ({**ready, 'runtime_ready': False, 'runtime_errors': ['differs']}, 'RUNTIME_MISMATCH')):
            with self.subTest(code=code), self.assertRaises(NodeError) as caught:
                self.backend(config, readiness).call('capabilities')
            self.assertEqual(caught.exception.code, code)
        backend = self.backend(config)
        backend.call('capabilities')
        backend._boot_provider = lambda: 'boot-2'
        with self.assertRaises(NodeError) as caught:
            backend.call('status')
        self.assertEqual(caught.exception.code, 'IDENTITY_CHANGED')
        local = {key: value for key, value in config.items() if key != 'kind'}
        with self.assertRaises(NodeError) as caught:
            self.backend(local, ready).call('capabilities')
        self.assertEqual(caught.exception.code, 'INVALID_QUEUE')

    def test_endpoint_serves_the_enrolled_pbs_kind(self):
        config = self.enrolled()
        self.assertIsInstance(default_backend(self.config_root, 'main'), SchedulerBackend)
        with self.assertRaises((ValueError, OSError)):
            default_backend(self.root / 'missing', 'main')
        request = {'protocol': 1, 'request_id': 'f' * 32, 'operation': 'status', 'target': None, 'params': {}}
        outgoing = io.BytesIO()
        serve(self.config_root, 'main', input_stream=io.BytesIO(json.dumps(request).encode() + b'\n'),
              output_stream=outgoing, backend_factory=lambda root, alias: self.backend(config))
        reply = json.loads(outgoing.getvalue())
        self.assertTrue(reply['ok'], reply)
        validate_envelope(reply['result'], 'status')

    def test_pinned_fake_clients_run_through_subprocess(self):
        fixture = self.root / 'qstat.json'
        fixture.write_text(json.dumps(document(JOBS)))
        clients = self.root / 'clients'
        clients.mkdir()
        ids = self.root / 'qselect.txt'
        ids.write_text(QSELECT)
        (clients / 'qselect').write_text(f'#!/bin/bash\n[[ "$*" == "-x -u {USER}" ]] || exit 2\n'
                                         f'cat {json.dumps(str(ids))}\n')
        (clients / 'qstat').write_text(f'#!/bin/bash\n[[ "$1 $2 $3 $4" == "-x -f -F json" ]] || exit 2\n'
                                       f'cat {json.dumps(str(fixture))}\n')
        for name in ('qselect', 'qstat'):
            (clients / name).chmod(0o755)
        pbs = pbs_status(str(clients / 'qselect'), str(clients / 'qstat'), USER)
        self.assertEqual([row['id'] for row in pbs['jobs']], ['101.server1', '99.server1', '98.server1'])

    def client(self, name, body):
        directory = self.root / 'helper-clients'
        directory.mkdir(exist_ok=True)
        path = directory / name
        path.write_text('#!/bin/bash\n' + body + '\n')
        path.chmod(0o755)
        return str(path)

    def test_helper_bounds_output_and_stderr_and_refuses_other_clients(self):
        flood = self.client('qstat', 'exec yes')
        started = time.monotonic()
        with patch.object(scheduler, 'MAX_OUTPUT', 4096), self.assertRaises(NodeError) as caught:
            scheduler._query(flood, LISTING, scheduler.run_helper)
        self.assertIn('exceeds its bound', str(caught.exception))
        self.assertLess(time.monotonic() - started, 10)
        noisy = self.client('qselect', 'head -c 20000 /dev/zero | tr "\\0" e >&2; exit 3')
        completed = scheduler._query(noisy, ['-x', '-u', USER], scheduler.run_helper)
        self.assertEqual((completed.returncode, len(completed.stderr)), (3, 4096))
        with self.assertRaises(NodeError) as caught:
            own = self.client('qselect', 'exit 3')
            scheduler.own_job_ids(own, USER)
        self.assertIn('qselect exited 3', str(caught.exception))
        for client in (self.client('echo', 'echo 1.server1'), 'qselect', str(self.root / 'helper-clients' / 'absent')):
            with self.subTest(client=client), self.assertRaises(NodeError) as caught:
                scheduler._query(client, [], scheduler.run_helper)
            self.assertIn('helper refused', str(caught.exception))
        # A client's own exit 125 is its answer, not a refusal to launch it.
        own = scheduler._query(self.client('qstat', 'echo own >&2; exit 125'), LISTING, scheduler.run_helper)
        self.assertEqual((own.returncode, own.stderr), (125, b'own\n'))

    def test_helper_timeout_stops_the_client_process_group(self):
        marker = self.root / 'client.pid'
        slow = self.client('qselect', f'echo $$ > {json.dumps(str(marker))}; exec sleep 30')
        with patch.object(scheduler, 'QUERY_TIMEOUT', 1), self.assertRaises(NodeError) as caught:
            scheduler.own_job_ids(slow, USER)
        self.assertIn('timed out', str(caught.exception))
        pid = int(marker.read_text())
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(.05)
        else:
            self.fail('PBS client survived the helper timeout')


class SubmittingNodeCase(unittest.TestCase):
    """An enrollable schema-4 node on fixture storage; `enroll` creates its PBS-owned queue."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.bin = install_tools(self.root, ('qselect', 'qstat', 'qsub', 'qdel'))
        self.storage = self.root / 'home' / 'calculations'
        self.storage.mkdir(parents=True)
        (self.root / 'private').mkdir()
        self.state = self.root / 'private' / 'queue'
        self.config_root = self.root / 'node'
        self.probe = str(runner_path('pbs/probe.sh'))
        self.spec = {'kind': 'pbs', 'queue': 'main', 'state': str(self.state),
                     'storages': {'home': str(self.storage)},
                     'profiles': {'probe': {'engine': 'Probe', 'runner': self.probe, 'max_cpus': 1}},
                     'scheduler': {**{name: str(self.bin / name) for name in ('qselect', 'qstat', 'qsub', 'qdel')},
                                   'max_walltime_seconds': 3600}}
        self.providers = {'host_provider': lambda: dict(HOST), 'runtime_provider': lambda: dict(RUNTIME)}
        self.checked = {**self.providers,
                        'storage_provider': lambda record: check_storage(record, probe=gpfs_volume, network=True)}

    def enroll(self, spec=None, root=None):
        return enroll(self.config_root if root is None else root, self.spec if spec is None else spec,
                      storage_provider=lambda path: identify_storage(path, probe=gpfs_volume, network=True),
                      **self.providers)


class SubmittingPBSNodeTests(SubmittingNodeCase):
    """Schema 4 (#81 Phase 2): the PBS-owned queue, network storage, typed profiles and qsub/qdel."""

    def test_enrollment_creates_a_pbs_owned_queue_and_pins_paths_by_statfs(self):
        config = self.enroll()
        self.assertEqual((config['schema'], config['kind'], config['filesystem_identity']), (4, 'pbs', 'statfs-v1'))
        self.assertEqual(load_node(self.config_root), config)
        self.assertEqual(sorted(path.name for path in self.config_root.iterdir()), ['node.json'])
        queue = config['queues']['main']
        self.assertEqual((queue['state'], queue['scheduler'], queue['identity']), (str(self.state), 'pbs', 'statfs-v1'))
        self.assertEqual(Store(self.state, scheduler='pbs').queue_identity(),
                         {key: value for key, value in queue.items() if key != 'state'})
        self.assertEqual(Store(self.state).owning_scheduler(), 'pbs')
        self.assertEqual(sorted(config['scheduler']), ['kind', 'max_walltime_seconds', 'qdel', 'qselect', 'qstat', 'qsub'])
        self.assertEqual(config['scheduler']['qsub']['resolved_path'], str(self.root / 'opt-pbs' / 'bin_enabled' / 'qsub'))
        self.assertEqual(config['storages']['home']['root_identity'],
                         [os.statvfs(self.storage).f_fsid, self.storage.stat().st_ino])
        profile = config['profiles']['probe']
        self.assertEqual((profile['engine'], profile['max_cpus'], profile['max_ranks']), ('Probe', 1, 1))
        self.assertEqual(profile['runner_identity']['identity'][:2], [os.statvfs(self.probe).f_fsid, os.stat(self.probe).st_ino])
        self.assertEqual({Path(item['path']).name for item in profile['dependencies']}, {'probe.sh', 'runtime_python.sh'})
        with self.assertRaisesRegex(ValueError, 'never overwritten'):
            self.enroll()

    def test_partial_unsafe_or_untyped_specs_are_refused_before_any_state(self):
        other = self.root / 'home' / 'other'
        other.mkdir()
        spaced = self.root / 'home' / 'with space'
        spaced.mkdir()
        tools = self.spec['scheduler']
        without = lambda value, key: {name: item for name, item in value.items() if name != key}
        observing = {'kind': 'pbs', 'queue': 'main', 'scheduler': without(without(tools, 'qdel'), 'max_walltime_seconds')}
        profile = self.spec['profiles']['probe']
        cases = {
            'no state': without(self.spec, 'state'), 'no storage': without(self.spec, 'storages'),
            'no profiles': without(self.spec, 'profiles'), 'no qdel': {**self.spec, 'scheduler': without(tools, 'qdel')},
            'no walltime limit': {**self.spec, 'scheduler': without(tools, 'max_walltime_seconds')},
            'qsub without a queue': observing,
            'two storages': {**self.spec, 'storages': {'home': str(self.storage), 'other': str(other)}},
            'command profile': {**self.spec, 'profiles': {'run': {**profile, 'engine': 'Command'}}},
            'two cpus': {**self.spec, 'profiles': {'probe': {**profile, 'max_cpus': 2}}},
            'unpackaged runner': {**self.spec, 'profiles': {'probe': {**profile, 'runner': str(self.bin / 'qsub')}}},
            'state in storage': {**self.spec, 'state': str(self.storage / 'queue')},
            'storage in state': {**self.spec, 'state': str(self.root / 'home')},
            'unsafe state': {**self.spec, 'state': str(self.root / 'private' / 'my queue')},
            'unsafe storage': {**self.spec, 'storages': {'home': str(spaced)}},
            'relative state': {**self.spec, 'state': 'queue'},
            'poll interval 1': {**self.spec, 'scheduler': {**tools, 'poll_interval_seconds': 1}}}
        for value in (59, 31 * 24 * 3600 + 1, 3600.0, True, '3600'):
            cases[f'walltime {value!r}'] = {**self.spec, 'scheduler': {**tools, 'max_walltime_seconds': value}}
        for name, spec in cases.items():
            with self.subTest(name), self.assertRaises((ValueError, OSError)):
                self.enroll(spec, self.root / 'refused')
        self.assertFalse((self.root / 'refused').exists())
        self.assertFalse(self.state.exists())

    def test_a_configuration_error_leaves_no_queue_to_refuse_a_corrected_retry(self):
        tools = self.spec['scheduler']
        with self.assertRaises(ValueError):
            self.enroll({**self.spec, 'scheduler': {**tools, 'poll_interval_seconds': 1}})
        self.assertFalse(self.state.exists())
        config = self.enroll({**self.spec, 'scheduler': {**tools, 'poll_interval_seconds': 60}})
        self.assertEqual((config['schema'], config['scheduler']['poll_interval_seconds']), (4, 60))

    def test_default_state_root_is_refused(self):
        with patch.dict(os.environ, {'CMW_JOBS_STATE': str(self.state)}), \
                self.assertRaisesRegex(JobsError, 'own state root'):
            self.enroll()
        self.assertFalse(self.state.exists())

    def test_readiness_checks_the_queue_storage_profiles_and_all_four_clients(self):
        config = self.enroll()
        ready = check_node(config, **self.checked)
        self.assertTrue(ready['ready'], ready)
        self.assertEqual((ready['storage_ready'], ready['profiles_ready']), (True, True))
        self.assertEqual(sorted(ready['scheduler']), ['qdel', 'qselect', 'qstat', 'qsub'])
        status = check_node(config, operation='status', queue_alias='main', **self.providers)
        self.assertTrue(status['ready'], status)
        self.assertNotIn('storages', status)
        self.assertFalse(check_node(config, operation='execution', queue_alias='main', **self.providers)['ready'])
        changed = deepcopy(config)
        changed['profiles']['probe']['runner_identity']['sha256'] = '0' * 64
        result = check_node(changed, **self.checked)
        self.assertEqual((result['profiles_ready'], result['ready']), (False, False))
        (self.root / 'opt-pbs' / 'bin_enabled' / 'qdel').unlink()
        self.assertEqual(check_node(config, **self.checked)['scheduler_ready'], False)

    def test_replaced_queue_database_is_an_identity_change(self):
        config = self.enroll()
        database = self.state / 'queue.sqlite3'
        shutil.copy2(database, self.root / 'copy.sqlite3')
        os.replace(self.root / 'copy.sqlite3', database)
        result = check_node(config, operation='status', queue_alias='main', **self.providers)
        self.assertEqual((result['identity_ready'], result['ready']), (False, False))

    def test_validation_refuses_changed_or_mixed_records(self):
        config = self.enroll()
        observing = enroll(self.root / 'observing', {'kind': 'pbs', 'queue': 'main', 'scheduler': {
            name: str(self.bin / name) for name in ('qselect', 'qstat')}}, **self.providers)
        mutations = {
            'queue scheduler': lambda value: value['queues']['main'].update(scheduler='slurm'),
            'queue identity kind': lambda value: value['queues']['main'].update(identity='device'),
            'node identity kind': lambda value: value.update(filesystem_identity='device'),
            'observing queue record': lambda value: value['queues'].update(main=observing['queues']['main']),
            'missing qsub': lambda value: value['scheduler'].pop('qsub'),
            'walltime limit': lambda value: value['scheduler'].update(max_walltime_seconds=0),
            'local storage': lambda value: value['storages']['home'].update(local=True),
            'second storage': lambda value: value['storages'].update(other=deepcopy(value['storages']['home'])),
            'command profile': lambda value: value['profiles']['probe'].update(engine='Command'),
            'profile cpus': lambda value: value['profiles']['probe'].update(max_cpus=2),
            'no profiles': lambda value: value.pop('profiles'),
            'schema 3 with storage': lambda value: value.update(schema=3)}
        for name, mutate in mutations.items():
            changed = deepcopy(config)
            mutate(changed)
            with self.subTest(name), self.assertRaises(ValueError):
                check_node(changed, **self.checked)

    def test_probe_runner_prints_facts_and_refuses_arguments(self):
        refused = subprocess.run(['/bin/bash', self.probe, 'extra'], capture_output=True, timeout=10)
        self.assertEqual(refused.returncode, 64)
        stub = self.root / 'stub'
        stub.mkdir()
        (stub / 'sleep').write_text('#!/bin/sh\nexit 0\n')
        (stub / 'sleep').chmod(0o755)
        environment = {**os.environ, 'PATH': f"{stub}:{os.environ['PATH']}", 'PBS_JOBID': '7.server1'}
        result = subprocess.run(['/bin/bash', self.probe], capture_output=True, timeout=10, env=environment)
        self.assertEqual(result.returncode, 0, result.stderr)
        facts = dict(line.split('=', 1) for line in result.stdout.decode().splitlines())
        self.assertEqual(facts['pbs_jobid'], '7.server1')
        self.assertTrue({'machine_id', 'boot_id', 'session', 'process_group', 'working_directory',
                         'directory_device_inode', 'filesystem_id_type', 'cgroup'} <= set(facts))


class HeldSubmissionCase(SubmittingNodeCase):
    """An enrolled submitting node with a backend, and requests as the frontend sends them."""

    def setUp(self):
        super().setUp()
        volume = patch('cmw.nodes.storage.network_volume', gpfs_volume)
        volume.start()
        self.addCleanup(volume.stop)
        self.config = self.enroll()
        self.namespace = self.storage / ('cmw-' + self.config['node_id'])
        self.queue_id = self.config['queues']['main']['queue_id']
        self.pbs = FakePBS()
        self.backend = self.open()

    def open(self, checker=None):
        checked = lambda config: check_node(config, operation='status', queue_alias='main', **self.providers)
        return SchedulerBackend(self.config_root, 'main', clock=lambda: 100., identity_checker=checker or checked,
                                boot_provider=lambda: 'boot-1', run=self.pbs, user=USER)

    def request(self, manifest=None, **changes):
        value = {'schema': 1, 'request_id': uuid4().hex, 'node_id': self.config['node_id'], 'queue_id': self.queue_id,
                 'storage': 'home', 'profile': 'probe', 'engine': 'Probe', 'name': 'probe',
                 'resources': {'cpus': 1, 'memory_gib': 0.5, 'walltime_seconds': 60},
                 'manifest': manifest or {'schema': 1, 'node_id': self.config['node_id'], 'queue_id': self.queue_id,
                                          'files': [], 'potcar_authorized': False},
                 'intent': 'held', 'dependencies_complete': True}
        value.update(changes)
        return value

    def mutate(self, operation, params, request_id=None, backend=None):
        """As the frontend sends it: with the guard from a fresh `capabilities` reply."""
        backend = backend or self.backend
        verified = backend.call('capabilities')
        guard = {'node_id': self.config['node_id'], 'queue_id': self.queue_id, 'host_id': self.config['host_id'],
                 'runtime_id': self.config['runtime']['fingerprint'], 'clock_id': verified['clock_id']}
        return backend.call(operation, {**params, '_endpoint': guard}, request_id=request_id or uuid4().hex)['result']

    def publish(self, spec, spool=None):
        names = {'storage': 'home', 'request_id': spec['request_id']}
        begun = self.mutate('transfer.begin', {**names, 'manifest': spec['manifest']})
        for path in Path(spool).glob('*.bin') if spool else ():
            shutil.copy(path, Path(begun['incoming_path']) / path.name)  # What SFTP uploads.
        return self.mutate('transfer.publish', {**names, 'manifest_digest': begun['manifest_digest']})

    def submit(self, spec=None):
        spec = spec or self.request()
        self.publish(spec)
        return self.mutate('submit', {'spec': spec}, spec['request_id'])['job']

    def refused(self, call, code):
        with self.assertRaises(NodeError) as caught:
            call()
        self.assertEqual(caught.exception.code, code, caught.exception)
        return str(caught.exception)


class HeldSubmissionTests(HeldSubmissionCase):
    """Held submission on a submitting node (#81 S10): staged and registered, and PBS is never told."""

    def test_capabilities_offer_submission_release_and_cancel_but_no_controller(self):
        capabilities = self.backend.call('capabilities')
        validate_envelope(capabilities, 'capabilities')
        compatible_capabilities(capabilities)
        result = capabilities['result']
        self.assertEqual(result['operations'], ['capabilities', 'status', 'lookup', 'show', 'logs',
            'progress', 'history', 'history.release', 'locations', 'review.preview', 'review.start', 'review.poll',
            'review.cancel', 'fetch.prepare', 'fetch.complete', 'request',
            'submit.parent', 'submit.check', 'submit.preview', 'submit', 'transfer.begin', 'transfer.publish',
            'transfer.lookup', 'control.preview', 'control'])
        self.assertTrue(result['mutations_supported'])
        self.assertEqual(result['scheduler'], {'schema': 1, 'kind': 'pbs', 'read_only': False,
            'poll_interval_seconds': 30, 'idle_exit_seconds': 120, 'max_walltime_seconds': 3600,
            'controls': ['cancel', 'release']})
        self.assertEqual(result['reconciliation'], {'at': 100., 'problems': []})
        self.assertEqual(result['native_manifests']['engines'], [])  # The probe takes none.
        self.assertEqual(result['result_review'], {'schema': 1, 'async': True, 'model': 'ReviewRecord'})
        self.assertIsInstance(default_backend(self.config_root, 'main'), SchedulerBackend)
        for operation in ('observe', 'sources.inspect', 'successor.plan', 'doctor.inspect'):
            with self.subTest(operation=operation):
                self.refused(lambda: self.backend.call(operation), 'UNSUPPORTED_OPERATION')

    def test_a_verified_bundle_registers_one_inert_held_job(self):
        source = self.root / 'facts.txt'
        source.write_text('support file\n')
        spool = prepare_local_bundle(self.root / 'spool', [{'source': str(source), 'path': 'support/facts.txt',
            'role': 'support'}], node_id=self.config['node_id'], queue_id=self.queue_id)
        spec = self.request(spool['manifest'])
        plan = self.backend.call('submit.preview', {'spec': spec})['result']
        self.assertEqual((plan['intent'], plan['argv']), ('Hold', [self.probe]))
        self.assertIn('release to PBS', plan['execution'])
        self.assertEqual(self.backend.call('submit.check', {'spec': spec})['result']['status'], 'UNASSESSED')
        self.assertFalse(self.namespace.exists())  # Neither one stages anything.
        self.refused(lambda: self.mutate('submit', {'spec': spec}, spec['request_id']), 'INVALID_SUBMISSION')
        receipt = self.publish(spec, spool['spool'])
        self.assertEqual((Path(receipt['published_root']) / 'support/facts.txt').read_text(), 'support file\n')
        registered = self.mutate('submit', {'spec': spec}, spec['request_id'])
        job = registered['job']
        self.assertEqual((registered['status'], registered['replayed'], job['status'], job['engine']),
                         ('REGISTERED', False, 'Hold', 'Probe'))
        self.assertEqual(job['resources'], {'cpus': 1, 'memory_gib': 0.5, 'mpi_ranks': 1, 'threads_per_rank': 1,
                                            'walltime_seconds': 60})
        # Logs and evidence belong on the storage: compute nodes never open the queue root (S08).
        attempt = self.namespace / 'attempts' / job['attempt_id']
        self.assertEqual(job['attempt_directory'], str(attempt))
        self.assertEqual(job['logs'], {name: str(attempt / 'pbs-1' / f'{name}.log') for name in ('stdout', 'stderr')})
        self.assertFalse(attempt.parent.exists())
        self.assertEqual([path.name for path in self.state.iterdir()], ['queue.sqlite3'])
        work = Path(job['cwd'])
        self.assertEqual(work, self.namespace / 'runs' / spec['request_id'])
        self.assertEqual(job['node_submission']['working_identity'],
                         {'identity': 'statfs-v1', 'pin': [os.statvfs(work).f_fsid, work.stat().st_ino]})
        self.assertEqual(self.pbs.calls, [])  # Nothing so far has asked PBS anything.
        again = self.mutate('submit', {'spec': spec}, spec['request_id'])
        self.assertEqual((again['replayed'], again['job']['attempt_id']), (True, job['attempt_id']))
        self.refused(lambda: self.mutate('submit', {'spec': {**spec, 'name': 'other'}}, spec['request_id']),
                     'REQUEST_CONFLICT')
        found = self.backend.call('request', {'request_id': spec['request_id']})['result']['request']
        self.assertEqual((found['operation'], found['result']['attempt_id']), ('submit', job['attempt_id']))

    def test_status_lists_held_jobs_beside_the_scheduler_report(self):
        before = self.backend.call('status')['result']
        self.assertEqual((before['state']['jobs'], before['job_count']), ([], 0))
        job = self.submit()
        status = self.backend.call('status')
        validate_envelope(status, 'status')
        result = status['result']
        row, = result['state']['jobs']
        self.assertEqual((row['id'], row['status'], row['elapsed'], 'scheduler' in row), (job['id'], 'Hold', None, False))
        self.assertEqual((result['job_count'], result['status_counts'], result['has_more']), (1, {'Hold': 1}, False))
        self.assertNotEqual(result['queue_revision'], before['queue_revision'])
        self.assertEqual(len(result['state']['scheduler_report']['jobs']), 3)
        self.assertEqual(result['state']['free_space']['storage'], 'home')
        self.assertIn('submitted by CMW, run by PBS · CMW Hold 1',
                      managed_text(result['state']['jobs'], result['state']['scheduler_report']))
        found = self.backend.call('lookup', {'id': row['display_id']})['result']
        self.assertEqual(found['target'], row['target'])
        self.assertEqual(self.backend.call('show', target=row['target'])['result']['job']['name'], 'probe')
        log = self.backend.call('logs', {'stream': 'stderr'}, row['target'])['result']
        self.assertEqual((log['status'], log['node_path']), ('NOT_CREATED', job['logs']['stderr']))
        self.refused(lambda: self.backend.call('show', target={**row['target'], 'attempt_id': 'a' * 32}), 'ATTEMPT_CHANGED')
        self.refused(lambda: self.backend.call('lookup', {'id': 1}, row['target']), 'INVALID_TARGET')

    def test_open_jobs_come_first_and_pages_stay_within_the_shared_budget(self):
        jobs = [self.submit() for _ in range(3)]
        with self.backend.store.transaction() as con:
            ended = Store.get(con, jobs[2]['id'])
            ended['status'] = 'Cancelled'
            Store.save(con, ended)
        listed = lambda **params: self.backend.call('status', params)['result']
        self.assertEqual([row['id'] for row in listed()['state']['jobs']], [jobs[1]['id'], jobs[0]['id'], jobs[2]['id']])
        size = max(scheduler._encoded(row) for row in listed()['state']['jobs'])
        with patch.object(scheduler, 'MAX_MANAGED_BYTES', 2 * size + 10):
            first = listed()
            rest = listed(offset=2)
        self.assertEqual(([row['id'] for row in first['state']['jobs']], first['has_more'], first['job_count']),
                         ([jobs[1]['id'], jobs[0]['id']], True, 3))
        self.assertEqual(([row['id'] for row in rest['state']['jobs']], rest['has_more']), ([jobs[2]['id']], False))
        taken = sum(scheduler._encoded(row) for row in listed()['state']['jobs'])
        with patch.object(scheduler, 'MAX_PAGE_BYTES', taken + 10):  # The report gets only what CMW's rows leave.
            report = listed()['state']['scheduler_report']
        self.assertEqual((report['jobs'], report['size_limited'], report['next_offset']), ([], True, 0))

    def test_refused_specifications_stage_and_register_nothing(self):
        resources = self.request()['resources']
        cases = {'no walltime': {'resources': {'cpus': 1, 'memory_gib': 1}},
                 'over the enrolled walltime': {'resources': {**resources, 'walltime_seconds': 3601}},
                 'fractional walltime': {'resources': {**resources, 'walltime_seconds': 60.5}},
                 'memory below one MiB steps': {'resources': {**resources, 'memory_gib': 0.1}},
                 'two cpus': {'resources': {**resources, 'cpus': 2}},
                 'two nodes': {'resources': {**resources, 'nodes': 2}},
                 'no node': {'resources': {**resources, 'nodes': 0}},
                 'arguments': {'arguments': ['extra']}, 'untyped command': {'engine': 'Command'},
                 'unknown profile': {'profile': 'vasp'},
                 'progress sources': {'progress_sources': [{'role': 'x', 'path': {'run': 'x'}}]},
                 'native manifest': {'native': {'id': '1'}}}
        for name, changes in cases.items():
            spec = self.request(**changes)
            for operation in ('submit.check', 'submit.preview'):
                with self.subTest(name, operation=operation), self.assertRaises(ValueError):
                    self.backend.call(operation, {'spec': spec})
            with self.subTest(name), self.assertRaises(ValueError):
                self.mutate('submit', {'spec': spec}, spec['request_id'])
        self.refused(lambda: self.backend.call('submit', {'spec': self.request()}, request_id='a' * 32), 'ENDPOINT_CHANGED')
        self.assertFalse(self.namespace.exists())
        self.assertEqual(self.backend.call('status')['result']['job_count'], 0)

    def test_a_given_node_count_is_recorded_and_an_absent_one_is_not_invented(self):
        plain = self.request()
        counted = self.request(resources={**plain['resources'], 'nodes': 1})
        self.assertEqual([self.submit(spec)['resources'].get('nodes') for spec in (plain, counted)], [None, 1])

    def test_changed_storage_or_profile_refuses_submission(self):
        spec = self.request()
        self.publish(spec)
        changed = deepcopy(self.config)
        changed['profiles']['probe']['runner_identity']['sha256'] = '0' * 64
        (self.config_root / 'node.json').write_text(json.dumps(changed))
        self.assertIn('Pinned runner', self.refused(
            lambda: self.mutate('submit', {'spec': spec}, spec['request_id']), 'NOT_READY'))
        (self.config_root / 'node.json').write_text(json.dumps(self.config))
        self.storage.rename(self.root / 'home' / 'moved')
        self.storage.mkdir()
        self.refused(lambda: self.mutate('submit', {'spec': spec}, spec['request_id']), 'NOT_READY')
        self.refused(lambda: self.publish(self.request()), 'STORAGE_UNAVAILABLE')
        self.assertEqual(list(self.storage.iterdir()), [])

    def test_staging_is_pinned_by_statfs_and_publishes_without_the_no_replace_flag(self):
        self.publish(self.request())
        owner = json.loads((self.namespace / 'owner.json').read_text())
        self.assertEqual((owner['schema'], owner['filesystem_identity']), (2, 'statfs-v1'))
        self.assertEqual(owner['identity'], [os.statvfs(self.namespace).f_fsid, self.namespace.stat().st_ino])
        unsupported = OSError(errno.EINVAL, 'Invalid argument')
        with patch('cmw.nodes.transfer._rename_exclusive', side_effect=unsupported):
            self.assertEqual(self.publish(self.request())['status'], 'PUBLISHED')
            taken = self.request()

            def appears(*_):
                (self.namespace / 'prepared' / taken['request_id']).mkdir()
                raise unsupported
            with patch('cmw.nodes.transfer._rename_exclusive', side_effect=appears), self.assertRaises(FileExistsError):
                self.publish(taken)
        (self.namespace / 'owner.json').write_text(json.dumps({**owner, 'filesystem_identity': 'device'}))
        self.refused(lambda: self.publish(self.request()), 'STORAGE_CHANGED')

    def test_a_briefly_locked_queue_is_unavailable_not_a_changed_identity(self):
        self.submit()
        con = sqlite3.connect(self.state / 'queue.sqlite3', isolation_level=None)
        self.addCleanup(con.close)
        con.execute('BEGIN EXCLUSIVE')
        self.refused(lambda: self.backend.call('status'), 'QUEUE_UNAVAILABLE')
        con.execute('ROLLBACK')
        self.assertEqual(self.backend.call('status')['result']['job_count'], 1)
        # After a mutation ran, the same condition leaves its outcome unknown until it is looked up.
        spec, answers = self.request(), []
        self.publish(spec)

        def checker(config):
            answers.append(None)
            ready = check_node(config, operation='status', queue_alias='main', **self.providers)
            unreadable = {**ready, 'queue_read_unavailable': True, 'identity_ready': False, 'identity_errors': ['locked']}
            return unreadable if len(answers) == 5 else ready  # Opened, capabilities twice, before submit, after it.
        backend = self.open(checker)
        self.refused(lambda: self.mutate('submit', {'spec': spec}, spec['request_id'], backend), 'OUTCOME_UNKNOWN')
        found = self.backend.call('request', {'request_id': spec['request_id']})['result']['request']
        self.assertEqual(found['result']['status'], 'Hold')

    def test_only_this_node_adds_to_the_queue(self):
        for arguments in ({}, {'walltime_seconds': 60}, {'walltime_seconds': 60, 'attempts_root': self.storage}):
            with self.subTest(arguments), self.assertRaisesRegex(JobsError, 'only typed submissions'):
                self.backend.store.add(argv=['/bin/true'], cwd=self.storage, name='local', **arguments)
        local = Store(self.root / 'private' / 'local')
        with self.assertRaisesRegex(JobsError, 'only to a PBS node queue'):
            local.add(argv=['/bin/true'], cwd=self.storage, name='local', walltime_seconds=60)
        with self.assertRaisesRegex(JobsError, 'only to a PBS node queue'):
            local.add(argv=['/bin/true'], cwd=self.storage, name='local', nodes=2)
        self.assertFalse(local.path.exists())


if __name__ == '__main__':
    unittest.main()
