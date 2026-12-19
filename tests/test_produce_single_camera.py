from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "runtime"))
import produce_single_camera as producer


class SingleCameraContractTests(unittest.TestCase):
    def test_adobe_only_policy_blocks_cli_discovery_and_output_creation(self):
        with tempfile.TemporaryDirectory() as directory:
            job = Path(directory)
            (job / "plans").mkdir()
            (job / "plans/init_state.json").write_text('{"editor_priority":"adobe-only"}')
            with patch.object(producer, "discover") as discover:
                with self.assertRaisesRegex(ValueError, "crafting-first"):
                    producer.produce(job, job / "source.mp4")
            discover.assert_not_called()
            self.assertFalse((job / "projects").exists())

    def test_reopened_timeline_rejects_detached_audio(self):
        clip = {"clip": 6, "item": 1, "link": 5, "startFrame": 0, "endFrame": 20,
                "sourceIn": 0, "sourceOut": 20 * 10160640000}
        timeline = {"id": 4, "durationFrames": 20,
                    "video": [{"items": [clip]}], "audio": [{"items": [dict(clip, clip=7, link=8)]}]}
        with self.assertRaisesRegex(ValueError, "linked"):
            producer.verify_timeline(timeline, item=1, sequence=4, source_in=0, source_out=20,
                                     ticks_per_frame=10160640000)


@unittest.skipUnless(os.environ.get("AAE_TEST_FILMCRAFT") == "1" and shutil.which("filmcraft-cli")
                     and shutil.which("ffmpeg") and shutil.which("ffprobe"),
                     "Opt in with AAE_TEST_FILMCRAFT=1 and trusted FilmCraft CLI, FFmpeg, FFprobe on PATH")
class SingleCameraFilmCraftTests(unittest.TestCase):
    def test_editable_cut_matches_requested_source_frames_and_qc(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            job = root / "job"
            (job / "plans").mkdir(parents=True)
            (job / "plans/init_state.json").write_text('{"editor_priority":"crafting-first"}')
            source = root / "합성 소스.mp4"
            subprocess.run([
                "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=160x90:r=25:d=2",
                "-f", "lavfi", "-i", "sine=sample_rate=48000:d=2", "-c:v", "libx264", "-c:a", "aac", str(source),
            ], check=True, capture_output=True, timeout=30)
            original = source.read_bytes()
            result = subprocess.run([sys.executable, str(ROOT / "runtime/produce_single_camera.py"),
                                     "--job-root", str(job), "--source", str(source),
                                     "--start-frame", "5", "--end-frame", "40"], check=True,
                                    text=True, encoding="utf-8", capture_output=True, timeout=120)
            record = json.loads(result.stdout)
            self.assertTrue(record["ok"])
            self.assertEqual(record["status"], "TECHNICAL_DELIVERY_VERIFIED")
            self.assertEqual(record["timeline"]["durationFrames"], 35)
            self.assertEqual(record["timeline"]["sourceFrameRange"], [5, 40])
            self.assertEqual(record["creativeReview"], "NOT_RUN")
            self.assertEqual(source.read_bytes(), original)
            for artifact in record["artifacts"]:
                path = Path(artifact["path"])
                self.assertTrue(path.is_file())
                self.assertEqual(producer.sha256_file(path), artifact["sha256"])
            qc = json.loads(Path(record["qc"]).read_text(encoding="utf-8"))
            self.assertTrue(qc["summary"]["ok"])
            self.assertEqual(qc["decode"]["returncode"], 0)


if __name__ == "__main__":
    unittest.main()
