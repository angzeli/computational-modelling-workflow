"""SCF classifier (#41 Phase 2a) against the Phase 0 parser-contract fixtures."""
import json
from pathlib import Path
import tempfile
import unittest

from cmw.periodic.vasp.scf_classifier import classify, classify_run

FIXTURES = Path(__file__).resolve().parents[2] / 'fixtures' / 'manifests' / 'parser-contracts'
FIELDS = ('scf_result', 'last_step', 'ionic_step', 'energy_ev', 'delta_energy_ev', 'total_magnetisation_mu_b')
CONVERGED = json.loads((FIXTURES / 'converged-at-nelm.json').read_text())


class ParserContractTests(unittest.TestCase):
    def test_every_contract_fixture(self):
        paths = sorted(FIXTURES.glob('*.json'))
        self.assertEqual(len(paths), 19)
        for path in paths:
            contract = json.loads(path.read_text())
            with self.subTest(contract=path.stem):
                result = classify(contract['OUTCAR_lines'], contract['stdout_lines'],
                                  invocation_bound=contract['invocation_bound'])
                expected = contract['expected']
                self.assertEqual({key: result[key] for key in FIELDS}, {key: expected[key] for key in FIELDS})
                for item in result['evidence']:
                    self.assertEqual(set(item), {'source', 'marker', 'line'})


class ClassifierRuleTests(unittest.TestCase):
    def outcar(self, *extra, base=CONVERGED['OUTCAR_lines']):
        return [*base, *extra]

    def test_file_entry_reads_outcar_and_stdout(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()  # The snapshot reader refuses symlinked paths.
            outcar, stdout = root / 'OUTCAR', root / 'stdout'
            outcar.write_text('\n'.join(CONVERGED['OUTCAR_lines']) + '\n')
            stdout.write_text('\n'.join(CONVERGED['stdout_lines']) + '\n')
            self.assertEqual(classify_run(outcar, stdout, invocation_bound=True)['scf_result'], 'converged')
            self.assertEqual(classify_run(outcar, invocation_bound=True)['last_step'], None)

    def test_unmatched_stdout_is_ignored_and_never_supplies_metrics_or_stops(self):
        stdout = [CONVERGED['stdout_lines'][0].replace('-1.0000000E+01', '-9.0000000E+00', 1),
                  CONVERGED['stdout_lines'][1], 'hard stop encountered! aborting job ...']
        result = classify(CONVERGED['OUTCAR_lines'], stdout, invocation_bound=True)
        self.assertEqual((result['scf_result'], result['last_step']), ('converged', None))
        self.assertIn('do not match', result['evidence'][0]['marker'])

    def test_an_ionic_total_with_corrections_neither_unbinds_the_rows_nor_becomes_the_energy(self):
        # VASP repeats the TOTEN label in its ionic summary; with a dispersion correction it differs.
        summary = [' FREE ENERGIE OF THE ION-ELECTRON SYSTEM (eV)', '  free  energy   TOTEN  =       {} eV']
        plain = classify(self.outcar(summary[0], summary[1].format('-10.00000001')), CONVERGED['stdout_lines'],
                         invocation_bound=True)
        corrected = classify(self.outcar(summary[0], summary[1].format('-12.50000000')), CONVERGED['stdout_lines'],
                             invocation_bound=True)
        for result in (plain, corrected):
            self.assertEqual((result['scf_result'], result['last_step'], result['energy_ev']),
                             ('converged', 2, -10.00000001))
        self.assertFalse([item for item in plain['evidence'] if 'ionic-step' in item['marker']])
        note = next(item for item in corrected['evidence'] if 'ionic-step' in item['marker'])
        self.assertIn('-12.50000000 eV', note['marker'])
        self.assertEqual((note['source'], note['line']), ('OUTCAR', len(CONVERGED['OUTCAR_lines']) + 2))

    def test_an_energy_rounded_at_a_tie_still_matches_its_row(self):
        # stdout prints one more decimal here, so a last digit of 5 is exactly half of OUTCAR's last place.
        for printed in ('-330.63523540', '-330.63523539'):
            outcar = [line.replace('-1.000000001E+01', printed) for line in CONVERGED['OUTCAR_lines']]
            stdout = [CONVERGED['stdout_lines'][0],
                      CONVERGED['stdout_lines'][1].replace('-1.000000001E+01', '-0.330635235395E+03')]
            with self.subTest(outcar=printed):
                self.assertEqual(classify(outcar, stdout, invocation_bound=True)['energy_ev'], -330.635235395)
        outcar = [line.replace('-1.000000001E+01', '-330.63523542') for line in CONVERGED['OUTCAR_lines']]
        self.assertIsNone(classify(outcar, stdout, invocation_bound=True)['energy_ev'])

    def test_multiple_invocations_and_echoed_markers(self):
        twice = classify(self.outcar('vasp.6.6.1'), CONVERGED['stdout_lines'], invocation_bound=True)
        self.assertEqual(twice['scf_result'], 'unknown')
        echoed = ['vasp.6.6.1', ' INCAR:', '   aborting loop because hard stop was set', ' POTCAR: fake',
                  'Iteration 1( 1)']
        self.assertEqual(classify(echoed, invocation_bound=True)['scf_result'], 'unknown')

    def test_opposing_markers_and_numeric_contradiction_are_unknown(self):
        opposing = classify(self.outcar('EDIFF was not reached'), CONVERGED['stdout_lines'], invocation_bound=True)
        self.assertEqual(opposing['scf_result'], 'unknown')
        stdout = [CONVERGED['stdout_lines'][0],
                  'DAV: 2 -1.000000001E+01 -1.0E-02 -1.0E-08 16 1.0E-08']
        self.assertEqual(classify(CONVERGED['OUTCAR_lines'], stdout, invocation_bound=True)['scf_result'], 'unknown')
        stdout = [CONVERGED['stdout_lines'][0],
                  'DAV: 2 -1.000000001E+01 -1.0E-08 -1.0E-02 16 1.0E-08']  # Only d_eps fails EDIFF.
        self.assertEqual(classify(CONVERGED['OUTCAR_lines'], stdout, invocation_bound=True)['scf_result'], 'unknown')

    def test_nonfinite_row_columns_are_invalid_evidence(self):
        for row in ('DAV: 2 -1.000000001E+01 NaN -1.0E-08 16 1.0E-08',
                    'DAV: 2 -1.000000001E+01 -1.0E-08 -1.0E-08 16 ***'):
            with self.subTest(row=row):
                result = classify(CONVERGED['OUTCAR_lines'], [CONVERGED['stdout_lines'][0], row],
                                  invocation_bound=True)
                self.assertEqual((result['scf_result'], result['last_step'], result['delta_energy_ev']),
                                 ('unknown', None, None))
                self.assertIn('nonfinite', result['evidence'][-1]['marker'])

    def test_vector_magnetisation_and_augmentation_stay_null(self):
        outcar = [line.replace('magnetization 2.0000000', 'magnetization 1.0 0.0 0.0')
                  for line in CONVERGED['OUTCAR_lines']]
        self.assertIsNone(classify(outcar, CONVERGED['stdout_lines'], invocation_bound=True)['total_magnetisation_mu_b'])
        outcar = [line.replace('number of electron', 'augmentation part number of electron')
                  for line in CONVERGED['OUTCAR_lines']]
        self.assertIsNone(classify(outcar, CONVERGED['stdout_lines'], invocation_bound=True)['total_magnetisation_mu_b'])

    def test_native_dialect_whitespace_is_accepted(self):
        outcar = ['vasp.6.6.1', ' Startparameter for this run:', '   NELM   =      2;   NELMIN=  2; NELMDL= -5',
                  '   EDIFF  = 0.1E-05   stopping-criterion for ELM',
                  '--------------------------------------- Iteration      1(   1)  ---------------------------------------',
                  '  free energy    TOTEN  =       -10.00000000 eV',
                  '--------------------------------------- Iteration      1(   2)  ---------------------------------------',
                  '  free energy    TOTEN  =       -10.00000001 eV',
                  ' number of electron       8.0000000 magnetization       2.0000000',
                  '------------------------ aborting loop because EDIFF is reached ----------------------------------------']
        stdout = ['DAV:   1    -0.100000000000E+02   -0.10000E+02   -0.10000E+01    16   0.100E-02',
                  'CG :   2    -0.100000000100E+02   -0.10000E-07   -0.10000E-07    16   0.100E-07']
        result = classify(outcar, stdout, invocation_bound=True)
        self.assertEqual((result['scf_result'], result['last_step'], result['total_magnetisation_mu_b']),
                         ('converged', 2, 2.0))


if __name__ == '__main__':
    unittest.main()
