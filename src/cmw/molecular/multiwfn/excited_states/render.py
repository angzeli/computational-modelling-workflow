"""Rendered Multiwfn excited-state input, shared renderer core and command spec."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
from pathlib import Path
import re
from typing import Mapping, Sequence

from cmw.core.provenance import file_hash
from cmw.molecular.excited_states import ExcitedStateIdentity, ExcitedStateRecord

from ..adapter import (
    MultiwfnAuxiliaryInputSpec, MultiwfnCommandSpec, MultiwfnOutputSpec, build_command_spec,
    materialize_auxiliary_inputs, validate_auxiliary_input_specs, validate_output_specs,
)
from ..runtime import MENU_CONTRACT
from ._common import (
    MULTIWFN2026_7_15_VERSION, MULTIWFN_EXCITED_STATE_RENDERER_VERSION,
    ORCA_OUTPUT_LOCAL_PATH, SUPPORTED_SERIES, MultiwfnExcitedStateError, _file_identity,
    _require_grammar, _settings_identity, _state_metadata,
)


@dataclass(frozen=True)
class RenderedMultiwfnExcitedStateInput:
    """Deterministic menu plus source/output/provenance contract."""

    analysis: str
    grammar_id: str
    selected_state: ExcitedStateRecord
    source_wavefunction_identity: Mapping[str, object]
    orca_output_identity: Mapping[str, object]
    menu_sequence: tuple[str, ...]
    outputs: tuple[MultiwfnOutputSpec, ...]
    scientific_protocol_hash: str
    source_geometry_hash: str
    execution_layout: Mapping[str, object]
    execution_attempt: Mapping[str, object]
    settings_metadata: Mapping[str, object]
    auxiliary_inputs: tuple[MultiwfnAuxiliaryInputSpec, ...] = ()
    renderer_version: str = MULTIWFN_EXCITED_STATE_RENDERER_VERSION

    def __post_init__(self) -> None:
        if self.analysis not in {"nto", "hole_electron", "ifct"}:
            raise MultiwfnExcitedStateError("unsupported excited-state analysis")
        if not self.menu_sequence or self.menu_sequence[-1] != "q":
            raise MultiwfnExcitedStateError("Multiwfn menu sequence must exit gracefully with q")
        if any("\n" in item or "\r" in item for item in self.menu_sequence):
            raise MultiwfnExcitedStateError("menu entries must be single lines")
        if not self.scientific_protocol_hash:
            raise MultiwfnExcitedStateError("scientific protocol hash is required")
        if not re.fullmatch(r"[0-9a-f]{64}", self.source_geometry_hash):
            raise MultiwfnExcitedStateError(
                "source geometry hash must be a lowercase SHA-256 identity"
            )
        if not self.execution_attempt.get("attempt_id"):
            raise MultiwfnExcitedStateError("execution attempt identifier is required")
        working_directory = self.execution_layout.get("working_directory")
        if not isinstance(working_directory, str) or not Path(working_directory).is_absolute():
            raise MultiwfnExcitedStateError(
                "execution layout requires an absolute working_directory"
            )
        layout_attempt = self.execution_layout.get("attempt_identifier")
        if layout_attempt is not None and layout_attempt != self.execution_attempt.get(
            "attempt_id"
        ):
            raise MultiwfnExcitedStateError(
                "execution layout and attempt identifiers do not match"
            )
        object.__setattr__(self, "menu_sequence", tuple(self.menu_sequence))
        object.__setattr__(self, "outputs", validate_output_specs(self.outputs))
        object.__setattr__(
            self, "auxiliary_inputs", validate_auxiliary_input_specs(self.auxiliary_inputs)
        )
        for name in (
            "source_wavefunction_identity",
            "orca_output_identity",
            "execution_layout",
            "execution_attempt",
            "settings_metadata",
        ):
            object.__setattr__(self, name, dict(getattr(self, name)))

    @property
    def stdin_text(self) -> str:
        return "\n".join(self.menu_sequence) + "\n"

    @property
    def stdin_sha256(self) -> str:
        return hashlib.sha256(self.stdin_text.encode("utf-8")).hexdigest()

    @property
    def canonical_identity(self) -> ExcitedStateIdentity:
        return self.selected_state.identity

    def to_dict(self) -> dict[str, object]:
        return {
            "analysis": self.analysis,
            "grammar_id": self.grammar_id,
            "renderer_version": self.renderer_version,
            "selected_state": _state_metadata(self.selected_state),
            "source_wavefunction_identity": dict(self.source_wavefunction_identity),
            "orca_output_identity": dict(self.orca_output_identity),
            "menu_sequence": list(self.menu_sequence),
            "stdin_sha256": self.stdin_sha256,
            "outputs": [item.to_dict() for item in self.outputs],
            "scientific_protocol_hash": self.scientific_protocol_hash,
            "source_geometry_hash": self.source_geometry_hash,
            "execution_layout": dict(self.execution_layout),
            "execution_attempt": dict(self.execution_attempt),
            "settings_metadata": dict(self.settings_metadata),
            "auxiliary_inputs": [item.to_dict() for item in self.auxiliary_inputs],
        }


def _state_menu(state: ExcitedStateRecord) -> tuple[str, ...]:
    """Singlets are chosen by index; triplets first select the triplet manifold."""

    if state.spin_manifold == "singlet":
        return (str(state.local_state_index),)
    return ("3", str(state.local_state_index))


class _ExcitedStateRenderer:
    """Shared source identities, session log, settings and ORCA-output alias.

    Each analysis renderer validates its own request, then passes its menu,
    analysis outputs and settings for the validated output prefix.
    """

    analysis: str
    grammar_id: str
    log_suffix: str
    exact_version: str | None = None
    settings_required = False

    def _rendered(
        self,
        selected_state: ExcitedStateRecord,
        prefix: str,
        menu: Sequence[str],
        outputs: Sequence[MultiwfnOutputSpec] = (),
        settings: Mapping[str, object] | None = None,
        *,
        orca_output_path: Path,
        source_wavefunction_path: Path,
        scientific_protocol_hash: str,
        source_geometry_hash: str,
        execution_layout: Mapping[str, object],
        execution_attempt: Mapping[str, object],
        settings_identity: Mapping[str, object] | None = None,
    ) -> RenderedMultiwfnExcitedStateInput:
        orca = _file_identity(orca_output_path)
        wavefunction = _file_identity(source_wavefunction_path)
        session_log = MultiwfnOutputSpec(
            "session_log",
            "multiwfn.session.log",
            f"logs/{prefix}_{self.log_suffix}.session.log",
            media_type="text/plain",
        )
        version = (
            {"exact_multiwfn_version": self.exact_version}
            if self.exact_version is not None
            else {"supported_multiwfn_series": SUPPORTED_SERIES}
        )
        return RenderedMultiwfnExcitedStateInput(
            self.analysis,
            self.grammar_id,
            selected_state,
            wavefunction,
            orca,
            tuple(menu),
            (session_log, *outputs),
            scientific_protocol_hash,
            source_geometry_hash,
            execution_layout,
            execution_attempt,
            {
                "required_menu_contract": MENU_CONTRACT,
                **version,
                **(settings or {}),
                **_settings_identity(settings_identity, required=self.settings_required),
            },
            auxiliary_inputs=(
                MultiwfnAuxiliaryInputSpec(
                    "orca_excited_state_output", orca, ORCA_OUTPUT_LOCAL_PATH
                ),
            ),
        )


def build_excited_state_command_spec(
    rendered: RenderedMultiwfnExcitedStateInput,
    *,
    runtime: Mapping[str, object],
    attempt_directory: Path,
    stdin_path: Path,
) -> MultiwfnCommandSpec:
    """Materialize one rendered plan through the existing command adapter."""

    version = runtime.get("version")
    if not isinstance(version, str):
        raise MultiwfnExcitedStateError("Multiwfn runtime version is required")
    _require_grammar(version, rendered.analysis, rendered.grammar_id)
    if runtime.get("menu_contract") != MENU_CONTRACT:
        raise MultiwfnExcitedStateError(
            "Multiwfn runtime menu contract does not match the renderer"
        )
    if version == MULTIWFN2026_7_15_VERSION:
        for key in (
            "settings_path",
            "settings_sha256",
            "settings_source_sha256",
            "requested_nthreads",
        ):
            if rendered.settings_metadata.get(key) != runtime.get(key):
                raise MultiwfnExcitedStateError(
                    f"runtime {key} does not match the rendered settings identity"
                )
    planned_directory = Path(str(rendered.execution_layout["working_directory"])).resolve()
    if attempt_directory.resolve() != planned_directory:
        raise MultiwfnExcitedStateError(
            "command attempt directory differs from the rendered execution layout"
        )
    try:
        stored = stdin_path.expanduser().resolve(strict=True).read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise MultiwfnExcitedStateError(
            "rendered Multiwfn stdin is missing or unreadable"
        ) from exc
    if stored != rendered.stdin_text:
        raise MultiwfnExcitedStateError(
            "materialized Multiwfn stdin differs from the rendered menu"
        )
    materialize_auxiliary_inputs(attempt_directory, rendered.auxiliary_inputs)
    for identity in (rendered.source_wavefunction_identity, rendered.orca_output_identity):
        path = Path(str(identity["path"]))
        if file_hash(path) != identity["sha256"] or path.stat().st_size != identity[
            "size_bytes"
        ]:
            raise MultiwfnExcitedStateError(
                f"rendered source identity changed before execution: {path}"
            )
    return build_command_spec(
        runtime=runtime,
        source_path=Path(str(rendered.source_wavefunction_identity["path"])),
        attempt_directory=attempt_directory,
        stdin_path=stdin_path,
        outputs=rendered.outputs,
    )
