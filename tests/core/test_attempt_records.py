from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from cmw.core.attempt_records import (
    REQUIRED_ARTIFACTS,
    RejectionReasons,
    ReuseDecision,
    verify_attempt_record,
)
from cmw.core.provenance import ArtifactRecord, records_to_dict


REASONS = RejectionReasons(
    typed_artifact="contradiction",
    manifest="no manifest",
    missing="absent {role}",
    mismatch="changed {role}",
)


class ReuseDecisionTests(unittest.TestCase):
    def test_serialized_keys_follow_each_verdict_shape(self) -> None:
        self.assertEqual(
            list(ReuseDecision(True, None, "ok").to_dict()), ["reuse", "reason"]
        )
        verdict = ReuseDecision(
            True,
            "VALID",
            "ok",
            details={"artifact_id": "a"},
            validation={"status": "PASSED"},
            paths={"output": Path("/never/serialized")},
        ).to_dict()
        self.assertEqual(
            verdict,
            {
                "reuse": True,
                "code": "VALID",
                "reason": "ok",
                "artifact_id": "a",
                "validation": {"status": "PASSED"},
            },
        )
        self.assertEqual(
            list(verdict), ["reuse", "code", "reason", "artifact_id", "validation"]
        )


class VerifyAttemptRecordTests(unittest.TestCase):
    def test_required_artifacts_resolve_beside_metadata_without_layout(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            output = root / "stage.out"
            output.write_text("synthetic\n", encoding="utf-8")
            record = {
                "artifacts": records_to_dict(
                    {"output": ArtifactRecord.from_path(output, role="output", relative_to=root)}
                ),
                "required_artifact_roles": ["output"],
            }
            verified = verify_attempt_record(
                record,
                metadata_path=root / "job.json",
                target_id="t",
                reasons=REASONS,
                steps=(REQUIRED_ARTIFACTS,),
            )
            self.assertTrue(verified.reuse)
            self.assertEqual(dict(verified.paths), {"output": output})
            output.write_text("synthetic, changed\n", encoding="utf-8")
            rejected = verify_attempt_record(
                record, metadata_path=root / "job.json", target_id="t", reasons=REASONS
            )
        self.assertEqual(
            rejected.to_dict(),
            {"reuse": False, "code": "ARTIFACT_MISMATCH", "reason": "changed output"},
        )

    def test_unknown_step_is_a_programming_error(self) -> None:
        with self.assertRaisesRegex(ValueError, "unknown attempt-record verification step"):
            verify_attempt_record(
                {}, metadata_path=Path("/job.json"), target_id="t", reasons=REASONS,
                steps=("bogus",),
            )


if __name__ == "__main__":
    unittest.main()
