"""Grammar constants, errors, helpers and session evidence shared by analyses."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
from typing import Any, Callable, Mapping

from cmw.core.provenance import file_hash
from cmw.molecular.excited_states import ExcitedStateIdentity, ExcitedStateRecord

from ..runtime import (
    MULTIWFN2026_7_15_VERSION, SUPPORTED_VERSION_SERIES, parse_version, version_fields,
)


MULTIWFN_EXCITED_STATE_RENDERER_VERSION = "1.0.0"
MULTIWFN_EXCITED_STATE_PARSER_VERSION = "1.0.0"
MULTIWFN38_NTO_GRAMMAR = "multiwfn_3_8_nto_v1"
MULTIWFN38_HEA_GRAMMAR = "multiwfn_3_8_nonfragment_hea_v1"
MULTIWFN2026_NTO_GRAMMAR = "multiwfn_2026_7_15_nto_v1"
MULTIWFN2026_HEA_GRAMMAR = "multiwfn_2026_7_15_nonfragment_hea_v1"
MULTIWFN2026_IFCT_GRAMMAR = "multiwfn_2026_7_15_ifct_hirshfeld_v1"
D_ROUNDING_POLICY = "decimal_rounding_interval_overlap_v1"
ORCA_OUTPUT_LOCAL_PATH = "cmw-orca-excited-state.out"
SUPPORTED_SERIES = ".".join(map(str, SUPPORTED_VERSION_SERIES))
# Analysis -> (fixture-tested 3.8.x series grammar, exact 2026.7.15 grammar).
GRAMMARS: dict[str, tuple[str | None, str]] = {
    "nto": (MULTIWFN38_NTO_GRAMMAR, MULTIWFN2026_NTO_GRAMMAR),
    "hole_electron": (MULTIWFN38_HEA_GRAMMAR, MULTIWFN2026_HEA_GRAMMAR),
    "ifct": (None, MULTIWFN2026_IFCT_GRAMMAR),
}
LABELS = {"nto": "NTO", "hole_electron": "HEA", "ifct": "IFCT"}

FLOAT = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[EeDd][+-]?\d+)?"
ANSI_ESCAPE = r"(?:\x1b\[[0-9;]*m)*"
VERSION_RE = re.compile(rf"^{ANSI_ESCAPE}\s*Version\s+([^,\s]+)", re.I | re.M)
THREAD_RE = re.compile(r"Number of parallel threads:\s*(\d+)", re.I)
LOADED_WAVEFUNCTION_RE = re.compile(r"^\s*Loaded\s+(.+?)\s+successfully!\s*$", re.M)
SELECTED_STATE_RE = re.compile(
    r"Loading configuration coefficients of excited state\s+(\d+)\.\.\.", re.I
)
SUMMARY_STATE_RE = re.compile(
    rf"^\s*State:\s*(\d+)\s+Exc\. Energy:\s*({FLOAT})\s+eV\s+"
    r"Multi\.:\s*(\d+)\s+MO pairs:\s*(\d+)\s*$",
    re.I | re.M,
)


class MultiwfnExcitedStateError(ValueError):
    """Base error carrying a stable machine-readable failure code."""

    code = "FAILED_MULTIWFN_EXCITED_STATE"

    def __init__(self, message: str) -> None:
        super().__init__(f"{self.code}: {message}")


class UnsupportedMultiwfnFormatError(MultiwfnExcitedStateError):
    code = "UNSUPPORTED_MULTIWFN_FORMAT"


class MultiwfnSessionParseError(MultiwfnExcitedStateError):
    code = "FAILED_MULTIWFN_PARSE"


class MultiwfnStateIdentityError(MultiwfnExcitedStateError):
    code = "FAILED_MULTIWFN_STATE_IDENTITY"


class MultiwfnFinalizationError(MultiwfnExcitedStateError):
    code = "FAILED_MULTIWFN_FINALIZATION"


class DeferredFragmentAnalysisError(MultiwfnExcitedStateError):
    code = "DEFERRED_FRAGMENT_RESOLVED_HEA"


def _number(value: str) -> float:
    return float(value.replace("D", "E").replace("d", "e"))


def _decimal_places(value: str) -> int:
    mantissa = re.split(r"[EeDd]", value, maxsplit=1)[0]
    return len(mantissa.rsplit(".", 1)[1]) if "." in mantissa else 0


def _single_match(pattern: re.Pattern[str], text: str, label: str) -> re.Match[str]:
    matches = list(pattern.finditer(text))
    if len(matches) != 1:
        raise MultiwfnSessionParseError(f"expected exactly one {label}; found {len(matches)}")
    return matches[0]


def _required_match(pattern: re.Pattern[str], text: str, label: str) -> re.Match[str]:
    match = pattern.search(text)
    if match is None:
        raise MultiwfnSessionParseError(f"missing {label}")
    return match


def _scalar(pattern: str, text: str, label: str) -> float:
    return _number(_required_match(re.compile(pattern, re.I | re.M), text, label).group(1))


def _grammar_for_version(version: str, analysis: str) -> str:
    try:
        fields = version_fields(version)
    except ValueError as exc:
        raise UnsupportedMultiwfnFormatError(f"invalid Multiwfn version {version!r}") from exc
    if analysis not in GRAMMARS:
        raise UnsupportedMultiwfnFormatError(
            f"unsupported Multiwfn excited-state analysis {analysis!r}"
        )
    series_grammar, exact_grammar = GRAMMARS[analysis]
    if version == MULTIWFN2026_7_15_VERSION:
        return exact_grammar
    if series_grammar is None:
        raise UnsupportedMultiwfnFormatError(
            "fragment-resolved IFCT is fixture-tested only for exact "
            f"Multiwfn {MULTIWFN2026_7_15_VERSION}; found {version}"
        )
    if fields[:2] == SUPPORTED_VERSION_SERIES:
        return series_grammar
    raise UnsupportedMultiwfnFormatError(
        f"only fixture-tested Multiwfn {SUPPORTED_SERIES}.x and exact "
        f"{MULTIWFN2026_7_15_VERSION} excited-state grammars are supported; found {version}"
    )


def _require_grammar(version: str, analysis: str, grammar_id: str) -> None:
    resolved = _grammar_for_version(version, analysis)
    if resolved != grammar_id:
        raise UnsupportedMultiwfnFormatError(
            f"Multiwfn {version} requires {resolved}, not {grammar_id}"
        )


def _settings_identity(
    value: Mapping[str, object] | None, *, required: bool
) -> dict[str, object]:
    if value is None:
        if required:
            raise MultiwfnExcitedStateError(
                "exact-version renderer requires immutable settings identity"
            )
        return {}
    settings = dict(value)
    path_value = settings.get("settings_path")
    digest = settings.get("settings_sha256")
    source_digest = settings.get("settings_source_sha256")
    threads = settings.get("requested_nthreads")
    if not isinstance(path_value, str) or not Path(path_value).is_absolute():
        raise MultiwfnExcitedStateError("settings_path must be absolute")
    try:
        path = Path(path_value).resolve(strict=True)
    except OSError as exc:
        raise MultiwfnExcitedStateError("settings_path is missing") from exc
    if not isinstance(digest, str) or digest != file_hash(path):
        raise MultiwfnExcitedStateError("settings identity hash mismatch")
    if not isinstance(source_digest, str) or re.fullmatch(r"[0-9a-f]{64}", source_digest) is None:
        raise MultiwfnExcitedStateError("settings source hash is required")
    if isinstance(threads, bool) or not isinstance(threads, int) or threads < 1:
        raise MultiwfnExcitedStateError("settings thread count must be positive")
    settings["settings_path"] = str(path)
    return settings


def _safe_prefix(value: str) -> str:
    prefix = str(value).strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", prefix):
        raise MultiwfnExcitedStateError(
            "output prefix must contain only letters, digits, dot, underscore, or dash"
        )
    return prefix


def _file_identity(path: Path) -> dict[str, object]:
    selected = path.expanduser().resolve(strict=True)
    if not selected.is_file():
        raise MultiwfnExcitedStateError(f"source file is not regular: {selected}")
    return {
        "path": str(selected),
        "sha256": file_hash(selected),
        "size_bytes": selected.stat().st_size,
    }


def _state_metadata(state: ExcitedStateRecord) -> dict[str, object]:
    return {
        "spin_manifold": state.spin_manifold,
        "local_state_index": state.local_state_index,
        "label": state.identity.label,
        "orca_local_state_index": state.local_state_index,
        "orca_global_state_index": state.orca_global_state_index,
        "multiwfn_local_state_index": state.local_state_index,
        "multiplicity": state.multiplicity,
        "excitation_energy_ev": state.excitation_energy_ev,
    }


@dataclass(frozen=True)
class MultiwfnSessionStateEvidence:
    multiwfn_version: str
    selected_identity: ExcitedStateIdentity
    selected_local_state_index: int
    selected_multiplicity: int
    selected_energy_ev: float
    selected_energy_decimal_places: int
    selected_mo_pair_count: int
    loaded_source_wavefunction_path: str
    parallel_threads: int | None
    energy_consistent_with_expected: bool

    def to_dict(self) -> dict[str, object]:
        return {
            "multiwfn_version": self.multiwfn_version,
            "selected_state_identity": self.selected_identity.to_dict(),
            "selected_local_state_index": self.selected_local_state_index,
            "selected_multiplicity": self.selected_multiplicity,
            "selected_energy_ev": self.selected_energy_ev,
            "selected_energy_decimal_places": self.selected_energy_decimal_places,
            "selected_mo_pair_count": self.selected_mo_pair_count,
            "loaded_source_wavefunction_path": self.loaded_source_wavefunction_path,
            "parallel_threads": self.parallel_threads,
            "energy_consistent_with_expected": self.energy_consistent_with_expected,
        }


def _rounded_value_contains(printed: float, decimals: int, expected: float) -> bool:
    half_quantum = 0.5 * 10.0 ** (-decimals)
    return printed - half_quantum - 1.0e-12 <= expected <= printed + half_quantum + 1.0e-12


def _parse_state_evidence(
    text: str, expected_state: ExcitedStateRecord, *, analysis: str, grammar_id: str
) -> MultiwfnSessionStateEvidence:
    version_match = _single_match(VERSION_RE, text, "Multiwfn version banner")
    version = version_match.group(1)
    if parse_version(version_match.group(0)) != version:
        raise MultiwfnSessionParseError("Multiwfn version banner is ambiguous")
    _require_grammar(version, analysis, grammar_id)
    selected = int(
        _single_match(SELECTED_STATE_RE, text, "selected excited-state evidence").group(1)
    )
    rows: dict[int, tuple[str, int, int]] = {}
    for match in SUMMARY_STATE_RE.finditer(text):
        index = int(match.group(1))
        if index in rows:
            raise MultiwfnSessionParseError(
                f"duplicate state-summary row for local state {index}"
            )
        rows[index] = (match.group(2), int(match.group(3)), int(match.group(4)))
    if selected not in rows:
        raise MultiwfnSessionParseError(
            "selected state is absent from the Multiwfn state summary"
        )
    energy_text, multiplicity, mo_pairs = rows[selected]
    spin = {1: "singlet", 3: "triplet"}.get(multiplicity)
    if spin is None:
        raise UnsupportedMultiwfnFormatError(
            f"unsupported selected-state multiplicity {multiplicity}"
        )
    identity = ExcitedStateIdentity(spin, selected)
    if identity != expected_state.identity:
        raise MultiwfnStateIdentityError(
            "transcript selected state "
            f"{identity.label} does not match expected {expected_state.identity.label}"
        )
    expected_multiplicity = 1 if expected_state.spin_manifold == "singlet" else 3
    if multiplicity != expected_multiplicity:
        raise MultiwfnStateIdentityError(
            "transcript multiplicity does not match the expected canonical state"
        )
    decimals = _decimal_places(energy_text)
    energy = _number(energy_text)
    energy_consistent = _rounded_value_contains(
        energy, decimals, expected_state.excitation_energy_ev
    )
    if not energy_consistent:
        raise MultiwfnStateIdentityError(
            "transcript energy is inconsistent with the expected ORCA state"
        )
    wavefunction = _single_match(
        LOADED_WAVEFUNCTION_RE, text, "loaded source wavefunction"
    ).group(1)
    thread_match = THREAD_RE.search(text)
    return MultiwfnSessionStateEvidence(
        version, identity, selected, multiplicity, energy, decimals, mo_pairs, wavefunction,
        int(thread_match.group(1)) if thread_match is not None else None,
        energy_consistent,
    )


_SESSION_PARSERS: dict[str, tuple[str, Callable[..., Any]]] = {}


def _session_parser(analysis: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Register an analysis parser for every grammar of that analysis."""

    def register(parser: Callable[..., Any]) -> Callable[..., Any]:
        for grammar_id in filter(None, GRAMMARS[analysis]):
            _SESSION_PARSERS[grammar_id] = (LABELS[analysis], parser)
        return parser

    return register


def parse_session(
    session: str | os.PathLike[str],
    *,
    grammar_id: str,
    expected_state: ExcitedStateRecord,
    **options: Any,
) -> Any:
    """Parse one Multiwfn excited-state session with a fixture-tested grammar.

    ``session`` is transcript text, or a path whose UTF-8 bytes are parsed and
    recorded as source provenance. ``options`` are the analysis keywords: NTO
    output references and cumulative-weight cutoff, the HEA grid quality, or
    the IFCT fragment labels.
    """

    if grammar_id not in _SESSION_PARSERS:
        raise UnsupportedMultiwfnFormatError(
            f"unsupported Multiwfn excited-state grammar {grammar_id!r}"
        )
    label, parser = _SESSION_PARSERS[grammar_id]
    if isinstance(session, os.PathLike):
        if "source_provenance" in options:
            raise TypeError("session file provenance is recorded by the parser")
        source = Path(session).expanduser().resolve(strict=True)
        data = source.read_bytes()
        try:
            session = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise MultiwfnSessionParseError(f"{label} session log is not UTF-8 text") from exc
        options["source_provenance"] = {
            "session_log_path": str(source),
            "session_log_sha256": hashlib.sha256(data).hexdigest(),
            "session_log_size_bytes": len(data),
            "parser_version": MULTIWFN_EXCITED_STATE_PARSER_VERSION,
            "fixture_tested_grammar_version": grammar_id,
            "process_exit_code_recorded": False,
        }
    return parser(session, expected_state=expected_state, grammar_id=grammar_id, **options)
