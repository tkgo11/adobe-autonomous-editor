from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))
from composite_green_screen import (PROXY_HEIGHT, PROXY_WIDTH, alpha_transfer_error, composite_error,
                                   key_evidence, matte_error, matte_passes, semantic_regions)
from clean_plate_roto import derive_masks


class GreenScreenEvidenceTests(unittest.TestCase):
    def test_connected_screen_and_protected_foreground_gate(self):
        source, keyed, missing_subject, composite = bytearray(), bytearray(), bytearray(), bytearray()
        background = bytes([16, 40, 208, 255]) * (PROXY_WIDTH * PROXY_HEIGHT)
        for y in range(PROXY_HEIGHT):
            for x in range(PROXY_WIDTH):
                subject = 20 <= x < 74 and 12 <= y < 47
                green_wardrobe = 40 <= x < 48 and 20 <= y < 27
                source.extend([28, 160, 42, 255] if not subject or green_wardrobe else [138, 74, 54, 255])
                keyed.extend([138, 74, 54, 255] if subject else [0, 0, 0, 0])
                missing_subject.extend([0, 0, 0, 0])
                composite.extend([138, 74, 54, 255] if subject else [16, 40, 208, 255])

        swatch, regions = key_evidence([source])
        self.assertEqual(swatch, [28 / 255, 160 / 255, 42 / 255, 1])
        self.assertNotIn(23 * PROXY_WIDTH + 43, regions[0][0])
        self.assertTrue(matte_passes(matte_error([keyed], regions)))
        self.assertFalse(matte_passes(matte_error([missing_subject], regions)))
        self.assertFalse(matte_passes(matte_error([source], regions)))
        self.assertEqual(composite_error([composite], [background], [keyed], regions),
                         [{"background": 0.0, "foreground": 0.0}])
        self.assertEqual(composite_error([background], [background], [keyed], regions)[0]["foreground"], 1.0)

    def test_rejects_clip_without_consistent_screen(self):
        red = bytes([200, 60, 50, 255]) * (PROXY_WIDTH * PROXY_HEIGHT)
        with self.assertRaisesRegex(ValueError, "border-connected"):
            key_evidence([red])

    def test_semantic_edge_check_detects_a_binary_matte_even_with_small_global_error(self):
        model = bytes((0, 0, 0, 0)) * 94 + bytes((0, 0, 0, 128)) + bytes((0, 0, 0, 255)) * 5
        thresholded = bytes((0, 0, 0, 0)) * 95 + bytes((0, 0, 0, 255)) * 5
        regions = semantic_regions([model])
        self.assertTrue(matte_passes(matte_error([thresholded], regions)))
        self.assertEqual(alpha_transfer_error([thresholded], [model]),
                         [{"meanCodeError": 1.28, "softAlphaMeanCodeError": 128}])

    def test_clean_plate_roto_tracks_native_polygon_and_rejects_subject_loss(self):
        width, height = 44, 28
        base = bytes([40, 40, 40, 255]) * width * height

        def subject(left):
            moving = bytearray(base)
            for y in range(6, 16):
                for x in range(left, left + 9):
                    offset = (y * width + x) * 4
                    moving[offset:offset + 4] = bytes([180, 65, 80, 255])
            return moving

        masks, evidence = derive_masks([subject(8), subject(11)], [base, base], width, height, 88, 56)
        self.assertEqual(masks[0]["vertices"], [[16, 12], [34, 12], [34, 32], [16, 32]])
        self.assertEqual(masks[1]["vertices"], [[22, 12], [40, 12], [40, 32], [22, 32]])
        self.assertEqual(len(evidence[0][1]), 56)
        with self.assertRaisesRegex(ValueError, "Subject track lost"):
            derive_masks([subject(8), subject(23)], [base, base], width, height, 88, 56)
