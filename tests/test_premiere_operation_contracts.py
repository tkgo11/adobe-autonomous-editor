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


class PremiereBatchClipContractTests(unittest.TestCase):
    def test_linked_clip_move_requires_inspected_a_v_ranges_and_verification(self):
        items = [
            {"mediaType": media, "trackId": index, "projectItemId": "clip", "startTicks": "0", "endTicks": "10"}
            for index, media in ((1, "video"), (2, "audio"))
        ]
        action = {"engine": "premiere", "op": "editTrackItems", "args": {
            "projectGuid": PROJECT, "sequenceGuid": SEQUENCE, "items": items, "moveBySeconds": 0.5},
            "verify": {"engine": "premiere", "op": "listTimeline", "args": {
                "projectGuid": PROJECT, "sequenceGuid": SEQUENCE},
                "assertions": [{"path": "/result/videoTracks/0/items/0/start", "op": "approx",
                                "value": 0.5, "tolerance": 0.000001}]}}
        validate_action(action, "linked move", strict=True)
        self.assertIn("editTrackItems", PREMIERE_SEQUENCE_MUTATIONS)
        self.assertNotIn("editTrackItems", PREMIERE_CLIP_MUTATIONS)

    def test_invalid_batch_ranges_and_edit_modes_are_rejected(self):
        base = {"engine": "premiere", "op": "editTrackItems", "args": {
            "projectGuid": PROJECT, "sequenceGuid": SEQUENCE, "items": [
                {"mediaType": "video", "trackId": 1, "projectItemId": "clip", "startTicks": "0", "endTicks": "10"}],
            "moveBySeconds": 1}, "verify": {"engine": "premiere", "op": "listTimeline", "args": {
                "projectGuid": PROJECT, "sequenceGuid": SEQUENCE},
                "assertions": [{"path": "/result/videoTracks/0/items/0/start", "op": "approx",
                                "value": 0.5, "tolerance": 0.000001}]}}
        for changes in ({"moveBySeconds": 0}, {"trimStartBySeconds": -1},
                        {"trimEndBySeconds": 1, "moveBySeconds": 1},
                        {"items": [{"mediaType": "audio", "trackId": 1, "projectItemId": "clip",
                                    "startTicks": "0", "endTicks": "bad"}], "moveBySeconds": 1}):
            broken = {**base, "args": {**base["args"], **changes}}
            with self.subTest(changes=changes), self.assertRaises(SystemExit):
                validate_action(broken, "invalid batch edit", strict=True)
        broken_ticks = {**base, "args": {**base["args"], "items": [
            {"mediaType": "video", "trackId": 1, "projectItemId": "clip", "startTicks": "--1", "endTicks": "10"}]}}
        with self.assertRaises(SystemExit):
            validate_action(broken_ticks, "invalid tick string", strict=True)


if __name__ == "__main__":
    unittest.main()
