"""Versioned Multiwfn excited-state render, parse, and finalization contracts.

Submodules depend only on those listed before them: ``_common`` (grammar
constants, errors, session evidence and ``parse_session``), ``metrics``,
``render``, ``nto``, ``hea``, ``ifct`` and ``finalize``. This package re-exports
every public name so existing imports keep working.
"""

from __future__ import annotations

from ._common import (
    ANSI_ESCAPE, D_ROUNDING_POLICY, FLOAT, LOADED_WAVEFUNCTION_RE,
    MULTIWFN2026_7_15_VERSION, MULTIWFN2026_HEA_GRAMMAR, MULTIWFN2026_IFCT_GRAMMAR,
    MULTIWFN2026_NTO_GRAMMAR, MULTIWFN38_HEA_GRAMMAR, MULTIWFN38_NTO_GRAMMAR,
    MULTIWFN_EXCITED_STATE_PARSER_VERSION, MULTIWFN_EXCITED_STATE_RENDERER_VERSION,
    ORCA_OUTPUT_LOCAL_PATH, SELECTED_STATE_RE, SUMMARY_STATE_RE, THREAD_RE, VERSION_RE,
    DeferredFragmentAnalysisError, MultiwfnExcitedStateError, MultiwfnFinalizationError,
    MultiwfnSessionParseError, MultiwfnSessionStateEvidence, MultiwfnStateIdentityError,
    UnsupportedMultiwfnFormatError, parse_session,
)
from .metrics import (
    DPrecisionValidation, NtoPairRecord, NtoPairSelection,
    select_nto_pairs_for_cumulative_cutoff, validate_reported_D_precision,
)
from .render import RenderedMultiwfnExcitedStateInput, build_excited_state_command_spec
from .nto import (
    NTO_HEADER_RE, NTO_SUM_RE, Multiwfn38NtoRenderer, Multiwfn2026NtoRenderer,
    ParsedMultiwfnNto, parse_multiwfn38_nto_session, parse_multiwfn38_nto_session_file,
    parse_multiwfn2026_nto_session, parse_multiwfn2026_nto_session_file,
)
from .hea import (
    GRID_DIMENSIONS_RE, GRID_END_RE, GRID_ORIGIN_RE, GRID_SPACING_RE, THRESHOLD_RE,
    Multiwfn38HoleElectronRenderer, Multiwfn2026HoleElectronRenderer,
    ParsedMultiwfnHoleElectron, parse_multiwfn38_hole_electron_session,
    parse_multiwfn38_hole_electron_session_file, parse_multiwfn2026_hole_electron_session,
    parse_multiwfn2026_hole_electron_session_file,
)
from .ifct import (
    IFCT_FRAGMENT_RE, IFCT_INTRAFRAGMENT_RE, IFCT_TRANSFER_RE, IFCT_VARIATION_RE,
    IfctFragmentPopulation, IfctTransferRecord, Multiwfn2026IfctRenderer,
    ParsedMultiwfnIfct, parse_multiwfn2026_ifct_session,
    parse_multiwfn2026_ifct_session_file,
)
from .finalize import (
    finalize_multiwfn_hole_electron_artifact, finalize_multiwfn_nto_artifact,
)

__all__ = [
    "DPrecisionValidation",
    "D_ROUNDING_POLICY",
    "DeferredFragmentAnalysisError",
    "MULTIWFN38_HEA_GRAMMAR",
    "MULTIWFN38_NTO_GRAMMAR",
    "MULTIWFN2026_7_15_VERSION",
    "MULTIWFN2026_HEA_GRAMMAR",
    "MULTIWFN2026_IFCT_GRAMMAR",
    "MULTIWFN2026_NTO_GRAMMAR",
    "MULTIWFN_EXCITED_STATE_PARSER_VERSION",
    "MULTIWFN_EXCITED_STATE_RENDERER_VERSION",
    "Multiwfn38HoleElectronRenderer",
    "Multiwfn38NtoRenderer",
    "Multiwfn2026HoleElectronRenderer",
    "Multiwfn2026IfctRenderer",
    "Multiwfn2026NtoRenderer",
    "MultiwfnExcitedStateError",
    "MultiwfnFinalizationError",
    "MultiwfnSessionParseError",
    "MultiwfnSessionStateEvidence",
    "MultiwfnStateIdentityError",
    "NtoPairRecord",
    "NtoPairSelection",
    "IfctFragmentPopulation",
    "IfctTransferRecord",
    "ParsedMultiwfnHoleElectron",
    "ParsedMultiwfnIfct",
    "ParsedMultiwfnNto",
    "RenderedMultiwfnExcitedStateInput",
    "UnsupportedMultiwfnFormatError",
    "build_excited_state_command_spec",
    "finalize_multiwfn_hole_electron_artifact",
    "finalize_multiwfn_nto_artifact",
    "parse_multiwfn38_hole_electron_session",
    "parse_multiwfn38_hole_electron_session_file",
    "parse_multiwfn38_nto_session",
    "parse_multiwfn38_nto_session_file",
    "parse_multiwfn2026_hole_electron_session",
    "parse_multiwfn2026_hole_electron_session_file",
    "parse_multiwfn2026_ifct_session",
    "parse_multiwfn2026_ifct_session_file",
    "parse_multiwfn2026_nto_session",
    "parse_multiwfn2026_nto_session_file",
    "parse_session",
    "select_nto_pairs_for_cumulative_cutoff",
    "validate_reported_D_precision",
]
