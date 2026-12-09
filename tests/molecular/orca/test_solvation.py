"""Declared implicit solvation (CPCM/SMD keywords) against ORCA's printed evidence."""
from __future__ import annotations

from pathlib import Path
import unittest

from cmw.molecular.orca.excited_states import parse_orca_tda_excited_states
from cmw.molecular.orca.input import OrcaScientificInputContractError, validate_orca_scientific_input_contract
from cmw.molecular.orca.jobs import Unsupported, _blocks, _keywords
from cmw.molecular.orca.protocol import ProtocolIntent, validate_protocol
from cmw.molecular.orca.status import StageType, parse_orca_output


FIXTURES = Path(__file__).parents[2] / "fixtures" / "orca"
# Real ORCA 6.1.1 ground-state SMD(water) excerpt; its input used CPCM(water) plus a %cpcm block.
SMD_OUTPUT = (FIXTURES / "solvation" / "orca_6_1_1_smd_water.out").read_text(encoding="utf-8")
# No real CPCM-only output was available: this copy only removes the two SMD lines.
CPCM_OUTPUT = (SMD_OUTPUT.replace("Your calculation utilizes the SMD solvation module\n", "")
               .replace("SMD-CDS solvent descriptors:\n", ""))
TDA = (FIXTURES / "excited_states" / "orca_6_1_1_tda_singlets.out").read_text(encoding="utf-8")


def solvation(output, **declared):
    result = validate_protocol(parse_orca_output(output), ProtocolIntent.from_mapping(declared), StageType.SP)
    return {name: passed for name, passed in result.checks.items() if name.startswith("solv")}, result


class SolvationEvidenceTests(unittest.TestCase):
    def test_real_smd_output_reports_model_solvent_and_printed_epsilon(self):
        evidence = parse_orca_output(SMD_OUTPUT)
        self.assertEqual(evidence.reported_solvation_models, ("CPCM", "SMD"))
        self.assertEqual(evidence.reported_solvents, ("WATER",))
        self.assertEqual(evidence.reported_solvent_epsilons, ("78.3550",))
        self.assertIn("CPCM(water)", evidence.input_keyword_tokens)
        self.assertEqual(parse_orca_output(CPCM_OUTPUT).reported_solvation_models, ("CPCM",))

    def test_declared_model_and_solvent_must_match_printed_evidence(self):
        checks, result = solvation(SMD_OUTPUT, solvation_model="SMD", solvent="water")
        self.assertEqual(checks, {"solvation_requested": True, "solvation_model_match": True, "solvent_match": True})
        self.assertEqual(result.detected["solvent_epsilons"], ["78.3550"])
        self.assertEqual(result.to_dict()["expected"]["solvation_model"], "SMD")
        checks, _ = solvation(SMD_OUTPUT, solvation_model="cpcm", solvent="Water")
        self.assertEqual(checks["solvation_model_match"], False)
        checks, _ = solvation(CPCM_OUTPUT, solvation_model="CPCM", solvent="water")
        self.assertTrue(all(checks.values()), checks)
        checks, _ = solvation(SMD_OUTPUT, solvation_model="SMD", solvent="acetonitrile")
        self.assertEqual((checks["solvation_requested"], checks["solvent_match"]), (False, False))
        checks, _ = solvation(SMD_OUTPUT.replace("CPCM(water)", "TightSCF"), solvation_model="SMD", solvent="water")
        self.assertFalse(checks["solvation_requested"])

    def test_undeclared_protocols_keep_their_record_shape_and_checks(self):
        checks, result = solvation(SMD_OUTPUT, method="r2SCAN-3c")
        self.assertEqual(checks, {})
        self.assertNotIn("solvation_model", result.to_dict()["expected"])
        self.assertNotIn("solvents", result.detected)
        for declared in ({"solvation_model": "SMD"}, {"solvent": "water"},
                         {"solvation_model": "COSMO", "solvent": "water"}):
            with self.subTest(declared=declared), self.assertRaises(ValueError):
                ProtocolIntent.from_mapping(declared)

    def test_tda_metadata_follows_the_printed_model(self):
        self.assertEqual(parse_orca_tda_excited_states(TDA).protocol.solvent_model, "SMD")
        cpcm_keyword = TDA.replace("SMD(Water)", "CPCM(Water)")
        self.assertEqual(parse_orca_tda_excited_states(cpcm_keyword).protocol.solvent_model, "SMD")
        plain = cpcm_keyword.replace("Your calculation utilizes the SMD solvation module", "")
        protocol = parse_orca_tda_excited_states(plain).protocol
        self.assertEqual((protocol.solvent_model, protocol.solvent_name), ("CPCM", "Water"))


class SolvationInputTests(unittest.TestCase):
    def test_jobs_vocabulary_admits_one_solvation_keyword_with_a_solvent(self):
        for keywords in ("r2SCAN-3c TightSCF SMD(water)", "B3LYP def2-SVP CPCM(water)",
                         "r2SCAN-3c CPCM(1,2-dichloroethane)"):
            with self.subTest(keywords=keywords):
                _keywords(keywords)
        with self.assertRaisesRegex(Unsupported, "explicit solvent"):
            _keywords("r2SCAN-3c CPCM")
        with self.assertRaisesRegex(ValueError, "At most one"):
            _keywords("r2SCAN-3c SMD(water) CPCM(water)")
        with self.assertRaises(Unsupported):
            _blocks(['%cpcm smd true SMDsolvent "water" end'])

    def test_declared_solvation_must_appear_in_the_keywords(self):
        validate_orca_scientific_input_contract(keywords="r2SCAN-3c SMD(water)",
                                                protocol={"solvation_model": "SMD", "solvent": "water"})
        validate_orca_scientific_input_contract(keywords="r2SCAN-3c CPCM(Water)",
                                                protocol={"solvation_model": "SMD", "solvent": "water"})
        for keywords, protocol in (("r2SCAN-3c", {"solvation_model": "SMD", "solvent": "water"}),
                                   ("r2SCAN-3c SMD(water)", {"solvation_model": "SMD", "solvent": "toluene"}),
                                   ("r2SCAN-3c SMD(water)", {"solvation_model": "SMD"}),
                                   ("r2SCAN-3c SMD(water)", {"solvation_model": "PCM", "solvent": "water"})):
            with self.subTest(keywords=keywords, protocol=protocol), self.assertRaises(OrcaScientificInputContractError):
                validate_orca_scientific_input_contract(keywords=keywords, protocol=protocol)


if __name__ == "__main__":
    unittest.main()
