"""Cover substitute ranking, ambiguity and the native-cut admission gate."""
from fractions import Fraction
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))
from reconstruct_reference import cut_spec
from semantic_footage import rank_shot

try:
    import numpy as np
except ImportError:
    np = None


class SemanticFootageTests(unittest.TestCase):
    @unittest.skipIf(np is None, "NumPy is optional outside semantic matching")
    def test_rank_uses_order_and_rejects_duplicate_candidate_ranges(self):
        frames = np.eye(4, dtype=np.float32)
        wrong_order = frames[::-1]
        match = rank_shot(frames, [(0, 16, wrong_order), (1, 16, frames)], 0, 16,
                          Fraction(24), 4, 0.82, 0.03, np)
        self.assertEqual((match["state"], match["source"], match["startFrame"], match["endFrame"]),
                         ("SUBSTITUTE", 1, 0, 16))
        ambiguous = rank_shot(frames, [(1, 16, frames), (2, 16, frames)], 0, 16,
                              Fraction(24), 4, 0.82, 0.03, np)
        self.assertEqual(ambiguous["state"], "AMBIGUOUS")

    def test_cut_requires_explicit_admission(self):
        stream = {"index": 0, "avg_frame_rate": "24", "r_frame_rate": "24", "start_time": "0"}
        report = {
            "observed": {"sources": [{"path": "alternate.mov", "streams": [stream], "videoStream": 0}]},
            "analysisGrid": {"rate": "24"},
            "inferred": {"shots": [{"sourceMatch": {"state": "NO_MATCH"}, "semanticMatch": {
                "state": "SUBSTITUTE", "source": 0, "startFrame": 2, "endFrame": 16}}]},
        }
        with self.assertRaises(ValueError):
            cut_spec(report)
        self.assertEqual(cut_spec(report, allow_semantic=True)["segments"],
                         [{"source": 0, "startFrame": 2, "endFrame": 16}])
        report["inferred"]["shots"][0]["sourceMatch"]["state"] = "SEARCH_LIMIT"
        with self.assertRaises(ValueError):
            cut_spec(report, allow_semantic=True)
