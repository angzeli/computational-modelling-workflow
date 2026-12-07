from __future__ import annotations

import re
import unittest

from cmw.molecular import units
from cmw.molecular.fragments import (
    BinaryPartitionError,
    FragmentContractError,
    FragmentDefinition,
    validate_binary_partition,
)
from cmw.molecular.parsing import NUMBER, NumberFieldError, parse_number, single_number
from cmw.molecular.stacking import FragmentDefinition as StackingFragmentDefinition
from cmw.molecular.stacking import HARTREE_TO_KJ_MOL as STACKING_HARTREE_TO_KJ_MOL
from cmw.molecular.workflows.cube import BOHR_TO_ANGSTROM as CUBE_BOHR_TO_ANGSTROM


FIELD = rf"^E\s+({NUMBER})\s*$"


class NumberParsingTests(unittest.TestCase):
    def test_fortran_exponents_and_grammar(self) -> None:
        self.assertEqual(parse_number("-1.5D+01"), -15.0)
        self.assertEqual(parse_number("2.0d-1"), 0.2)
        for text in ("1", "1.", ".5", "+1e3", "-2.5D-3"):
            self.assertRegex(text, rf"^{NUMBER}$")
        self.assertNotRegex("NaN", rf"^{NUMBER}$")

    def test_single_number_reasons(self) -> None:
        self.assertEqual(single_number(FIELD, "E 1.0D+00\n", name="e"), 1.0)
        cases = {
            "missing": ("", "e is missing"),
            "ambiguous": ("E 1.0\nE 1.0\n", "e is ambiguous"),
            "not finite": ("E 1.0D+999\n", "e is not finite"),
        }
        for reason, (text, message) in cases.items():
            with self.subTest(reason=reason), self.assertRaises(NumberFieldError) as caught:
                single_number(FIELD, text, name="e")
            self.assertEqual((caught.exception.reason, str(caught.exception)), (reason, message))
        with self.assertRaisesRegex(NumberFieldError, "e parser returned an invalid row"):
            single_number(r"^E\s+(\d+)\s+(\d+)$", "E 1 2", name="e")

    def test_identical_repeats_and_compiled_patterns(self) -> None:
        self.assertEqual(
            single_number(FIELD, "E 2.0\nE 2.0D+00\n", name="e", repeats="identical"), 2.0
        )
        with self.assertRaises(NumberFieldError) as caught:
            single_number(FIELD, "E 2.0\nE 3.0\n", name="e", repeats="identical")
        self.assertEqual((caught.exception.reason, caught.exception.count), ("ambiguous", 2))
        # A compiled pattern keeps its own flags; without MULTILINE nothing matches.
        with self.assertRaisesRegex(NumberFieldError, "is missing"):
            single_number(re.compile(FIELD), "x\nE 1.0\n", name="e")
        with self.assertRaisesRegex(ValueError, "repeat policy"):
            single_number(FIELD, "E 1.0", name="e", repeats="first")  # type: ignore[arg-type]


class BinaryPartitionTests(unittest.TestCase):
    def reason(self, *args: object, **kwargs: object) -> BinaryPartitionError:
        with self.assertRaises(BinaryPartitionError) as caught:
            validate_binary_partition(*args, **kwargs)  # type: ignore[arg-type]
        return caught.exception

    def test_returns_integer_fragments_in_given_order(self) -> None:
        self.assertEqual(
            validate_binary_partition([("3", 0), (2, 1)], 4), ((3, 0), (2, 1))
        )
        self.assertEqual(
            validate_binary_partition([(1, 2), (3,)], 3, index_base=1), ((1, 2), (3,))
        )

    def test_rules_are_checked_in_documented_order(self) -> None:
        cases = {
            "count": (([(0,)], 1), {}),
            "labels": (([(0,), (1,)], 2), {"labels": ["A", "A"]}),
            "atom_count": (([(0,), (1,)], None), {}),
            "empty": (([(), (0, 1)], 2), {}),
            "duplicate": (([(0, 0), (1,)], 2), {}),
            "overlap": (([(0, 1, 2), (2, 1, 3)], 4), {}),
            "coverage": (([(0,), (2,)], 2), {}),
        }
        for reason, (args, kwargs) in cases.items():
            with self.subTest(reason=reason):
                self.assertEqual(self.reason(*args, **kwargs).reason, reason)
        overlap = self.reason([(0, 1, 2), (2, 1, 3)], 4)
        self.assertEqual(overlap.overlap, (1, 2))
        coverage = self.reason([(1, 2), (5,)], 4, index_base=1)
        self.assertEqual((coverage.missing, coverage.invalid), ((3, 4), (5,)))
        self.assertIsInstance(coverage, FragmentContractError)


class SharedDefinitionTests(unittest.TestCase):
    def test_fragment_definition_and_units_have_one_home(self) -> None:
        self.assertIs(StackingFragmentDefinition, FragmentDefinition)
        self.assertIs(STACKING_HARTREE_TO_KJ_MOL, units.HARTREE_TO_KJ_MOL)
        self.assertIs(CUBE_BOHR_TO_ANGSTROM, units.BOHR_TO_ANGSTROM)
        with self.assertRaisesRegex(FragmentContractError, "fragment identifier is required"):
            FragmentDefinition(" ", (0,))


if __name__ == "__main__":
    unittest.main()
