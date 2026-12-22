"""Technical delivery acceptance exercises the real executor and FFmpeg."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.job = Path(temporary.name).resolve()
        for directory in ("analysis", "logs", "plans", "renders", "runtime"):
            (self.job / directory).mkdir()
        self.video = self.job / "renders/export.mp4"
        self.spec = self.job / "plans/spec.json"
        self.spec.write_text(json.dumps({"width": 160, "height": 90, "fps": "25/1", "audioRequired": True}))
        self.contract = self.job / "plans/delivery.json"
        self.report = self.job / "logs/execution-report.json"
        self.set_contract()
        (self.job / "analysis/environment.json").write_text("{}")
        (self.job / "runtime/bridge-secret.txt").write_text("local-test-only-bridge-token")
        (self.job / "plans/init_state.json").write_text('{"editor_priority":"crafting-first"}')

    def set_contract(self, **overrides):
        self.contract.write_text(json.dumps({
            "schemaVersion": 1,
            "deliverables": [{"media": "renders/export.mp4", "qcSpec": "plans/spec.json"}],
            "nativeProjectRequired": False,
            "creativeReviewRequired": False,
            **overrides,
        }))

    def record_real_plan(self, *additional_actions):
        if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
            self.skipTest("FFmpeg and FFprobe required")
        plan = self.job / "plans/create.json"
        process = [
            shutil.which("ffmpeg"), "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=160x90:r=25",
            "-f", "lavfi", "-i", "sine=frequency=523:sample_rate=48000", "-t", "1",
            "-c:v", "mpeg4", "-c:a", "aac", str(self.video),
        ]
        plan.write_text(json.dumps({"actions": [{
            "idempotencyKey": "synthetic-deliverable", "engine": "shell", "argv": process,
            "verify": [{"engine": "artifact", "path": str(self.video),
                        "assertions": [{"path": "/exists", "op": "eq", "value": True},
                                       {"path": "/size", "op": "gte", "value": 1}]}],
        }, *additional_actions]}))
        result = subprocess.run([
            sys.executable, str(ROOT / "runtime/execute_plan.py"), str(plan), "--job-root", str(self.job),
            "--skill-root", str(ROOT), "--allow-shell",
        ], capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertEqual(json.loads(self.report.read_text())["status"], "PLAN_VERIFIED")

    def gate(self):
        result = subprocess.run([
            sys.executable, str(ROOT / "runtime/verify_delivery.py"), str(self.contract),
            "--job-root", str(self.job),
        ], cwd=ROOT, capture_output=True, text=True, timeout=60)
        self.assertIn(result.returncode, (0, 2), result.stderr)
        self.assertTrue(result.stdout, result.stderr)
        response = json.loads(result.stdout)
        if "receipt" in response:
            receipt = Path(response["receipt"])
            self.assertTrue(receipt.is_relative_to(self.job / "qc"))
            self.assertEqual(json.loads(receipt.read_text(encoding="utf-8"))["status"], response["status"])
        return result.returncode, response

    def test_real_verified_render_produces_fresh_qc_and_unique_receipts(self):
        self.record_real_plan()
        code, accepted = self.gate()
        self.assertEqual(code, 0, accepted)
        self.assertEqual(accepted["status"], "TECHNICAL_DELIVERY_VERIFIED")
        video = accepted["deliverables"][0]
        self.assertEqual(video["media"]["sha256"], hashlib.sha256(self.video.read_bytes()).hexdigest())
        self.assertEqual(video["qcSpec"]["sha256"], hashlib.sha256(self.spec.read_bytes()).hexdigest())
        report = json.loads(Path(video["qcReport"]["path"]).read_text())
        self.assertTrue(report["decode"]["ok"])
        self.assertTrue(any(row["name"] == "audio_stream_present" and row["state"] == "PASS"
                            for row in report["checks"]))
        code, repeated = self.gate()
        self.assertEqual(code, 0)
        self.assertNotEqual(accepted["receipt"], repeated["receipt"])

    def test_unrelated_action_cannot_treat_unchanged_media_as_produced(self):
        self.record_real_plan()
        baseline = self.video.read_bytes()
        plan = self.job / "plans/inspect-existing.json"
        plan.write_text(json.dumps({"actions": [{
            "engine": "shell",
            "argv": [sys.executable, "-c", "from pathlib import Path; import sys; Path(sys.argv[1]).touch()",
                     str(self.job / "side-effect.txt")],
            "verify": {"engine": "artifact", "path": str(self.video),
                       "assertions": [{"path": "/exists", "op": "eq", "value": True}]},
        }]}), encoding="utf-8")
        result = subprocess.run([
            sys.executable, str(ROOT / "runtime/execute_plan.py"), str(plan), "--job-root", str(self.job),
            "--skill-root", str(ROOT), "--allow-shell",
        ], capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertEqual(self.video.read_bytes(), baseline)
        code, receipt = self.gate()
        self.assertEqual(code, 2, receipt)
        self.assertIn("produced", receipt["error"])

    def test_unverified_report_prefix_cannot_claim_completed_plan(self):
        self.record_real_plan()
        shortened = json.loads(self.report.read_text())
        shortened["phaseHistory"].pop()
        self.report.write_text(json.dumps(shortened))
        code, receipt = self.gate()
        self.assertEqual(code, 2, receipt)
        self.assertIn("disagrees with its journal", receipt["error"])

    def test_required_native_and_creative_claims_remain_blocked(self):
        self.record_real_plan()
        self.set_contract(nativeProjectRequired=True, creativeReviewRequired=True)
        code, report = self.gate()
        self.assertEqual(code, 2)
        self.assertEqual(report["status"], "BLOCKED")
        self.assertEqual(report["technicalStatus"], "PASS")
        self.assertEqual({row["criterion"] for row in report["pending"]}, {"native_project", "creative_review"})

    def test_media_change_invalidates_verified_execution(self):
        self.record_real_plan()
        self.video.write_bytes(b"not the verified bytes")
        code, report = self.gate()
        self.assertEqual(code, 2)
        self.assertEqual(report["status"], "BLOCKED")
        self.assertIn("changed since execution", report["error"])

    def test_unfulfilled_delivery_spec_returns_failure_and_qc_proof(self):
        self.record_real_plan()
        self.spec.write_text(json.dumps({"width": 1024, "audioRequired": True}))
        code, report = self.gate()
        self.assertEqual(code, 2)
        self.assertEqual(report["technicalStatus"], "FAIL")
        self.assertIn("width", report["deliverables"][0]["failedChecks"])

    def test_decoded_frame_grid_and_sample_count_are_enforced(self):
        self.record_real_plan()
        self.spec.write_text(json.dumps({
            "fps": "25/1", "frameCount": 25, "constantFrameGrid": True,
            "minimumBitDepth": 8, "continuousAudioClock": True,
        }))
        code, report = self.gate()
        self.assertEqual(code, 0, report)
        qc = json.loads(Path(report["deliverables"][0]["qcReport"]["path"]).read_text())
        checks = {row["name"]: row for row in qc["checks"]}
        self.assertEqual(checks["frameCount"]["actual"], 25)
        samples = checks["continuousAudioClock"]["actual"]["samplesPerChannel"]
        self.assertGreaterEqual(samples, 48000)
        self.spec.write_text(json.dumps({"audioSamplesPerChannel": samples + 1, "minimumBitDepth": 10,
                                         "alphaRequired": True, "frameCount": 26}))
        code, report = self.gate()
        self.assertEqual(code, 2, report)
        self.assertEqual(set(report["deliverables"][0]["failedChecks"]),
                         {"frameCount", "minimumBitDepth", "alphaRequired", "audioSamplesPerChannel"})

    def test_effectcraft_native_delivery_reopens_editable_layers(self):
        executable = shutil.which("effectcraft-cli")
        if not executable:
            self.skipTest("EffectCraft CLI required on PATH")
        project = self.job / "renders/editable.ecproj"
        self.record_real_plan({
            "engine": "shell",
            "argv": [executable, "run", "comp.new", json.dumps({"name": "Editable", "width": 160, "height": 90,
                                                               "frameRate": 25, "duration": 1}),
                     "layer.newSolid", json.dumps({"name": "Patch", "width": 160, "height": 90, "color": [1, 0, 0]}),
                     "--empty", "--save-as", str(project), "--json"],
            "verify": {"engine": "artifact", "path": str(project),
                       "assertions": [{"path": "/size", "op": "gte", "value": 1}]},
        })
        self.set_contract(nativeProjectRequired=True, nativeProjects=[{
            "path": "renders/editable.ecproj", "assertions": [
                {"path": "/activeComp/name", "op": "eq", "value": "Editable"},
                {"path": "/activeComp/layers/0/name", "op": "eq", "value": "Patch"},
            ],
        }])
        code, report = self.gate()
        self.assertEqual(code, 0, report)
        native = report["nativeProjects"][0]
        self.assertEqual(native["project"]["sha256"], hashlib.sha256(project.read_bytes()).hexdigest())
        self.assertEqual(native["readback"]["activeComp"]["layers"][0]["type"], "Solid")
        (self.job / "plans/init_state.json").write_text('{"editor_priority":"adobe-only"}')
        code, blocked = self.gate()
        self.assertEqual(code, 2, blocked)
        self.assertIn("crafting-first policy", blocked["error"])

    def test_missing_journal_and_path_escape_never_receive_success(self):
        self.report.write_text(json.dumps({"ok": True, "status": "PLAN_VERIFIED", "results": []}))
        code, report = self.gate()
        self.assertEqual(code, 2)
        self.assertEqual(report["status"], "BLOCKED")
        self.set_contract(deliverables=[{"media": "../other.mp4", "qcSpec": "plans/spec.json"}])
        code, report = self.gate()
        self.assertEqual(code, 2)
        self.assertEqual(report["status"], "BLOCKED")

    def test_unverified_report_cannot_claim_a_durable_media_output(self):
        self.record_real_plan()
        forged = json.loads(self.report.read_text())
        checkpoint = forged["results"][0]["result"]["durableArtifacts"][0]
        checkpoint["sha256"] = "0" * 64
        self.report.write_text(json.dumps(forged))
        code, report = self.gate()
        self.assertEqual(code, 2)
        self.assertIn("disagrees with its journal", report["error"])

    def test_required_captions_use_actual_time_range_and_record_file_hash(self):
        self.record_real_plan()
        captions = self.job / "renders/export.srt"
        captions.write_text("1\n00:00:00,000 --> 00:00:00,600\n안녕하세요\n", encoding="utf-8")
        self.set_contract(deliverables=[{"media": "renders/export.mp4", "qcSpec": "plans/spec.json",
                                        "captions": "renders/export.srt"}])
        code, accepted = self.gate()
        self.assertEqual(code, 0, accepted)
        self.assertEqual(accepted["deliverables"][0]["captions"]["sha256"],
                         hashlib.sha256(captions.read_bytes()).hexdigest())
        captions.write_text("1\n00:00:01,000 --> 00:00:05,000\nToo late\n", encoding="utf-8")
        code, rejected = self.gate()
        self.assertEqual(code, 2)
        self.assertIn("caption_media_range", rejected["deliverables"][0]["failedChecks"])

    def test_empty_deliverables_are_rejected(self):
        self.set_contract(deliverables=[])
        code, report = self.gate()
        self.assertEqual(code, 2)
        self.assertIn("at least one", report["error"])


if __name__ == "__main__":
    unittest.main()
