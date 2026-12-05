"""Managed IFCT refuses spin manifolds without native menu evidence."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from cmw.molecular.multiwfn.jobs import check
from tests.molecular.multiwfn.jobs_fixtures import make_spec


class IfctSpinManifoldTests(unittest.TestCase):
    def test_triplet_ifct_is_unsupported_at_check(self):
        with tempfile.TemporaryDirectory(prefix='cmw-ifct-spin-') as temporary:
            spec = make_spec(Path(temporary).resolve() / 'triplet', 'IFCT')
            spec['scientific']['spin_manifold'] = 'triplet'
            with patch('subprocess.run', side_effect=AssertionError('Pure preflight must not launch')):
                checked = check(spec)
        self.assertEqual(checked['status'], 'UNSUPPORTED', checked)
        self.assertIn('singlet', checked['findings'][-1]['message'])


if __name__ == '__main__':
    unittest.main()
