"""Identity-preserving runtime switch of an enrolled node and its frontend re-pin."""
from contextlib import redirect_stdout
from copy import deepcopy
import fcntl
import io
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from cmw.cli import main
from cmw.core.locks import acquire_lock, release_lock
from cmw.jobs.store import Store
from cmw.nodes.connections import read_connections, save_connection
from cmw.nodes.identity import check_node, enroll, load_node
from cmw.nodes.protocol import NodeError
from cmw.nodes.runtime_switch import LOCK_NAME, switch_runtime
from cmw.jobs.runner_assets import file_identity, runner_path
from cmw.nodes.storage import check_storage, identify_storage
from tests.cluster_site import InventedSite
from tests.nodes.test_identity import HOST, RUNTIME
from tests.nodes.test_queue_identity import held_pbs_job
from tests.nodes.test_scheduler import HOST as LINUX_HOST, install_tools
from tests.nodes.test_storage import gpfs_volume, volume


NEW_RUNTIME = {**RUNTIME, 'fingerprint': 'c' * 64, 'package_sha256': 'd' * 64,
               'package_origin': '/fixture/new/package', 'executable': '/fixture/new/python'}


class RuntimeSwitchTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='cmw-runtime-switch-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.storage = self.root / 'scratch'
        self.storage.mkdir()
        self.runner = self.root / 'benign-command'
        self.runner.write_text('#!/bin/sh\nexit 0\n')
        self.runner.chmod(0o700)
        self.interpreter = self.root / 'synthetic-python'
        self.interpreter.write_text('#!/bin/sh\n# synthetic placeholder; never executed\nexit 0\n')
        self.interpreter.chmod(0o700)
        self.node = self.root / 'node'
        self.state = self.root / 'queue'
        self.profiles = {'benign': {'engine': 'Command', 'runner': str(self.runner), 'max_cpus': 2}}
        self.providers = {'host_provider': lambda: dict(HOST),
                          'storage_provider': lambda record: check_storage(record, probe=volume)}
        self.config = enroll(self.node, {'queues': {'main': str(self.state)}, 'storages': {'scratch': str(self.storage)},
                                         'profiles': self.profiles},
                             host_provider=lambda: dict(HOST), runtime_provider=lambda: dict(RUNTIME),
                             storage_provider=lambda path: identify_storage(path, probe=volume))
        self.before = (self.node / 'node.json').read_bytes()

    def spec(self, **changes):
        return {'expected_runtime': RUNTIME['fingerprint'], 'profiles': deepcopy(self.profiles), **changes}

    def switch(self, spec=None, *, apply=False, runtime=NEW_RUNTIME):
        return switch_runtime(self.node, self.spec() if spec is None else spec, apply=apply,
                              runtime_provider=lambda: dict(runtime), **self.providers)

    def assertUnchanged(self):
        self.assertEqual((self.node / 'node.json').read_bytes(), self.before)
        self.assertFalse((self.node / 'history').exists())

    def test_preview_reports_the_switch_without_writing(self):
        result = self.switch()
        self.assertEqual(result['status'], 'READY')
        self.assertEqual(result['blockers'], [])
        self.assertEqual(result['runtime']['from']['fingerprint'], RUNTIME['fingerprint'])
        self.assertEqual(result['runtime']['to']['fingerprint'], NEW_RUNTIME['fingerprint'])
        self.assertIn('runtime_fingerprint', result['profiles']['benign']['changed'])
        self.assertEqual(result['queues']['main']['jobs'], {'terminal': 0, 'pending': 0, 'active': 0})
        self.assertIsNone(result['archive'])
        self.assertUnchanged()

    def test_apply_keeps_identities_and_archives_the_previous_pin(self):
        queue = Store(self.state).queue_identity()
        result = self.switch(apply=True)
        self.assertEqual(result['status'], 'SWITCHED')
        switched = load_node(self.node)
        self.assertEqual(switched['runtime'], NEW_RUNTIME)
        self.assertEqual(switched['profiles']['benign']['runtime_fingerprint'], NEW_RUNTIME['fingerprint'])
        for key in ('node_id', 'host_id', 'host', 'queues', 'storages'):
            self.assertEqual(switched[key], self.config[key], key)
        self.assertEqual(Store(self.state).queue_identity(), queue)
        archive = Path(result['archive'])
        self.assertEqual(archive.read_bytes(), self.before)
        self.assertEqual(stat.S_IMODE(archive.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(archive.parent.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((self.node / 'node.json').stat().st_mode), 0o600)
        self.assertFalse((self.node / LOCK_NAME).exists())
        self.assertTrue(check_node(switched, runtime_provider=lambda: dict(NEW_RUNTIME), **self.providers)['ready'])
        self.assertFalse(check_node(switched, runtime_provider=lambda: dict(RUNTIME), **self.providers)['ready'])
        # Rolling back is the same supported operation in the other direction.
        back = switch_runtime(self.node, self.spec(expected_runtime=NEW_RUNTIME['fingerprint']), apply=True,
                              runtime_provider=lambda: dict(RUNTIME), **self.providers)
        self.assertEqual(back['status'], 'SWITCHED')
        self.assertEqual(load_node(self.node)['runtime'], RUNTIME)

    def test_refusals_leave_the_enrollment_untouched(self):
        cases = {
            'RUNTIME_CHANGED': (self.spec(expected_runtime='e' * 64), NEW_RUNTIME),
            'RUNTIME_UNCHANGED': (self.spec(), RUNTIME),
            'PROFILE_MISMATCH': (self.spec(profiles={}), NEW_RUNTIME),
            'INVALID_SPEC': (None, NEW_RUNTIME)}
        engine = self.spec()
        engine['profiles']['benign']['engine'] = 'VASP'
        for code, (spec, runtime) in {**cases, 'PROFILE_MISMATCH engine': (engine, NEW_RUNTIME)}.items():
            for apply in (False, True):
                with self.subTest(code=code, apply=apply), self.assertRaises(ValueError) as raised:
                    switch_runtime(self.node, {'unexpected': True} if spec is None else spec, apply=apply,
                                   runtime_provider=lambda runtime=runtime: dict(runtime), **self.providers)
                if isinstance(raised.exception, NodeError) and code != 'INVALID_SPEC':
                    self.assertEqual(raised.exception.code, code.split()[0])
        self.assertUnchanged()

    def test_interpreter_pin_cannot_be_dropped(self):
        pinned = {'benign': {**self.profiles['benign'], 'schema': 2, 'runner_interpreter': str(self.interpreter)}}
        node = self.root / 'pinned-node'
        enroll(node, {'queues': {'main': str(self.root / 'pinned-queue')}, 'storages': {'scratch': str(self.storage)},
                      'profiles': pinned}, host_provider=lambda: dict(HOST), runtime_provider=lambda: dict(RUNTIME),
               storage_provider=lambda path: identify_storage(path, probe=volume))
        with self.assertRaises(NodeError) as raised:
            switch_runtime(node, self.spec(), runtime_provider=lambda: dict(NEW_RUNTIME), **self.providers)
        self.assertEqual(raised.exception.code, 'PROFILE_MISMATCH')
        result = switch_runtime(node, self.spec(profiles=pinned), apply=True,
                                runtime_provider=lambda: dict(NEW_RUNTIME), **self.providers)
        self.assertEqual(result['profiles']['benign']['runner_interpreter'],
                         {'from': str(self.interpreter), 'to': str(self.interpreter)})
        self.assertEqual(load_node(node)['schema'], 2)

    def test_open_work_or_a_running_controller_blocks_the_switch(self):
        job = Store(self.state).add(argv=['/bin/echo', 'benign fixture'], cwd=self.root, name='Pending fixture', hold=True)
        result = self.switch()
        self.assertEqual(result['status'], 'BLOCKED')
        self.assertEqual(result['queues']['main']['jobs']['pending'], 1)
        self.assertIn('non-terminal jobs', result['blockers'][0])
        with self.assertRaises(NodeError) as raised:
            self.switch(apply=True)
        self.assertEqual(raised.exception.code, 'RUNTIME_SWITCH_REFUSED')
        self.assertUnchanged()
        Store(self.state).change(job['id'], 'cancel', confirm=True)
        self.assertEqual(self.switch()['status'], 'READY')
        with open(self.state / 'controller.lock', 'w') as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            result = self.switch()
            self.assertEqual(result['status'], 'BLOCKED')
            self.assertIn('controller is running', result['blockers'][0])
            with self.assertRaises(NodeError):
                self.switch(apply=True)
        self.assertUnchanged()

    def test_a_concurrent_node_change_refuses_and_an_unchanged_host_is_required(self):
        owner = acquire_lock(self.node / LOCK_NAME, job_id='fixture')
        try:
            with self.assertRaises(NodeError) as raised:
                self.switch(apply=True)
            self.assertEqual(raised.exception.code, 'NODE_BUSY')
        finally:
            release_lock(self.node / LOCK_NAME, token=owner.token)
        moved = {**self.providers, 'host_provider': lambda: {**HOST, 'hardware_id': 'another-host'}}
        result = switch_runtime(self.node, self.spec(), runtime_provider=lambda: dict(NEW_RUNTIME), **moved)
        self.assertEqual(result['status'], 'BLOCKED')
        with self.assertRaises(NodeError):
            switch_runtime(self.node, self.spec(), apply=True, runtime_provider=lambda: dict(NEW_RUNTIME), **moved)
        self.assertUnchanged()

    def test_the_real_runtime_must_run_isolated(self):
        with patch('cmw.nodes.runtime_switch.sys') as fake:
            fake.flags.isolated, fake.flags.dont_write_bytecode = 0, 1
            with self.assertRaises(NodeError) as raised:
                switch_runtime(self.node, self.spec(), **self.providers)
        self.assertEqual(raised.exception.code, 'UNSAFE_RUNTIME')
        self.assertUnchanged()

    def test_cli_preview_exit_codes(self):
        spec = self.root / 'switch.json'
        spec.write_text(json.dumps(self.spec()))
        for status, code in (('READY', 0), ('BLOCKED', 2)):
            with self.subTest(status=status), patch('cmw.nodes.runtime_switch.switch_runtime',
                                                    return_value={'status': status}) as called:
                output = io.StringIO()
                with redirect_stdout(output):
                    self.assertEqual(main(['nodes', 'switch-runtime', '--config', str(self.node),
                                           '--spec', str(spec), '--json']), code)
                self.assertEqual(json.loads(output.getvalue()), {'status': status})
                self.assertIs(called.call_args.kwargs['apply'], False)


class ConnectionRepinTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='cmw-connection-repin-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve() / 'frontend'
        self.entry = {'transport': 'ssh', 'ssh_alias': 'fixture', 'ssh_host_key': 'SHA256:' + 'a' * 43,
                      'executable': '/owner/runtimes/old/cmw-endpoint', 'config_root': '/owner/node',
                      'node_id': uuid4().hex, 'host_id': 'darwin:fixture', 'runtime_id': 'a' * 64,
                      'queues': {'main': uuid4().hex}, 'default_queue': 'main', 'read_only': False}
        save_connection(self.root, 'node_b', self.entry)
        self.before = (self.root / 'connections.json').read_bytes()

    def test_replace_runtime_changes_only_runtime_evidence_and_archives(self):
        new = {**self.entry, 'executable': '/owner/runtimes/new/cmw-endpoint', 'runtime_id': 'c' * 64}
        with self.assertRaises(NodeError) as raised:
            save_connection(self.root, 'node_b', new)
        self.assertEqual(raised.exception.code, 'ENROLLMENT_CONFLICT')
        self.assertEqual(save_connection(self.root, 'node_b', new, replace_runtime=True), new)
        self.assertEqual(read_connections(self.root)['node_b'], new)
        archives = list((self.root / 'history').iterdir())
        self.assertEqual([path.read_bytes() for path in archives], [self.before])
        self.assertEqual(stat.S_IMODE(archives[0].stat().st_mode), 0o600)

    def test_replace_runtime_refuses_other_changes_and_unknown_aliases(self):
        for alias, change, code in (('node_b', {'ssh_alias': 'other'}, 'ENROLLMENT_CONFLICT'),
                                    ('node_b', {'node_id': uuid4().hex}, 'ENROLLMENT_CONFLICT'),
                                    ('node_c', {'runtime_id': 'c' * 64}, 'UNKNOWN_NODE')):
            with self.subTest(alias=alias, change=change), self.assertRaises(NodeError) as raised:
                save_connection(self.root, alias, {**self.entry, 'runtime_id': 'c' * 64, **change},
                                replace_runtime=True)
            self.assertEqual(raised.exception.code, code)
        self.assertEqual((self.root / 'connections.json').read_bytes(), self.before)
        self.assertFalse((self.root / 'history').exists())


class PBSRuntimeSwitchTests(unittest.TestCase):
    """A PBS node (#81) re-pins its runtime; a submitting one also its profiles and queue."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='cmw-pbs-switch-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.bin = install_tools(self.root, ('qselect', 'qstat', 'qsub', 'qdel'))
        self.storage = self.root / 'home'
        self.storage.mkdir()
        self.state = self.root / 'queue'
        self.profiles = {'probe': {'engine': 'Probe', 'runner': str(runner_path('pbs/probe.sh')), 'max_cpus': 1}}
        self.providers = {'host_provider': lambda: dict(LINUX_HOST),
                          'storage_provider': lambda record: check_storage(record, probe=gpfs_volume, network=True)}

    def enroll(self, name, submitting):
        spec = {'kind': 'pbs', 'queue': 'main', 'runtime_observation_seconds': 30,
                'scheduler': {name: str(self.bin / name) for name in ('qselect', 'qstat')}}
        if submitting:
            spec['scheduler'].update(qsub=str(self.bin / 'qsub'), qdel=str(self.bin / 'qdel'), max_walltime_seconds=600)
            spec.update(state=str(self.state), storages={'home': str(self.storage)}, profiles=deepcopy(self.profiles))
        node = self.root / name
        config = enroll(node, spec, host_provider=lambda: dict(LINUX_HOST), runtime_provider=lambda: dict(RUNTIME),
                        storage_provider=lambda path: identify_storage(path, probe=gpfs_volume, network=True))
        return node, config

    def switch(self, node, spec, *, apply=False):
        return switch_runtime(node, spec, apply=apply, runtime_provider=lambda: dict(NEW_RUNTIME), **self.providers)

    def test_an_observing_node_switches_only_its_runtime(self):
        node, config = self.enroll('observing', submitting=False)
        spec = {'expected_runtime': RUNTIME['fingerprint']}
        preview = self.switch(node, spec)
        self.assertEqual((preview['status'], preview['blockers']), ('READY', []))
        self.assertEqual(preview['queues'], {'main': {'queue_id': config['queues']['main']['queue_id'], 'jobs': None}})
        with self.assertRaises(NodeError) as raised:
            self.switch(node, {**spec, 'profiles': deepcopy(self.profiles)})
        self.assertEqual(raised.exception.code, 'PROFILE_MISMATCH')
        self.assertEqual(self.switch(node, spec, apply=True)['status'], 'SWITCHED')
        self.assertEqual(load_node(node), {**config, 'runtime': NEW_RUNTIME})

    def test_a_submitting_node_repins_its_profiles_and_keeps_its_queue(self):
        site = InventedSite(self.root / 'site')
        self.profiles['vasp'] = {'engine': 'VASP', 'runner': str(runner_path('pbs/run-vasp.sh')), 'max_cpus': 4, **site.values()}
        node, config = self.enroll('submitting', submitting=True)
        spec = {'expected_runtime': RUNTIME['fingerprint'], 'profiles': deepcopy(self.profiles)}
        site.tool('vasp_std', '#!/bin/bash\n# rebuilt\n')  # The switch is also where a new VASP build is pinned.
        with self.assertRaises(ValueError):
            self.switch(node, {'expected_runtime': RUNTIME['fingerprint']})
        preview = self.switch(node, spec)
        self.assertEqual((preview['status'], preview['queues']['main']['jobs']),
                         ('READY', {'terminal': 0, 'pending': 0, 'active': 0}))
        self.assertEqual(self.switch(node, spec, apply=True)['status'], 'SWITCHED')
        switched = load_node(node)
        self.assertEqual(switched['profiles']['probe']['runtime_fingerprint'], NEW_RUNTIME['fingerprint'])
        pinned = {item['path']: item['sha256'] for item in switched['profiles']['vasp']['dependencies']}
        std = site.values()['binaries']['std']
        self.assertEqual(pinned[std], file_identity(std)['sha256'])
        for key in ('schema', 'node_id', 'queues', 'storages', 'scheduler', 'filesystem_identity',
                    'runtime_observation_seconds'):
            self.assertEqual(switched[key], config[key], key)
        self.assertEqual(Store(self.state, scheduler='pbs').queue_identity(),
                         {key: value for key, value in config['queues']['main'].items() if key != 'state'})

    def test_a_held_job_blocks_a_submitting_node(self):
        node, _ = self.enroll('submitting', submitting=True)
        held_pbs_job(Store(self.state, scheduler='pbs'), self.root)
        spec = {'expected_runtime': RUNTIME['fingerprint'], 'profiles': deepcopy(self.profiles)}
        preview = self.switch(node, spec)
        self.assertEqual(preview['status'], 'BLOCKED')
        self.assertIn('non-terminal jobs', ' '.join(preview['blockers']))
        with self.assertRaises(NodeError) as raised:
            self.switch(node, spec, apply=True)
        self.assertEqual(raised.exception.code, 'RUNTIME_SWITCH_REFUSED')


if __name__ == '__main__':
    unittest.main()
