"""Versioned filesystem pins for paths a node keeps across restarts (#81 S09).

``device`` pins a path by ``(st_dev, st_ino)``, as every node did before
scheduler-backed nodes. On a network filesystem ``st_dev`` is a number the
kernel assigns when it mounts the filesystem, so a reboot of the login node can
change it. ``statfs-v1`` pins the filesystem ID that ``statfs`` reports instead
(F08), with the same inode. Each record names its kind, so a runtime that does
not know a kind refuses the record rather than comparing different numbers.
"""
from __future__ import annotations

import os

DEVICE = 'device'
STATFS = 'statfs-v1'
KINDS = frozenset({DEVICE, STATFS})


def filesystem_id(path):
    """The nonzero filesystem ID that statfs reports for the filesystem holding ``path``."""
    value = os.statvfs(path).f_fsid
    if type(value) is not int or value <= 0:
        raise ValueError(f'The filesystem holding {path} reports no statfs filesystem ID')
    return value


def pin(path, kind, *, info=None):
    """``[filesystem, inode]`` of ``path`` under ``kind``; ``info`` defaults to an lstat."""
    if kind not in KINDS:
        raise ValueError(f'Unsupported filesystem identity kind: {kind!r}')
    info = os.lstat(path) if info is None else info
    return [info.st_dev if kind == DEVICE else filesystem_id(path), info.st_ino]
