"""Non-fragment hole/electron analysis (HEA) rendering and session parsing."""

from __future__ import annotations

from dataclasses import dataclass, field
import math
from pathlib import Path
import re
from typing import Any, Mapping, Sequence

from cmw.molecular.excited_states import ExcitedStateRecord

from ..adapter import MultiwfnOutputSpec
from ._common import (
    FLOAT, MULTIWFN2026_7_15_VERSION, MULTIWFN2026_HEA_GRAMMAR, MULTIWFN38_HEA_GRAMMAR,
    MULTIWFN_EXCITED_STATE_PARSER_VERSION, ORCA_OUTPUT_LOCAL_PATH,
    DeferredFragmentAnalysisError, MultiwfnSessionParseError, MultiwfnSessionStateEvidence,
    UnsupportedMultiwfnFormatError, _decimal_places, _number, _parse_state_evidence,
    _required_match, _safe_prefix, _scalar, _session_parser, _single_match, parse_session,
)
from .metrics import DPrecisionValidation, validate_reported_D_precision
from .render import RenderedMultiwfnExcitedStateInput, _ExcitedStateRenderer, _state_menu


class Multiwfn38HoleElectronRenderer(_ExcitedStateRenderer):
    """Render the fixture-tested non-fragment Multiwfn 3.8 HEA grammar."""

    analysis = "hole_electron"
    log_suffix = "hea"
    grammar_id = MULTIWFN38_HEA_GRAMMAR
    exit_menu = ("0", "0", "q")

    def render(
        self,
        selected_state: ExcitedStateRecord,
        *,
        output_prefix: str | None = None,
        fragment_definitions: Sequence[object] | None = None,
        **request: Any,
    ) -> RenderedMultiwfnExcitedStateInput:
        """Render one HEA run; ``request`` holds the source and layout keywords."""

        if fragment_definitions:
            raise DeferredFragmentAnalysisError(
                "fragment-resolved HEA requires a real two-fragment Multiwfn fixture"
            )
        prefix = _safe_prefix(output_prefix or selected_state.identity.label)
        menu = (
            "18", "1", ORCA_OUTPUT_LOCAL_PATH, *_state_menu(selected_state),
            "1", "2", "10", "1", "11", "1", *self.exit_menu,
        )
        outputs = (
            MultiwfnOutputSpec("hole_density", "hole.cub", f"analysis/{prefix}_hole.cub"),
            MultiwfnOutputSpec(
                "electron_density", "electron.cub", f"analysis/{prefix}_electron.cub"
            ),
        )
        settings = {"grid_quality": "medium", "fragment_resolved": False}
        return self._rendered(selected_state, prefix, menu, outputs, settings, **request)


class Multiwfn2026HoleElectronRenderer(Multiwfn38HoleElectronRenderer):
    """Render the exact Multiwfn 2026.7.15 non-fragment HEA grammar."""

    grammar_id = MULTIWFN2026_HEA_GRAMMAR
    exact_version = MULTIWFN2026_7_15_VERSION
    settings_required = True
    exit_menu = ("0", "0", "0", "q")


@dataclass(frozen=True)
class ParsedMultiwfnHoleElectron:
    state_evidence: MultiwfnSessionStateEvidence
    sr: float
    reported_D_angstrom: float
    derived_D_from_reported_centroids_angstrom: float
    t_angstrom: float
    hole_centroid_angstrom: tuple[float, float, float]
    electron_centroid_angstrom: tuple[float, float, float]
    centroid_difference_angstrom: tuple[float, float, float]
    hole_extent_angstrom: float
    electron_extent_angstrom: float
    hole_extent_components_angstrom: tuple[float, float, float]
    electron_extent_components_angstrom: tuple[float, float, float]
    h_index_angstrom: float
    h_ct_angstrom: float
    hole_integral: float
    electron_integral: float
    transition_density_integral: float
    sm: float | None
    hdi: float | None
    edi: float | None
    grid_dimensions: tuple[int, int, int]
    total_grid_points: int
    grid_quality_label: str
    grid_quality_source: str
    grid_origin_bohr: tuple[float, float, float]
    grid_end_bohr: tuple[float, float, float]
    grid_spacing_bohr: tuple[float, float, float]
    coefficient_cross_term_threshold: float
    D_validation: DPrecisionValidation
    generated_output_references: tuple[str, ...]
    parser_complete: bool
    source_provenance: Mapping[str, object]
    parser_version: str = MULTIWFN_EXCITED_STATE_PARSER_VERSION
    grammar_id: str = MULTIWFN38_HEA_GRAMMAR
    units: Mapping[str, str] = field(
        default_factory=lambda: {
            "centroids": "angstrom",
            "D": "angstrom",
            "t": "angstrom",
            "spatial_extents": "angstrom",
            "H": "angstrom",
            "H_CT": "angstrom",
            "grid_coordinates": "bohr",
            "grid_spacing": "bohr",
            "Sr": "atomic_unit",
            "Sm": "atomic_unit",
            "integrals": "dimensionless",
        }
    )

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "generated_output_references", tuple(self.generated_output_references)
        )
        object.__setattr__(self, "source_provenance", dict(self.source_provenance))
        object.__setattr__(self, "units", dict(self.units))

    def to_dict(self) -> dict[str, object]:
        return {
            "parser_version": self.parser_version,
            "grammar_id": self.grammar_id,
            "parser_complete": self.parser_complete,
            "state_evidence": self.state_evidence.to_dict(),
            "Sr": self.sr,
            "Sm": self.sm,
            "reported_D_angstrom": self.reported_D_angstrom,
            "derived_D_from_reported_centroids_angstrom": (
                self.derived_D_from_reported_centroids_angstrom
            ),
            "t_angstrom": self.t_angstrom,
            "hole_centroid_angstrom": list(self.hole_centroid_angstrom),
            "electron_centroid_angstrom": list(self.electron_centroid_angstrom),
            "centroid_difference_angstrom": list(self.centroid_difference_angstrom),
            "hole_extent_angstrom": self.hole_extent_angstrom,
            "electron_extent_angstrom": self.electron_extent_angstrom,
            "hole_extent_components_angstrom": list(self.hole_extent_components_angstrom),
            "electron_extent_components_angstrom": list(
                self.electron_extent_components_angstrom
            ),
            "H_angstrom": self.h_index_angstrom,
            "H_CT_angstrom": self.h_ct_angstrom,
            "hole_integral": self.hole_integral,
            "electron_integral": self.electron_integral,
            "transition_density_integral": self.transition_density_integral,
            "HDI": self.hdi,
            "EDI": self.edi,
            "grid_dimensions": list(self.grid_dimensions),
            "total_grid_points": self.total_grid_points,
            "grid_quality_label": self.grid_quality_label,
            "grid_quality_source": self.grid_quality_source,
            "grid_origin_bohr": list(self.grid_origin_bohr),
            "grid_end_bohr": list(self.grid_end_bohr),
            "grid_spacing_bohr": list(self.grid_spacing_bohr),
            "coefficient_cross_term_threshold": self.coefficient_cross_term_threshold,
            "D_validation": self.D_validation.to_dict(),
            "generated_output_references": list(self.generated_output_references),
            "units": dict(self.units),
            "source_provenance": dict(self.source_provenance),
        }

    def to_metrics(self) -> object:
        from cmw.molecular.stacking.hole_electron import HoleElectronMetrics

        return HoleElectronMetrics(
            self.hole_centroid_angstrom,
            self.electron_centroid_angstrom,
            self.reported_D_angstrom,
            self.sr,
            self.t_angstrom,
            reported_D_angstrom=self.reported_D_angstrom,
            centroid_decimal_places=self.D_validation.centroid_decimal_places,
            reported_D_decimal_places=self.D_validation.reported_D_decimal_places,
            hole_extent_angstrom=self.hole_extent_angstrom,
            electron_extent_angstrom=self.electron_extent_angstrom,
        )


GRID_ORIGIN_RE = re.compile(
    rf"Coordinate of origin in X,Y,Z is\s+({FLOAT})\s+({FLOAT})\s+({FLOAT})\s+Bohr", re.I
)
GRID_END_RE = re.compile(
    rf"Coordinate of end point in X,Y,Z is\s+({FLOAT})\s+({FLOAT})\s+({FLOAT})\s+Bohr", re.I
)
GRID_SPACING_RE = re.compile(
    rf"Grid spacing in X,Y,Z is\s+({FLOAT})\s+({FLOAT})\s+({FLOAT})\s+Bohr", re.I
)
GRID_DIMENSIONS_RE = re.compile(
    r"Number of points in X,Y,Z is\s+(\d+)\s+(\d+)\s+(\d+)\s+Total:\s+(\d+)", re.I
)
THRESHOLD_RE = re.compile(
    rf"absolute value of coefficient\s*<\s*({FLOAT})\s+will be ignored", re.I
)


def _line(pattern: str, text: str, label: str) -> re.Match[str]:
    return _required_match(re.compile(pattern, re.I), text, label)


def _vector(match: re.Match[str]) -> tuple[float, float, float]:
    return (_number(match.group(1)), _number(match.group(2)), _number(match.group(3)))


def _optional(pattern: str, text: str) -> float | None:
    match = re.search(pattern, text, re.I | re.M)
    return _number(match.group(1)) if match is not None else None


@_session_parser("hole_electron")
def _parse_multiwfn_hole_electron_session(
    text: str,
    *,
    expected_state: ExcitedStateRecord,
    expected_grid_quality: str,
    grammar_id: str,
    source_provenance: Mapping[str, object] | None = None,
) -> ParsedMultiwfnHoleElectron:
    if expected_grid_quality != "medium":
        raise UnsupportedMultiwfnFormatError(
            "only the fixture-tested medium-grid HEA contract is supported"
        )
    state = _parse_state_evidence(
        text, expected_state, analysis="hole_electron", grammar_id=grammar_id
    )
    origin = _vector(_required_match(GRID_ORIGIN_RE, text, "grid origin"))
    end = _vector(_required_match(GRID_END_RE, text, "grid end point"))
    spacing = _vector(_required_match(GRID_SPACING_RE, text, "grid spacing"))
    grid = _single_match(GRID_DIMENSIONS_RE, text, "grid dimensions")
    dimensions = tuple(int(grid.group(index)) for index in range(1, 4))
    total = int(grid.group(4))
    if any(item < 1 for item in dimensions) or math.prod(dimensions) != total:
        raise MultiwfnSessionParseError(
            "grid dimensions are invalid or conflict with the printed total"
        )
    threshold = _number(
        _single_match(THRESHOLD_RE, text, "coefficient cross-term threshold").group(1)
    )
    hole_integral = _scalar(rf"^\s*Integral of hole:\s*({FLOAT})", text, "hole integral")
    electron_integral = _scalar(
        rf"^\s*Integral of electron:\s*({FLOAT})", text, "electron integral"
    )
    transition_integral = _scalar(
        rf"^\s*Integral of transition density:\s*({FLOAT})", text, "transition-density integral"
    )
    sm = _optional(rf"^\s*Sm index \(integral of Sm function\):\s*({FLOAT})\s+a\.u\.", text)
    sr = _scalar(
        rf"^\s*Sr index \(integral of Sr function\):\s*({FLOAT})\s+a\.u\.", text, "Sr index"
    )
    vector = rf"({FLOAT})\s+({FLOAT})\s+({FLOAT})"
    hole_centroid_match = _line(
        rf"Centroid of hole in X/Y/Z:\s*{vector}\s+Angstrom", text, "hole centroid"
    )
    electron_centroid_match = _line(
        rf"Centroid of electron in X/Y/Z:\s*{vector}\s+Angstrom", text, "electron centroid"
    )
    hole_centroid = _vector(hole_centroid_match)
    electron_centroid = _vector(electron_centroid_match)
    centroid_decimals = min(
        _decimal_places(match.group(index))
        for match in (hole_centroid_match, electron_centroid_match)
        for index in range(1, 4)
    )
    D_match = _line(
        rf"D_x:\s*({FLOAT})\s+D_y:\s*({FLOAT})\s+D_z:\s*({FLOAT})"
        rf"\s+D index:\s*({FLOAT})\s+Angstrom",
        text,
        "D descriptor line",
    )
    reported_D = _number(D_match.group(4))
    D_validation = validate_reported_D_precision(
        hole_centroid,
        electron_centroid,
        reported_D_angstrom=reported_D,
        centroid_decimal_places=centroid_decimals,
        reported_D_decimal_places=_decimal_places(D_match.group(4)),
    )
    if not D_validation.consistent:
        raise MultiwfnSessionParseError(
            "printed D is inconsistent with centroid rounding intervals"
        )
    hole_extent_match = _line(
        rf"RMSD of hole in X/Y/Z:\s*{vector}\s+Norm:\s*({FLOAT})\s+Angstrom",
        text,
        "hole spatial extent",
    )
    electron_extent_match = _line(
        rf"RMSD of electron in X/Y/Z:\s*{vector}\s+Norm:\s*({FLOAT})\s+Angstrom",
        text,
        "electron spatial extent",
    )
    H_match = _line(
        rf"H_x:\s*{FLOAT}\s+H_y:\s*{FLOAT}\s+H_z:\s*{FLOAT}"
        rf"\s+H_CT:\s*({FLOAT})\s+H index:\s*({FLOAT})\s+Angstrom",
        text,
        "H and H_CT descriptor line",
    )
    t_value = _scalar(rf"^\s*t index:\s*({FLOAT})\s+Angstrom", text, "t index")
    hdi = _optional(rf"^\s*Hole delocalization index \(HDI\):\s*({FLOAT})", text)
    edi = _optional(rf"^\s*Electron delocalization index \(EDI\):\s*({FLOAT})", text)
    if "Outputting hole distribution to hole.cub" not in text:
        raise MultiwfnSessionParseError("hole cube output evidence is missing")
    if "Outputting electron distribution to electron.cub" not in text:
        raise MultiwfnSessionParseError("electron cube output evidence is missing")
    return ParsedMultiwfnHoleElectron(
        state,
        sr,
        reported_D,
        D_validation.derived_D_from_reported_centroids_angstrom,
        t_value,
        hole_centroid,
        electron_centroid,
        _vector(D_match),
        _number(hole_extent_match.group(4)),
        _number(electron_extent_match.group(4)),
        _vector(hole_extent_match),
        _vector(electron_extent_match),
        _number(H_match.group(2)),
        _number(H_match.group(1)),
        hole_integral,
        electron_integral,
        transition_integral,
        sm,
        hdi,
        edi,
        dimensions,  # type: ignore[arg-type]
        total,
        expected_grid_quality,
        "renderer_contract",
        origin,
        end,
        spacing,
        threshold,
        D_validation,
        ("hole.cub", "electron.cub"),
        True,
        dict(source_provenance or {}),
        grammar_id=grammar_id,
    )


# Versioned names keep their original signatures; ``_file`` variants read a path.
def parse_multiwfn38_hole_electron_session(
    text: str, *, expected_state: ExcitedStateRecord, expected_grid_quality: str,
    source_provenance: Mapping[str, object] | None = None,
) -> ParsedMultiwfnHoleElectron:
    return parse_session(
        text, grammar_id=MULTIWFN38_HEA_GRAMMAR, expected_state=expected_state,
        expected_grid_quality=expected_grid_quality, source_provenance=source_provenance,
    )


def parse_multiwfn38_hole_electron_session_file(
    path: Path, *, expected_state: ExcitedStateRecord, expected_grid_quality: str
) -> ParsedMultiwfnHoleElectron:
    return parse_session(
        Path(path), grammar_id=MULTIWFN38_HEA_GRAMMAR, expected_state=expected_state,
        expected_grid_quality=expected_grid_quality,
    )


def parse_multiwfn2026_hole_electron_session(
    text: str, *, expected_state: ExcitedStateRecord, expected_grid_quality: str,
    source_provenance: Mapping[str, object] | None = None,
) -> ParsedMultiwfnHoleElectron:
    return parse_session(
        text, grammar_id=MULTIWFN2026_HEA_GRAMMAR, expected_state=expected_state,
        expected_grid_quality=expected_grid_quality, source_provenance=source_provenance,
    )


def parse_multiwfn2026_hole_electron_session_file(
    path: Path, *, expected_state: ExcitedStateRecord, expected_grid_quality: str
) -> ParsedMultiwfnHoleElectron:
    return parse_session(
        Path(path), grammar_id=MULTIWFN2026_HEA_GRAMMAR, expected_state=expected_state,
        expected_grid_quality=expected_grid_quality,
    )
