"""Shared I/O primitives keep every adopter's persisted bytes, modes, timestamps and errors."""
from __future__ import annotations

from datetime import datetime
import math
import os
from pathlib import Path
import re
import stat
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from cmw.core import attempt_cleanup, fsio
from cmw.core.external_scratch import _now as scratch_now
from cmw.core.job import ExecutionAttempt
from cmw.core.locks import acquire_lock, release_lock
from cmw.core.process_health import FileMetric, MonitorState, ProcessTreeSnapshot, save_monitor_state
from cmw.core.provenance import atomic_write_json
from cmw.jobs import manifest_state, manifests, study_plan, thermal
from cmw.jobs.manifests import ManifestError
from cmw.jobs.retirement import _attempt_metadata
from cmw.jobs.review_engines import _Sources
from cmw.jobs.review_models import DOMAIN_NAMES, ReviewDomain, ReviewRecord
from cmw.jobs.study_models import StudyResult
from cmw.jobs.successor_models import SuccessorResult
from cmw.maintenance.mutable_metadata import (
    MutableBackupPolicy,
    apply_structured_json_patch,
    plan_structured_json_patch,
)
from cmw.nodes import identity as node_identity
from cmw.nodes.protocol import NodeError, decode
from cmw.periodic.vasp import backend_evidence
from cmw.periodic.vasp.preparation import PreparationError, _decode
from cmw.periodic.vasp.result_sources import SnapshotReader, SourceSnapshotError, read_json_source

DUPLICATE = '{"a": 1, "a": 2}'
NONFINITE = '{"a": NaN}'
ISO_OFFSET = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d{6})?\+00:00")
Z_MICROSECONDS = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}Z")


class _TemporaryDirectory(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="cmw-fsio-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()


class AtomicWriteCharacterizationTests(_TemporaryDirectory):
    def test_atomic_write_json_bytes_and_mode_are_unchanged(self):
        path = self.root / "new" / "record.json"
        atomic_write_json(path, {"b": [1, 2.5, None, True], "a": "\u00fc", "c": {}})
        self.assertEqual(
            path.read_bytes(),
            b'{\n  "a": "\\u00fc",\n  "b": [\n    1,\n    2.5,\n    null,\n    true\n  ],\n  "c": {}\n}\n',
        )
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual([item.name for item in path.parent.iterdir()], ["record.json"])

    def test_atomic_write_json_rejects_nonfinite_without_replacing(self):
        path = self.root / "record.json"
        path.write_bytes(b"old")
        with self.assertRaises(ValueError):
            atomic_write_json(path, {"a": float("nan")})
        self.assertEqual(path.read_bytes(), b"old")
        self.assertEqual([item.name for item in self.root.iterdir()], ["record.json"])

    def test_manifest_state_write_keeps_canonical_bytes_and_public_mode(self):
        path = self.root / "state.json"
        manifest_state._write(path, {"b": 1, "a": "x"})
        self.assertEqual(path.read_bytes(), b'{\n  "a": "x",\n  "b": 1\n}\n')
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o644)

    def test_manifest_publish_new_is_exclusive_and_keeps_mode(self):
        path = self.root / "job.json"
        manifests._publish_new(path, b"first\n", 0o444)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o444)
        with self.assertRaises(ManifestError) as raised:
            manifests._publish_new(path, b"second\n", 0o444)
        self.assertEqual(str(raised.exception), f"Refusing to overwrite existing {path}")
        self.assertEqual(path.read_bytes(), b"first\n")
        self.assertEqual([item.name for item in self.root.iterdir()], ["job.json"])

    def test_monitor_state_bytes_and_mode_are_unchanged(self):
        path = self.root / "new" / "health.json"
        save_monitor_state(path, MonitorState(
            ProcessTreeSnapshot(7, 1.5, True, True), (FileMetric("/xü", True, 3, 4),), 2))
        self.assertEqual(path.read_bytes(), (
            b'{\n  "files": [\n    {\n      "exists": true,\n      "mtime_ns": 4,\n'
            b'      "path": "/x\\u00fc",\n      "size_bytes": 3\n    }\n  ],\n'
            b'  "inactive_intervals": 2,\n  "schema_version": 1,\n  "snapshot": {\n'
            b'    "alive": true,\n    "error": "",\n    "processes": [],\n    "root_pid": 7,\n'
            b'    "sampling_available": true,\n    "timestamp": 1.5\n  }\n}\n'))
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual([item.name for item in path.parent.iterdir()], ["health.json"])

    def test_structured_patch_keeps_bytes_and_copied_mode(self):
        path = self.root / "record.json"
        path.write_text('{\n  "path": "/old",\n  "schema_version": 1\n}\n', encoding="utf-8")
        os.chmod(path, 0o640)
        plan = plan_structured_json_patch(path, {"/old": "/new"},
                                          policy=MutableBackupPolicy(full_copy_max_bytes=1))
        apply_structured_json_patch(path, plan.patches, expected_source_sha256=plan.preimage_sha256,
                                    expected_result_sha256=plan.postimage_sha256)
        self.assertEqual(path.read_bytes(), b'{\n  "path": "/new",\n  "schema_version": 1\n}\n')
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o640)
        self.assertEqual([item.name for item in self.root.iterdir()], ["record.json"])


class AtomicWriteTests(_TemporaryDirectory):
    def test_replaces_and_syncs_parent_directory(self):
        path = self.root / "out.txt"
        path.write_bytes(b"old")
        with patch("cmw.core.fsio.sync_directory", wraps=fsio.sync_directory) as synced:
            fsio.atomic_write_text(path, "a\r\nb\né")
        synced.assert_called_once_with(self.root)
        self.assertEqual(path.read_bytes(), "a\r\nb\né".encode())
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_exclusive_never_replaces_and_leaves_no_temporary(self):
        path = self.root / "out.bin"
        fsio.atomic_write_bytes(path, b"one", exclusive=True, mode=0o644)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o644)
        with self.assertRaises(FileExistsError):
            fsio.atomic_write_bytes(path, b"two", exclusive=True)
        self.assertEqual(path.read_bytes(), b"one")
        self.assertEqual([item.name for item in self.root.iterdir()], ["out.bin"])

    def test_failed_publication_leaves_no_temporary(self):
        path = self.root / "out.bin"
        with patch("cmw.core.fsio.os.replace", side_effect=OSError("synthetic")), self.assertRaises(OSError):
            fsio.atomic_write_bytes(path, b"one")
        self.assertEqual(list(self.root.iterdir()), [])


class LoadsStrictTests(unittest.TestCase):
    def test_rejections_are_selectable(self):
        with self.assertRaises(fsio.StrictJSONError) as raised:
            fsio.loads_strict(DUPLICATE)
        self.assertEqual((raised.exception.kind, raised.exception.token), ("duplicate", "a"))
        with self.assertRaises(fsio.StrictJSONError) as raised:
            fsio.loads_strict('[-Infinity]')
        self.assertEqual((raised.exception.kind, raised.exception.token), ("nonfinite", "-Infinity"))
        self.assertEqual(fsio.loads_strict(DUPLICATE, reject_duplicates=False), {"a": 2})
        self.assertTrue(math.isnan(fsio.loads_strict(NONFINITE, reject_nonfinite=False)["a"]))
        with self.assertRaises(ValueError):
            fsio.loads_strict("{")


class TimestampCharacterizationTests(_TemporaryDirectory):
    def test_offset_isoformat_timestamps(self):
        attempt = ExecutionAttempt.create(target_id="t", resources={}, executable={},
                                          generated_input_sha256="0" * 64)
        source = self.root / "source.txt"
        source.write_text("x\n")
        lock = self.root / "held.lock"
        owner = acquire_lock(lock, job_id="t")
        self.addCleanup(release_lock, lock, token=owner.token)
        for value in (scratch_now(), attempt.created_at, attempt_cleanup._now(), owner.created_at,
                      _Sources(1024, None).observe(source)["observed_at"],
                      SnapshotReader(source, "role").record["observed_at"]):
            self.assertRegex(value, ISO_OFFSET)
            self.assertEqual(datetime.fromisoformat(value).utcoffset().total_seconds(), 0)

    def test_manifest_z_timestamps(self):
        self.assertRegex(manifests._utc_now(), Z_MICROSECONDS)
        self.assertEqual(manifest_state._utc(1700000000.25), "2023-11-14T22:13:20.250000Z")
        self.assertEqual(manifest_state._utc(0), "1970-01-01T00:00:00.000000Z")
        self.assertIsNone(manifest_state._utc(None))
        self.assertIsNone(manifest_state._utc("1700000000"))
        with patch("time.time", return_value=1700000000.5):
            self.assertEqual(manifests._utc_now(), "2023-11-14T22:13:20.500000Z")
            self.assertEqual(fsio.utc_now_z(), "2023-11-14T22:13:20.500000Z")
        self.assertRegex(fsio.utc_now_iso(), ISO_OFFSET)


def _review(evidence_json):
    return ReviewRecord(1, None, None, 1, "a" * 32, "", "PREVIEW", "VASP", 1.0,
                        tuple(ReviewDomain(name, "NOT ASSESSED", "") for name in DOMAIN_NAMES),
                        "metadata only", 1024, 30, "[]", evidence_json, "{}", "")


def _study(payload_json):
    return StudyResult(1, "a" * 32, "b" * 32, "c" * 32, "plan", "READY", "d" * 64, payload_json)


def _successor(payload_json):
    return SuccessorResult(1, "a" * 32, "b" * 32, 1, "e" * 32, "plan", "READY", "d" * 64, payload_json)


def _backend_summary(summary):
    output = Path("/nonexistent-output")
    backend_evidence.verify_record(
        {"backend_evidence_status": "AGGREGATION_FAILED",
         "backend_evidence": f"{output / 'vmb-evidence.json'}; sha256=NONE", "backend_summary": summary},
        output, attempt_id="a" * 32, world_size=1, mode="cpu", check=False)


class StrictJsonCallerCharacterizationTests(_TemporaryDirectory):
    """Each caller keeps its own exception type and message for both rejections."""

    def assert_error(self, call, error_type, message, code=None):
        with self.assertRaises(error_type) as raised:
            call()
        self.assertIs(type(raised.exception), error_type)
        self.assertEqual(str(raised.exception), message)
        if code is not None:
            self.assertEqual(raised.exception.code, code)

    def test_study_plan(self):
        self.assert_error(lambda: study_plan._json(DUPLICATE), study_plan.StudyPlanError,
                          "Duplicate JSON field: a")
        self.assert_error(lambda: study_plan._json(NONFINITE), study_plan.StudyPlanError,
                          "Nonfinite JSON value: NaN")

    def test_study_response(self):
        self.assert_error(lambda: _study(DUPLICATE), ValueError, "Duplicate study response field")
        self.assert_error(lambda: _study(NONFINITE), ValueError, "NaN")

    def test_thermal(self):
        for raw in (DUPLICATE, NONFINITE):
            self.assert_error(lambda: thermal.parse_macmon(raw, started_at=1.0, received_at=2.0),
                              thermal.ThermalError, "Malformed or multiple macmon JSON frames")

    def test_node_protocol(self):
        self.assert_error(lambda: decode(DUPLICATE.encode() + b"\n"), NodeError,
                          "Duplicate JSON object key", "INVALID_FRAME")
        self.assert_error(lambda: decode(NONFINITE.encode() + b"\n"), NodeError,
                          "Malformed JSON protocol frame", "INVALID_FRAME")

    def test_vasp_preparation(self):
        self.assert_error(lambda: _decode(DUPLICATE.encode()), PreparationError, "Duplicate JSON definition: a")
        self.assert_error(lambda: _decode(NONFINITE.encode()), PreparationError, "Nonfinite JSON value: NaN")

    def test_review_record(self):
        self.assert_error(lambda: _review(NONFINITE), ValueError, "NaN")
        self.assertEqual(_review(DUPLICATE).to_dict()["evidence"], {"a": 2})

    def test_successor_response(self):
        self.assert_error(lambda: _successor('{"a": Infinity}'), ValueError, "Infinity")
        self.assertEqual(_successor(DUPLICATE).payload_json, DUPLICATE)

    def test_backend_evidence(self):
        self.assert_error(lambda: _backend_summary(NONFINITE), ValueError, "non-finite JSON constant NaN")

    def test_node_configuration(self):
        self.assert_error(lambda: node_identity._decode(DUPLICATE.encode()), ValueError,
                          "Duplicate node configuration key")
        self.assert_error(lambda: node_identity._decode(b'[-Infinity]'), ValueError, "Nonfinite JSON value")

    def test_vasp_result_json_source(self):
        path = self.root / "receipt.json"
        for text, message in ((DUPLICATE, "duplicate JSON key: a"), (NONFINITE, "nonfinite JSON number: NaN"),
                              ('[1e999]', "nonfinite JSON number")):
            path.write_text(text)
            self.assert_error(lambda: read_json_source(path, "receipt"), SourceSnapshotError, message,
                              "source.invalid_json")

    def test_retirement_metadata(self):
        os.chmod(self.root, 0o700)
        attempt = self.root / "attempts" / ("a" * 32)
        attempt.mkdir(parents=True)
        store = SimpleNamespace(root=self.root)
        (attempt / "meta.json").write_text(DUPLICATE)
        self.assert_error(lambda: _attempt_metadata(store, "a" * 32), ValueError, "Duplicate metadata key: a")
        (attempt / "meta.json").write_text(NONFINITE)
        value = _attempt_metadata(store, "a" * 32)["/".join(("attempts", "a" * 32, "meta.json"))]["value"]
        self.assertTrue(math.isnan(value["a"]))


if __name__ == "__main__":
    unittest.main()
