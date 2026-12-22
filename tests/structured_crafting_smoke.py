#!/usr/bin/env python3
"""Exercise the integrated plan dispatcher using installed official Crafting CLIs."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "runtime"))

from crafting_apps import discover_probe
from managed_release import sha256_file


def assert_equal(path, value):
    return {"path": path, "op": "eq", "value": value}


def action(engine, name, expected_width=160):
    params = {"name": name, "width": 160, "height": 90}
    if engine == "filmcraft":
        suffix, create, inspect = "fcproj", "file.newSequence", "sequence.inspect"
        width, height = "/json/settings/width", "/json/settings/height"
    else:
        suffix, create, inspect = "ecproj", "comp.new", "comp.info"
        width, height = "/json/width", "/json/height"
    path = f"projects/{engine}/{name}.{suffix}"
    return {
        "engine": engine, "op": create, "idempotencyKey": name,
        "args": {"params": params, "checkpoint": path},
        "verify": [
            {"engine": "artifact", "path": path, "sha256": True, "assertions": [
                assert_equal("/exists", True), {"path": "/size", "op": "gte", "value": 1},
            ]},
            {"engine": engine, "op": inspect, "args": {"project": path}, "durable": True,
             "assertions": [assert_equal("/json/name", name), assert_equal(width, expected_width), assert_equal(height, 90)]},
        ],
    }


def smoke(job, state_dir):
    engines = ("filmcraft", "effectcraft")
    catalogs = {engine: discover_probe(engine, state_dir) for engine in engines}
    if not all(row["available"] for row in catalogs.values()):
        raise RuntimeError(f"Both official CLIs are required: {[(k, v.get('error')) for k, v in catalogs.items()]}")
    for directory in ("analysis", "plans", "runtime", *(f"projects/{engine}" for engine in engines)):
        (job / directory).mkdir(parents=True)
    (job / "runtime/bridge-secret.txt").write_text("disposable-structured-smoke", encoding="utf-8")
    (job / "analysis/environment.json").write_text(json.dumps({
        "tools": {f"{engine}_cli": row["path"] for engine, row in catalogs.items()},
    }), encoding="utf-8")
    (job / "plans/init_state.json").write_text(json.dumps({
        "editor_priority": "crafting-first", "machine_state_dir": str(state_dir),
    }), encoding="utf-8")
    (job / "plans/capability_matrix.json").write_text(json.dumps({
        "routing": {"policy": "crafting-first"}, "crafting_apps": catalogs,
    }), encoding="utf-8")
    env = {**os.environ, "AAE_STATE_DIR": str(state_dir)}

    def run(plan, actions, status, *, interrupt=False):
        path = job / "plans" / f"{plan}.json"
        path.write_text(json.dumps({"actions": actions}), encoding="utf-8")
        entry = [str(ROOT / "runtime/execute_plan.py")]
        if interrupt:
            # Exit after the real CLI saves its checkpoint, before the executor can verify it.
            entry = ["-c", """
import os
import sys
sys.path.insert(0, sys.argv.pop(1))
import execute_plan
primitive = execute_plan.Executor.primitive
def interrupted(self, action, **kwargs):
    result = primitive(self, action, **kwargs)
    if action.get("op") == "file.newSequence" and result.get("ok"):
        os._exit(43)
    return result
execute_plan.Executor.primitive = interrupted
execute_plan.main()
""", str(ROOT / "runtime")]
        command = [sys.executable, *entry, str(path), "--job-root", str(job), "--skill-root", str(ROOT)]
        completed = subprocess.run(command, env=env, capture_output=True, text=True, encoding="utf-8", timeout=180)
        if interrupt:
            if completed.returncode != 43:
                raise RuntimeError(f"Expected an interrupted mutation: {completed.stdout} {completed.stderr}")
            return None
        if not completed.stdout:
            raise RuntimeError(f"Plan {plan} produced no report: {completed.stderr}")
        report = json.loads(completed.stdout)
        if report["status"] != status:
            raise RuntimeError(f"Expected {status}: {json.dumps(report)}")
        return report["results"]

    edits = [action(engine, f"verified-{engine}") for engine in engines]
    first = run("native-edit", edits, "PLAN_VERIFIED")
    resumed = run("native-edit", edits, "PLAN_VERIFIED")
    evidence = {}
    for edit, executed, replayed in zip(edits, first, resumed):
        checkpoint = job / edit["args"]["checkpoint"]
        digest = sha256_file(checkpoint)
        if not replayed["resumed"] or digest != executed["result"]["durableArtifacts"][0]["sha256"]:
            raise RuntimeError("A journal resume did not preserve its verified checkpoint")
        evidence[edit["engine"]] = {"version": executed["result"]["result"]["version"],
                                    "checkpointSha256": digest, "reopened": True, "resumed": True}

    interrupted = action("filmcraft", "interrupted-filmcraft")
    interrupted["reconcileOnResume"] = True
    run("interrupted-edit", [interrupted], None, interrupt=True)
    checkpoint = job / interrupted["args"]["checkpoint"]
    unchanged = sha256_file(checkpoint)
    reconciled, = run("interrupted-edit", [interrupted], "PLAN_VERIFIED")
    if reconciled["result"]["selected"] != "reconciled" or sha256_file(checkpoint) != unchanged:
        raise RuntimeError("A saved checkpoint was replayed instead of reconciled")
    evidence["crashRecovery"] = {"checkpointSha256": unchanged, "reopenedAfterProcessExit": True}

    # File creation succeeds, but the independent inspector measures the wrong width.
    # This forces a durable unknown outcome and must never trigger the fallback.
    bad = action("filmcraft", "unverified-filmcraft", expected_width=162)
    fallback = action("effectcraft", "forbidden-fallback")
    bad["fallbacks"] = [fallback]
    bad["acceptance"] = {"engine": "artifact", "path": "analysis/environment.json", "assertions": [
        assert_equal("/exists", True),
    ]}
    run("uncertain-edit", [bad], "UNKNOWN_OUTCOME")
    checkpoint = job / bad["args"]["checkpoint"]
    unchanged = sha256_file(checkpoint)
    run("uncertain-edit", [bad], "UNKNOWN_OUTCOME")
    if sha256_file(checkpoint) != unchanged or (job / fallback["args"]["checkpoint"]).exists():
        raise RuntimeError("An uncertain operation was replayed or switched engines")
    evidence["unknownOutcome"] = {"checkpointSha256": unchanged, "fallbackDispatched": False, "resumeBlocked": True}
    return evidence


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, required=True, help="Machine state containing installed official Crafting CLIs")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="aae-structured-") as temporary:
        print(json.dumps(smoke(Path(temporary).resolve(), args.state_dir.resolve(strict=True)), indent=2))
