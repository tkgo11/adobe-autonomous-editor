from collections import defaultdict
from pathlib import Path
from random import Random
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))
from reconstruct_reference import candidate_frames, color_bin, distance
from reference_retime import match_retime


class ReferenceRetimeTests(unittest.TestCase):
    def test_variable_rate_path_ambiguity_and_exhaustion(self):
        rng = Random(214)
        source = [bytes(rng.randrange(256) for _ in range(12 * 8 * 3)) for _ in range(40)]
        expected = [4, 5, 6, 6, 7, 8, 10, 12, 15, 18, 20, 22]
        edited = [bytes(max(0, value - 2) for value in source[index]) for index in expected]
        indexed = defaultdict(list)
        for ordinal, frame in enumerate(source):
            indexed[color_bin(frame)].append((ordinal, 0, source))
        match = match_retime(edited, indexed, candidate_frames, distance, 8, [10_000])
        self.assertEqual(match["state"], "RETIMED")
        self.assertEqual(match["sourceFrames"], expected)
        self.assertLess(match["maxRgbError"], 2.01)
        self.assertEqual(match_retime(edited, indexed, candidate_frames, distance, 8, [1])["state"],
                         "SEARCH_LIMIT")
        self.assertEqual(match_retime(edited[::-1], indexed, candidate_frames, distance, 8, [10_000])["state"],
                         "NO_MATCH")
        for ordinal, frame in enumerate(source):
            indexed[color_bin(frame)].append((ordinal, 1, source))
        self.assertEqual(match_retime(edited, indexed, candidate_frames, distance, 8, [10_000])["state"],
                         "AMBIGUOUS")
