"""IFCT protocol identity follows input content, not input location."""
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from cmw.molecular.multiwfn.ifct_job import ifct_protocol_hash
from cmw.molecular.multiwfn.jobs import check, prepare
from tests.molecular.multiwfn.jobs_fixtures import make_spec


class IfctProtocolHashTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='cmw-ifct-protocol-')
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()

    def _spec(self, directory):
        donor = make_spec(directory, 'IFCT')['scientific']
        sources = Path(donor['source_result']).parent
        return {'orca_output': str(sources / 'source.out'), 'wavefunction': str(sources / 'source.molden.input'),
                'geometry': str(sources / 'geometry.xyz'), 'spin_manifold': 'singlet', 'state_index': 1,
                'atom_count': 5, 'fragments': donor['fragments']}

    def test_relocated_inputs_keep_the_protocol_hash(self):
        first = self._spec(self.root / 'first')
        moved = self.root / 'moved'
        shutil.copytree(Path(first['orca_output']).parent, moved)
        second = dict(first, **{key: str(moved / Path(first[key]).name)
                                for key in ('orca_output', 'wavefunction', 'geometry')})
        self.assertEqual(ifct_protocol_hash(first), ifct_protocol_hash(second))
        self.assertNotEqual(ifct_protocol_hash(first), ifct_protocol_hash(dict(first, state_index=2)))
        Path(second['wavefunction']).write_text('[Molden Format]\nchanged\n')
        self.assertNotEqual(ifct_protocol_hash(first), ifct_protocol_hash(second))

    def test_prepared_attempts_in_different_directories_share_the_protocol_hash(self):
        recorded = []
        for name in ('first', 'second'):
            spec = make_spec(self.root / name, 'IFCT')
            with patch('subprocess.run', side_effect=AssertionError('Pure preflight must not launch')):
                checked = check(spec)
            self.assertEqual(checked['status'], 'READY', checked)
            Path(spec['workdir']).mkdir()
            plan = prepare(spec, checked)
            record = json.loads((Path(plan['attempt_directory']) / 'plan.json').read_text())
            recorded.append(record['rendered']['scientific_protocol_hash'])
            self.assertEqual(recorded[-1], ifct_protocol_hash(record['spec']))
        self.assertEqual(recorded[0], recorded[1])


if __name__ == '__main__':
    unittest.main()
