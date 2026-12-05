"""Natural transition orbital (NTO) rendering and session parsing."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
from typing import Any, Mapping, Sequence

from cmw.molecular.excited_states import ExcitedStateRecord

from ..adapter import MultiwfnOutputSpec
from ._common import (
    FLOAT, MULTIWFN2026_7_15_VERSION, MULTIWFN2026_NTO_GRAMMAR, MULTIWFN38_NTO_GRAMMAR,
    MULTIWFN_EXCITED_STATE_PARSER_VERSION, ORCA_OUTPUT_LOCAL_PATH,
    MultiwfnSessionParseError, MultiwfnSessionStateEvidence, _decimal_places, _number,
    _parse_state_evidence, _safe_prefix, _session_parser, _single_match, parse_session,
)
from .metrics import NtoPairRecord, NtoPairSelection, select_nto_pairs_for_cumulative_cutoff
from .render import RenderedMultiwfnExcitedStateInput, _ExcitedStateRenderer, _state_menu


class Multiwfn38NtoRenderer(_ExcitedStateRenderer):
    """Render the fixture-tested Multiwfn 3.8 NTO menu grammar."""

    analysis = log_suffix = "nto"
    grammar_id = MULTIWFN38_NTO_GRAMMAR

    def render(
        self,
        selected_state: ExcitedStateRecord,
        *,
        output_prefix: str | None = None,
        **request: Any,
    ) -> RenderedMultiwfnExcitedStateInput:
        """Render one NTO export; ``request`` holds the source and layout keywords."""

        prefix = _safe_prefix(output_prefix or selected_state.identity.label)
        name = f"{prefix}_nto.mwfn"
        menu = (
            "18", "6", ORCA_OUTPUT_LOCAL_PATH, *_state_menu(selected_state),
            "3", name, "0", "0", "q",
        )
        output = MultiwfnOutputSpec(
            "nto_mwfn", name, f"analysis/{name}", media_type="chemical/x-mwfn"
        )
        return self._rendered(selected_state, prefix, menu, (output,), **request)


class Multiwfn2026NtoRenderer(Multiwfn38NtoRenderer):
    """Render the empirically validated exact Multiwfn 2026.7.15 NTO grammar."""

    grammar_id = MULTIWFN2026_NTO_GRAMMAR
    exact_version = MULTIWFN2026_7_15_VERSION
    settings_required = True


@dataclass(frozen=True)
class ParsedMultiwfnNto:
    state_evidence: MultiwfnSessionStateEvidence
    pairs: tuple[NtoPairRecord, ...]
    reported_printed_cumulative_weight: float
    printed_pair_count: int
    cutoff_selection: NtoPairSelection | None
    output_mwfn_path: str | None
    generated_output_references: tuple[str, ...]
    parser_complete: bool
    source_provenance: Mapping[str, object]
    parser_version: str = MULTIWFN_EXCITED_STATE_PARSER_VERSION
    grammar_id: str = MULTIWFN38_NTO_GRAMMAR

    def __post_init__(self) -> None:
        object.__setattr__(self, "pairs", tuple(self.pairs))
        object.__setattr__(
            self, "generated_output_references", tuple(self.generated_output_references)
        )
        object.__setattr__(self, "source_provenance", dict(self.source_provenance))

    def to_dict(self) -> dict[str, object]:
        return {
            "parser_version": self.parser_version,
            "grammar_id": self.grammar_id,
            "parser_complete": self.parser_complete,
            "state_evidence": self.state_evidence.to_dict(),
            "pairs": [item.to_dict() for item in self.pairs],
            "reported_printed_cumulative_weight": self.reported_printed_cumulative_weight,
            "printed_pair_count": self.printed_pair_count,
            "cutoff_selection": (
                self.cutoff_selection.to_dict() if self.cutoff_selection is not None else None
            ),
            "output_mwfn_path": self.output_mwfn_path,
            "generated_output_references": list(self.generated_output_references),
            "source_provenance": dict(self.source_provenance),
        }


NTO_HEADER_RE = re.compile(
    r"^\s*The highest\s+(\d+)\s+eigenvalues of NTO pairs:\s*$", re.I | re.M
)
NTO_SUM_RE = re.compile(rf"^\s*Sum of all eigenvalues:\s*({FLOAT})\s*$", re.I | re.M)


@_session_parser("nto")
def _parse_multiwfn_nto_session(
    text: str,
    *,
    expected_state: ExcitedStateRecord,
    grammar_id: str,
    output_mwfn_path: str | None = None,
    generated_output_references: Sequence[str] = (),
    cumulative_weight_cutoff: float | None = None,
    source_provenance: Mapping[str, object] | None = None,
) -> ParsedMultiwfnNto:
    state = _parse_state_evidence(text, expected_state, analysis="nto", grammar_id=grammar_id)
    header = _single_match(NTO_HEADER_RE, text, "NTO eigenvalue header")
    sum_matches = list(NTO_SUM_RE.finditer(text, header.end()))
    if len(sum_matches) != 1:
        raise MultiwfnSessionParseError(
            f"expected one NTO cumulative-weight line; found {len(sum_matches)}"
        )
    sum_match = sum_matches[0]
    weight_tokens = re.findall(FLOAT, text[header.end() : sum_match.start()])
    declared_count = int(header.group(1))
    weights = tuple(_number(item) for item in weight_tokens)
    if declared_count != 10 or len(weights) != declared_count:
        raise MultiwfnSessionParseError(
            "Multiwfn 3.8 NTO block must contain the declared top 10 weights"
        )
    if "Exporting .mwfn file finished!" not in text:
        raise MultiwfnSessionParseError("NTO mwfn export completion marker is missing")
    pairs: list[NtoPairRecord] = []
    cumulative = 0.0
    for index, weight in enumerate(weights, 1):
        cumulative += weight
        pairs.append(NtoPairRecord(index, weight, cumulative))
    reported_text = sum_match.group(1)
    reported = _number(reported_text)
    weight_decimals = max(_decimal_places(item) for item in weight_tokens)
    reported_decimals = _decimal_places(reported_text)
    uncertainty = len(weights) * 0.5 * 10.0 ** (-weight_decimals)
    uncertainty += 0.5 * 10.0 ** (-reported_decimals)
    if abs(cumulative - reported) > uncertainty + 1.0e-12:
        raise MultiwfnSessionParseError(
            "printed NTO weights are inconsistent with their reported cumulative value"
        )
    return ParsedMultiwfnNto(
        state,
        tuple(pairs),
        reported,
        len(pairs),
        (
            select_nto_pairs_for_cumulative_cutoff(pairs, cumulative_weight_cutoff)
            if cumulative_weight_cutoff is not None
            else None
        ),
        output_mwfn_path,
        tuple(str(item) for item in generated_output_references),
        True,
        dict(source_provenance or {}),
        grammar_id=grammar_id,
    )


# Versioned names keep their original signatures; ``_file`` variants read a path.
def parse_multiwfn38_nto_session(
    text: str, *, expected_state: ExcitedStateRecord, output_mwfn_path: str | None = None,
    generated_output_references: Sequence[str] = (), cumulative_weight_cutoff: float | None = None,
    source_provenance: Mapping[str, object] | None = None,
) -> ParsedMultiwfnNto:
    return parse_session(
        text, grammar_id=MULTIWFN38_NTO_GRAMMAR, expected_state=expected_state,
        output_mwfn_path=output_mwfn_path, generated_output_references=generated_output_references,
        cumulative_weight_cutoff=cumulative_weight_cutoff, source_provenance=source_provenance,
    )


def parse_multiwfn38_nto_session_file(
    path: Path, *, expected_state: ExcitedStateRecord, output_mwfn_path: str | None = None,
    generated_output_references: Sequence[str] = (), cumulative_weight_cutoff: float | None = None,
) -> ParsedMultiwfnNto:
    return parse_session(
        Path(path), grammar_id=MULTIWFN38_NTO_GRAMMAR, expected_state=expected_state,
        output_mwfn_path=output_mwfn_path, generated_output_references=generated_output_references,
        cumulative_weight_cutoff=cumulative_weight_cutoff,
    )


def parse_multiwfn2026_nto_session(
    text: str, *, expected_state: ExcitedStateRecord, output_mwfn_path: str | None = None,
    generated_output_references: Sequence[str] = (), cumulative_weight_cutoff: float | None = None,
    source_provenance: Mapping[str, object] | None = None,
) -> ParsedMultiwfnNto:
    return parse_session(
        text, grammar_id=MULTIWFN2026_NTO_GRAMMAR, expected_state=expected_state,
        output_mwfn_path=output_mwfn_path, generated_output_references=generated_output_references,
        cumulative_weight_cutoff=cumulative_weight_cutoff, source_provenance=source_provenance,
    )


def parse_multiwfn2026_nto_session_file(
    path: Path, *, expected_state: ExcitedStateRecord, output_mwfn_path: str | None = None,
    generated_output_references: Sequence[str] = (), cumulative_weight_cutoff: float | None = None,
) -> ParsedMultiwfnNto:
    return parse_session(
        Path(path), grammar_id=MULTIWFN2026_NTO_GRAMMAR, expected_state=expected_state,
        output_mwfn_path=output_mwfn_path, generated_output_references=generated_output_references,
        cumulative_weight_cutoff=cumulative_weight_cutoff,
    )
