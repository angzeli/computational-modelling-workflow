"""Characterization of attempt-record verification and reuse verdicts.

Each adopter of the shared verification freezes the code, the reason text and
the JSON keys it reports, including which rejection wins when a record has
more than one defect.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any, Callable

from cmw.core.artifacts import AnalysisArtifact, ArtifactValidation, ValidationStatus
from cmw.core.execution_layout import (
    ExecutionLayout,
    ExecutionLayoutVersion,
    build_target_manifest,
    write_target_manifest,
)
from cmw.core.job import GeometryLineage, JobTarget
from cmw.core.provenance import (
    ArtifactRecord,
    atomic_write_json,
    file_hash,
    read_json,
    records_to_dict,
)
from cmw.core.structure_artifacts import structure_artifact_from_file
from cmw.molecular.orca.conversion import (
    OrcaWavefunctionConversionError,
    _validated_source_artifact,
    finalize_molden_conversion,
    plan_molden_conversion,
    prepare_molden_conversion,
)
from cmw.molecular.orca.input import (
    OrcaResources,
    OrcaStageSpec,
    make_target,
    render_orca_input,
)
from cmw.molecular.orca.job import (
    check_reuse,
    finalize_attempt,
    revalidate_attempt,
    write_target,
)
from cmw.molecular.orca.status import StageType
from cmw.molecular.workflows import multiwfn_analysis
from cmw.molecular.workflows.intermolecular_led import (
    build_intermolecular_led_plan,
    check_intermolecular_led_reuse,
    finalize_intermolecular_led_artifact,
)
from cmw.molecular.workflows.opt_freq_sp import _artifact_locations
from cmw.molecular.workflows.source import (
    ValidatedSource,
    WavefunctionSemantics,
    _validated_artifact,
)
from cmw.structure.xyz import geometry_hash, read_xyz, write_xyz
from tests.molecular.orca.test_wavefunction_conversion import ORCA_OUTPUT, molden_output
from tests.molecular.workflows.test_intermolecular_led import (
    FIXTURES as LED_FIXTURES,
    _finalized_parent,
    _fragments,
    _spec,
    _states,
    _write_dimer,
)


FIXTURE = Path(__file__).parents[1] / "fixtures" / "xyz" / "synthetic.xyz"
REJECTION_KEYS = ["reuse", "code", "reason"]
OTHER_TARGET = "f" * 64


def _valid_opt_output() -> str:
    return (
        "Program Version 6.0.1\n"
        "SCF CONVERGED AFTER 6 CYCLES\n"
        "FINAL SINGLE POINT ENERGY -3.000000000\n"
        "THE OPTIMIZATION HAS CONVERGED\n"
        "ORCA TERMINATED NORMALLY\n"
    )


def _rewrite(path: Path, mutate: Callable[[dict[str, Any]], None]) -> None:
    record = read_json(path)
    mutate(record)
    atomic_write_json(path, record)


def _same_size_change(path: Path) -> None:
    data = path.read_bytes()
    path.write_bytes(bytes([data[0] ^ 1]) + data[1:])


def _layout_dict(root: Path, target_id: str) -> dict[str, object]:
    other = ExecutionLayout(
        root,
        "system-a",
        "optimization",
        target_id,
        "attempt_001",
        version=ExecutionLayoutVersion.V2,
    )
    other.create_working_directory()
    return other.to_dict()


class _Case(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="cmw-reuse-verdicts-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()

    def assertRejected(self, result: dict[str, object], code: str, reason: str) -> None:
        json.dumps(result, allow_nan=False)
        self.assertEqual(result, {"reuse": False, "code": code, "reason": reason})
        self.assertEqual(list(result), REJECTION_KEYS)


class OrcaAttemptVerdicts(_Case):
    """``cmw.molecular.orca.job.check_reuse`` and ``revalidate_attempt``."""

    def _attempt(
        self, version: ExecutionLayoutVersion | None = None, *, root: Path | None = None
    ) -> tuple[Path, Path, dict[str, Any], ExecutionLayout | None]:
        root = root or self.root
        geometry = read_xyz(FIXTURE)
        spec = OrcaStageSpec(StageType.OPT, "HF STO-3G")
        target = make_target(geometry, charge=0, multiplicity=1, spec=spec)
        layout = None
        if version is None:
            work = root
            target_path = root / "target.json"
            metadata = root / "job.json"
        else:
            layout = ExecutionLayout(
                root, "system-a", "optimization", target.target_id, "attempt_001",
                version=version,
            )
            layout.create_working_directory()
            work = layout.working_directory
            target_path = layout.target_directory / "target.json"
            metadata = layout.metadata_path("job.json")
        write_target(
            target_path, target, GeometryLineage("input_structure", geometry_hash(geometry))
        )
        write_xyz(work / "input.xyz", geometry)
        input_path = work / "stage.inp"
        input_path.write_text(
            render_orca_input(
                geometry_path=Path("input.xyz"),
                charge=0,
                multiplicity=1,
                spec=spec,
                resources=OrcaResources(),
            ),
            encoding="utf-8",
        )
        (work / "stage.out").write_text(_valid_opt_output(), encoding="utf-8")
        (work / "stage.err").write_text("", encoding="utf-8")
        write_xyz(work / "stage.xyz", geometry)
        record = finalize_attempt(
            target_path=target_path,
            metadata_path=metadata,
            input_path=input_path,
            output_path=work / "stage.out",
            stderr_path=work / "stage.err",
            process_exit_code=0,
            executable={"path": "synthetic-orca", "version": "test"},
            resources=OrcaResources().to_dict(),
            artifacts={"final_geometry": work / "stage.xyz"},
            execution_layout=layout,
        )
        self.assertTrue(record["reusable"])
        return target_path, metadata, record, layout

    def _migrated_attempt(self) -> tuple[Path, Path, ExecutionLayout, ExecutionLayout]:
        """Move a v1 attempt under a registered v2 overlay; store absolute attempt paths."""

        target_path, metadata, record, old = self._attempt(ExecutionLayoutVersion.V1)
        assert old is not None
        new = ExecutionLayout(
            self.root / "migrated", old.system_identifier, old.workflow_node_identifier,
            old.target_identifier, old.attempt_identifier,
            version=ExecutionLayoutVersion.V2,
        )
        write_target_manifest(
            new.target_directory / "target-manifest.json",
            build_target_manifest(new, target=record["target"]),
        )
        new.attempts_directory.mkdir()
        shutil.move(old.working_directory, new.working_directory)
        registry = self.root / ".cmw" / "layout-migrations" / "registry.json"
        registry.parent.mkdir(parents=True)
        registry.write_text(
            json.dumps({
                "schema_version": 1,
                "migrations": [],
                "paths": {
                    str(old.working_directory): {"new_path": str(new.working_directory)}
                },
            }),
            encoding="utf-8",
        )
        migrated = new.metadata_path("job.json")

        def absolute(value: dict[str, Any]) -> None:
            for artifact in value["artifacts"].values():
                artifact["path"] = str(old.working_directory / artifact["path"])

        _rewrite(migrated, absolute)
        return target_path, migrated, old, new

    def test_reusable_record_without_layout(self) -> None:
        target_path, metadata, record, _ = self._attempt()
        result = check_reuse(target_path, metadata)
        self.assertEqual(
            result,
            {
                "reuse": True,
                "code": "REUSABLE",
                "reason": "target identity, scientific validity, and artifact integrity match",
                "metadata": str(metadata),
                "attempt_id": record["attempt"]["attempt_id"],
                "target_id": record["target"]["target_id"],
            },
        )
        self.assertEqual(
            list(result),
            ["reuse", "code", "reason", "metadata", "attempt_id", "target_id"],
        )

    def test_reusable_v1_and_v2_layout_records(self) -> None:
        for version in ExecutionLayoutVersion:
            with self.subTest(version=version.value):
                target_path, metadata, _, _ = self._attempt(
                    version, root=self.root / version.value
                )
                result = check_reuse(target_path, metadata)
                self.assertTrue(result["reuse"], result)
                self.assertEqual(result["code"], "REUSABLE")
                self.assertEqual(result["attempt_id"], "attempt_001")

    def test_migrated_v1_record_resolves_absolute_attempt_paths(self) -> None:
        target_path, migrated, _, _ = self._migrated_attempt()
        result = check_reuse(target_path, migrated)
        self.assertTrue(result["reuse"], result)
        self.assertEqual(result["code"], "REUSABLE")

    def test_missing_or_absent_artifact(self) -> None:
        target_path, metadata, _, _ = self._attempt()
        (self.root / "stage.out").unlink()
        self.assertRejected(
            check_reuse(target_path, metadata),
            "ARTIFACT_MISSING",
            "required artifact is absent: output",
        )
        _rewrite(metadata, lambda record: record["artifacts"].pop("output"))
        self.assertRejected(
            check_reuse(target_path, metadata),
            "ARTIFACT_MISSING",
            "required artifact is absent: output",
        )

    def test_hash_and_size_mismatch(self) -> None:
        target_path, metadata, _, _ = self._attempt()
        output = self.root / "stage.out"
        _same_size_change(output)
        self.assertRejected(
            check_reuse(target_path, metadata),
            "ARTIFACT_MISMATCH",
            "artifact integrity mismatch: output",
        )
        output.write_text(_valid_opt_output() + "\n", encoding="utf-8")
        self.assertRejected(
            check_reuse(target_path, metadata),
            "ARTIFACT_MISMATCH",
            "artifact integrity mismatch: output",
        )

    def test_invalid_manifest(self) -> None:
        target_path, metadata, _, _ = self._attempt()
        _rewrite(metadata, lambda record: record.update(artifacts=[]))
        self.assertRejected(
            check_reuse(target_path, metadata),
            "ARTIFACT_MANIFEST_INVALID",
            "artifact manifest is missing",
        )

    def test_wrong_layout_attempt_and_target_identity(self) -> None:
        target_path, metadata, _, _ = self._attempt(ExecutionLayoutVersion.V2)
        original = read_json(metadata)
        _rewrite(metadata, lambda record: record.update(execution_layout="bogus"))
        self.assertRejected(
            check_reuse(target_path, metadata),
            "LAYOUT_INVALID",
            "execution layout must be a mapping",
        )
        atomic_write_json(metadata, original)
        _rewrite(metadata, lambda record: record["attempt"].update(attempt_id="attempt_002"))
        self.assertRejected(
            check_reuse(target_path, metadata),
            "LAYOUT_INVALID",
            "FAILED_EXECUTION_LAYOUT: conflicting attempt identity 'attempt_002'; "
            "expected 'attempt_001'",
        )
        atomic_write_json(metadata, original)
        other = _layout_dict(self.root / "other", OTHER_TARGET)
        _rewrite(metadata, lambda record: record.update(execution_layout=other))
        self.assertRejected(
            check_reuse(target_path, metadata),
            "LAYOUT_INVALID",
            "layout target identity differs",
        )

    def test_scientific_target_mismatch(self) -> None:
        target_path, metadata, _, _ = self._attempt()
        _rewrite(metadata, lambda record: record["target"].update(target_id=OTHER_TARGET))
        self.assertRejected(
            check_reuse(target_path, metadata),
            "TARGET_MISMATCH",
            "scientific target identity differs",
        )

    def test_typed_artifact_contradiction_and_parse_failure(self) -> None:
        target_path, metadata, _, _ = self._attempt()
        original = read_json(metadata)

        def contradict(record: dict[str, Any]) -> None:
            record["scientific_artifact"].update(
                producing_calculation=OTHER_TARGET, artifact_id=None
            )

        _rewrite(metadata, contradict)
        self.assertRejected(
            check_reuse(target_path, metadata),
            "TYPED_ARTIFACT_INVALID",
            "typed artifact contradicts the reusable calculation result",
        )
        atomic_write_json(metadata, original)
        _rewrite(metadata, lambda record: record.update(scientific_artifact={"schema_version": 999}))
        self.assertRejected(
            check_reuse(target_path, metadata),
            "TYPED_ARTIFACT_INVALID",
            "unsupported scientific artifact schema",
        )

    def test_rejection_precedence(self) -> None:
        target_path, metadata, _, _ = self._attempt(ExecutionLayoutVersion.V2)
        original = read_json(metadata)
        _rewrite(
            metadata,
            lambda record: record.update(execution_layout="bogus", reusable=False),
        )
        self.assertEqual(check_reuse(target_path, metadata)["code"], "LAYOUT_INVALID")
        atomic_write_json(metadata, original)

        def contradict_and_drop_manifest(record: dict[str, Any]) -> None:
            record["scientific_artifact"].update(
                producing_calculation=OTHER_TARGET, artifact_id=None
            )
            record["artifacts"] = []

        _rewrite(metadata, contradict_and_drop_manifest)
        self.assertEqual(
            check_reuse(target_path, metadata)["code"], "TYPED_ARTIFACT_INVALID"
        )

    def _revalidation_error(self, target_path: Path, metadata: Path) -> str:
        with self.assertRaises(ValueError) as caught:
            revalidate_attempt(
                target_path=target_path, metadata_path=metadata, reason="characterization"
            )
        self.assertIs(type(caught.exception), ValueError)
        return str(caught.exception)

    def test_revalidation_artifact_and_layout_errors(self) -> None:
        target_path, metadata, _, layout = self._attempt(ExecutionLayoutVersion.V2)
        assert layout is not None
        original = read_json(metadata)
        output = layout.output_path("stage.out")
        content = output.read_bytes()
        _same_size_change(output)
        self.assertEqual(
            self._revalidation_error(target_path, metadata),
            "artifact integrity mismatch: output",
        )
        output.unlink()
        self.assertEqual(
            self._revalidation_error(target_path, metadata), "artifact is missing: output"
        )
        output.write_bytes(content)
        _rewrite(metadata, lambda record: record["artifacts"].update(output="bogus"))
        self.assertEqual(
            self._revalidation_error(target_path, metadata),
            "artifact manifest entry is invalid: output",
        )
        atomic_write_json(metadata, original)
        _rewrite(metadata, lambda record: record.update(execution_layout="bogus"))
        with self.assertRaises(ValueError) as caught:
            revalidate_attempt(
                target_path=target_path, metadata_path=metadata, reason="characterization"
            )
        self.assertIs(type(caught.exception), ValueError)
        self.assertEqual(str(caught.exception), "execution layout must be a mapping")
        atomic_write_json(metadata, original)
        revalidated = revalidate_attempt(
            target_path=target_path, metadata_path=metadata, reason="characterization"
        )
        self.assertTrue(revalidated["reusable"])
        self.assertTrue(check_reuse(target_path, metadata)["reuse"])

    def test_opt_freq_sp_artifact_locations_without_layout(self) -> None:
        _, metadata, record, _ = self._attempt()
        locations = _artifact_locations(metadata, record)
        self.assertEqual(set(locations), set(record["artifacts"]))
        for role, artifact in record["artifacts"].items():
            self.assertEqual(
                locations[role]["path"], str((self.root / artifact["path"]).resolve())
            )
            self.assertEqual(locations[role]["sha256"], artifact["sha256"])
        self.assertEqual(
            locations["final_geometry"]["geometry_sha256"],
            geometry_hash(read_xyz(FIXTURE)),
        )

    def test_opt_freq_sp_artifact_locations_follow_migrated_layout(self) -> None:
        # Behaviour change: locations were resolved beside job.json, ignoring the
        # recorded layout, so migrated absolute paths pointed at the old directory.
        _, migrated, old, new = self._migrated_attempt()
        record = read_json(migrated)
        locations = _artifact_locations(migrated, record)
        for role, artifact in record["artifacts"].items():
            relative = Path(artifact["path"]).relative_to(old.working_directory)
            self.assertEqual(
                locations[role]["path"], str(new.working_directory / relative)
            )
        self.assertEqual(
            locations["final_geometry"]["geometry_sha256"],
            geometry_hash(read_xyz(FIXTURE)),
        )


class MultiwfnAnalysisVerdicts(_Case):
    """``cmw.molecular.workflows.multiwfn_analysis.check_reuse``."""

    def setUp(self) -> None:
        super().setUp()
        geometry = self.root / "geometry.xyz"
        shutil.copyfile(FIXTURE, geometry)
        geometry_sha = geometry_hash(read_xyz(geometry))
        self.source = ValidatedSource(
            result_path=str(self.root / "source.json"),
            target_id="b" * 64,
            geometry_path=str(geometry),
            geometry_sha256=geometry_sha,
            wavefunction_path=str(self.root / "source.molden"),
            wavefunction_sha256="a" * 64,
            charge=0,
            multiplicity=1,
            wavefunction=WavefunctionSemantics("restricted", "molden"),
        )
        self.target = JobTarget("MULTIWFN_FMO", geometry_sha, 0, 1, {"operation": "FMO"})

    def _result(self, *, layout: bool = False) -> tuple[Path, Path]:
        if layout:
            selected = ExecutionLayout(
                self.root, "system-a", "fmo", self.target.target_id, "attempt_001",
                version=ExecutionLayoutVersion.V2,
            )
            selected.create_working_directory()
            work = selected.working_directory
            result_path = selected.target_directory / "result.json"
        else:
            selected = None
            work = self.root / "analysis"
            work.mkdir()
            result_path = work / "result.json"
        report = work / "report.txt"
        report.write_text("synthetic analysis report\n", encoding="utf-8")
        atomic_write_json(
            result_path,
            {
                "schema_version": multiwfn_analysis.ANALYSIS_SCHEMA_VERSION,
                "target": self.target.to_dict(),
                "source": {"wavefunction_sha256": self.source.wavefunction_sha256},
                "reusable": True,
                "scientific_artifact": AnalysisArtifact(
                    producing_calculation=self.target.target_id,
                    validation=ArtifactValidation(ValidationStatus.PASSED),
                ).to_dict(),
                "attempt": {"attempt_id": "attempt_001"},
                **({"execution_layout": selected.to_dict()} if selected else {}),
                "artifacts": records_to_dict(
                    {"report": ArtifactRecord.from_path(report, role="report", relative_to=work)}
                ),
                "required_artifact_roles": ["report"],
                "command": {"outputs": [{"role": "report", "media_type": "text/plain"}]},
            },
        )
        return result_path, report

    def _check(self, result_path: Path) -> dict[str, object]:
        return multiwfn_analysis.check_reuse(self.target, result_path, self.source)

    def test_reusable_with_and_without_layout(self) -> None:
        for layout in (False, True):
            with self.subTest(layout=layout):
                result_path, report = self._result(layout=layout)
                result = self._check(result_path)
                self.assertEqual(
                    result,
                    {
                        "reuse": True,
                        "code": "REUSABLE",
                        "reason": "target, source, cube structure, and artifact integrity match",
                        "result_path": str(result_path),
                        "target_id": self.target.target_id,
                    },
                )
                self.assertEqual(
                    list(result), ["reuse", "code", "reason", "result_path", "target_id"]
                )
                path, artifact = multiwfn_analysis.resolve_result_artifact(
                    read_json(result_path), result_path, "report"
                )
                self.assertEqual(path, report)
                self.assertEqual(artifact["sha256"], file_hash(report))

    def test_missing_absent_and_changed_artifact(self) -> None:
        result_path, report = self._result()
        original = read_json(result_path)
        _same_size_change(report)
        self.assertRejected(self._check(result_path), "ARTIFACT_MISMATCH", "changed report")
        report.unlink()
        self.assertRejected(self._check(result_path), "ARTIFACT_MISSING", "missing report")
        _rewrite(result_path, lambda record: record["artifacts"].pop("report"))
        self.assertRejected(self._check(result_path), "ARTIFACT_MISSING", "missing report")
        atomic_write_json(result_path, original)
        _rewrite(result_path, lambda record: record.update(artifacts=[]))
        self.assertRejected(
            self._check(result_path), "ARTIFACT_MANIFEST_INVALID", "artifact manifest missing"
        )

    def test_size_mismatch(self) -> None:
        # Behaviour change: a size mismatch was reported as ARTIFACT_MISSING.
        result_path, report = self._result()
        report.write_text("synthetic analysis report, extended\n", encoding="utf-8")
        self.assertRejected(self._check(result_path), "ARTIFACT_MISMATCH", "changed report")

    def test_wrong_layout_attempt_and_target_identity(self) -> None:
        result_path, _ = self._result(layout=True)
        original = read_json(result_path)
        _rewrite(result_path, lambda record: record.update(execution_layout="bogus"))
        self.assertRejected(
            self._check(result_path), "LAYOUT_INVALID", "execution layout must be a mapping"
        )
        atomic_write_json(result_path, original)
        _rewrite(result_path, lambda record: record["attempt"].update(attempt_id="attempt_002"))
        self.assertRejected(
            self._check(result_path),
            "LAYOUT_INVALID",
            "FAILED_EXECUTION_LAYOUT: conflicting attempt identity 'attempt_002'; "
            "expected 'attempt_001'",
        )
        atomic_write_json(result_path, original)
        other = _layout_dict(self.root / "other", OTHER_TARGET)
        _rewrite(result_path, lambda record: record.update(execution_layout=other))
        self.assertRejected(
            self._check(result_path), "LAYOUT_INVALID", "layout target identity differs"
        )

    def test_typed_artifact_contradiction_and_precedence(self) -> None:
        result_path, _ = self._result(layout=True)

        def contradict(record: dict[str, Any]) -> None:
            record["scientific_artifact"].update(
                producing_calculation=OTHER_TARGET, artifact_id=None
            )

        _rewrite(result_path, contradict)
        self.assertRejected(
            self._check(result_path),
            "TYPED_ARTIFACT_INVALID",
            "typed artifact contradicts the reusable analysis result",
        )
        _rewrite(result_path, lambda record: record.update(execution_layout="bogus"))
        self.assertEqual(self._check(result_path)["code"], "TYPED_ARTIFACT_INVALID")


class SourceArtifactVerdicts(_Case):
    """``source._validated_artifact`` and ``conversion._validated_source_artifact``."""

    def _record(self, *, layout: bool) -> tuple[Path, dict[str, Any], Path]:
        if layout:
            selected = ExecutionLayout(
                self.root, "system-a", "orca", "c" * 64, "attempt_001",
                version=ExecutionLayoutVersion.V2,
            )
            selected.create_working_directory()
            work = selected.working_directory
            result_path = selected.target_directory / "result.json"
        else:
            selected = None
            work = self.root
            result_path = self.root / "result.json"
        wavefunction = work / "stage.gbw"
        wavefunction.write_bytes(b"synthetic wavefunction")
        record = {
            **({"execution_layout": selected.to_dict()} if selected else {}),
            "artifacts": records_to_dict(
                {
                    "wavefunction": ArtifactRecord.from_path(
                        wavefunction, role="wavefunction", relative_to=work
                    )
                }
            ),
        }
        return result_path, record, wavefunction

    def test_validated_files_with_and_without_layout(self) -> None:
        for layout in (False, True):
            with self.subTest(layout=layout):
                result_path, record, wavefunction = self._record(layout=layout)
                self.assertEqual(
                    _validated_artifact(
                        result_path, record["artifacts"], "wavefunction", record
                    ),
                    (wavefunction.resolve(), file_hash(wavefunction)),
                )
                self.assertEqual(
                    _validated_source_artifact(
                        result_path, record["artifacts"], "wavefunction", record
                    ),
                    wavefunction.resolve(),
                )

    def _errors(
        self, result_path: Path, record: dict[str, Any], role: str
    ) -> tuple[BaseException, BaseException]:
        failures = []
        for check in (_validated_artifact, _validated_source_artifact):
            with self.assertRaises(Exception) as caught:
                check(result_path, record["artifacts"], role, record)
            failures.append(caught.exception)
        return failures[0], failures[1]

    def test_absent_missing_and_mismatched_files(self) -> None:
        result_path, record, wavefunction = self._record(layout=False)
        source, conversion = self._errors(result_path, record, "geometry")
        self.assertIs(type(source), ValueError)
        self.assertEqual(str(source), "validated source lacks required artifact role: geometry")
        self.assertIs(type(conversion), OrcaWavefunctionConversionError)
        self.assertEqual(
            str(conversion),
            "FAILED_WAVEFUNCTION_CONVERSION: source result lacks required artifact role: geometry",
        )

        _same_size_change(wavefunction)
        source, conversion = self._errors(result_path, record, "wavefunction")
        self.assertIs(type(source), ValueError)
        self.assertEqual(str(source), "source artifact integrity mismatch: wavefunction")
        self.assertIs(type(conversion), OrcaWavefunctionConversionError)
        self.assertEqual(
            str(conversion),
            "FAILED_WAVEFUNCTION_CONVERSION: source artifact integrity mismatch: wavefunction",
        )

        wavefunction.write_bytes(b"synthetic wavefunction, extended")
        source, conversion = self._errors(result_path, record, "wavefunction")
        self.assertEqual(str(source), "source artifact integrity mismatch: wavefunction")
        self.assertEqual(
            str(conversion),
            "FAILED_WAVEFUNCTION_CONVERSION: source artifact integrity mismatch: wavefunction",
        )

        wavefunction.unlink()
        source, conversion = self._errors(result_path, record, "wavefunction")
        self.assertIs(type(source), FileNotFoundError)
        self.assertEqual(
            str(source), f"source artifact is missing: wavefunction: {wavefunction}"
        )
        self.assertIs(type(conversion), OrcaWavefunctionConversionError)
        self.assertEqual(
            str(conversion),
            "FAILED_WAVEFUNCTION_CONVERSION: source artifact is missing: wavefunction: "
            f"{wavefunction.resolve()}",
        )


class MoldenConversionVerdicts(_Case):
    """``conversion.plan_molden_conversion`` reuse verdict (``_result_reuse``)."""

    def setUp(self) -> None:
        super().setUp()
        geometry = self.root / "input.xyz"
        geometry.write_text("2\nsource\nH 0.0 0.0 0.0\nH 0.0 0.0 0.74\n", encoding="utf-8")
        gbw = self.root / "stage.gbw"
        gbw.write_bytes(b"synthetic gbw fixture")
        output = self.root / "stage.out"
        output.write_text(ORCA_OUTPUT, encoding="utf-8")
        self.converter = self.root / "orca_2mkl"
        self.converter.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        self.converter.chmod(0o755)
        target = JobTarget(
            "SP", geometry_hash(read_xyz(geometry)), 0, 1,
            {"adapter": "orca", "keywords": "r2SCAN-3c"},
        )
        self.source_result = self.root / "source-job.json"
        atomic_write_json(
            self.source_result,
            {
                "schema_version": 1,
                "target": target.to_dict(),
                "attempt": {"attempt_id": "attempt_001", "target_id": target.target_id},
                "execution": {"status": "SUCCESS"},
                "scientific": {"status": "VALID"},
                "artifacts": records_to_dict(
                    {
                        "wavefunction": ArtifactRecord.from_path(gbw, role="wavefunction"),
                        "input_geometry": ArtifactRecord.from_path(geometry, role="input_geometry"),
                        "output": ArtifactRecord.from_path(output, role="output"),
                    }
                ),
                "reusable": True,
            },
        )

    def _plan(self):
        return plan_molden_conversion(
            source_result=self.source_result,
            output_root=self.root / "outputs",
            converter=self.converter,
            spin_mode="restricted",
        )

    def _verdict(self) -> dict[str, object]:
        verdict = self._plan().to_dict()["reuse"]
        self.assertEqual(list(verdict), ["reuse", "reason"])
        return verdict

    def test_absent_reusable_changed_and_missing_conversion(self) -> None:
        self.assertEqual(
            self._verdict(), {"reuse": False, "reason": "conversion result does not exist"}
        )
        prepared = prepare_molden_conversion(self._plan())
        converted = Path(str(prepared["output_wavefunction"]))
        converted.write_text(molden_output(), encoding="utf-8")
        finalize_molden_conversion(
            plan_path=Path(str(prepared["plan_path"])), process_exit_code=0
        )
        self.assertEqual(
            self._verdict(),
            {"reuse": True, "reason": "validated Molden conversion is reusable"},
        )
        _same_size_change(converted)
        self.assertEqual(
            self._verdict(),
            {
                "reuse": False,
                "reason": "FAILED_WAVEFUNCTION_CONVERSION: source artifact integrity "
                "mismatch: wavefunction",
            },
        )
        converted.unlink()
        self.assertEqual(
            self._verdict(),
            {
                "reuse": False,
                "reason": "FAILED_WAVEFUNCTION_CONVERSION: source artifact is missing: "
                f"wavefunction: {converted.resolve()}",
            },
        )


class IntermolecularLEDVerdicts(_Case):
    """``intermolecular_led.check_intermolecular_led_reuse`` keeps ``validation``."""

    def test_reusable_and_changed_output_verdicts(self) -> None:
        structure = structure_artifact_from_file(
            _write_dimer(self.root / "dimer.xyz"), source="synthetic fixed dimer"
        )
        fragments = _fragments()
        plan = build_intermolecular_led_plan(structure, fragments, _states(), _spec())
        parents = []
        for name, template, attempt in (
            ("dimer", "led_dimer", "attempt-dimer"),
            ("fragment_a", "led_fragment_reference_1", "attempt-fragment-a"),
            ("fragment_b", "led_fragment_reference_2", "attempt-fragment-b"),
        ):
            output = self.root / f"{name}.out"
            shutil.copyfile(LED_FIXTURES / f"h4tbapy_{name}.out", output)
            parents.append(
                _finalized_parent(plan.artifact_templates[template][0], output, attempt)
            )
        artifact = finalize_intermolecular_led_artifact(
            structure, fragments, parents[0], tuple(parents[1:])
        )

        def verdict() -> dict[str, object]:
            value = check_intermolecular_led_reuse(
                artifact, structure=structure, fragments=fragments, parents=tuple(parents)
            )
            json.dumps(value, allow_nan=False)
            self.assertEqual(
                list(value), ["reuse", "code", "reason", "artifact_id", "validation"]
            )
            self.assertEqual(value["artifact_id"], artifact.artifact_id)
            self.assertEqual(value["code"], value["validation"]["code"])
            self.assertEqual(value["reason"], value["validation"]["reason"])
            return value

        reusable = verdict()
        self.assertTrue(reusable["reuse"])
        self.assertEqual(reusable["code"], "VALID_INTERMOLECULAR_LED")
        self.assertEqual(
            reusable["reason"], "LED numerical content, lineage, and source outputs revalidated"
        )
        self.assertEqual(reusable["validation"]["status"], "PASSED")

        Path(parents[2].files["output"]).write_text("changed", encoding="utf-8")
        changed = verdict()
        self.assertFalse(changed["reuse"])
        self.assertEqual(changed["code"], "FAILED_INTERMOLECULAR_LED_WORKFLOW")
        self.assertEqual(
            changed["reason"],
            "FAILED_INTERMOLECULAR_LED_WORKFLOW: one or more LED validation checks failed",
        )
        self.assertEqual(changed["validation"]["status"], "FAILED")


class ReviewEngineVerdicts(_Case):
    """``jobs.review_engines`` reports a synthetic verdict for an absent record."""

    def test_absent_finalizer_record_is_pending(self) -> None:
        from cmw.jobs import molecular
        from cmw.jobs.review_engines import inspect_engine
        from tests.molecular.orca.jobs_fixture import make_spec

        spec = make_spec(self.root / "orca")
        checked = molecular.check(spec)
        self.assertEqual(checked["status"], "READY", checked)
        plan = molecular.prepare(spec, checked)
        job = {
            "engine": spec["engine"], "status": "Done", "exit_code": 0,
            "resources": spec["resources"], "argv": molecular._stored_argv(plan["argv"]),
            "env": plan["env"], "cwd": plan["cwd"],
            "molecular_submission": molecular.binding(spec, plan),
        }
        run = subprocess.run(
            plan["argv"], cwd=plan["cwd"],
            env={**os.environ, **plan["env"], "PYTHONDONTWRITEBYTECODE": "1"},
            capture_output=True, text=True, timeout=40,
        )
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        Path(plan["result_path"]).unlink()
        result = inspect_engine(job, max_bytes=8 * 1024**2)
        evidence = result["domains"]["endpoint"]["evidence"]
        self.assertEqual(
            evidence[0]["reverification"],
            {"reuse": False, "code": "RECORD_PENDING", "reason": "Finalizer record is absent"},
        )
        self.assertEqual(list(evidence[0]["reverification"]), REJECTION_KEYS)
        self.assertEqual(result["domains"]["endpoint"]["status"], "UNKNOWN")


if __name__ == "__main__":
    unittest.main()
