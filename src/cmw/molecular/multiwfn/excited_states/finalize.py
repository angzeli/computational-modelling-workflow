"""Finalize parsed NTO and HEA sessions into lineage-checked artifacts."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Mapping

from cmw.core.artifacts import (
    ArtifactValidation, ExcitedStateArtifact, HoleElectronArtifact, NTOArtifact,
    ValidationStatus, validate_artifact_compatibility,
)
from cmw.molecular.excited_states import (
    ExcitedStateRecord, ExcitedStateSelectionContractError,
    validate_excited_state_selection_contract,
)

from ..runtime import MENU_CONTRACT
from ._common import (
    GRAMMARS, LABELS, MultiwfnFinalizationError, _file_identity, _require_grammar,
    _state_metadata,
)
from .hea import ParsedMultiwfnHoleElectron
from .nto import ParsedMultiwfnNto
from .render import RenderedMultiwfnExcitedStateInput


def _excited_state_parent_check(
    excited_state: ExcitedStateArtifact, selected_state: ExcitedStateRecord
) -> None:
    try:
        validate_excited_state_selection_contract(excited_state, selected_state)
    except ExcitedStateSelectionContractError as exc:
        raise MultiwfnFinalizationError(str(exc)) from exc


def _alias_manifest(runtime_provenance: Mapping[str, object]) -> dict[str, str] | None:
    value = runtime_provenance.get("alias_manifest_path")
    if value is None:
        return None
    if not isinstance(value, str):
        raise MultiwfnFinalizationError("runtime alias manifest path is invalid")
    try:
        path = Path(value).expanduser().resolve(strict=True)
        data = path.read_bytes()
        text = data.decode("utf-8")
    except (OSError, UnicodeError) as exc:
        raise MultiwfnFinalizationError("runtime alias manifest is missing or unreadable") from exc
    expected_hash = runtime_provenance.get("alias_manifest_sha256")
    if not isinstance(expected_hash, str) or hashlib.sha256(data).hexdigest() != expected_hash:
        raise MultiwfnFinalizationError("runtime alias manifest hash mismatch")
    required = {"settings", "settings_target", "source", "source_target"}
    result: dict[str, str] = {}
    for line in text.splitlines():
        if not line or "=" not in line:
            raise MultiwfnFinalizationError("runtime alias manifest is malformed")
        key, item = line.split("=", 1)
        if key in result or key not in required:
            raise MultiwfnFinalizationError("runtime alias manifest is malformed")
        result[key] = item
    if set(result) != required:
        raise MultiwfnFinalizationError(
            "runtime alias manifest lacks required source/settings identities"
        )
    return result


def _validate_loaded_wavefunction(
    loaded_wavefunction_path: str,
    rendered: RenderedMultiwfnExcitedStateInput,
    runtime_provenance: Mapping[str, object],
) -> None:
    expected_wavefunction = Path(str(rendered.source_wavefunction_identity["path"])).resolve()
    manifest = _alias_manifest(runtime_provenance)
    if manifest is None:
        loaded = Path(loaded_wavefunction_path).expanduser().resolve()
        if loaded != expected_wavefunction:
            raise MultiwfnFinalizationError(
                "session wavefunction does not match the rendered command source"
            )
        return
    if loaded_wavefunction_path != manifest["source"]:
        raise MultiwfnFinalizationError(
            "session wavefunction does not match the recorded runtime alias"
        )
    source_target = Path(manifest["source_target"]).expanduser().resolve()
    if source_target != expected_wavefunction:
        raise MultiwfnFinalizationError(
            "runtime alias source target differs from the rendered source"
        )
    settings_target = Path(manifest["settings_target"]).expanduser().resolve()
    expected_settings = Path(str(runtime_provenance.get("settings_path", ""))).resolve()
    if settings_target != expected_settings.parent:
        raise MultiwfnFinalizationError(
            "runtime alias settings target differs from runtime provenance"
        )


def _finalization_evidence(
    analysis: str,
    excited_state: ExcitedStateArtifact,
    rendered: RenderedMultiwfnExcitedStateInput,
    parsed: ParsedMultiwfnNto | ParsedMultiwfnHoleElectron,
    *,
    process_exit_code: int | None,
    files: Mapping[str, str | Path],
    runtime_provenance: Mapping[str, object],
) -> tuple[dict[str, str], dict[str, dict[str, object]]]:
    label = LABELS[analysis]
    if rendered.analysis != analysis or rendered.grammar_id not in GRAMMARS[analysis]:
        raise MultiwfnFinalizationError(f"{label} finalization received another grammar")
    if parsed.grammar_id != rendered.grammar_id:
        raise MultiwfnFinalizationError(f"{label} parser and renderer grammars differ")
    if not parsed.parser_complete:
        raise MultiwfnFinalizationError(f"{label} parser evidence is incomplete")
    _excited_state_parent_check(excited_state, rendered.selected_state)
    if isinstance(process_exit_code, bool) or process_exit_code != 0:
        raise MultiwfnFinalizationError(
            "artifact finalization requires a captured zero process exit code"
        )
    evidence = parsed.state_evidence
    _require_grammar(evidence.multiwfn_version, analysis, rendered.grammar_id)
    runtime_version = runtime_provenance.get("version")
    if not isinstance(runtime_version, str) or runtime_version != evidence.multiwfn_version:
        raise MultiwfnFinalizationError("runtime and parsed Multiwfn versions do not match")
    if runtime_provenance.get("menu_contract") != MENU_CONTRACT:
        raise MultiwfnFinalizationError("runtime menu contract is incompatible")
    if evidence.selected_identity != rendered.canonical_identity:
        raise MultiwfnFinalizationError("parsed and rendered state identities differ")
    _validate_loaded_wavefunction(
        evidence.loaded_source_wavefunction_path, rendered, runtime_provenance
    )
    metadata = excited_state.metadata
    if rendered.scientific_protocol_hash != metadata.get("scientific_protocol_hash"):
        raise MultiwfnFinalizationError("scientific protocol hash mismatch")
    if rendered.source_geometry_hash != metadata.get("source_geometry_hash"):
        raise MultiwfnFinalizationError("source geometry hash mismatch")
    source_identity = metadata.get("source_output_identity")
    if not isinstance(source_identity, Mapping) or source_identity.get(
        "source_sha256"
    ) != rendered.orca_output_identity.get("sha256"):
        raise MultiwfnFinalizationError("ORCA source output identity mismatch")
    required_roles = {item.role for item in rendered.outputs if item.required}
    if not required_roles.issubset(files):
        raise MultiwfnFinalizationError(
            "required Multiwfn outputs are absent: "
            + ", ".join(sorted(required_roles - set(files)))
        )
    normalized: dict[str, str] = {}
    identities: dict[str, dict[str, object]] = {}
    specs = {item.role: item for item in rendered.outputs}
    working_directory = Path(str(rendered.execution_layout["working_directory"])).resolve()
    for role in required_roles:
        try:
            path = Path(files[role]).expanduser().resolve(strict=True)
        except OSError as exc:
            raise MultiwfnFinalizationError(
                f"required Multiwfn output is missing or unreadable: {role}"
            ) from exc
        if not path.is_file() or path.stat().st_size < 1:
            raise MultiwfnFinalizationError(
                f"required Multiwfn output is missing or empty: {role}"
            )
        expected_path = (working_directory / specs[role].output_path).resolve()
        if path != expected_path:
            raise MultiwfnFinalizationError(
                f"Multiwfn output path differs from the rendered specification: {role}"
            )
        normalized[role] = str(path)
        identities[role] = _file_identity(path)
    if parsed.source_provenance.get("session_log_sha256") != identities["session_log"]["sha256"]:
        raise MultiwfnFinalizationError(
            f"parsed {label} session identity differs from the finalized session log"
        )
    return normalized, identities


def _finalize(
    analysis: str,
    excited_state: ExcitedStateArtifact,
    rendered: RenderedMultiwfnExcitedStateInput,
    parsed: ParsedMultiwfnNto | ParsedMultiwfnHoleElectron,
    process_exit_code: int | None,
    files: Mapping[str, str | Path],
    runtime_provenance: Mapping[str, object],
) -> NTOArtifact | HoleElectronArtifact:
    """Wrap analysis fields in the shared lineage, provenance and metadata."""

    normalized, output_identities = _finalization_evidence(
        analysis, excited_state, rendered, parsed,
        process_exit_code=process_exit_code, files=files, runtime_provenance=runtime_provenance,
    )
    checks = dict.fromkeys(
        ("process_exit_code", "parser_complete", "required_outputs", "state_identity",
         "source_identity"),
        True,
    )
    if analysis == "nto":
        artifact_type, protocol_analysis = NTOArtifact, "natural_transition_orbitals"
        code = "VALID_MULTIWFN_NTO_ARTIFACT"
        reason = "Multiwfn NTO execution, parser, outputs, and lineage are complete"
        head: dict[str, object] = {"nto_contract": "multiwfn_nto_v1"}
        body = {
            "generation_method": (
                f"Multiwfn {parsed.state_evidence.multiwfn_version} natural transition orbitals"
            ),
            "orbital_pairs": [item.to_dict() for item in parsed.pairs],
            "printed_pair_count": parsed.printed_pair_count,
            "printed_cumulative_weight": parsed.reported_printed_cumulative_weight,
            "pair_selection": (
                parsed.cutoff_selection.to_dict() if parsed.cutoff_selection is not None else None
            ),
            "output_mwfn_file": normalized["nto_mwfn"],
            "generated_output_references": list(parsed.generated_output_references),
        }
        tail = {}
    else:
        metrics = parsed.to_metrics()
        artifact_type, protocol_analysis = HoleElectronArtifact, "nonfragment_hole_electron"
        checks["D_rounding_consistency"] = parsed.D_validation.consistent
        code = "VALID_MULTIWFN_NONFRAGMENT_HEA_ARTIFACT"
        reason = "Multiwfn HEA execution, parser, outputs, metrics, and lineage are complete"
        head = {
            "hole_electron_contract": "multiwfn_nonfragment_hea_v1",
            "multiwfn_protocol": rendered.to_dict(),
        }
        # Metric keys first; parser fields then overwrite any shared key.
        body = {**metrics.to_dict(), **parsed.to_dict()}
        tail = {"fragment_resolved": False}
    artifact = artifact_type(
        producing_calculation=f"multiwfn_{analysis}",
        method=excited_state.method,
        basis=excited_state.basis,
        protocol={
            "analysis": protocol_analysis,
            "selected_state": rendered.canonical_identity.to_dict(),
            "renderer_grammar": rendered.grammar_id,
        },
        parent_artifacts=(excited_state.artifact_id,),
        files=normalized,
        validation=ArtifactValidation(ValidationStatus.PASSED, checks, code, reason),
        provenance={
            "runtime": dict(runtime_provenance),
            "renderer": rendered.to_dict(),
            "parser": dict(parsed.source_provenance),
            "execution_attempt": {
                **dict(rendered.execution_attempt),
                "process_exit_code": process_exit_code,
            },
            "output_identities": output_identities,
        },
        metadata={
            **head,
            "excited_state_artifact": excited_state.artifact_id,
            "selected_state_identity": rendered.canonical_identity.to_dict(),
            "state_source_indices": _state_metadata(rendered.selected_state),
            **body,
            "source_geometry_hash": rendered.source_geometry_hash,
            "scientific_protocol_hash": rendered.scientific_protocol_hash,
            "renderer_version": rendered.renderer_version,
            "renderer_grammar": rendered.grammar_id,
            "stdin_sha256": rendered.stdin_sha256,
            "parser_version": parsed.parser_version,
            "parser_grammar": parsed.grammar_id,
            "source_wavefunction_identity": dict(rendered.source_wavefunction_identity),
            "orca_source_output_identity": dict(rendered.orca_output_identity),
            **tail,
        },
    )
    validate_artifact_compatibility(artifact, (excited_state,))
    return artifact


def finalize_multiwfn_nto_artifact(
    excited_state: ExcitedStateArtifact,
    rendered: RenderedMultiwfnExcitedStateInput,
    parsed: ParsedMultiwfnNto,
    *,
    process_exit_code: int | None,
    files: Mapping[str, str | Path],
    runtime_provenance: Mapping[str, object],
) -> NTOArtifact:
    return _finalize(  # type: ignore[return-value]
        "nto", excited_state, rendered, parsed, process_exit_code, files, runtime_provenance
    )


def finalize_multiwfn_hole_electron_artifact(
    excited_state: ExcitedStateArtifact,
    rendered: RenderedMultiwfnExcitedStateInput,
    parsed: ParsedMultiwfnHoleElectron,
    *,
    process_exit_code: int | None,
    files: Mapping[str, str | Path],
    runtime_provenance: Mapping[str, object],
) -> HoleElectronArtifact:
    return _finalize(  # type: ignore[return-value]
        "hole_electron", excited_state, rendered, parsed, process_exit_code, files,
        runtime_provenance,
    )
