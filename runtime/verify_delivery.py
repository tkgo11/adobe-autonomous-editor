#!/usr/bin/env python3
"""Verify produced deliverables against the live job journal and fresh media QC."""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import stat
import subprocess
import sys
import tempfile

from jsonschema import Draft202012Validator

from execute_plan import artifact_stamp
from execution_journal import Journal, atomic_report

ROOT = Path(__file__).resolve().parents[1]
MANIFEST_LIMIT = 16 * 1024 * 1024
CORE_CHECKS = {"file_nonempty", "container_valid", "decode_integrity"}


def contained(job, value, *, directory=False):
    if not isinstance(value, (str, Path)) or not str(value).strip():
        raise ValueError("Delivery paths must be nonempty")
    raw = Path(value)
    path = raw if raw.is_absolute() else job / raw
    if path == job or not path.is_relative_to(job) or ".." in path.relative_to(job).parts:
        raise ValueError(f"Delivery path must be within the job: {value}")
    current = job
    parts = path.relative_to(job).parts
    for i, part in enumerate(parts):
        current /= part
        info = current.lstat()
        if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT or stat.S_ISLNK(info.st_mode):
            raise ValueError(f"Delivery path cannot traverse a link: {value}")
        expected = stat.S_ISDIR if directory or i < len(parts) - 1 else stat.S_ISREG
        if not expected(info.st_mode):
            raise ValueError(f"Unexpected file type at delivery path: {value}")
    return path


def read_object(path):
    with path.open("rb") as handle:
        raw = handle.read(MANIFEST_LIMIT + 1)
    if len(raw) > MANIFEST_LIMIT:
        raise ValueError(f"JSON evidence is too large: {path.name}")
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError(f"Expected a JSON object: {path.name}")
    return value


def stamp(job, path):
    observed = artifact_stamp(contained(job, path))
    if not observed["exists"] or not observed["sha256"]:
        raise ValueError(f"Evidence file became unavailable: {path}")
    return observed


def load_contract(job, path):
    document = read_object(path)
    schema = read_object(ROOT / "schemas/delivery_contract.schema.json")
    problems = list(Draft202012Validator(schema).iter_errors(document))
    if problems:
        problem = problems[0]
        if list(problem.path) == ["deliverables"] and problem.validator == "minItems":
            raise ValueError("Specify at least one required deliverable")
        field = "/".join(map(str, problem.path)) or "contract"
        raise ValueError(f"Invalid delivery contract at {field}: {problem.message}")
    normalized = [
        {name: contained(job, value) for name, value in item.items()}
        for item in document["deliverables"]
    ]
    if len({item["media"] for item in normalized}) != len(normalized):
        raise ValueError("Duplicate delivery media path")
    return document, normalized


def verified_plan(job, journal, report):
    if journal.uncertain_operations():
        raise ValueError("Execution journal has unresolved operations")
    rows = report.get("results")
    if report.get("status") != "PLAN_VERIFIED" or report.get("ok") is not True or not isinstance(rows, list) or not rows:
        raise ValueError("A completed verified execution report is required")
    if not journal.has_verified_report(report):
        raise ValueError("Completed execution report disagrees with its journal")
    expected_outputs = set()
    checked_files = {}
    seen = set()
    for index, row in enumerate(rows):
        if not isinstance(row, dict) or row.get("index") != index or not isinstance(row.get("idempotencyKey"), str):
            raise ValueError("Invalid execution operation entry")
        key = row["idempotencyKey"]
        if key in seen:
            raise ValueError("Duplicate execution operation identity")
        seen.add(key)
        result = row.get("result")
        if not isinstance(result, dict) or result.get("outcome") != "VERIFIED" or result.get("ok") is not True:
            raise ValueError("Execution operation has no verified outcome")
        stored = journal.lookup(key)
        if stored is None:
            # Pure inspections do not have mutation intents.
            if result.get("producedArtifacts"):
                raise ValueError("Produced artifacts lack journal evidence")
            continue
        if stored[1] != "VERIFIED" or json.loads(stored[2]) != result:
            raise ValueError("Execution report disagrees with its journal")
        outputs = result.get("durableArtifacts", [])
        for declared in [*outputs, *result.get("durableInputs", [])]:
            if not isinstance(declared, dict) or type(declared.get("exists")) is not bool:
                raise ValueError("Malformed execution artifact evidence")
            path = declared["path"]
            if path not in checked_files:
                expected_exists = declared["exists"]
                if expected_exists is False:
                    try:
                        contained(job, path)
                    except FileNotFoundError:
                        checked_files[path] = {"path": path, "exists": False, "sha256": None}
                    else:
                        raise ValueError(f"An absent artifact changed since execution: {path}")
                else:
                    try:
                        checked_files[path] = stamp(job, path)
                    except FileNotFoundError as exc:
                        raise ValueError(f"Verified artifact changed since execution: {path}") from exc
            if checked_files[path] != declared:
                raise ValueError(f"Verified artifact changed since execution: {path}")
        for declared in result.get("producedArtifacts", []):
            if not declared.get("exists") or declared not in outputs:
                raise ValueError("Produced artifact is missing durable verification")
            expected_outputs.add(Path(declared["path"]))
    return expected_outputs, checked_files


def verify_media(job, deliverable, output, timeout):
    before = {name: stamp(job, path) for name, path in deliverable.items()}
    spec = read_object(deliverable["qcSpec"])
    if not spec:
        raise ValueError("A delivery spec must define at least one configured check")
    command = [
        sys.executable, str(ROOT / "scripts/qc.py"), str(deliverable["media"]),
        "--spec", str(deliverable["qcSpec"]), "--out", str(output),
    ]
    environment = job / "analysis/environment.json"
    if environment.exists() or environment.is_symlink():
        command += ["--environment", str(contained(job, environment))]
    if "captions" in deliverable:
        command += ["--captions", str(deliverable["captions"])]
    measured = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
    if measured.returncode not in (0, 2) or not output.is_file():
        raise ValueError("QC did not publish valid measurement evidence" +
                         (f": {measured.stderr[-1000:].strip()}" if measured.stderr.strip() else ""))
    qc_stamp = stamp(job, output)
    evidence = read_object(output)
    if evidence.get("media") != str(deliverable["media"].resolve()) or evidence.get("spec") != spec:
        raise ValueError("QC evidence does not match the delivery media and specification")
    if "captions" in deliverable and (evidence.get("captions") or {}).get("path") != str(deliverable["captions"]):
        raise ValueError("QC evidence does not match the requested caption file")
    for name, path in deliverable.items():
        if stamp(job, path) != before[name]:
            raise ValueError(f"Delivery {name} changed while QC was running")
    summary = evidence.get("summary")
    checks = evidence.get("checks")
    if not isinstance(summary, dict) or not isinstance(checks, list):
        raise ValueError("Missing required QC measurement states")
    if any(not isinstance(row, dict) or type(row.get("required")) is not bool for row in checks):
        raise ValueError("Malformed QC measurement states")
    required = {row["name"]: row["state"] for row in checks if row["required"]}
    if not CORE_CHECKS.issubset(required):
        raise ValueError("QC did not perform its mandatory file, container and decoding checks")
    failures = sorted(name for name, state in required.items() if state != "PASS")
    accepted = measured.returncode == 0 and summary.get("ok") is True and not failures
    blocked = any(state in ("BLOCKED", "NOT_MEASURED", "NOT_APPLICABLE") for state in required.values())
    state = "PASS" if accepted else "BLOCKED" if blocked else "FAIL"
    return {**before, "qcReport": qc_stamp, "state": state, "failedChecks": failures}


def gate(job, contract_path, timeout):
    qc_dir = job / "qc"
    qc_dir.mkdir(mode=0o700, exist_ok=True)
    contained(job, qc_dir, directory=True)
    attempt = Path(tempfile.mkdtemp(dir=qc_dir, prefix="delivery-")).resolve()
    receipt = attempt / "receipt.json"
    result = {
        "schemaVersion": 1, "receipt": str(receipt),
        "status": "VERIFYING", "technicalStatus": "NOT_MEASURED", "deliverables": [], "pending": [],
    }
    atomic_report(receipt, result)
    try:
        contract_file = contained(job, contract_path)
        result["contract"] = stamp(job, contract_file)
        contract, deliverables = load_contract(job, contract_file)
        report = contained(job, contract.get("executionReport", "logs/execution-report.json"))
        contained(job, job / "runtime/execution-journal.sqlite3")
        with Journal.open(job) as journal:
            result["executionReport"] = stamp(job, report)
            outputs, inputs = verified_plan(job, journal, read_object(report))
            if any(item["media"] not in outputs for item in deliverables):
                raise ValueError("Every deliverable must have been produced and independently verified by an executed operation")
            for index, item in enumerate(deliverables, 1):
                measurement = verify_media(job, item, attempt / f"qc-{index:04d}.json", timeout)
                result["deliverables"].append(measurement)
                atomic_report(receipt, result)
            supporting_files = [result["executionReport"], result["contract"], *inputs.values()] + [
                value for measurement in result["deliverables"] for key, value in measurement.items()
                if key in {"media", "qcSpec", "captions", "qcReport"}
            ]
            by_path = {}
            for previous in supporting_files:
                name = previous["path"]
                if name in by_path and by_path[name] != previous:
                    raise ValueError("Acceptance evidence changed between measurements")
                by_path[name] = previous
            for name, previous in by_path.items():
                if not previous["exists"]:
                    try:
                        contained(job, name)
                    except FileNotFoundError:
                        continue
                    raise ValueError("An absent artifact changed before acceptance")
                if stamp(job, name) != previous:
                    raise ValueError("Acceptance evidence changed before publication")
            for requirement, criterion in [("nativeProjectRequired", "native_project"),
                                           ("creativeReviewRequired", "creative_review")]:
                if contract[requirement]:
                    result["pending"].append({"criterion": criterion, "state": "NOT_MEASURED"})
            states = {item["state"] for item in result["deliverables"]}
            result["technicalStatus"] = "FAIL" if "FAIL" in states else "BLOCKED" if "BLOCKED" in states else "PASS"
            result["status"] = {"FAIL": "FAILED", "BLOCKED": "BLOCKED", "PASS": "TECHNICAL_DELIVERY_VERIFIED"}[
                result["technicalStatus"]
            ]
            if result["technicalStatus"] == "PASS" and result["pending"]:
                result["status"] = "BLOCKED"
            atomic_report(receipt, result)
            return result
    except (KeyError, OSError, RuntimeError, TypeError, ValueError, subprocess.TimeoutExpired) as error:
        result.update(status="BLOCKED", technicalStatus="BLOCKED", error=str(error))
    atomic_report(receipt, result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("contract", type=Path)
    parser.add_argument("--job-root", type=Path, required=True)
    parser.add_argument("--qc-timeout", type=float, default=600, help="Maximum seconds per deliverable")
    arguments = parser.parse_args()
    if not math.isfinite(arguments.qc_timeout) or arguments.qc_timeout <= 0:
        parser.error("--qc-timeout must be positive and finite")
    try:
        job = arguments.job_root.resolve(strict=True)
        result = gate(job, arguments.contract, arguments.qc_timeout)
    except (OSError, ValueError) as error:
        result = {"status": "BLOCKED", "technicalStatus": "BLOCKED", "error": str(error)}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["status"] == "TECHNICAL_DELIVERY_VERIFIED" else 2


if __name__ == "__main__":
    raise SystemExit(main())
