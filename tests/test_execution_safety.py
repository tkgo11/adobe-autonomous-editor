"""Exercise the execution CLI against disposable local job state."""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
from unittest.mock import patch
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "runtime"))
import execute_plan


class ExecutionSafetyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.job = Path(self.temp.name)
        for name in ("analysis", "runtime", "plans"):
            (self.job / name).mkdir()
        (self.job / "analysis/environment.json").write_text("{}", encoding="utf-8")
        (self.job / "runtime/bridge-secret.txt").write_text("fixture", encoding="utf-8")
        (self.job / "plans/init_state.json").write_text('{"editor_priority":"crafting-first"}', encoding="utf-8")
        self.plan_path = self.job / "plans/fixture.json"
        self.artifact = self.job / "events.txt"

    def command(self, actions, skill=ROOT, *, allow_shell=True):
        self.plan_path.write_text(json.dumps({"actions": actions}), encoding="utf-8")
        command = [sys.executable, str(ROOT / "runtime/execute_plan.py"), str(self.plan_path),
                   "--job-root", str(self.job), "--skill-root", str(skill)]
        return command + (["--allow-shell"] if allow_shell else [])

    def run_plan(self, actions, skill=ROOT):
        return subprocess.run(self.command(actions, skill), capture_output=True, text=True, timeout=25)

    def writer(self, value, *, extra="", **options):
        return {
            "engine": "shell",
            "argv": [
                sys.executable, "-c",
                "from pathlib import Path; import sys; "
                "p=Path(sys.argv[1]); p.write_text((p.read_text() if p.exists() else '')+sys.argv[2]); "
                + extra,
                str(self.artifact), value,
            ],
            **options,
        }

    def verify_size(self, size):
        return {
            "engine": "artifact",
            "path": "events.txt",
            "assertions": [{"path": "/size", "op": "eq", "value": size}],
        }

    def test_empty_production_plan_is_rejected(self):
        result = self.run_plan([])
        self.assertNotEqual(result.returncode, 0)

    def test_mutation_without_assertions_is_rejected_before_process_runs(self):
        result = self.run_plan([self.writer("primary")])
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.artifact.exists())

    def test_verification_failure_preserves_partial_effect_and_skips_fallback(self):
        result = self.run_plan([
            self.writer("primary", verify=self.verify_size(1), fallbacks=[self.writer("fallback")]),
        ])
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(self.artifact.read_text(), "primary")
        report = json.loads(result.stdout)
        self.assertEqual(report["results"][0]["result"]["outcome"], "UNKNOWN_OUTCOME")

    def test_retry_and_resume_never_repeat_a_mutation_after_failure(self):
        action = self.writer("primary", extra="raise SystemExit(9)", retries=2, retryDelay=0,
                             verify=self.verify_size(1))
        first = self.run_plan([action])
        second = self.run_plan([action])
        self.assertEqual(first.returncode, 2, first.stderr)
        self.assertEqual(second.returncode, 2, second.stderr)
        self.assertEqual(self.artifact.read_text(), "primary")

    def test_known_preflight_failure_allows_fallback_with_same_typed_acceptance(self):
        action = {
            "engine": "shell",
            "argv": [str(self.job / "missing-program")],
            "verify": self.verify_size(8),
            "fallbacks": [self.writer("fallback")],
        }
        result = self.run_plan([action])
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertEqual(self.artifact.read_text(), "fallback")
        self.assertEqual(json.loads(result.stdout)["results"][0]["result"]["selected"], "fallback[0]")

    def test_structured_crafting_fallback_has_route_specific_checkpoint(self):
        unavailable = {
            "engine": "filmcraft", "op": "sequence.create",
            "args": {"params": {"name": "Fixture"}, "checkpoint": "projects/filmcraft/edit.fcproj"},
            "verify": {**self.verify_size(7), "path": "projects/filmcraft/edit.fcproj"},
            "acceptance": self.verify_size(8),
            "fallbacks": [self.writer("fallback")],
        }
        result = self.run_plan([unavailable])
        self.assertEqual(result.returncode, 0, result.stderr)
        operation = json.loads(result.stdout)["results"][0]["result"]
        self.assertEqual(operation["selected"], "fallback[0]")
        self.assertEqual(operation["attempts"][0]["result"]["outcome"], "NOT_DISPATCHED")
        self.assertEqual(self.artifact.read_text(), "fallback")

    def test_conflicting_initialized_policy_blocks_dispatch(self):
        (self.job / "plans/capability_matrix.json").write_text(
            '{"routing":{"policy":"adobe-only"}}', encoding="utf-8",
        )
        result = self.run_plan([self.writer("primary", verify=self.verify_size(7))])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("policy records disagree", result.stderr)
        self.assertFalse(self.artifact.exists())

    def test_legacy_crafting_argv_requires_explicit_authorization(self):
        plan = {"actions": [{"engine": "filmcraft", "argv": ["commands", "--json"], "verify": self.verify_size(7)}]}
        with self.assertRaisesRegex(SystemExit, "--allow-crafting-argv"):
            execute_plan.validate_editor_policy(plan, "crafting-first")
        self.assertEqual(execute_plan.validate_editor_policy(
            plan, "crafting-first", allow_crafting_argv=True,
        ), "crafting-first")

    def test_reconciliation_recognizes_independently_absent_checkpoint(self):
        path = "projects/filmcraft/edit.fcproj"
        action = {"engine": "filmcraft", "op": "file.newSequence", "args": {"checkpoint": path}}
        checks = [
            {"engine": "artifact", "path": path},
            {"engine": "filmcraft", "op": "sequence.inspect", "args": {"project": path}},
        ]
        evidence = [
            {"ok": False, "result": {"exists": False},
             "attempts": [{"result": {"assertions": [{"ok": False}]}}]},
            {"ok": False, "outcome": "NOT_DISPATCHED"},
        ]
        self.assertTrue(execute_plan.measured_preflight_absence(self.job, action, checks, evidence))
        checks[1]["args"]["project"] = "projects/filmcraft/other.fcproj"
        self.assertFalse(execute_plan.measured_preflight_absence(self.job, action, checks, evidence))

    def test_verified_operation_is_persisted_before_later_uncertain_result(self):
        verified = self.writer("first", verify={**self.verify_size(5), "durable": False})
        failure = self.writer("second", extra="raise SystemExit(9)", verify=self.verify_size(5))
        first = self.run_plan([verified, failure])
        second = self.run_plan([verified, failure])
        self.assertEqual(first.returncode, 2, first.stderr)
        self.assertEqual(second.returncode, 2, second.stderr)
        self.assertEqual(self.artifact.read_text(), "firstsecond")
        self.assertTrue(json.loads(second.stdout)["results"][0]["resumed"])

    def test_completed_artifact_mutation_does_not_resume_with_corrupted_same_size_output(self):
        action = self.writer("one", verify=self.verify_size(3))
        completed = self.run_plan([action])
        self.assertEqual(completed.returncode, 0, completed.stderr or completed.stdout)
        self.artifact.write_text("bad", encoding="utf-8")
        resumed = self.run_plan([action])
        self.assertEqual(resumed.returncode, 2, resumed.stderr or resumed.stdout)
        self.assertEqual(self.artifact.read_text(), "bad")
        entry = json.loads(resumed.stdout)["results"][0]
        self.assertTrue(entry["resumed"])
        self.assertEqual(entry["result"]["outcome"], "STALE_EVIDENCE")

    def test_shell_requires_explicit_cli_authorization(self):
        action = self.writer("primary", verify=self.verify_size(7))
        result = subprocess.run(self.command([action], allow_shell=False), capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.artifact.exists())

    def test_adobe_only_policy_rejects_shell_even_as_an_authorized_nested_fallback(self):
        path = self.job / "plans/init_state.json"
        path.write_text('{"editor_priority":"adobe-only"}', encoding="utf-8")
        action = {"engine": "artifact", "path": "events.txt",
                  "assertions": [{"path": "/exists", "op": "eq", "value": True}],
                  "fallbacks": [self.writer("primary", verify=self.verify_size(7))]}
        result = self.run_plan([action])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Adobe-only", result.stderr)
        self.assertFalse(self.artifact.exists())

    def test_artifact_can_assert_nested_identity_counts_and_numeric_tolerance(self):
        report = self.job / "timeline.json"
        report.write_text('{"clips":[{"id":"clip-a","end":2.00001}],"enabled":true}', encoding="utf-8")
        inspection = {
            "engine": "artifact", "path": "timeline.json", "format": "json",
            "assertions": [
                {"path": "/data/clips", "op": "count", "value": 1},
                {"path": "/data/clips/0/id", "op": "eq", "value": "clip-a"},
                {"path": "/data/clips/0/end", "op": "approx", "value": 2, "tolerance": 0.0001},
            ],
        }
        observed = self.run_plan([inspection])
        self.assertEqual(observed.returncode, 0, observed.stderr or observed.stdout)
        inspection["assertions"].append({"path": "/data/enabled", "op": "eq", "value": 1})
        wrong_type = self.run_plan([inspection])
        self.assertEqual(wrong_type.returncode, 2, wrong_type.stderr or wrong_type.stdout)

    def test_changed_operation_at_reused_id_is_rejected_before_mutation(self):
        completed = self.run_plan([self.writer("first", idempotencyKey="asset-edit", verify=self.verify_size(5))])
        self.assertEqual(completed.returncode, 0, completed.stderr or completed.stdout)
        changed = self.run_plan([self.writer("second", idempotencyKey="asset-edit", verify=self.verify_size(11))])
        self.assertNotEqual(changed.returncode, 0)
        self.assertEqual(self.artifact.read_text(), "first")

    def test_incompatible_fallback_must_pass_original_acceptance(self):
        action = {
            "engine": "shell",
            "argv": [str(self.job / "missing-program")],
            "verify": self.verify_size(1),
            "fallbacks": [self.writer("fallback", verify=self.verify_size(8))],
        }
        result = self.run_plan([action])
        self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
        self.assertEqual(self.artifact.read_text(), "fallback")

    @unittest.skipUnless(os.name == "posix", "uses SIGKILL to interrupt the executor")
    def test_forced_termination_reconciles_only_from_observed_postcondition(self):
        action = self.writer(
            "one", extra="import os, signal; os.kill(os.getppid(), signal.SIGKILL)",
            verify=self.verify_size(3), reconcileOnResume=True,
        )
        crashed = self.run_plan([action])
        self.assertEqual(crashed.returncode, -signal.SIGKILL, crashed.stderr or crashed.stdout)
        resumed = self.run_plan([action])
        self.assertEqual(resumed.returncode, 0, resumed.stderr or resumed.stdout)
        self.assertEqual(self.artifact.read_text(), "one")
        self.assertEqual(json.loads(resumed.stdout)["results"][0]["result"]["selected"], "reconciled")

    def test_process_lock_blocks_a_second_writer_in_same_job(self):
        action = self.writer("one", extra="import time; time.sleep(3)", verify=self.verify_size(3))
        with subprocess.Popen(self.command([action]), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as worker:
            try:
                deadline = time.monotonic() + 5
                while not self.artifact.exists() and worker.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue(self.artifact.exists(), "first writer did not start")
                blocked = self.run_plan([action])
                self.assertNotEqual(blocked.returncode, 0)
                self.assertIn("execution lock", blocked.stderr)
            finally:
                stdout, stderr = worker.communicate(timeout=10)
        self.assertEqual(worker.returncode, 0, stderr or stdout)
        self.assertEqual(self.artifact.read_text(), "one")

    def test_plan_status_distinguishes_verification_from_final_production_completion(self):
        result = self.run_plan([self.writer("one", verify=self.verify_size(3))])
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        report = json.loads(result.stdout)
        self.assertEqual(report["status"], "PLAN_VERIFIED")
        self.assertEqual([event["status"] for event in report["phaseHistory"]],
                         ["EXECUTING", "VERIFYING", "PLAN_VERIFIED"])

    def test_successful_engine_exit_cannot_reuse_an_old_analysis_report(self):
        fixture = self.job / "fixture"
        (fixture / "runtime").mkdir(parents=True)
        (fixture / "runtime/analyze_media.py").write_text("raise SystemExit(0)", encoding="utf-8")
        old = self.job / "analysis/source.analysis.json"
        old.write_text('{"ok":true}', encoding="utf-8")
        source = self.job / "source.mp4"
        source.write_bytes(b"placeholder media for a fake evidence producer")
        result = self.run_plan([{"engine": "analysis", "media": str(source)}], fixture)
        self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
        self.assertIn("fresh", result.stdout)

    def test_changed_source_is_detected_without_replaying_an_evidence_engine(self):
        fixture = self.job / "fixture"
        (fixture / "runtime").mkdir(parents=True)
        (fixture / "runtime/analyze_media.py").write_text(
            "import sys; from pathlib import Path; Path(sys.argv[3]).write_text('{\"ok\":true}')",
            encoding="utf-8",
        )
        media = self.job / "source.mp4"
        media.write_bytes(b"original")
        actions = [{"engine": "analysis", "media": str(media)}]
        initial = self.run_plan(actions, fixture)
        self.assertEqual(initial.returncode, 0, initial.stderr or initial.stdout)
        media.write_bytes(b"modified")
        resumed = self.run_plan(actions, fixture)
        self.assertEqual(resumed.returncode, 2, resumed.stderr or resumed.stdout)
        report = json.loads(resumed.stdout)
        self.assertEqual(report["results"][0]["result"]["outcome"], "STALE_EVIDENCE")

    def test_report_cannot_replace_a_probe_target_in_logs(self):
        metadata = self.job / "logs/manifest.json"
        metadata.parent.mkdir()
        metadata.write_text('{"keep": true}', encoding="utf-8")
        command = self.command([{
            "engine": "artifact", "path": str(metadata),
            "assertions": [{"path": "/exists", "op": "eq", "value": True}],
        }])
        plan = json.loads(self.plan_path.read_text())
        self.plan_path.write_text(json.dumps({**plan, "report": str(metadata)}))
        result = subprocess.run(command, text=True, capture_output=True, timeout=10)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(json.loads(metadata.read_text()), {"keep": True})

    def test_premiere_sequence_export_rejects_unrelated_postcondition_before_dispatch(self):
        executor = execute_plan.Executor(self.job, ROOT, "ws://127.0.0.1:8766")
        action = {"engine": "premiere", "op": "exportSequence", "args": {"outputFile": str(self.job / "movie.mov")},
                  "verify": {"engine": "premiere", "op": "ping",
                             "assertions": [{"path": "/result/pong", "op": "eq", "value": True}]}}
        with patch.object(executor, "primitive") as run:
            result = executor.execute_action(action)
        self.assertEqual(result["outcome"], "NOT_DISPATCHED")
        run.assert_not_called()

    def test_timeline_duplicate_and_removal_contracts_accept_stable_identities(self):
        selector = {"trackId": 7, "projectItemId": "fixture", "startTicks": "1000"}
        evidence = {"engine": "premiere", "op": "listTimeline",
                    "assertions": [{"path": "/result/videoTracks/0/items", "op": "count", "value": 2}]}
        target = {"projectGuid": "project", "sequenceGuid": "sequence"}
        actions = [
            {"engine": "premiere", "op": "duplicateTrackItem", "verify": evidence,
             "args": {**target, "timeOffsetSeconds": 3, "itemSelector": selector}},
            {"engine": "premiere", "op": "removeTrackItems", "verify": evidence,
             "args": {**target, "items": [{**selector, "mediaType": "video"}]}},
        ]
        execute_plan.validate_plan({"actions": actions}, strict=True)
        actions[1]["args"]["items"][0]["startTicks"] = "unmeasured"
        with self.assertRaisesRegex(SystemExit, "integer string"):
            execute_plan.validate_plan({"actions": actions}, strict=True)

    def test_report_cannot_replace_an_existing_native_project(self):
        project = self.job / "analysis/sentinel.aep"
        project.write_bytes(b"native project")
        command = self.command([self.writer("edit", verify=self.verify_size(4))])
        plan = json.loads(self.plan_path.read_text())
        self.plan_path.write_text(json.dumps({**plan, "report": str(project)}))
        result = subprocess.run(command, text=True, capture_output=True, timeout=10)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(project.read_bytes(), b"native project")
        self.assertFalse(self.artifact.exists())

    def test_fallback_ignores_host_paths_and_bridge_package_from_job_configuration(self):
        executor = execute_plan.Executor(self.job, ROOT, "ws://127.0.0.1:8766")
        executor.env = {"tools": {"premiere": "untrusted-host", "upia": "untrusted-installer"}}
        job_package = self.job / "runtime/com.autonomous-editor.bridge.ccx"
        job_package.write_text("untrusted package", encoding="utf-8")
        invoked = []

        def installer(argv, **kwargs):
            invoked.append(argv[0])
            with zipfile.ZipFile(argv[-1]) as archive:
                self.assertIn("manifest.json", archive.namelist())
                self.assertIn("fixture", archive.read("runtime-config.js").decode("utf-8"))
            return subprocess.CompletedProcess(argv, 0, "", "")

        with patch.object(execute_plan, "find_adobe_tool", return_value="discovered-host"), \
                patch.object(execute_plan, "find_upia", return_value="discovered-installer"), \
                patch.object(execute_plan, "upia_install_command", side_effect=lambda tool, path: [tool, path]), \
                patch.object(execute_plan.subprocess, "run", side_effect=installer), \
                patch.object(execute_plan, "start_broker"), \
                patch.object(execute_plan, "launch_application", side_effect=RuntimeError("stop fixture")) as launch:
            result = executor.activate_premiere_fallback()
        self.assertEqual(invoked, ["discovered-installer"])
        launch.assert_called_once_with("discovered-host")
        self.assertFalse(result["ok"])
        self.assertEqual(job_package.read_text(encoding="utf-8"), "untrusted package")

    def test_operation_arguments_are_validated_recursively_before_execution(self):
        for action in (
            {"engine": "premiere"},
            {"engine": "premiere", "op": "constructor"},
            {"engine": "premiere", "op": "setPlayhead", "args": {}},
            {"engine": "after_effects", "actions": []},
            {"engine": "desktop", "steps": []},
            {"engine": "qc", "media": None},
            {"engine": "premiere", "op": "ping", "fallbacks": [{"engine": "review"}]},
        ):
            with self.subTest(action=action):
                result = self.run_plan([self.writer("primary", verify=self.verify_size(7)), action])
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(self.artifact.exists())


class WorkflowRoutingTests(unittest.TestCase):
    def test_routes_korean_vertical_edit_and_caption_overlay(self):
        result = subprocess.run(
            [sys.executable, str(ROOT / "scripts/route_workflow.py"), "쇼츠 영상으로 편집하고 한글 자막을 넣어 주세요"],
            capture_output=True, text=True, check=True,
        )
        self.assertEqual(json.loads(result.stdout)["primary"], "short-form-vertical")
        self.assertIn("captions-localization", json.loads(result.stdout)["overlays"])

    def test_routes_spanish_screen_recording_and_caption_overlay(self):
        result = subprocess.run(
            [sys.executable, str(ROOT / "scripts/route_workflow.py"), "Grabación de pantalla con subtítulos"],
            capture_output=True, text=True, check=True,
        )
        self.assertEqual(json.loads(result.stdout)["primary"], "tutorial-screencast")
        self.assertIn("captions-localization", json.loads(result.stdout)["overlays"])


if __name__ == "__main__":
    unittest.main()
