from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "runtime"))
import produce_multicut as producer

TICK = 10160640000  # 25 fps


def sample_spec(**overrides):
    spec = {
        "version": 1,
        "name": "test-cut",
        "sources": [{"path": "a.mp4"}, {"path": "b.mp4"}],
        "segments": [
            {"source": 0, "startFrame": 5, "endFrame": 25},
            {"source": 1, "startFrame": 10, "endFrame": 35},
            {"source": 0, "startFrame": 30, "endFrame": 45},
        ],
        "transition": {"type": "cross_dissolve", "frames": 8},
    }
    spec.update(overrides)
    return spec


def timeline_clip(item, start, end, source_in_frame, source_out_frame):
    return {
        "clip": start + item * 100 + 1, "item": item, "link": start + item * 100,
        "startFrame": start, "endFrame": end, "durationFrames": end - start,
        "sourceIn": source_in_frame * TICK, "sourceOut": source_out_frame * TICK, "speed": 1.0,
    }


def timeline_with(segments, *, transition=None, detach=False, extra_clip=False, bad_transition=None):
    video, audio = [], []
    for index, (item, start, end, source_in, source_out) in enumerate(segments):
        v = timeline_clip(item, start, end, source_in, source_out)
        v["clip"] = 10 + index * 2
        v["link"] = 100 + index
        a = dict(v, clip=11 + index * 2)
        if detach and index == 0:
            a["link"] = 999
        video.append(v)
        audio.append(a)
    if extra_clip:
        extra = dict(video[-1], clip=77, startFrame=video[-1]["endFrame"],
                     endFrame=video[-1]["endFrame"] + 5)
        video.append(extra)
    transitions = []
    if transition is not None:
        frames, tick = transition
        for index in range(len(video) - 1):
            boundary = video[index + 1]["startFrame"] * tick
            row = {"effect": "cross_dissolve", "from": video[index]["clip"], "to": video[index + 1]["clip"],
                   "duration": frames * tick, "align": "center", "start": boundary - frames * tick // 2,
                   "reverse": False}
            transitions.append(row)
        if bad_transition:
            bad_transition(transitions)
    total = segments[-1][2]
    return {"id": 5, "durationFrames": total, "video": [{"id": 3, "items": video, "transitions": transitions}],
            "audio": [{"id": 4, "items": audio, "transitions": []}],
            "settings": {"width": 160, "height": 90, "frame_rate": {"num": 25, "den": 1}}}


class MultiCutContractTests(unittest.TestCase):
    def test_normalize_spec_accepts_multi_source_cut(self):
        normalized = producer.normalize_spec(sample_spec())
        self.assertEqual(normalized["segments"][1]["source"], 1)
        self.assertEqual(normalized["transition"], {"type": "cross_dissolve", "frames": 8})

    def test_normalize_spec_rejects_malformed_edits(self):
        cases = {
            "version": sample_spec(version=2),
            "unknown field": sample_spec(extra=True),
            "empty segments": sample_spec(segments=[]),
            "bad source index": sample_spec(segments=[{"source": 2, "startFrame": 0, "endFrame": 5}]),
            "reversed range": sample_spec(segments=[{"source": 0, "startFrame": 10, "endFrame": 10}]),
            "bool frame": sample_spec(segments=[{"source": 0, "startFrame": False, "endFrame": 5}]),
            "unknown segment key": sample_spec(segments=[{"source": 0, "startFrame": 0, "endFrame": 5, "speed": 2}]),
            "odd transition": sample_spec(transition={"type": "cross_dissolve", "frames": 7}),
            "unknown transition": sample_spec(transition={"type": "wipe", "frames": 4}),
            "transition too long": sample_spec(transition={"type": "cross_dissolve", "frames": 40}),
            "transition with one segment": sample_spec(
                segments=[{"source": 0, "startFrame": 0, "endFrame": 10}],
                transition={"type": "cross_dissolve", "frames": 4}),
        }
        for label, spec in cases.items():
            with self.subTest(label), self.assertRaises(ValueError):
                producer.normalize_spec(spec)

    def test_normalize_spec_rejects_single_cut_transition(self):
        with self.assertRaisesRegex(ValueError, "at least two"):
            producer.normalize_spec(sample_spec(
                segments=[{"source": 0, "startFrame": 0, "endFrame": 10}],
                transition={"type": "cross_dissolve", "frames": 4}))

    def test_schema_document_matches_runtime_contract(self):
        try:
            from jsonschema import Draft202012Validator
        except ImportError:
            self.skipTest("jsonschema is unavailable")
        schema = json.loads((ROOT / "schemas/edit_spec.schema.json").read_text(encoding="utf-8"))
        validator = Draft202012Validator(schema)
        self.assertEqual(list(validator.iter_errors(sample_spec())), [])
        invalid = sample_spec(segments=[{"source": 0, "startFrame": 5, "endFrame": 3}])
        # JSON Schema cannot express endFrame > startFrame; the runtime validator owns that invariant.
        self.assertEqual(list(validator.iter_errors(invalid)), [])

    def test_verify_timeline_accepts_expected_cut_and_rejects_mismatches(self):
        segments = [
            {"index": 0, "item": 1, "startFrame": 0, "durationFrames": 20, "sourceStartFrame": 5, "sourceEndFrame": 25},
            {"index": 1, "item": 2, "startFrame": 20, "durationFrames": 25, "sourceStartFrame": 10, "sourceEndFrame": 35},
            {"index": 2, "item": 1, "startFrame": 45, "durationFrames": 15, "sourceStartFrame": 30, "sourceEndFrame": 45},
        ]
        rows = [(1, 0, 20, 5, 25), (2, 20, 45, 10, 35), (1, 45, 60, 30, 45)]
        good = timeline_with(rows, transition=(8, TICK))
        summary = producer.verify_timeline(good, segments=segments, ticks_per_frame=TICK,
                                           transition={"type": "cross_dissolve", "frames": 8})
        self.assertEqual(summary["durationFrames"], 60)
        self.assertEqual(len(summary["transitions"]), 2)
        self.assertEqual(summary["segments"][2]["videoClipId"], 14)

        detached = timeline_with(rows, transition=(8, TICK), detach=True)
        with self.assertRaisesRegex(ValueError, "linked"):
            producer.verify_timeline(detached, segments=segments, ticks_per_frame=TICK,
                                     transition={"type": "cross_dissolve", "frames": 8})
        extra = timeline_with(rows, transition=(8, TICK), extra_clip=True)
        with self.assertRaisesRegex(ValueError, "clip count"):
            producer.verify_timeline(extra, segments=segments, ticks_per_frame=TICK,
                                     transition={"type": "cross_dissolve", "frames": 8})
        wrong_range = timeline_with([(1, 0, 20, 5, 25), (2, 20, 45, 11, 36), (1, 45, 60, 30, 45)],
                                    transition=(8, TICK))
        with self.assertRaisesRegex(ValueError, "source range"):
            producer.verify_timeline(wrong_range, segments=segments, ticks_per_frame=TICK,
                                     transition={"type": "cross_dissolve", "frames": 8})
        missing = timeline_with(rows, transition=None)
        with self.assertRaisesRegex(ValueError, "transition count"):
            producer.verify_timeline(missing, segments=segments, ticks_per_frame=TICK,
                                     transition={"type": "cross_dissolve", "frames": 8})
        shifted = timeline_with(rows, transition=(8, TICK),
                                bad_transition=lambda rows_: rows_[1].update(start=rows_[1]["start"] + TICK))
        with self.assertRaisesRegex(ValueError, "transition"):
            producer.verify_timeline(shifted, segments=segments, ticks_per_frame=TICK,
                                     transition={"type": "cross_dissolve", "frames": 8})

    def test_measure_source_rejects_non_whole_frame_duration(self):
        probe = {"video": {"frame_rate": {"num": 25, "den": 1}, "width": 160, "height": 90, "par": [1, 1]},
                 "audio_streams": [{"sample_rate": 48000}], "duration": TICK * 50 + 7}
        with tempfile.TemporaryDirectory() as directory:
            media = Path(directory) / "x.mp4"
            media.write_bytes(b"0" * 32)
            with mock.patch.object(producer, "source_properties", return_value=(160, 90, 25, TICK)), \
                    mock.patch.object(producer, "probe_media", return_value={
                        "ok": True, "data": {"streams": [
                            {"index": 0, "codec_type": "video"}, {"index": 1, "codec_type": "audio", "sample_rate": "48000"}]}}):
                with self.assertRaisesRegex(ValueError, "whole FilmCraft frames"):
                    producer.measure_source("/usr/bin/ffprobe", probe, media)

    def test_adobe_only_policy_blocks_before_probing_or_output(self):
        with tempfile.TemporaryDirectory() as directory:
            job = Path(directory) / "job"
            (job / "plans").mkdir(parents=True)
            (job / "plans/init_state.json").write_text('{"editor_priority":"adobe-only"}', encoding="utf-8")
            spec = Path(directory) / "spec.json"
            spec.write_text(json.dumps(sample_spec()), encoding="utf-8")
            with mock.patch.object(producer, "discover") as discover:
                with self.assertRaisesRegex(ValueError, "crafting-first"):
                    producer.produce(job, spec)
            discover.assert_not_called()
            self.assertFalse((job / "projects").exists())


@unittest.skipUnless(os.environ.get("AAE_TEST_FILMCRAFT") == "1" and shutil.which("filmcraft-cli")
                     and shutil.which("ffmpeg") and shutil.which("ffprobe"),
                     "Opt in with AAE_TEST_FILMCRAFT=1 and trusted FilmCraft CLI, FFmpeg, FFprobe on PATH")
class MultiCutFilmCraftTests(unittest.TestCase):
    def make_source(self, path: Path, color: str, frequency: int, duration: int = 2):
        subprocess.run([
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"color=c={color}:s=160x90:r=25:d={duration}",
            "-f", "lavfi", "-i", f"sine=frequency={frequency}:sample_rate=48000:duration={duration}",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(path),
        ], check=True, capture_output=True, timeout=30)

    def make_job(self, root: Path) -> Path:
        job = root / "job"
        (job / "plans").mkdir(parents=True)
        (job / "plans/init_state.json").write_text('{"editor_priority":"crafting-first"}', encoding="utf-8")
        return job

    def sample_frame_rgb(self, media: Path, frame: int):
        result = subprocess.run(
            ["ffmpeg", "-v", "error", "-i", str(media), "-vf",
             f"select='eq(n\\,{frame})',format=rgb24,crop=1:1:80:45", "-frames:v", "1", "-f", "rawvideo", "-"],
            check=True, capture_output=True, timeout=30,
        )
        return tuple(result.stdout[:3])

    def test_multi_source_cut_with_dissolves_verifies_editable_timeline_and_render(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            job = self.make_job(root)
            self.make_source(root / "a.mp4", "red", 440)
            self.make_source(root / "b.mp4", "blue", 880)
            original_a = (root / "a.mp4").read_bytes()
            original_b = (root / "b.mp4").read_bytes()
            spec_path = root / "spec.json"
            spec_path.write_text(json.dumps(sample_spec(), indent=2), encoding="utf-8")
            result = subprocess.run([
                sys.executable, str(ROOT / "runtime/produce_multicut.py"),
                "--job-root", str(job), "--spec", str(spec_path),
            ], text=True, encoding="utf-8", capture_output=True, timeout=180)
            self.assertEqual(result.returncode, 0, result.stderr[-2000:] + result.stdout[-2000:])
            record = json.loads(result.stdout)
            self.assertTrue(record["ok"], record.get("error"))
            self.assertEqual(record["status"], "TECHNICAL_DELIVERY_VERIFIED")
            self.assertEqual(record["creativeReview"], "NOT_RUN")
            self.assertEqual(record["adobeNativeProject"], "NOT_PRODUCED")
            timeline = record["timeline"]
            self.assertEqual(timeline["durationFrames"], 60)
            self.assertEqual([segment["startFrame"] for segment in timeline["segments"]], [0, 20, 45])
            self.assertEqual([(segment["sourceStartFrame"], segment["sourceEndFrame"])
                              for segment in timeline["segments"]], [(5, 25), (10, 35), (30, 45)])
            self.assertEqual([row["effect"] for row in timeline["transitions"]], ["cross_dissolve", "cross_dissolve"])
            self.assertEqual(len(timeline["transitionIds"]), 2)
            self.assertEqual((root / "a.mp4").read_bytes(), original_a)
            self.assertEqual((root / "b.mp4").read_bytes(), original_b)
            for artifact in record["artifacts"]:
                path = Path(artifact["path"])
                self.assertTrue(path.is_file(), path)
                self.assertEqual(producer.sha256_file(path), artifact["sha256"])
            qc = json.loads(Path(record["qc"]).read_text(encoding="utf-8"))
            self.assertTrue(qc["summary"]["ok"])
            self.assertEqual(qc["decode"]["returncode"], 0)
            render = Path(record["render"])
            probes = {"first_red": self.sample_frame_rgb(render, 5),
                      "second_blue": self.sample_frame_rgb(render, 30),
                      "third_red": self.sample_frame_rgb(render, 50)}
            self.assertGreater(probes["first_red"][0], 200, probes)
            self.assertGreater(probes["second_blue"][2], 200, probes)
            self.assertLess(probes["second_blue"][0], 40, probes)
            self.assertGreater(probes["third_red"][0], 200, probes)

    def test_rejects_segment_beyond_measured_source_and_mixed_formats(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            job = self.make_job(root)
            self.make_source(root / "a.mp4", "red", 440)
            self.make_source(root / "wide.mp4", "green", 660)
            subprocess.run([
                "ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=green:s=162x90:r=25:d=2",
                "-f", "lavfi", "-i", "sine=frequency=660:sample_rate=48000:duration=2",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(root / "wide.mp4"),
            ], check=True, capture_output=True, timeout=30)
            beyond = root / "beyond.json"
            beyond.write_text(json.dumps({
                "version": 1, "sources": [{"path": "a.mp4"}],
                "segments": [{"source": 0, "startFrame": 0, "endFrame": 51}],
            }), encoding="utf-8")
            record = producer.produce(job, beyond)
            self.assertFalse(record["ok"])
            self.assertEqual(record["status"], "FAILED")
            self.assertIn("beyond source", record["error"])
            mixed = root / "mixed.json"
            mixed.write_text(json.dumps({
                "version": 1, "sources": [{"path": "a.mp4"}, {"path": "wide.mp4"}],
                "segments": [{"source": 0, "startFrame": 0, "endFrame": 10}],
            }), encoding="utf-8")
            record = producer.produce(job, mixed)
            self.assertFalse(record["ok"])
            self.assertEqual(record["status"], "FAILED")
            self.assertIn("share resolution", record["error"])


if __name__ == "__main__":
    unittest.main()
