"""Read-only identity checks for explicitly enrolled calculation storage.

Store-backed nodes enroll local disks (schema 1). A PBS node enrolls storage on
the cluster's shared network filesystem instead (schema 2, #81 S09), pinned by
the statfs filesystem ID because such a filesystem has no volume UUID (F08).
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys
from uuid import uuid4
import re

from cmw.core.fs_identity import STATFS, filesystem_id, pin


_LOCAL_FILESYSTEMS = frozenset({'apfs', 'hfs', 'hfsplus', 'ext2', 'ext3', 'ext4',
                              'xfs', 'btrfs', 'zfs', 'ufs', 'exfat', 'msdos', 'vfat'})
_STORAGE_FIELDS = {'schema', 'storage_id', 'root', 'root_identity', 'mount_point',
                   'volume_uuid', 'filesystem', 'device', 'local'}
# Only filesystems whose statfs ID has been probed are accepted (F08).
_NETWORK_FILESYSTEMS = frozenset({'gpfs'})
_NETWORK_STORAGE_FIELDS = {'schema', 'storage_id', 'root', 'root_identity', 'identity',
                           'mount_point', 'source', 'filesystem', 'local'}
_NETWORK_EVIDENCE = {'mount_point', 'source', 'filesystem', 'mounted'}


# About three stages of a large relaxation: 5 GiB of WAVECAR and 1 GiB of CHGCAR each.
LOW_SPACE_BYTES = 20 * 1024**3


def _canonical_directory(value):
    if not isinstance(value, (str, Path)):
        raise ValueError('Storage root must be an absolute directory')
    path = Path(value)
    if not path.is_absolute() or path != path.resolve(strict=True) or not path.is_dir():
        raise ValueError('Storage root must exist and be canonical without symlinks')
    return path


def platform_volume(root):
    """Observe an exact local volume; unknown/network filesystems fail closed."""
    if sys.platform == 'darwin':
        located = subprocess.run(['/bin/df', '-P', str(root)], check=True, capture_output=True, timeout=5)
        if len(located.stdout) > 64 * 1024:
            raise ValueError('Mount evidence exceeds 64 KiB')
        rows = located.stdout.decode('utf-8').splitlines()
        if len(rows) != 2 or not rows[1].split():
            raise ValueError('Expected one mounted device for the storage root')
        device = rows[1].split()[0]
        if re.fullmatch(r'/dev/disk[0-9]+(?:s[0-9]+)*', device) is None:
            raise ValueError('Storage root is not on a directly attached local disk')
        result = subprocess.run(['/usr/sbin/diskutil', 'info', '-plist', device],
                                check=True, capture_output=True, timeout=5)
        if len(result.stdout) > 256 * 1024:
            raise ValueError('Volume evidence exceeds 256 KiB')
        value = plistlib.loads(result.stdout)
        return {'mount_point': value.get('MountPoint'), 'volume_uuid': value.get('VolumeUUID'),
                'filesystem': value.get('FilesystemType'), 'device': value.get('DeviceIdentifier'),
                'local': not bool(value.get('NetworkVolume', False)), 'mounted': bool(value.get('MountPoint')) and value.get('Mounted', True) is True}
    if sys.platform.startswith('linux'):
        executable = shutil.which('findmnt')
        if executable is None:
            raise ValueError('Local volume UUID discovery requires findmnt')
        result = subprocess.run([executable, '--json', '--target', str(root), '--output',
                                 'TARGET,SOURCE,FSTYPE,UUID'], check=True, capture_output=True, timeout=5)
        if len(result.stdout) > 256 * 1024:
            raise ValueError('Volume evidence exceeds 256 KiB')
        rows = json.loads(result.stdout).get('filesystems', [])
        if len(rows) != 1:
            raise ValueError('Expected one exact mounted filesystem')
        value = rows[0]
        return {'mount_point': value.get('target'), 'volume_uuid': value.get('uuid'),
                'filesystem': value.get('fstype'), 'device': value.get('source'),
                'local': isinstance(value.get('source'), str) and value['source'].startswith('/dev/'), 'mounted': True}
    raise ValueError('Local volume identity is supported on macOS and Linux only')


def _observe(root, probe):
    root = _canonical_directory(root)
    before = root.stat()
    evidence = (platform_volume if probe is None else probe)(root)
    if not isinstance(evidence, dict) or set(evidence) != {
            'mount_point', 'volume_uuid', 'filesystem', 'device', 'local', 'mounted'}:
        raise ValueError('Malformed volume identity evidence')
    for key in ('mount_point', 'volume_uuid', 'filesystem', 'device'):
        value = evidence[key]
        if not isinstance(value, str) or not value or len(value) > 4096 or '\0' in value:
            raise ValueError(f'Volume {key} is unavailable or invalid')
    filesystem = evidence['filesystem'].lower()
    if evidence['local'] is not True or filesystem not in _LOCAL_FILESYSTEMS:
        raise ValueError('Active calculation storage must be a supported local filesystem')
    mount = _canonical_directory(evidence['mount_point'])
    if evidence['mounted'] is not True or mount.stat().st_dev != before.st_dev:
        raise ValueError('Registered volume is not currently mounted at its declared mount')
    # APFS firmlinks can expose the internal Data volume outside its mount path.
    # External /Volumes roots must still be lexically below their exact mount.
    if root.parts[1:2] == ('Volumes',) and not root.is_relative_to(mount):
        raise ValueError('External storage root is outside its exact volume mount')
    after = _canonical_directory(root).stat()
    if (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino):
        raise ValueError('Storage root changed during observation')
    evidence = {key: value for key, value in evidence.items() if key != 'mounted'}
    return {'root': str(root), 'root_identity': [after.st_dev, after.st_ino],
            **evidence, 'mount_point': str(mount), 'filesystem': filesystem}


def network_volume(root):
    """Observe the network filesystem holding ``root`` through findmnt (Linux only)."""
    if not sys.platform.startswith('linux'):
        raise ValueError('Network storage identity is supported on Linux only')
    executable = shutil.which('findmnt')
    if executable is None:
        raise ValueError('Network volume discovery requires findmnt')
    result = subprocess.run([executable, '--json', '--target', str(root), '--output',
                             'TARGET,SOURCE,FSTYPE'], check=True, capture_output=True, timeout=5)
    if len(result.stdout) > 256 * 1024:
        raise ValueError('Volume evidence exceeds 256 KiB')
    rows = json.loads(result.stdout).get('filesystems', [])
    if len(rows) != 1:
        raise ValueError('Expected one exact mounted filesystem')
    value = rows[0]
    return {'mount_point': value.get('target'), 'source': value.get('source'),
            'filesystem': value.get('fstype'), 'mounted': True}


def _observe_network(root, probe):
    root = _canonical_directory(root)
    before = root.lstat()
    evidence = (network_volume if probe is None else probe)(root)
    if not isinstance(evidence, dict) or set(evidence) != _NETWORK_EVIDENCE:
        raise ValueError('Malformed network volume evidence')
    for key in ('mount_point', 'source', 'filesystem'):
        value = evidence[key]
        if not isinstance(value, str) or not value or len(value) > 4096 or '\0' in value:
            raise ValueError(f'Volume {key} is unavailable or invalid')
    filesystem = evidence['filesystem'].lower()
    if filesystem not in _NETWORK_FILESYSTEMS:
        raise ValueError('PBS storage must be on a probed network filesystem: '
                         + ', '.join(sorted(_NETWORK_FILESYSTEMS)))
    mount = _canonical_directory(evidence['mount_point'])
    if (evidence['mounted'] is not True or not root.is_relative_to(mount)
            or filesystem_id(mount) != filesystem_id(root)):
        raise ValueError('Registered network filesystem is not mounted at its declared mount')
    identity = pin(root, STATFS, info=before)
    if pin(root, STATFS, info=_canonical_directory(root).lstat()) != identity:
        raise ValueError('Storage root changed during observation')
    return {'root': str(root), 'root_identity': identity, 'identity': STATFS, 'mount_point': str(mount),
            'source': evidence['source'], 'filesystem': filesystem, 'local': False}


def identify_storage(root, *, probe=None, network=False):
    """Create enrollment evidence without creating a root, mount or directory."""
    if network:
        return {'schema': 2, 'storage_id': uuid4().hex, **_observe_network(root, probe)}
    return {'schema': 1, 'storage_id': uuid4().hex, **_observe(root, probe)}


def _validate_network_storage(identity):
    if not isinstance(identity, dict) or set(identity) != _NETWORK_STORAGE_FIELDS:
        raise ValueError('Malformed network storage enrollment')
    if type(identity['schema']) is not int or identity['schema'] != 2 or identity['identity'] != STATFS:
        raise ValueError('Unsupported network storage enrollment schema')
    if not isinstance(identity['storage_id'], str) or re.fullmatch(r'[0-9a-f]{32}', identity['storage_id']) is None:
        raise ValueError('Storage identity must be a lowercase 32-hex UUID')
    root_identity = identity['root_identity']
    if not isinstance(root_identity, list) or len(root_identity) != 2 or any(
            type(value) is not int or value < 0 for value in root_identity) or root_identity[0] == 0:
        raise ValueError('Malformed storage directory identity')
    for key in ('root', 'mount_point', 'source', 'filesystem'):
        value = identity[key]
        if not isinstance(value, str) or not value or len(value) > 4096 or '\0' in value:
            raise ValueError(f'Malformed storage {key}')
    if not Path(identity['root']).is_absolute() or not Path(identity['mount_point']).is_absolute():
        raise ValueError('Storage paths must be absolute')
    if identity['local'] is not False or identity['filesystem'] not in _NETWORK_FILESYSTEMS:
        raise ValueError('Network storage enrollment must identify a probed network filesystem')
    return identity


def validate_storage(identity, *, network=False):
    if network:
        return _validate_network_storage(identity)
    if not isinstance(identity, dict) or set(identity) != _STORAGE_FIELDS:
        raise ValueError('Malformed storage enrollment')
    if type(identity['schema']) is not int or identity['schema'] != 1:
        raise ValueError('Unsupported storage enrollment schema')
    if not isinstance(identity['storage_id'], str) or re.fullmatch(r'[0-9a-f]{32}', identity['storage_id']) is None:
        raise ValueError('Storage identity must be a lowercase 32-hex UUID')
    root_identity = identity['root_identity']
    if not isinstance(root_identity, list) or len(root_identity) != 2 or any(
            type(value) is not int or value < 0 for value in root_identity):
        raise ValueError('Malformed storage directory identity')
    for key in ('root', 'mount_point', 'volume_uuid', 'filesystem', 'device'):
        value = identity[key]
        if not isinstance(value, str) or not value or len(value) > 4096 or '\0' in value:
            raise ValueError(f'Malformed storage {key}')
    if not Path(identity['root']).is_absolute() or not Path(identity['mount_point']).is_absolute():
        raise ValueError('Storage paths must be absolute')
    if identity['local'] is not True or identity['filesystem'] not in _LOCAL_FILESYSTEMS:
        raise ValueError('Storage enrollment must identify a supported local filesystem')
    return identity


def free_space(alias, identity):
    """What the filesystem reports to be left at one enrolled network storage root; advisory only.

    Such a filesystem answers either with a limit set on the directory or with its own
    totals. Only a total that differs from the mount point's shows a limit. Otherwise
    the quota is unknown, and it can be used up long before the space shown here is.
    """
    try:
        root, mount = os.statvfs(identity['root']), os.statvfs(identity['mount_point'])
    except OSError as exc:
        return {'storage': alias, 'error': exc.strerror or type(exc).__name__}
    free, total, whole = (blocks * info.f_frsize for blocks, info in (
        (root.f_bavail, root), (root.f_blocks, root), (mount.f_blocks, mount)))
    return {'storage': alias, 'free_bytes': free, 'total_bytes': total, 'quota_reported': total != whole,
            'low': free < LOW_SPACE_BYTES}


def check_storage(identity, *, probe=None, network=False):
    """Report missing/replaced storage without repairing it or creating paths."""
    try:
        validate_storage(identity, network=network)
        observed = (_observe_network if network else _observe)(identity['root'], probe)
        expected = {key: identity[key] for key in observed}
        if observed != expected:
            raise ValueError('Enrolled storage identity changed; explicit review is required')
        return {'ready': True, 'identity': identity, 'error': None}
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as exc:
        return {'ready': False, 'identity': None, 'error': str(exc)}
