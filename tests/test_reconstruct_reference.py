"""Exercise source inference and comparison against decoded video and audio."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))
from reconstruct_reference import (
    analyze, audio_alignment_windows, compare, cut_spec, decoded_frame_count, fidelity_checks, local_media,
    native_audio_plan, resolve_audio_sources, timing_repair,
)
from media_evidence import first_stream


class AudioAlignmentTests(unittest.TestCase):
    def test_shared_offset_proposal_clamps_ranges_and_rejects_ambiguity(self):
        source = Path("source.mov")
        spec = {"sources": [{"path": str(source)}],
                "segments": [{"source": 0, "startFrame": 0, "endFrame": 48}]}
        window = {"state": "LOCAL_BEST", "correlation": 0.99, "candidateLagSamples": -320}
        metrics = {"video": {"rate": "24", "referenceFrames": 48}, "audio": {
            "channelLayout": {"referenceChannels": 2, "candidateChannels": 2},
            "alignmentHypotheses": {"windows": [window.copy(), window.copy()]}}}
        sources = {source: {"hasAudio": True}}
        result = timing_repair(metrics, spec, sources)
        self.assertEqual(result["audioPlan"]["clips"], [
            {"source": 0, "sourceStartSeconds": 0, "timelineStartSeconds": 0.04, "durationSeconds": 1.96}])
        metrics["audio"]["alignmentHypotheses"]["windows"][1]["state"] = "AMBIGUOUS"
        self.assertIsNone(timing_repair(metrics, spec, sources))

    def test_separate_audio_assets_resolve_relative_to_cut_and_validate_source_indices(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            asset = root / "dialogue.wav"
            asset.write_bytes(b"fixture")
            document = {"version": 1, "sources": [{"path": "dialogue.wav"}], "clips": [
                {"source": 2, "sourceStartSeconds": 0, "timelineStartSeconds": 0, "durationSeconds": 1}]}
            self.assertEqual(resolve_audio_sources(document, root / "cut.json"), [asset.resolve()])
            self.assertEqual(native_audio_plan(document, 3, 2)[0]["source"], 2)
            with self.assertRaises(ValueError):
                native_audio_plan(document, 2, 2)
            asset.unlink()
            with self.assertRaises(ValueError):
                resolve_audio_sources(document, root / "cut.json")

    def test_explicit_audio_plan_checks_source_and_timeline_bounds(self):
        plan = {"version": 1, "clips": [{"source": 0, "sourceStartSeconds": 0,
                 "timelineStartSeconds": 1, "durationSeconds": 1, "gainDb": [-3, -6]}]}
        self.assertEqual(native_audio_plan(plan, 1, 2)[0]["gainDb"], [-3, -6])
        with self.assertRaises(ValueError):
            native_audio_plan(plan, 1, 1)
        with self.assertRaises(ValueError):
            native_audio_plan(plan, 0, 2)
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

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg is required")
    def test_stereo_channel_swap_is_reported_per_channel(self):
        ffmpeg = shutil.which("ffmpeg")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            reference = root / "stereo-reference.wav"
            swapped = root / "stereo-swapped.wav"
            pcm_reference = root / "stereo-reference.mov"
            pcm_swapped = root / "stereo-swapped.mov"
            subprocess.run([ffmpeg, "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                            "aevalsrc=0.25*sin(2*PI*440*t)|0.5*sin(2*PI*880*t):s=48000:d=1",
                            "-c:a", "pcm_s16le", str(reference)], check=True, capture_output=True, timeout=30)
            subprocess.run([ffmpeg, "-nostdin", "-v", "error", "-i", str(reference), "-af",
                            "pan=stereo|c0=c1|c1=c0", "-c:a", "pcm_s16le", str(swapped)],
                           check=True, capture_output=True, timeout=30)
            subprocess.run([ffmpeg, "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                            "color=black:s=64x64:r=24:d=1", "-i", str(reference), "-map", "0:v:0", "-map", "1:a:0",
                            "-c:v", "mpeg4", "-c:a", "pcm_s16le", str(pcm_reference)],
                           check=True, capture_output=True, timeout=30)
            subprocess.run([ffmpeg, "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                            "color=black:s=64x64:r=24:d=1", "-i", str(swapped), "-map", "0:v:0", "-map", "1:a:0",
                            "-c:v", "mpeg4", "-c:a", "pcm_s16le", str(pcm_swapped)],
                           check=True, capture_output=True, timeout=30)
            report = compare(shutil.which("ffmpeg"), shutil.which("ffprobe"), pcm_reference, pcm_swapped)
            channels = report["audio"]["channelLayout"]["perChannel"]
            self.assertEqual(report["audio"]["channelLayout"]["referenceChannels"], 2)
            self.assertEqual(report["audio"]["channelLayout"]["candidateChannels"], 2)
            self.assertEqual(len(channels), 2)
            self.assertGreater(channels[0]["overlapRmseFullScale"], 0.05)
            self.assertGreater(channels[1]["overlapRmseFullScale"], 0.05)


FFMPEG, FFPROBE = shutil.which("ffmpeg"), shutil.which("ffprobe")


@unittest.skipUnless(FFMPEG and FFPROBE, "FFmpeg and FFprobe are required")
class ReferenceTests(unittest.TestCase):
    def test_two_shots_comparison_and_missing_asset(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            red, blue, reference = (root / name for name in ("red.mp4", "blue.mp4", "reference.mov"))
            broken_reference = root / "reference-untrimmed.mp4"

            def ffmpeg(*args):
                subprocess.run([FFMPEG, "-v", "error", "-nostdin", *args], check=True, capture_output=True, timeout=30)

            for path, color, tone in ((red, "red", 440), (blue, "blue", 880)):
                ffmpeg("-f", "lavfi", "-i", f"color={color}:s=128x72:r=24:d=1", "-f", "lavfi", "-i",
                       f"sine=f={tone}:r=48000:d=1", "-c:v", "mpeg4", "-c:a", "aac", str(path))
            ffmpeg("-i", str(red), "-i", str(blue), "-filter_complex",
                   "[0:a]atrim=end_sample=48000,asetpts=N/SR/TB[a0];"
                   "[1:a]atrim=end_sample=48000,asetpts=N/SR/TB[a1];"
                   "[0:v][a0][1:v][a1]concat=n=2:v=1:a=1[v][a]",
                   "-map", "[v]", "-map", "[a]", "-c:v", "mpeg4", "-c:a", "pcm_s16le", str(reference))
            ffmpeg("-i", str(red), "-i", str(blue), "-filter_complex", "concat=n=2:v=1:a=1[v][a]",
                   "-map", "[v]", "-map", "[a]", "-c:v", "mpeg4", "-c:a", "aac", str(broken_reference))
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
            _, metadata = local_media(FFPROBE, blue)
            self.assertEqual(decoded_frame_count(FFPROBE, blue, first_stream(metadata, "video")), 24)
            self.assertFalse(fidelity_checks(wrong, 255, 2)["videoPassed"])
            self.assertFalse(fidelity_checks(wrong, 255, 2)["audioPassed"])
            self.assertEqual((wrong["video"]["referenceFrames"], wrong["video"]["candidateFrames"]), (48, 24))
            self.assertGreater(wrong["video"]["overlapMeanRgbError"], 100)
            self.assertGreater(wrong["audio"]["overlapRmseFullScale"], 0.05)
            shifted = compare(FFMPEG, FFPROBE, broken_reference, reference)
            self.assertGreater(shifted["audio"]["overlapRmseFullScale"], 0.05)
