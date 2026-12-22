from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))
from reference_grade import IDENTITY, fit_shots, native_levels
from reconstruct_reference import flip_shots, mirrored


class ReferenceGradeTests(unittest.TestCase):
    def test_accepts_repeatable_color_adjustment_and_rejects_temporal_mismatch(self):
        source = [bytes(component for x in range(96) for component in (32 + 2 * x, 40 + x, 50 + x))
                  for _ in range(12)]
        reference = [bytes(round(0.8 * value + 20) if i % 3 == 0 else value for i, value in enumerate(frame))
                     for frame in source]
        grades = fit_shots(reference, source, [12])
        self.assertNotEqual(grades[1][0], IDENTITY)
        self.assertEqual(grades[1][1:], [IDENTITY, IDENTITY])
        actions, checks = native_levels("comp", "layer", grades[1])
        self.assertEqual(actions[0]["matchName"], "ADBE Pro Levels2")
        self.assertEqual([row["path"] for row in actions[1:]], [row["path"] for row in checks])
        self.assertEqual(fit_shots([reference[i] if i % 2 == 0 else source[i] for i in range(12)], source, [12]), {})

    def test_flip_requires_consistent_direction_across_the_whole_shot(self):
        frame = bytes(30 if i < 18 else 180 for i in range(36)) * 8
        alternate = bytes(pixel + 10 for pixel in mirrored(frame))
        self.assertEqual(flip_shots([alternate] * 8, [frame] * 8, [8]), [1])
        self.assertEqual(flip_shots([alternate] * 7 + [frame], [frame] * 8, [8]), [])
        self.assertEqual(mirrored(mirrored(frame)), frame)

    def test_accepts_corroborated_lift_with_clipped_highlights(self):
        frame = bytes(component for x in range(96) for component in (32 + 2 * x, 40 + x, 50 + x))
        lifted = bytes(min(255, round(0.96 * value + 53)) for value in frame)
        controls = fit_shots([lifted] * 8, [frame] * 8, [8])[1]
        self.assertAlmostEqual(controls[0][2], 53 / 255, delta=0.005)
