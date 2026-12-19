"""Offline regression tests for source, analysis, subtitle and QC evidence."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "runtime"), str(ROOT / "scripts")]

import qc
import source_inventory
import transcribe


class MediaEvidenceTests(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name)

    def run_tool(self, script, *args):
        return subprocess.run(
            [sys.executable, str(ROOT / script), *map(str, args)],
            capture_output=True, text=True, timeout=45,
        )

    def test_qc_rejects_unknown_spec_and_measures_rational_display_aspect(self):
        path = self.root / "delivery.json"
        path.write_text(json.dumps({"unsupportedCriterion": True}), encoding="utf-8")
        with self.assertRaisesRegex(SystemExit, "unsupportedCriterion"):
            qc.load_spec(path)
        path.write_text(json.dumps({"aspectRatio": "16:9"}), encoding="utf-8")
        spec = qc.load_spec(path)
        video = {"codec_type": "video", "index": 0, "width": 720, "height": 576, "sample_aspect_ratio": "64:45"}
        evidence = {"data": {"streams": [video]}}
        measure = lambda: next(row for row in qc.spec_checks(evidence, spec) if row["name"] == "display_aspect_ratio")
        self.assertEqual(measure()["state"], "PASS")
        video["side_data_list"] = [{"side_data_type": "Display Matrix", "rotation": "-90"}]
        rotated = measure()
        self.assertEqual(rotated["actual"], "9/16")
        self.assertEqual(rotated["state"], "FAIL")
        video["side_data_list"][0]["rotation"] = 12.5
        self.assertEqual(measure()["state"], "NOT_MEASURED")
        del video["side_data_list"]
        video["sample_aspect_ratio"] = "1:1"
        self.assertEqual(measure()["state"], "FAIL")
        del video["sample_aspect_ratio"]
        self.assertEqual(measure()["state"], "NOT_MEASURED")

    def test_qc_checks_pq_color_tags_and_fails_closed_for_missing_values(self):
        path = self.root / "hdr.json"
        path.write_text(json.dumps({
            "pixelFormat": "yuv420p10le", "colorPrimaries": "bt2020",
            "colorTransfer": "smpte2084", "colorSpace": "bt2020nc",
        }), encoding="utf-8")
        spec = qc.load_spec(path)
        video = {"codec_type": "video", "index": 0, "pix_fmt": "yuv420p10le",
                 "color_primaries": "bt2020", "color_transfer": "smpte2084", "color_space": "bt2020nc"}
        def states():
            return {row["name"]: row["state"] for row in qc.spec_checks({"data": {"streams": [video]}}, spec)}
        self.assertEqual(states(), {
            "video_stream_present": "PASS", "pixel_format": "PASS", "color_primaries": "PASS",
            "color_transfer": "PASS", "color_space": "PASS",
        })
        video["color_transfer"] = "arib-std-b67"
        self.assertEqual(states()["color_transfer"], "FAIL")
        video["color_transfer"] = "unknown"
        self.assertEqual(states()["color_transfer"], "NOT_MEASURED")
        del video["color_primaries"]
        self.assertEqual(states()["color_primaries"], "NOT_MEASURED")

    def create_wave(self):
        target = self.root / "silent.wav"
        with wave.open(str(target), "wb") as sound:
            sound.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
            sound.writeframes(b"\0" * 16000)
        return target

    def create_video(self):
        target = self.root / "video.mp4"
        subprocess.run([
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i",
            "testsrc2=s=64x64:r=20:d=1", "-c:v", "mpeg4", str(target),
        ], capture_output=True, check=True, timeout=30)
        return target

    def test_fingerprint_detects_edit_between_head_and_tail(self):
        path = self.root / "footage.mov"
        path.write_bytes(b"a" * 1024)
        old = source_inventory.fingerprint(path, chunk=64)
        with path.open("r+b") as footage:
            footage.seek(512)
            footage.write(b"b")
        self.assertNotEqual(source_inventory.fingerprint(path, chunk=64), old)

    def test_inventory_does_not_follow_external_file_link(self):
        root = self.root / "sources"
        root.mkdir()
        external = self.root / "private.mov"
        external.write_bytes(b"private")
        try:
            (root / "linked.mov").symlink_to(external)
        except OSError as exc:
            self.skipTest(f"symlink unavailable: {exc}")
        self.assertEqual(list(source_inventory.iter_files(root)), [])

    @unittest.skipUnless(shutil.which("ffprobe") and shutil.which("ffmpeg"), "FFmpeg required")
    def test_missing_media_exits_analysis_without_success_report(self):
        result = self.run_tool("runtime/analyze_media.py", self.root / "absent.mov",
                               "--out", self.root / "analysis.json")
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertFalse((self.root / "analysis.json").exists())

    @unittest.skipUnless(shutil.which("ffprobe") and shutil.which("ffmpeg"), "FFmpeg required")
    def test_audio_only_analysis_measures_audio_and_marks_video_inapplicable(self):
        out = self.root / "analysis.json"
        result = self.run_tool("runtime/analyze_media.py", self.create_wave(), "--out", out)
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(out.read_text())
        self.assertEqual(payload["measurements"]["scenes"]["state"], "NOT_APPLICABLE")
        self.assertEqual(payload["measurements"]["loudness"]["state"], "PASS")

    @unittest.skipUnless(shutil.which("ffprobe") and shutil.which("ffmpeg"), "FFmpeg required")
    def test_review_rejects_audio_only_visual_packet_and_omits_missing_images(self):
        result = self.run_tool("runtime/review_packet.py", self.create_wave(),
                               "--out-dir", self.root, "--frames", 2)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        payload = json.loads((self.root / "review-packet.json").read_text())
        self.assertFalse(payload["ok"])
        self.assertIsNone(payload["contact_sheet"])
        self.assertFalse(any(frame["path"] for frame in payload["frames"]))

    @unittest.skipUnless(shutil.which("ffprobe") and shutil.which("ffmpeg"), "FFmpeg required")
    def test_review_enumerates_verifiable_video_only_artifacts(self):
        result = self.run_tool("runtime/review_packet.py", self.create_video(),
                               "--out-dir", self.root, "--frames", 3)
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads((self.root / "review-packet.json").read_text())
        self.assertTrue(payload["ok"])
        self.assertEqual(len(payload["frames"]), 3)
        self.assertEqual(payload["waveform_state"], "NOT_APPLICABLE")
        self.assertIsNone(payload["waveform"])
        for name in [payload["contact_sheet"], *(frame["path"] for frame in payload["frames"])]:
            artifact = Path(name)
            self.assertGreater(artifact.stat().st_size, 0)
            probe = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                                    "-show_entries", "stream=width", "-of", "csv=p=0", name],
                                   capture_output=True, text=True, check=True)
            self.assertGreater(int(probe.stdout.strip()), 0)

    @unittest.skipUnless(shutil.which("ffprobe"), "ffprobe required")
    def test_inventory_marks_corrupt_media_unready(self):
        corrupt = self.root / "corrupt.mp4"
        corrupt.write_bytes(b"invalid media payload")
        report = self.root / "inventory.json"
        result = self.run_tool("runtime/source_inventory.py", corrupt, "--out", report)
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(report.read_text())
        self.assertFalse(data["summary"]["ok"])
        self.assertTrue(data["sources"][0]["exists"])
        self.assertEqual(data["sources"][0]["validation_state"], "FAIL")

    @unittest.skipUnless(shutil.which("ffprobe") and shutil.which("ffmpeg"), "FFmpeg required")
    def test_qc_does_not_accept_audio_requirements_on_video_only_file(self):
        spec = self.root / "spec.json"
        spec.write_text(json.dumps({"sampleRate": 48000, "targetLufs": -14, "maxTruePeakDbfs": -1}))
        out = self.root / "qc.json"
        result = self.run_tool("scripts/qc.py", self.create_video(), "--spec", spec, "--out", out)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        payload = json.loads(out.read_text())
        self.assertFalse(payload["summary"]["ok"])
        checks = {check["name"]: check["state"] for check in payload["checks"]}
        self.assertEqual(checks["audio_stream_present"], "FAIL")
        self.assertEqual(checks["integrated_loudness"], "NOT_MEASURED")
        self.assertEqual(checks["true_peak"], "NOT_MEASURED")

    @unittest.skipUnless(shutil.which("ffprobe") and shutil.which("ffmpeg"), "FFmpeg required")
    def test_qc_does_not_accept_missing_loudness_on_existing_audio(self):
        spec = self.root / "spec.json"
        spec.write_text(json.dumps({"videoRequired": False, "audioRequired": True, "targetLufs": -14}))
        out = self.root / "qc.json"
        media = self.create_wave()
        with patch.object(sys, "argv", ["qc.py", str(media), "--spec", str(spec), "--out", str(out)]), \
             patch.object(qc, "parse_loudness", return_value=(None, None)):
            self.assertEqual(qc.main(), 2)
        payload = json.loads(out.read_text())
        loudness = next(check for check in payload["checks"] if check["name"] == "integrated_loudness")
        self.assertEqual(loudness["state"], "NOT_MEASURED")

    def test_transcript_refuses_invalid_cues_before_writing(self):
        srt, vtt = self.root / "transcript.srt", self.root / "transcript.vtt"
        invalid = [
            {"start": 2, "end": 1, "text": "안녕하세요"},
            {"start": -1, "end": 1, "text": "안녕하세요"},
            {"start": 1, "end": 1.0001, "text": "안녕하세요"},
            {"start": 0, "end": 1, "text": "안녕\n\n하세요"},
        ]
        for cue in invalid:
            with self.subTest(cue=cue), self.assertRaises(ValueError):
                transcribe.write_subs([cue], srt, vtt)
        self.assertFalse(srt.exists())
        self.assertFalse(vtt.exists())

    def test_transcript_preserves_valid_korean_cue(self):
        srt, vtt = self.root / "transcript.srt", self.root / "transcript.vtt"
        transcribe.write_subs([{"start": 0, "end": 1.5, "text": "안녕하세요"}], srt, vtt)
        self.assertIn("00:00:00,000 --> 00:00:01,500\n안녕하세요", srt.read_text(encoding="utf-8"))
        self.assertIn("00:00:00.000 --> 00:00:01.500\n안녕하세요", vtt.read_text(encoding="utf-8"))

    @unittest.skipUnless(shutil.which("ffprobe") and shutil.which("ffmpeg"), "FFmpeg required")
    def test_required_captions_are_not_silently_ignored(self):
        spec = self.root / "spec.json"
        spec.write_text(json.dumps({"captionsRequired": True}))
        out = self.root / "qc.json"
        result = self.run_tool("scripts/qc.py", self.create_video(), "--spec", spec, "--out", out)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("caption_file", json.loads(out.read_text())["summary"]["failed_checks"])

    @unittest.skipUnless(shutil.which("ffprobe") and shutil.which("ffmpeg"), "FFmpeg required")
    def test_qc_checks_korean_caption_reading_speed_and_media_range(self):
        specs = {
            "good": ("00:00.000 --> 00:00.800", True),
            "fast": ("00:00.000 --> 00:00.100", False),
            "too_long": ("00:00.000 --> 00:01.200", False),
        }
        media = self.create_video()
        spec = self.root / "spec.json"
        spec.write_text(json.dumps({"captionsRequired": True, "maxCaptionCharactersPerSecond": 15}))
        out = self.root / "qc.json"
        for name, (timing, success) in specs.items():
            captions = self.root / f"{name}.vtt"
            captions.write_text(f"WEBVTT\n\n{timing}\n안녕하세요\n\n", encoding="utf-8")
            with self.subTest(name=name):
                result = self.run_tool("scripts/qc.py", media, "--spec", spec, "--out", out, "--captions", captions)
                self.assertEqual(result.returncode, 0 if success else 2, result.stdout + result.stderr)
                checks = {check["name"]: check["state"] for check in json.loads(out.read_text())["checks"]}
                self.assertEqual(checks["caption_reading_speed"], "FAIL" if name == "fast" else "PASS")
                self.assertEqual(checks["caption_media_range"], "FAIL" if name == "too_long" else "PASS")


if __name__ == "__main__":
    unittest.main()
