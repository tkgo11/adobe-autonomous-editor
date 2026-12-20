"""Exercise source inference and comparison against decoded video and audio."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))
from reconstruct_reference import analyze, audio_alignment_windows, compare, cut_spec


class AudioAlignmentTests(unittest.TestCase):
    def test_delayed_nonperiodic_audio_and_silence(self):
        import random
        generator = random.Random(42)
        original = [generator.randrange(-10000, 10000) for _ in range(8000)]
        delayed = [0] * 37 + original
        result = audio_alignment_windows(original, delayed)["windows"][0]
        self.assertEqual(result["candidateLagSamples"], 37)
        self.assertEqual(result["alignedRmseFullScale"], 0)
        self.assertEqual(result["candidateGainToReference"], 1)
        self.assertEqual(result["state"], "LOCAL_BEST")
        silence = audio_alignment_windows([0] * 8000, [0] * 8000)["windows"][0]
        self.assertEqual(silence["state"], "AMBIGUOUS")
        self.assertIsNone(silence["correlation"])


FFMPEG, FFPROBE = shutil.which("ffmpeg"), shutil.which("ffprobe")


@unittest.skipUnless(FFMPEG and FFPROBE, "FFmpeg and FFprobe are required")
class ReferenceTests(unittest.TestCase):
    def test_two_shots_comparison_and_missing_asset(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            red, blue, reference = (root / name for name in ("red.mp4", "blue.mp4", "reference.mp4"))

            def ffmpeg(*args):
                subprocess.run([FFMPEG, "-v", "error", "-nostdin", *args], check=True, capture_output=True, timeout=30)

            for path, color, tone in ((red, "red", 440), (blue, "blue", 880)):
                ffmpeg("-f", "lavfi", "-i", f"color={color}:s=128x72:r=24:d=1", "-f", "lavfi", "-i",
                       f"sine=f={tone}:r=48000:d=1", "-c:v", "mpeg4", "-c:a", "aac", str(path))
            ffmpeg("-i", str(red), "-i", str(blue), "-filter_complex", "concat=n=2:v=1:a=1[v][a]",
                   "-map", "[v]", "-map", "[a]", "-c:v", "mpeg4", "-c:a", "aac", str(reference))
            report = analyze(FFMPEG, FFPROBE, reference, [red, blue])
            self.assertEqual([(shot["startFrame"], shot["endFrame"]) for shot in report["inferred"]["shots"]],
                             [(0, 24), (24, 48)])
            self.assertEqual(cut_spec(report)["segments"], [{"source": 0, "startFrame": 0, "endFrame": 24},
                                                            {"source": 1, "startFrame": 0, "endFrame": 24}])
            self.assertTrue(all(source["hasAudio"] for source in report["observed"]["sources"]))
            deficient = analyze(FFMPEG, FFPROBE, reference, [red])
            self.assertEqual(deficient["inferred"]["shots"][1]["reshoot"]["minimumActionFrames"], 24)
            with self.assertRaises(ValueError):
                cut_spec(deficient)
            with self.assertRaises(ValueError):
                analyze(FFMPEG, FFPROBE, reference, [reference])
            wrong = compare(FFMPEG, FFPROBE, reference, blue)
            self.assertEqual((wrong["video"]["referenceFrames"], wrong["video"]["candidateFrames"]), (48, 24))
            self.assertGreater(wrong["video"]["overlapMeanRgbError"], 100)
            self.assertGreater(wrong["audio"]["overlapRmseFullScale"], 0.05)
