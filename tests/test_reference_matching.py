"""Exercise recovery of cuts below the reference RGB cut threshold."""
from collections import defaultdict
from pathlib import Path
import random
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))
from reconstruct_reference import color_bin, match_shots, match_span


def index_sources(*sources):
    indexed = defaultdict(list)
    for source, frames in enumerate(sources):
        for ordinal, frame in enumerate(frames):
            indexed[color_bin(frame)].append((ordinal, source, frames))
    return indexed


class ReferenceMatchingTests(unittest.TestCase):
    def setUp(self):
        randomizer = random.Random(42)
        frames = [bytes(randomizer.choice((112, 144)) for _ in range(288)) for _ in range(24)]
        self.left, self.right = frames[:12], frames[12:]
        self.reference = self.left[2:8] + self.right[4:10]

    def test_recovers_subthreshold_cut_with_exact_source_handles(self):
        shots = list(match_shots(self.reference, index_sources(self.left, self.right), 42, 10, [10_000]))
        self.assertEqual([(start, end, match["source"], match["startFrame"], match["endFrame"])
                          for start, end, _, match, _ in shots], [(0, 6, 0, 2, 8), (6, 12, 1, 4, 10)])
        self.assertEqual(shots[0][4], "sourceEvidence")
        self.assertLess(shots[0][2], 42)

    def test_leaves_duplicate_source_and_budget_exhaustion_unresolved(self):
        ambiguous = index_sources(self.left, self.right, self.right)
        shots = list(match_shots(self.reference, ambiguous, 42, 10, [10_000]))
        self.assertEqual([(start, end, match["state"]) for start, end, _, match, _ in shots],
                         [(0, 12, "AMBIGUOUS")])
        budget = [15]
        shots = list(match_shots(self.reference, ambiguous, 42, 10, budget))
        self.assertEqual(shots[0][3]["state"], "SEARCH_LIMIT")
        self.assertEqual(budget[0], 0)

    def test_index_preserves_a_match_with_a_two_bin_channel_shift(self):
        reference = [bytes((15, 100, 100)) * 96]
        shifted = [bytes((34, 100, 100)) * 96]
        result = match_span(reference, index_sources(shifted), 10, [100])
        self.assertEqual(result["state"], "MATCHED")
        self.assertAlmostEqual(result["meanRgbError"], 19 / 3)
