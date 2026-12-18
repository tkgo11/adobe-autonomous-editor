from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "runtime"))
from operation_contracts import (
    PREMIERE_CLIP_MUTATIONS,
    PREMIERE_READS,
    PREMIERE_SEQUENCE_MUTATIONS,
    validate_action,
)

PROJECT = "project-a"
SEQUENCE = "sequence-a"


def caption_verify(operation, field, value):
    return {
        "engine": "premiere", "op": operation,
        "args": {"projectGuid": PROJECT, "sequenceGuid": SEQUENCE},
        "assertions": [{"path": "/result/tracks/0/" + field, "op": "eq", "value": value}],
    }


class PremiereCaptionEncoderContractTests(unittest.TestCase):
    def test_new_read_operations_are_allowed_without_mutation_fields(self):
        self.assertTrue({"listCaptionTracks", "encoderStatus"} <= PREMIERE_READS)
        validate_action({"engine": "premiere", "op": "encoderStatus", "args": {}}, "read", strict=True)
        validate_action({"engine": "premiere", "op": "listCaptionTracks",
                         "args": {"projectGuid": PROJECT, "sequenceGuid": SEQUENCE}},
                       "read", strict=True)

    def test_caption_mutations_require_scope_fields_and_typed_verification(self):
        for operation in ("setCaptionTrackMute", "renameCaptionTrack", "launchEncoder", "startEncoderBatch"):
            with self.subTest(operation):
                self.assertIn(operation, PREMIERE_SEQUENCE_MUTATIONS)
        mute = {
            "engine": "premiere", "op": "setCaptionTrackMute",
            "args": {"projectGuid": PROJECT, "sequenceGuid": SEQUENCE, "trackIndex": 0, "muted": True},
            "verify": caption_verify("listCaptionTracks", "muted", True),
        }
        validate_action(mute, "mute", strict=True)
        rename = {
            "engine": "premiere", "op": "renameCaptionTrack",
            "args": {"projectGuid": PROJECT, "sequenceGuid": SEQUENCE, "trackIndex": 0, "name": "한국어 자막"},
            "verify": caption_verify("listCaptionTracks", "name", "한국어 자막"),
        }
        validate_action(rename, "rename", strict=True)

    def test_encoder_operations_require_target_scope_and_postcondition(self):
        for operation in ("launchEncoder", "startEncoderBatch"):
            action = {
                "engine": "premiere", "op": operation,
                "args": {"projectGuid": PROJECT, "sequenceGuid": SEQUENCE},
                "verify": {
                    "engine": "premiere", "op": "encoderStatus", "args": {},
                    "assertions": [{"path": "/result/available", "op": "eq", "value": True}],
                },
            }
            validate_action(action, operation, strict=True)
            action["args"] = {"projectGuid": PROJECT}
            with self.subTest(operation), self.assertRaises(SystemExit):
                validate_action(action, operation, strict=True)

    def test_invalid_caption_fields_are_rejected_before_execution(self):
        base = {"engine": "premiere", "op": "setCaptionTrackMute",
                "args": {"projectGuid": PROJECT, "sequenceGuid": SEQUENCE, "trackIndex": 0, "muted": True},
                "verify": caption_verify("listCaptionTracks", "muted", True)}
        for field, value in (("muted", "true"), ("trackIndex", -1), ("trackIndex", True)):
            broken = {**base, "args": {**base["args"], field: value}}
            with self.subTest(field=field, value=value), self.assertRaises(SystemExit):
                validate_action(broken, "invalid", strict=True)
        without_verify = {key: value for key, value in base.items() if key != "verify"}
        with self.assertRaises(SystemExit):
            validate_action(without_verify, "no verify", strict=True)

    def test_caption_track_mutations_are_not_clip_scoped(self):
        self.assertNotIn("setCaptionTrackMute", PREMIERE_CLIP_MUTATIONS)
        self.assertNotIn("renameCaptionTrack", PREMIERE_CLIP_MUTATIONS)


if __name__ == "__main__":
    unittest.main()
