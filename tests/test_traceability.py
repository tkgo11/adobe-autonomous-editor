from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROGRESS = ROOT / "docs/audit/implementation-progress.json"
REGISTRY = ROOT / "docs/audit/capability-registry.json"
STATUSES = {
    "NOT_IMPLEMENTED", "IMPLEMENTED_AND_OFFLINE_VERIFIED",
    "IMPLEMENTED_BUT_HOST_PENDING", "BLOCKED_BY_EXTERNAL_REQUIREMENT",
}


class TraceabilityIntegrityTests(unittest.TestCase):
    def load(self, path):
        return json.loads(path.read_text(encoding="utf-8"))

    def test_requirement_progress_ids_statuses_and_evidence_paths(self):
        progress = self.load(PROGRESS)
        self.assertEqual(progress["schema_version"], 1)
        self.assertEqual(progress["status"], "PARTIALLY_IMPLEMENTED_WITH_EXTERNAL_BLOCKERS")
        self.assertRegex(progress["baseline"], r"^[0-9a-f]{40}$")
        rows = progress["requirements"]
        ids = [row["id"] for row in rows]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertGreaterEqual(len(ids), 94)
        for row in rows:
            self.assertRegex(row["id"], r"^[A-Z]+-\d{3}$")
            self.assertTrue(row["name"].strip())
            self.assertIn(row["status"], STATUSES)
            self.assertIsInstance(row["evidence"], list)
            for reference in row["evidence"]:
                path = ROOT / reference.split("#", 1)[0]
                self.assertTrue(path.exists(), f"{row['id']} evidence is missing: {reference}")
            if row["status"] == "NOT_IMPLEMENTED":
                self.assertTrue(row.get("limitation"))
        self.assertIn({"runtime/produce_multicut.py", "tests/test_produce_multicut.py"},
                      [set(row["evidence"]) & {"runtime/produce_multicut.py", "tests/test_produce_multicut.py"}
                       for row in rows])
        for milestone in progress["other_milestones"]:
            self.assertIn(milestone["status"], STATUSES)
            for reference in milestone["evidence"]:
                self.assertTrue((ROOT / reference.split("#", 1)[0]).exists(), reference)

    def test_capability_registry_matches_generator_and_references_exist(self):
        result = subprocess.run(
            [sys.executable, str(ROOT / "scripts/update_capability_registry.py"), "--check"],
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        registry = self.load(REGISTRY)
        capabilities = registry["capabilities"]
        ids = [row["id"] for row in capabilities]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(registry["counts"]["premiere_handler_declarations"],
                         sum(1 for row in capabilities if row["id"].startswith("premiere.uxp.")))
        self.assertEqual(registry["counts"]["ae_case_declarations"],
                          sum(1 for row in capabilities if row["id"].startswith("after-effects.extendscript.")))
        self.assertEqual(registry["counts"]["live_observed_native_declarations"],
                         sum(bool(row.get("host_observations")) for row in capabilities
                             if row["id"].startswith(("premiere.uxp.", "after-effects.extendscript."))))
        self.assertEqual(registry["counts"]["known_gap_groups"],
                         sum(1 for row in capabilities if row["implementation_status"] == "NOT_IMPLEMENTED"))
        self.assertEqual(registry["counts"]["offline_runtime_contracts"],
                         sum(1 for row in capabilities if row["implementation_status"] == "IMPLEMENTED_AND_OFFLINE_VERIFIED"))
        for row in capabilities:
            for reference in [*row.get("implementation_references", []), *row.get("test_references", [])]:
                path = ROOT / reference.split("#", 1)[0]
                self.assertTrue(path.exists(), f"{row['id']} reference is missing: {reference}")
            if row["implementation_status"] == "IMPLEMENTED_AND_OFFLINE_VERIFIED":
                self.assertEqual(row["verification_status"], "PASS_OFFLINE")
                self.assertTrue(row["test_references"])
            elif row["implementation_status"] == "IMPLEMENTED_BUT_HOST_PENDING":
                self.assertEqual(row["verification_status"], "NOT_RUN")
                self.assertTrue(row["implementation_references"])
            elif row["implementation_status"] == "IMPLEMENTED_SCOPED":
                self.assertIn(row["verification_status"],
                              {"PASS_HOST_SCOPED", "PASS_MODEL_SCOPED", "PASS_ANALYSIS_SCOPED"})
                self.assertTrue(row["implementation_references"])
                self.assertTrue(row["evidence"])
                self.assertTrue(row["remaining_limitations"])
            else:
                self.assertEqual(row["implementation_status"], "NOT_IMPLEMENTED")
                self.assertTrue(row["remaining_limitations"])
        progress = self.load(PROGRESS)
        self.assertEqual(registry["baseline"], progress["baseline"])

    def test_all_schema_documents_are_valid_json_objects(self):
        schemas = sorted((ROOT / "schemas").glob("*.schema.json"))
        self.assertGreaterEqual(len(schemas), 5)
        for path in schemas:
            document = json.loads(path.read_text(encoding="utf-8"))
            self.assertIsInstance(document, dict)
            self.assertEqual(document.get("$schema"), "https://json-schema.org/draft/2020-12/schema")
        self.assertIn("edit_spec.schema.json", {path.name for path in schemas})

    def test_updated_capability_documents_are_present(self):
        registry = self.load(REGISTRY)
        by_id = {row["id"]: row for row in registry["capabilities"]}
        for name in ("listCaptionTracks", "encoderStatus"):
            self.assertEqual(by_id["premiere.uxp." + name]["implementation_status"],
                             "IMPLEMENTED_BUT_HOST_PENDING")
            self.assertEqual(by_id["premiere.uxp." + name]["permissions"], ["local_authorized_adobe_host"])
        for name in ("setCaptionTrackMute", "renameCaptionTrack", "launchEncoder", "startEncoderBatch"):
            self.assertEqual(by_id["premiere.uxp." + name]["verification_status"], "NOT_RUN")
            self.assertIn("project_access", by_id["premiere.uxp." + name]["permissions"])
        multicut = by_id["filmcraft.workflow.multi-cut"]
        self.assertEqual(multicut["verification_status"], "PASS_OFFLINE")
        self.assertEqual(multicut["test_references"], ["tests/test_produce_multicut.py"])
        self.assertTrue((ROOT / "docs/testing/filmcraft-production.md").exists())


if __name__ == "__main__":
    unittest.main()
