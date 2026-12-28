"""Storage identity checks use local disposable roots and injected volume evidence."""
import copy
import os
import plistlib
from types import SimpleNamespace
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from cmw.nodes.protocol import NodeError
from cmw.nodes.scheduler_report import space_text, validate_space
from cmw.nodes.storage import (check_storage, free_space, identify_storage, network_volume, platform_volume,
                               validate_storage)


def volume(root):
    mount = root
    while mount.parent != mount and not os.path.ismount(mount):
        mount = mount.parent
    return {'mount_point': str(mount), 'volume_uuid': 'fixture-volume-uuid',
            'filesystem': 'apfs', 'device': 'fixture-local-device', 'local': True, 'mounted': True}


def gpfs_volume(root):
    """Network-filesystem evidence for a local fixture root: its filesystem's top, an invented source."""
    mount, fsid = Path(root), os.statvfs(root).f_fsid
    while mount.parent != mount and os.statvfs(mount.parent).f_fsid == fsid:
        mount = mount.parent
    return {'mount_point': str(mount), 'source': 'fixture-cluster-filesystem', 'filesystem': 'gpfs',
            'mounted': True}


def filesystem(free, total):
    """A statvfs answer of ``free`` and ``total`` GiB."""
    return SimpleNamespace(f_frsize=1024**2, f_bavail=int(free * 1024), f_blocks=int(total * 1024))


class FreeSpaceTests(unittest.TestCase):
    def measured(self, root, mount):
        answers = {'/shared/u0001': root, '/shared': mount}
        with patch('cmw.nodes.storage.os.statvfs', side_effect=lambda path: answers[path]):
            return validate_space(free_space('home', {'root': '/shared/u0001', 'mount_point': '/shared'}))

    def test_a_directory_limit_is_told_from_the_whole_filesystem(self):
        whole = filesystem(900 * 1024, 4000 * 1024)
        limited = self.measured(filesystem(180.25, 1024), whole)
        self.assertEqual((limited['quota_reported'], limited['low'], space_text(limited)),
                         (True, False, 'home: 180.2 GiB free of 1024.0 GiB'))
        unknown = self.measured(whole, whole)
        self.assertEqual((unknown['quota_reported'], unknown['low'], space_text(unknown)),
                         (False, False, 'home: 900.0 TiB free on the whole filesystem, quota unknown'))

    def test_low_space_leads_with_the_warning(self):
        whole = filesystem(900 * 1024, 4000 * 1024)
        self.assertFalse(self.measured(filesystem(20, 1024), whole)['low'])
        low = self.measured(filesystem(19.9, 1024), whole)
        self.assertTrue(low['low'])
        self.assertEqual(space_text(low), 'LOW SPACE home: 19.9 GiB free of 1024.0 GiB; '
                                          'VASP may not be able to write a complete WAVECAR')

    def test_an_unreadable_filesystem_is_reported_not_raised(self):
        with patch('cmw.nodes.storage.os.statvfs', side_effect=OSError(116, 'Stale file handle')):
            space = validate_space(free_space('home', {'root': '/shared/u0001', 'mount_point': '/shared'}))
        self.assertEqual(space_text(space), 'home: free space unknown (Stale file handle)')

    def test_malformed_reports_are_refused(self):
        good = self.measured(filesystem(30, 1024), filesystem(1, 1))
        for change in ({'free_bytes': -1}, {'free_bytes': 1.5}, {'total_bytes': True}, {'low': 1}, {'storage': None},
                       {'storage': 'two\nlines'}, {'extra': 1}, {'error': 'both'}):
            with self.subTest(change), self.assertRaises(NodeError):
                validate_space({**good, **change})
        for space in (None, {}, {'storage': 'home'}, {'storage': 'home', 'error': None}):
            with self.subTest(space), self.assertRaises(NodeError):
                validate_space(space)


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()

    def test_enroll_and_check_do_not_create_files(self):
        record = identify_storage(self.root, probe=volume)
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertTrue(check_storage(record, probe=volume)['ready'])
        self.assertRegex(record['storage_id'], r'^[0-9a-f]{32}$')

    def test_replaced_same_named_volume_refused(self):
        record = identify_storage(self.root, probe=volume)
        observed = lambda root: {**volume(root), 'volume_uuid': 'replacement'}
        self.assertFalse(check_storage(record, probe=observed)['ready'])

    def test_replaced_root_refused(self):
        root = self.root / 'calculations'
        root.mkdir()
        record = identify_storage(root, probe=volume)
        root.rename(self.root / 'old')
        root.mkdir()
        self.assertFalse(check_storage(record, probe=volume)['ready'])

    def test_missing_root_refused_without_mkdir(self):
        root = self.root / 'calculations'
        root.mkdir()
        record = identify_storage(root, probe=volume)
        root.rmdir()
        self.assertFalse(check_storage(record, probe=volume)['ready'])
        self.assertFalse(root.exists())

    def test_symlink_and_network_storage_refused(self):
        link = self.root / 'link'
        link.symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(ValueError):
            identify_storage(link, probe=volume)
        for filesystem in ('smbfs', 'nfs', 'sshfs', 'unknown'):
            with self.subTest(filesystem=filesystem), self.assertRaises(ValueError):
                identify_storage(self.root, probe=lambda path: {**volume(path), 'filesystem': filesystem})
        with self.assertRaises(ValueError):
            identify_storage(self.root, probe=lambda path: {**volume(path), 'local': False})

    def test_missing_uuid_mount_and_malformed_schema_refused(self):
        with self.assertRaises(ValueError):
            identify_storage(self.root, probe=lambda path: {**volume(path), 'volume_uuid': None})
        with patch('cmw.nodes.storage.os.path.ismount', return_value=False):
            with self.assertRaises(ValueError):
                identify_storage(self.root, probe=lambda path: {**volume(path), 'mount_point': '/', 'mounted': False})
        record = identify_storage(self.root, probe=volume)
        for change in ({'schema': True}, {'storage_id': None}, {'local': 'yes'},
                       {'root_identity': [True, 1]}, {'unexpected': 'field'}):
            broken = {**copy.deepcopy(record), **change}
            self.assertFalse(check_storage(broken, probe=volume)['ready'])
            with self.assertRaises(ValueError):
                validate_storage(broken)

    def test_darwin_resolves_directory_to_exact_device_before_diskutil(self):
        disk = {'MountPoint': '/System/Volumes/Data', 'VolumeUUID': 'fixture-volume',
                'FilesystemType': 'apfs', 'DeviceIdentifier': 'disk3s5'}
        results = [SimpleNamespace(stdout=b'Filesystem Blocks Used Available Capacity Mounted on\n/dev/disk3s5 100 40 60 40% /System/Volumes/Data\n'),
                   SimpleNamespace(stdout=plistlib.dumps(disk))]
        with patch('cmw.nodes.storage.sys.platform', 'darwin'), patch(
                'cmw.nodes.storage.subprocess.run', side_effect=results) as run:
            value = platform_volume(self.root)
            self.assertEqual(value['volume_uuid'], 'fixture-volume')
            self.assertEqual(run.call_args_list[0].args[0], ['/bin/df', '-P', str(self.root)])
            self.assertEqual(run.call_args_list[1].args[0][-1], '/dev/disk3s5')


class NetworkStorageTests(unittest.TestCase):
    """A PBS node's storage (#81 S09): a network filesystem pinned by statfs ID, not a volume UUID."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve() / 'calculations'
        self.root.mkdir()

    def test_network_storage_is_pinned_by_statfs_identity_without_creating_files(self):
        record = identify_storage(self.root, probe=gpfs_volume, network=True)
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertEqual((record['schema'], record['identity'], record['filesystem'], record['local']),
                         (2, 'statfs-v1', 'gpfs', False))
        self.assertEqual(record['root_identity'], [os.statvfs(self.root).f_fsid, self.root.stat().st_ino])
        self.assertTrue(check_storage(record, probe=gpfs_volume, network=True)['ready'])
        # Each schema is accepted only by the caller that asked for it.
        with self.assertRaises(ValueError):
            validate_storage(record)
        self.assertFalse(check_storage(record, probe=gpfs_volume)['ready'])
        with self.assertRaises(ValueError):
            validate_storage(identify_storage(self.root, probe=volume), network=True)

    def test_unprobed_or_inconsistent_network_evidence_is_refused(self):
        elsewhere = self.root.parent / 'elsewhere'
        elsewhere.mkdir()
        for change in ({'filesystem': 'nfs'}, {'filesystem': 'apfs'}, {'source': ''}, {'mounted': False},
                       {'mount_point': str(elsewhere)}, {'mount_point': 'relative'}, {'unexpected': 1}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                identify_storage(self.root, probe=lambda path: {**gpfs_volume(path), **change}, network=True)
        missing = lambda path: {key: value for key, value in gpfs_volume(path).items() if key != 'source'}
        with self.assertRaises(ValueError):
            identify_storage(self.root, probe=missing, network=True)

    def test_replaced_root_or_changed_filesystem_identity_is_not_ready(self):
        record = identify_storage(self.root, probe=gpfs_volume, network=True)
        fsid, inode = record['root_identity']
        moved = {**record, 'root_identity': [fsid + 1, inode]}
        self.assertFalse(check_storage(moved, probe=gpfs_volume, network=True)['ready'])
        for change in ({'identity': 'device'}, {'local': True}, {'root_identity': [0, inode]}, {'schema': 1}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                validate_storage({**record, **change}, network=True)
        self.root.rename(self.root.parent / 'old')
        self.root.mkdir()
        self.assertFalse(check_storage(record, probe=gpfs_volume, network=True)['ready'])

    def test_network_volume_reads_one_findmnt_row_on_linux_only(self):
        row = b'{"filesystems": [{"target": "/cluster", "source": "fs0", "fstype": "gpfs"}]}'
        with patch('cmw.nodes.storage.sys.platform', 'linux'), \
                patch('cmw.nodes.storage.shutil.which', return_value='/usr/bin/findmnt'), \
                patch('cmw.nodes.storage.subprocess.run', return_value=SimpleNamespace(stdout=row)) as run:
            self.assertEqual(network_volume(self.root), {'mount_point': '/cluster', 'source': 'fs0',
                                                         'filesystem': 'gpfs', 'mounted': True})
            self.assertEqual(run.call_args.args[0], ['/usr/bin/findmnt', '--json', '--target', str(self.root),
                                                     '--output', 'TARGET,SOURCE,FSTYPE'])
        with patch('cmw.nodes.storage.sys.platform', 'darwin'), self.assertRaisesRegex(ValueError, 'Linux'):
            network_volume(self.root)
