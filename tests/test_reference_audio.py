"""Exercise supplied overlapping stem recovery and repeated-placement rejection."""
from array import array
from pathlib import Path
import random
import shutil
import sys
from tempfile import TemporaryDirectory
import unittest
import wave

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))

from managed_release import sha256_file
from media_evidence import first_stream
from reconstruct_reference import audio_channel_samples, local_media
from reference_audio import infer_stem_mix


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg and FFprobe are required")
class StemMixTests(unittest.TestCase):
    def test_overlapping_stems_fit_stereo_faders_and_reject_equal_repeats(self):
        rate = 8000
        rng = random.Random(712)
        a = [(rng.randint(-11000, 11000), rng.randint(-8500, 8500)) for _ in range(9000)]
        b = [(rng.randint(-6500, 6500), rng.randint(-11000, 11000)) for _ in range(10000)]
        with TemporaryDirectory() as temp:
            folder = Path(temp).resolve()
            first, second, reference = (folder / f"{name}.wav" for name in ("first", "second", "reference"))

            def write(path, samples):
                values = array("h", (sample for row in samples for sample in row))
                if sys.byteorder != "little":
                    values.byteswap()
                with wave.open(str(path), "wb") as output:
                    output.setparams((2, 2, rate, 0, "NONE", ""))
                    output.writeframes(values.tobytes())

            write(first, a)
            write(second, b)
            offsets = (-577, 2843)
            duration = 16800
            gains = ((0.5, 0.65), (0.6, 0.45))

            def mixed(index, channel):
                return sum(round(track[index - placement][channel] * gain[channel])
                           for track, placement, gain in zip((a, b), offsets, gains)
                           if 0 <= index - placement < len(track))

            write(reference, [(mixed(index, 0), mixed(index, 1)) for index in range(duration)])
            probe = lambda path: local_media(shutil.which("ffprobe"), path)
            ffmpeg = shutil.which("ffmpeg")

            def infer(paths, samples):
                return infer_stem_mix(ffmpeg, reference, first_stream(probe(reference)[1], "audio"),
                                     paths, 3, samples / rate, rate, probe, audio_channel_samples,
                                     sha256_file)

            plan, evidence, hashes = infer([first, second], duration)
            self.assertEqual(evidence["status"], "SUPPORTED_STEM_MIX", evidence)
            self.assertEqual(set(hashes), {first, second})
            self.assertEqual([clip["source"] for clip in plan["clips"]], [3, 4])
            for index, clip in enumerate(plan["clips"]):
                self.assertEqual(clip["timelineStartSeconds"], max(0, offsets[index]) / rate)
                self.assertEqual(clip["sourceStartSeconds"], max(0, -offsets[index]) / rate)
                for db, expected in zip(clip["gainDb"], gains[index]):
                    self.assertAlmostEqual(10 ** (db / 20), expected, places=3)
            self.assertLess(max(result["heldOutRmse"] for result in evidence["channelFits"]), 1e-4)

            repeat = a + [(0, 0)] * 1000 + a
            write(reference, repeat)
            plan, evidence, _ = infer([first], len(repeat))
            self.assertIsNone(plan)
            self.assertEqual(evidence["status"], "INSUFFICIENT_STEM_EVIDENCE")
            self.assertEqual(evidence["stems"][0]["placement"][0]["reason"], "AMBIGUOUS_PLACEMENT")
