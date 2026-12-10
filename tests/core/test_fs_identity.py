"""Versioned filesystem pins keep device and statfs identities apart (#81 S09)."""
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from cmw.core.fs_identity import DEVICE, STATFS, filesystem_id, pin


class FilesystemIdentityTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()

    def test_each_kind_pins_its_filesystem_number_with_the_inode(self):
        info = os.lstat(self.root)
        self.assertEqual(pin(self.root, DEVICE), [info.st_dev, info.st_ino])
        self.assertEqual(pin(self.root, STATFS), [os.statvfs(self.root).f_fsid, info.st_ino])
        self.assertEqual(pin(self.root, STATFS, info=info), pin(self.root, STATFS))
        self.assertGreater(filesystem_id(self.root), 0)

    def test_unknown_kind_or_absent_statfs_id_is_refused(self):
        with self.assertRaisesRegex(ValueError, 'Unsupported filesystem identity kind'):
            pin(self.root, 'statfs-v2')
        with patch('cmw.core.fs_identity.os.statvfs', return_value=SimpleNamespace(f_fsid=0)), \
                self.assertRaisesRegex(ValueError, 'no statfs filesystem ID'):
            pin(self.root, STATFS)


if __name__ == '__main__':
    unittest.main()
