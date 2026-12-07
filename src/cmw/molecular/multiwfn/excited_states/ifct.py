"""Two-fragment Hirshfeld interfragment charge transfer (IFCT) analysis."""

from __future__ import annotations

from dataclasses import dataclass
import math
from pathlib import Path
import re
from typing import Any, Mapping, Sequence

from cmw.molecular.excited_states import ExcitedStateRecord
from cmw.molecular.fragments import BinaryPartitionError, validate_binary_partition

from ._common import (
    FLOAT, MULTIWFN2026_7_15_VERSION, MULTIWFN2026_IFCT_GRAMMAR,
    MULTIWFN_EXCITED_STATE_PARSER_VERSION, ORCA_OUTPUT_LOCAL_PATH, MultiwfnExcitedStateError,
    MultiwfnSessionParseError, MultiwfnSessionStateEvidence, UnsupportedMultiwfnFormatError,
    _number, _parse_state_evidence, _safe_prefix, _scalar, _session_parser, parse_session,
)
from .render import RenderedMultiwfnExcitedStateInput, _ExcitedStateRenderer


def _multiwfn_atom_selection(atom_indices: Sequence[int]) -> str:
    values = tuple(atom_indices)
    if (
        not values
        or any(isinstance(value, bool) or not isinstance(value, int) for value in values)
        or min(values) < 0
        or len(set(values)) != len(values)
    ):
        raise MultiwfnExcitedStateError(
            "fragment definitions require unique zero-based atom indices"
        )
    one_based = tuple(value + 1 for value in sorted(values))
    ranges: list[str] = []
    start = previous = one_based[0]
    for value in one_based[1:]:
        if value == previous + 1:
            previous = value
            continue
        ranges.append(str(start) if start == previous else f"{start}-{previous}")
        start = previous = value
    ranges.append(str(start) if start == previous else f"{start}-{previous}")
    return ",".join(ranges)


def _ifct_fragment_contract(
    fragment_definitions: Sequence[object], atom_count: int
) -> tuple[dict[str, object], ...]:
    if isinstance(atom_count, bool) or not isinstance(atom_count, int) or atom_count < 1:
        raise MultiwfnExcitedStateError("IFCT source atom count must be positive")
    fragments = tuple(fragment_definitions)
    if len(fragments) != 2:
        raise MultiwfnExcitedStateError(
            "the validated IFCT contract requires exactly two fragments"
        )
    result: list[dict[str, object]] = []
    labels: list[str] = []
    for fragment in fragments:
        label = str(getattr(fragment, "fragment_id", "")).strip()
        indices = tuple(getattr(fragment, "atom_indices", ()))
        if not label:
            raise MultiwfnExcitedStateError("IFCT fragment labels are required")
        if label in labels:
            raise MultiwfnExcitedStateError("IFCT fragment labels must be unique")
        selection = _multiwfn_atom_selection(indices)
        labels.append(label)
        result.append(
            {
                "fragment_label": label,
                "atom_indices_zero_based": list(indices),
                "multiwfn_atom_selection_one_based": selection,
            }
        )
    try:
        validate_binary_partition(
            (item["atom_indices_zero_based"] for item in result), atom_count
        )
    except BinaryPartitionError as exc:
        if exc.reason == "overlap":
            raise MultiwfnExcitedStateError("IFCT fragment atom mappings overlap") from exc
        detail = f"missing={list(exc.missing)}" if exc.missing else f"invalid={list(exc.invalid)}"
        raise MultiwfnExcitedStateError(
            "IFCT fragments must cover the source structure exactly: " + detail
        ) from exc
    return tuple(result)


class Multiwfn2026IfctRenderer(_ExcitedStateRenderer):
    """Render exact-version, two-fragment Hirshfeld IFCT input."""

    analysis = log_suffix = "ifct"
    grammar_id = MULTIWFN2026_IFCT_GRAMMAR
    exact_version = MULTIWFN2026_7_15_VERSION
    settings_required = True

    def render(
        self,
        selected_state: ExcitedStateRecord,
        *,
        fragment_definitions: Sequence[object],
        atom_count: int,
        output_prefix: str | None = None,
        **request: Any,
    ) -> RenderedMultiwfnExcitedStateInput:
        """Render one IFCT run; ``request`` holds the source and layout keywords."""

        if selected_state.spin_manifold != "singlet":
            # No native IFCT session evidences the spin prompt of this menu path.
            raise UnsupportedMultiwfnFormatError(
                "IFCT supports singlet states only; no native "
                f"{MULTIWFN2026_7_15_VERSION} IFCT session evidences the triplet menu"
            )
        fragments = _ifct_fragment_contract(fragment_definitions, atom_count)
        prefix = _safe_prefix(output_prefix or selected_state.identity.label)
        menu = (
            "18", "8", "2", ORCA_OUTPUT_LOCAL_PATH, str(selected_state.local_state_index),
            str(len(fragments)),
            *(str(item["multiwfn_atom_selection_one_based"]) for item in fragments),
            "0", "0", "q",
        )
        settings = {
            "population_scheme": "hirshfeld",
            "fragment_resolved": True,
            "atom_count": atom_count,
            "fragment_definitions": list(fragments),
        }
        return self._rendered(selected_state, prefix, menu, (), settings, **request)


@dataclass(frozen=True)
class IfctFragmentPopulation:
    fragment_index: int
    fragment_label: str
    hole_fraction: float
    electron_fraction: float
    population_variation: float
    intrafragment_redistribution: float

    @property
    def delta_e_minus_h(self) -> float:
        return self.electron_fraction - self.hole_fraction


@dataclass(frozen=True)
class IfctTransferRecord:
    source_fragment_index: int
    target_fragment_index: int
    source_fragment_label: str
    target_fragment_label: str
    forward_electrons: float
    reverse_electrons: float
    net_source_to_target_electrons: float


@dataclass(frozen=True)
class ParsedMultiwfnIfct:
    state_evidence: MultiwfnSessionStateEvidence
    population_scheme: str
    fragments: tuple[IfctFragmentPopulation, ...]
    transfer: IfctTransferRecord
    intrinsic_ct_fraction: float
    intrinsic_le_fraction: float
    apparent_ct_fraction: float
    apparent_le_fraction: float
    parser_complete: bool
    source_provenance: Mapping[str, object]
    parser_version: str = MULTIWFN_EXCITED_STATE_PARSER_VERSION
    grammar_id: str = MULTIWFN2026_IFCT_GRAMMAR

    def __post_init__(self) -> None:
        object.__setattr__(self, "fragments", tuple(self.fragments))
        object.__setattr__(self, "source_provenance", dict(self.source_provenance))


IFCT_FRAGMENT_RE = re.compile(
    rf"^\s*(\d+)\s+Hole:\s*({FLOAT})\s*%\s+Electron:\s*({FLOAT})\s*%\s*$",
    re.I | re.M,
)
IFCT_VARIATION_RE = re.compile(
    rf"^\s*Variation of population number of fragment\s+(\d+):\s*({FLOAT})\s*$",
    re.I | re.M,
)
IFCT_INTRAFRAGMENT_RE = re.compile(
    rf"^\s*Intrafragment electron redistribution of fragment\s+(\d+):\s*({FLOAT})\s*$",
    re.I | re.M,
)
IFCT_TRANSFER_RE = re.compile(
    rf"^\s*(\d+)\s*->\s*(\d+):\s*({FLOAT})\s+"
    rf"\1\s*<-\s*\2:\s*({FLOAT})\s+Net\s+\1\s*->\s*\2:\s*({FLOAT})\s*$",
    re.I | re.M,
)


def _indexed_ifct_values(
    pattern: re.Pattern[str], text: str, *, label: str
) -> dict[int, float]:
    values: dict[int, float] = {}
    for match in pattern.finditer(text):
        index = int(match.group(1))
        if index in values:
            raise MultiwfnSessionParseError(f"duplicate IFCT {label} for fragment {index}")
        values[index] = _number(match.group(2))
    return values


@_session_parser("ifct")
def _parse_multiwfn_ifct_session(
    text: str,
    *,
    expected_state: ExcitedStateRecord,
    grammar_id: str,
    fragment_labels: Sequence[str],
    source_provenance: Mapping[str, object] | None = None,
) -> ParsedMultiwfnIfct:
    """Parse and validate the exact Multiwfn 2026.7.15 Hirshfeld IFCT grammar."""

    labels = tuple(str(value).strip() for value in fragment_labels)
    if len(labels) != 2 or any(not value for value in labels) or len(set(labels)) != 2:
        raise MultiwfnSessionParseError(
            "IFCT parsing requires exactly two unique fragment labels"
        )
    state = _parse_state_evidence(text, expected_state, analysis="ifct", grammar_id=grammar_id)
    if re.search(r"Radial grids:\s*\d+\s+Angular grids:\s*\d+\s+Total:\s*\d+", text, re.I) is None:
        raise MultiwfnSessionParseError(
            "Hirshfeld atomic-grid evidence is missing from IFCT output"
        )
    if "Construction of interfragment charger-transfer matrix has finished!" not in text:
        raise MultiwfnSessionParseError("IFCT matrix completion marker is missing")

    population_matches = list(IFCT_FRAGMENT_RE.finditer(text))
    if len(population_matches) != 2:
        raise MultiwfnSessionParseError(
            "expected two IFCT fragment-population rows; "
            f"found {len(population_matches)}"
        )
    populations: dict[int, tuple[float, float]] = {}
    for match in population_matches:
        index = int(match.group(1))
        if index in populations:
            raise MultiwfnSessionParseError(f"duplicate IFCT population for fragment {index}")
        populations[index] = (
            _number(match.group(2)) / 100.0,
            _number(match.group(3)) / 100.0,
        )
    expected_indices = {1, 2}
    if set(populations) != expected_indices:
        raise MultiwfnSessionParseError("IFCT population fragment indices are incomplete")
    if any(not 0.0 <= value <= 1.0 for pair in populations.values() for value in pair):
        raise MultiwfnSessionParseError("IFCT fragment populations must be within [0, 1]")
    printed_population_tolerance = 2 * 0.5e-4 + 1.0e-12
    if (
        abs(sum(value[0] for value in populations.values()) - 1.0)
        > printed_population_tolerance
        or abs(sum(value[1] for value in populations.values()) - 1.0)
        > printed_population_tolerance
    ):
        raise MultiwfnSessionParseError(
            "IFCT fragment hole/electron populations do not close to unity"
        )

    variations = _indexed_ifct_values(IFCT_VARIATION_RE, text, label="population variation")
    redistributions = _indexed_ifct_values(
        IFCT_INTRAFRAGMENT_RE, text, label="intrafragment redistribution"
    )
    if set(variations) != expected_indices or set(redistributions) != expected_indices:
        raise MultiwfnSessionParseError("IFCT per-fragment quantities are incomplete")
    if any(not math.isfinite(value) for value in variations.values()) or any(
        not math.isfinite(value) or value < 0.0
        for value in redistributions.values()
    ):
        raise MultiwfnSessionParseError(
            "IFCT per-fragment quantities are not finite physical values"
        )

    transfers = list(IFCT_TRANSFER_RE.finditer(text))
    if len(transfers) != 1:
        raise MultiwfnSessionParseError(
            f"expected one two-fragment IFCT transfer row; found {len(transfers)}"
        )
    transfer_match = transfers[0]
    source_index = int(transfer_match.group(1))
    target_index = int(transfer_match.group(2))
    if {source_index, target_index} != expected_indices:
        raise MultiwfnSessionParseError("IFCT transfer indices do not match fragments")
    forward = _number(transfer_match.group(3))
    reverse = _number(transfer_match.group(4))
    net = _number(transfer_match.group(5))
    if any(not math.isfinite(value) or value < 0.0 for value in (forward, reverse)):
        raise MultiwfnSessionParseError("IFCT directional transfers must be non-negative")
    if not math.isclose(forward - reverse, net, abs_tol=1.5e-5):
        raise MultiwfnSessionParseError("IFCT net transfer conflicts with directional terms")

    fragments: list[IfctFragmentPopulation] = []
    for index in (1, 2):
        hole, electron = populations[index]
        delta = electron - hole
        if not math.isclose(delta, variations[index], abs_tol=1.1e-4):
            raise MultiwfnSessionParseError(
                f"IFCT population variation conflicts for fragment {index}"
            )
        if not math.isclose(hole * electron, redistributions[index], abs_tol=1.2e-4):
            raise MultiwfnSessionParseError(
                f"IFCT intrafragment redistribution conflicts for fragment {index}"
            )
        fragments.append(
            IfctFragmentPopulation(
                index, labels[index - 1], hole, electron, variations[index], redistributions[index]
            )
        )
    if not math.isclose(sum(variations.values()), 0.0, abs_tol=1.1e-5):
        raise MultiwfnSessionParseError("IFCT population variations do not conserve charge")
    source_consistent = math.isclose(variations[source_index], -net, abs_tol=1.1e-5)
    target_consistent = math.isclose(variations[target_index], net, abs_tol=1.1e-5)
    if not source_consistent or not target_consistent:
        raise MultiwfnSessionParseError(
            "IFCT fragment variations conflict with net directional transfer"
        )

    def percentage(name: str) -> float:
        pattern = rf"^\s*{name} percentage, (?:CT|LE)\(%\):\s*({FLOAT})\s*%"
        fraction = _scalar(pattern, text, name) / 100.0
        if not math.isfinite(fraction) or not 0.0 <= fraction <= 1.0:
            raise MultiwfnSessionParseError(f"{name} fraction must be within [0, 1]")
        return fraction

    intrinsic_ct = percentage("Intrinsic charge transfer")
    intrinsic_le = percentage("Intrinsic local excitation")
    apparent_ct = percentage("Apparent charge transfer")
    apparent_le = percentage("Apparent local excitation")
    if not math.isclose(intrinsic_ct + intrinsic_le, 1.0, abs_tol=1.1e-5):
        raise MultiwfnSessionParseError("intrinsic IFCT and LE fractions do not close")
    if not math.isclose(apparent_ct + apparent_le, 1.0, abs_tol=1.1e-5):
        raise MultiwfnSessionParseError("apparent IFCT and LE fractions do not close")
    if not math.isclose(intrinsic_ct, forward + reverse, abs_tol=1.6e-5):
        raise MultiwfnSessionParseError("intrinsic IFCT conflicts with directional terms")
    if not math.isclose(apparent_ct, abs(net), abs_tol=1.1e-5):
        raise MultiwfnSessionParseError("apparent IFCT conflicts with net transfer")

    return ParsedMultiwfnIfct(
        state,
        "hirshfeld",
        tuple(fragments),
        IfctTransferRecord(
            source_index, target_index, labels[source_index - 1], labels[target_index - 1],
            forward, reverse, net,
        ),
        intrinsic_ct,
        intrinsic_le,
        apparent_ct,
        apparent_le,
        True,
        dict(source_provenance or {}),
        grammar_id=grammar_id,
    )


# Versioned names keep their original signatures; ``_file`` variants read a path.
def parse_multiwfn2026_ifct_session(
    text: str, *, expected_state: ExcitedStateRecord, fragment_labels: Sequence[str],
    source_provenance: Mapping[str, object] | None = None,
) -> ParsedMultiwfnIfct:
    return parse_session(
        text, grammar_id=MULTIWFN2026_IFCT_GRAMMAR, expected_state=expected_state,
        fragment_labels=fragment_labels, source_provenance=source_provenance,
    )


def parse_multiwfn2026_ifct_session_file(
    path: Path, *, expected_state: ExcitedStateRecord, fragment_labels: Sequence[str]
) -> ParsedMultiwfnIfct:
    return parse_session(
        Path(path), grammar_id=MULTIWFN2026_IFCT_GRAMMAR, expected_state=expected_state,
        fragment_labels=fragment_labels,
    )
