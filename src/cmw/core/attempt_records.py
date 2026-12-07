"""Shared verification of recorded attempts and one shape for reuse verdicts.

A recorded attempt (an ORCA ``job.json``, a Multiwfn ``result.json``, a
conversion result) names its execution layout, an optional typed scientific
artifact, and an artifact manifest with sizes and hashes. Callers decide which
domain checks apply and in which order; the layout, typed-artifact and
artifact-integrity checks, and the location of recorded files, live here.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

from .artifacts import Artifact, artifact_from_dict
from .execution_layout import (
    ExecutionLayout,
    ExecutionLayoutError,
    resolve_internal_path,
    resolve_recorded_layout,
)
from .provenance import file_hash


ARTIFACT_MISSING = "ARTIFACT_MISSING"
ARTIFACT_MISMATCH = "ARTIFACT_MISMATCH"

LAYOUT = "layout"
TYPED_ARTIFACT = "typed_artifact"
REQUIRED_ARTIFACTS = "required_artifacts"
ALL_STEPS = (LAYOUT, TYPED_ARTIFACT, REQUIRED_ARTIFACTS)


@dataclass(frozen=True)
class ReuseDecision:
    """A reuse verdict; ``to_dict`` is the JSON form callers already publish.

    ``details`` and ``validation`` are serialized after ``reason``; ``code`` is
    omitted when ``None``. ``layout``, ``paths`` and ``artifact`` carry what
    verification resolved and are never serialized.
    """

    reuse: bool
    code: str | None
    reason: str
    details: Mapping[str, object] = field(default_factory=dict)
    validation: Mapping[str, object] | None = None
    layout: ExecutionLayout | None = None
    paths: Mapping[str, Path] = field(default_factory=dict)
    artifact: Artifact | None = None

    @classmethod
    def reject(cls, code: str | None, reason: str) -> "ReuseDecision":
        return cls(False, code, reason)

    def to_dict(self) -> dict[str, object]:
        value: dict[str, object] = {"reuse": self.reuse}
        if self.code is not None:
            value["code"] = self.code
        value["reason"] = self.reason
        value.update(self.details)
        if self.validation is not None:
            value["validation"] = dict(self.validation)
        return value


@dataclass(frozen=True)
class RejectionReasons:
    """Caller wording for shared rejections; ``{role}`` names the artifact role."""

    typed_artifact: str
    manifest: str
    missing: str
    mismatch: str


class AttemptArtifactError(ValueError):
    """A recorded artifact is absent from the manifest, missing, or changed.

    ``path`` is ``None`` when the manifest has no usable entry for ``role``.
    """

    def __init__(self, code: str, role: object, path: Path | None = None) -> None:
        self.code = code
        self.role = role
        self.path = path
        super().__init__(f"{code}: {role}" + (f": {path}" if path is not None else ""))


def recorded_layout(
    record: Mapping[str, Any], *, metadata_path: Path
) -> ExecutionLayout | None:
    """Resolve a record's layout, following a registered v1 migration, unvalidated."""

    layout_record = record.get("execution_layout")
    if not isinstance(layout_record, Mapping):
        return None
    return resolve_recorded_layout(layout_record, metadata_path=metadata_path)


def verified_layout(
    record: Mapping[str, Any],
    *,
    metadata_path: Path,
    target_id: str | None = None,
) -> ExecutionLayout | None:
    """Resolve and validate a record's layout; raise when it is unusable.

    With ``target_id`` the layout must also name the record's attempt and that
    target. Revalidation omits it and leaves the target binding to
    ``finalize_attempt``.
    """

    layout_record = record.get("execution_layout")
    if layout_record is None:
        return None
    if not isinstance(layout_record, Mapping):
        # A plain ValueError: revalidation surfaces the exception type.
        raise ValueError("execution layout must be a mapping")
    layout = resolve_recorded_layout(layout_record, metadata_path=metadata_path)
    layout.validate(require_existing=True)
    if target_id is not None:
        layout.validate_attempt_identity(
            str(record.get("attempt", {}).get("attempt_id", ""))
        )
        if layout.target_identifier != target_id:
            raise ExecutionLayoutError("layout target identity differs")
    return layout


def record_artifact_path(
    record: Mapping[str, Any],
    artifact: Mapping[str, Any],
    *,
    metadata_path: Path,
    layout: ExecutionLayout | None = None,
) -> Path:
    """Locate one recorded artifact as reuse checking does.

    A recorded layout resolves attempt-owned paths, including absolute paths
    from before a migration. Records without one keep paths relative to the
    metadata file. ``layout`` defaults to the record's resolved layout.
    """

    stored = Path(str(artifact.get("path", "")))
    layout_record = record.get("execution_layout")
    if layout is None:
        layout = recorded_layout(record, metadata_path=metadata_path)
    if layout is not None and isinstance(layout_record, Mapping):
        return resolve_internal_path(
            stored, layout_record=layout_record, resolved_layout=layout
        )
    return metadata_path.parent / stored


def validated_artifact_file(
    metadata_path: Path,
    artifacts: Mapping[str, Any],
    role: str,
    record: Mapping[str, Any],
    *,
    layout: ExecutionLayout | None = None,
) -> tuple[Path, str]:
    """Return the unresolved path and SHA-256 of an intact recorded artifact.

    Raises ``AttemptArtifactError`` with ``ARTIFACT_MISSING`` or
    ``ARTIFACT_MISMATCH``. The size is compared before the file is hashed.
    """

    artifact = artifacts.get(role)
    if not isinstance(artifact, Mapping):
        raise AttemptArtifactError(ARTIFACT_MISSING, role)
    path = record_artifact_path(
        record, artifact, metadata_path=metadata_path, layout=layout
    )
    if not path.is_file():
        raise AttemptArtifactError(ARTIFACT_MISSING, role, path)
    if path.stat().st_size != artifact.get("size_bytes"):
        raise AttemptArtifactError(ARTIFACT_MISMATCH, role, path)
    digest = file_hash(path)
    if digest != artifact.get("sha256"):
        raise AttemptArtifactError(ARTIFACT_MISMATCH, role, path)
    return path, digest


def verify_attempt_record(
    record: Mapping[str, Any],
    *,
    metadata_path: Path,
    target_id: str,
    reasons: RejectionReasons,
    steps: Sequence[str] = ALL_STEPS,
    layout: ExecutionLayout | None = None,
) -> ReuseDecision:
    """Run the requested verification steps in order; stop at the first rejection.

    ``steps`` is a subsequence of ``ALL_STEPS`` so that callers keep their own
    rejection precedence around domain checks. A ``layout`` from an earlier
    ``LAYOUT`` step is reused by ``REQUIRED_ARTIFACTS``. The accepting decision
    carries the resolved layout, the parsed typed artifact and the required
    artifact paths; callers publish their own accepting verdict.
    """

    artifact = None
    paths: dict[str, Path] = {}
    for step in steps:
        if step == LAYOUT:
            try:
                layout = verified_layout(
                    record, metadata_path=metadata_path, target_id=target_id
                )
            except (KeyError, TypeError, ValueError) as exc:
                return ReuseDecision.reject("LAYOUT_INVALID", str(exc))
        elif step == TYPED_ARTIFACT:
            typed_artifact = record.get("scientific_artifact")
            if typed_artifact is None:
                continue
            try:
                artifact = artifact_from_dict(typed_artifact)
            except (KeyError, TypeError, ValueError) as exc:
                return ReuseDecision.reject("TYPED_ARTIFACT_INVALID", str(exc))
            if (
                artifact.producing_calculation != target_id
                or not artifact.validation.passed
            ):
                return ReuseDecision.reject(
                    "TYPED_ARTIFACT_INVALID", reasons.typed_artifact
                )
        elif step == REQUIRED_ARTIFACTS:
            artifacts = record.get("artifacts")
            if not isinstance(artifacts, Mapping):
                return ReuseDecision.reject("ARTIFACT_MANIFEST_INVALID", reasons.manifest)
            for role in record.get("required_artifact_roles", ()):
                try:
                    paths[role], _ = validated_artifact_file(
                        metadata_path, artifacts, role, record, layout=layout
                    )
                except AttemptArtifactError as exc:
                    template = (
                        reasons.missing if exc.code == ARTIFACT_MISSING else reasons.mismatch
                    )
                    return ReuseDecision.reject(exc.code, template.format(role=role))
        else:
            raise ValueError(f"unknown attempt-record verification step: {step}")
    return ReuseDecision(
        True,
        "VERIFIED",
        "attempt record verified: " + ", ".join(steps),
        layout=layout,
        paths=paths,
        artifact=artifact,
    )


__all__ = [
    "ALL_STEPS",
    "ARTIFACT_MISMATCH",
    "ARTIFACT_MISSING",
    "AttemptArtifactError",
    "LAYOUT",
    "REQUIRED_ARTIFACTS",
    "RejectionReasons",
    "ReuseDecision",
    "TYPED_ARTIFACT",
    "record_artifact_path",
    "recorded_layout",
    "validated_artifact_file",
    "verified_layout",
    "verify_attempt_record",
]
