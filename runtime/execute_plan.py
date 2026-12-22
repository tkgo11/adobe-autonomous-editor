#!/usr/bin/env python3
"""Execute a machine-readable edit plan across Crafting Apps, Adobe, desktop and QC.

Each action can carry bounded retries, verification actions, and explicit fallbacks.
This lets a job downgrade per operation (e.g. FilmCraft -> Premiere -> platform
desktop accessibility)
without restarting the whole orchestration cycle.
"""
from __future__ import annotations

import argparse
import asyncio
import errno
import hashlib
import json
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

from ae_rpc import compile_jsx, dispatch as ae_dispatch
from broker_util import start_broker
from crafting_apps import matches_trusted_cli, prepare_command, probe as probe_crafting_cli, run_cli as run_crafting_cli
from managed_release import job_machine_state, sha256_file
from desktop_driver import run_steps
from execution_journal import Journal, atomic_report, operation_records
from operation_contracts import (
    CRAFTING_ENGINES, EVIDENCE_ENGINES, assertion_results, canonical_json, initialized_editor_policy, is_read_only,
    validate_plan, verification_actions,
)
from package_bridge import package as package_premiere_bridge
from platform_support import find_adobe_tool, find_upia, launch_application, upia_install_command
from rpc_client import call as ws_call
from toolchain import restore_media_path
from transcription_runtime import ensure_transcription_runtime


def minimal_plan_check(plan):
    """Run the built-in validation, including when jsonschema is unavailable."""
    validate_plan(plan)


def load_plan(plan_path: Path, skill: Path):
    try:
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise SystemExit(f"Could not read plan {plan_path}: {exc}")
    minimal_plan_check(plan)
    schema_path = skill / "schemas/execution_plan.schema.json"
    if not schema_path.exists():
        return plan
    try:
        import jsonschema
    except ImportError:
        return plan
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    errors = sorted(
        jsonschema.Draft202012Validator(schema).iter_errors(plan),
        key=lambda e: list(e.absolute_path),
    )
    if errors:
        detail = "\n".join(
            f"  - {'/'.join(map(str, e.absolute_path)) or '<root>'}: {e.message}"
            for e in errors[:25]
        )
        raise SystemExit(f"Plan failed schema validation ({schema_path.name}):\n{detail}")
    return plan


def premiere_needs_activation(result: dict) -> bool:
    if result.get("ok") or result.get("outcome") == "UNKNOWN_OUTCOME":
        return False
    error = str(result.get("error") or "").lower()
    if result.get("activationRequired") or result.get("errorCode") == "CONNECTION_REFUSED":
        return True
    return any(marker in error for marker in (
        "premiere bridge is not connected", "broker unavailable",
        "connection refused", "connect call failed",
        "actively refused", "remote computer refused",
        "winerror 10061", "winerror 1225",
    ))


def premiere_connection_exception(exc: BaseException) -> bool:
    """Recognize refusal errors without depending on platform-specific wording."""
    current = exc
    seen = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, ConnectionRefusedError):
            return True
        if getattr(current, "errno", None) in {errno.ECONNREFUSED, 10061, 1225}:
            return True
        if getattr(current, "winerror", None) in {10061, 1225}:
            return True
        current = current.__cause__ or current.__context__
    return False


def _read_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except Exception:
        return {}


def _walk_actions(actions):
    for action in actions:
        if not isinstance(action, dict):
            continue
        yield action
        for field in ("acceptance", "verify"):
            checks = verification_actions(action, field)
            if isinstance(checks, list):
                yield from _walk_actions(checks)
        fallbacks = action.get("fallbacks")
        if isinstance(fallbacks, list):
            yield from _walk_actions(fallbacks)


def validate_editor_policy(plan: dict, initialized_policy: str, *, allow_shell=False, allow_crafting_argv=False) -> str:
    """Require the plan to stay within the policy recorded at initialization."""
    if initialized_policy not in {"crafting-first", "adobe-only"}:
        raise SystemExit("Execution requires an initialized editor policy in capability_matrix.json or init_state.json")
    requested = plan.get("editorPolicy")
    if requested is not None and requested != initialized_policy:
        raise SystemExit(
            f"Plan editorPolicy {requested!r} does not match initialized policy {initialized_policy!r}; reinitialize the job to change policy"
        )
    if initialized_policy == "adobe-only":
        violations = [
            action.get("engine") for action in _walk_actions(plan.get("actions", []))
            if action.get("engine") in CRAFTING_ENGINES | {"shell"}
        ]
        if violations:
            engines = ", ".join(sorted(set(violations)))
            raise SystemExit(f"Adobe-only policy forbids these engines: {engines}")
    if not allow_shell and any(action.get("engine") == "shell" for action in _walk_actions(plan.get("actions", []))):
        raise SystemExit("Local shell actions require operator authorization with --allow-shell")
    if not allow_crafting_argv and any(action["engine"] in CRAFTING_ENGINES and "argv" in action
                                       for action in _walk_actions(plan.get("actions", []))):
        raise SystemExit("Legacy Crafting argv actions require operator authorization with --allow-crafting-argv")
    return initialized_policy


class Executor:
    def __init__(self, job: Path, skill: Path, control_uri: str, *, allow_shell=False):
        self.job = job
        self.skill = skill
        self.control_uri = control_uri
        self.allow_shell = allow_shell
        self.secret = (job / "runtime/bridge-secret.txt").read_text(encoding="utf-8").strip()
        self.env = json.loads((job / "analysis/environment.json").read_text(encoding="utf-8"))
        self.capabilities = _read_json(job / "plans/capability_matrix.json")
        self.init_state = _read_json(job / "plans/init_state.json")
        self.editor_policy = initialized_editor_policy(self.capabilities, self.init_state)
        self.machine_state = job_machine_state(job)
        self.bridge_marker = self.machine_state / "premiere-bridge-install.json" if self.machine_state else None
        restore_media_path(self.env, job)

    def bridge_marker_matches(self, package_hash: str | None) -> bool:
        if not self.bridge_marker or not package_hash:
            return False
        marker = _read_json(self.bridge_marker)
        return marker.get("ok") is True and marker.get("package_sha256") == package_hash

    def persist_bridge_marker(self, package_hash: str, ccx: Path) -> None:
        if not self.bridge_marker:
            return
        self.bridge_marker.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "ok": True, "package_sha256": package_hash,
            "installed_at": time.time(), "ccx": str(ccx),
        }
        temporary = self.bridge_marker.with_name(self.bridge_marker.name + f".{uuid.uuid4().hex}.tmp")
        temporary.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        temporary.replace(self.bridge_marker)

    def install_premiere_bridge(self, upia: str | None, ccx: Path, package_hash: str | None, timeout: float, op: str = "install_bridge") -> dict:
        if not upia or not ccx.exists():
            missing = "Adobe UPIA not found" if not upia else f"bridge package not found: {ccx}"
            return {"op": op, "ok": False, "error": missing}
        try:
            install = subprocess.run(
                upia_install_command(upia, ccx), text=True, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, timeout=min(120, max(20, timeout)),
            )
            step = {
                "op": op, "ok": install.returncode == 0,
                "returncode": install.returncode, "packageSha256": package_hash, "stdout": install.stdout[-4000:],
                "stderr": install.stderr[-4000:],
            }
            step["verified"] = False
            return step
        except Exception as exc:
            return {"op": op, "ok": False, "error": str(exc)}

    def activate_premiere_fallback(self, timeout: float = 60, *, start_new_broker=False) -> dict:
        """Prepare Premiere using current host discovery and a freshly built local bridge."""
        premiere = find_adobe_tool("premiere")
        if not premiere:
            return {"ok": False, "attempted": True, "steps": [], "error": "Premiere Pro is not installed"}
        try:
            template = self.skill / "templates/premiere-uxp"
            version = _read_json(template / "manifest.json").get("version")
            if not isinstance(version, str) or not version:
                raise ValueError("Trusted Premiere bridge manifest is missing its version")
            with tempfile.TemporaryDirectory(prefix="aae-premiere-bridge-") as stage:
                _, ccx = package_premiere_bridge(template, Path(stage).resolve(strict=True), self.secret)
                package_hash = sha256_file(ccx)
                return self._activate_premiere(premiere, find_upia(), ccx, package_hash, version, timeout, start_new_broker)
        except (OSError, ValueError) as exc:
            return {"ok": False, "attempted": True, "steps": [], "error": str(exc)}

    def _activate_premiere(self, premiere, upia, ccx, package_hash, version, timeout, start_new_broker):
        recovery = {"ok": False, "attempted": True, "steps": []}
        bridge_ready = self.bridge_marker_matches(package_hash)
        if bridge_ready:
            recovery["steps"].append({"op": "install_bridge", "ok": True, "reused": True})
        else:
            recovery["steps"].append(self.install_premiere_bridge(upia, ccx, package_hash, timeout))

        if start_new_broker:
            try:
                process = start_broker(self.skill, self.job, control_uri=self.control_uri)
                recovery["steps"].append({"op": "start_broker", "ok": True, "pid": process.pid})
            except (OSError, ValueError, RuntimeError) as exc:
                recovery["steps"].append({"op": "start_broker", "ok": False, "error": str(exc)})
        try:
            launch_application(premiere)
            recovery["steps"].append({"op": "launch_premiere", "ok": True})
        except Exception as exc:
            recovery["steps"].append({"op": "launch_premiere", "ok": False, "error": str(exc)})
            recovery["error"] = str(exc)
            return recovery

        deadline = time.time() + max(5, timeout)
        repair_at = time.time() + min(10, max(1, timeout / 3)) if bridge_ready else None
        repair_attempted = False
        last_error = None
        while time.time() < deadline:
            try:
                ping = asyncio.run(ws_call(self.control_uri, self.secret, "ping", {}, 4, open_timeout=2, close_timeout=1))
                details = ping.get("result")
                if (ping.get("ok") is True and ping.get("bridgeProtocol") == 2 and isinstance(details, dict)
                        and details.get("pong") is True and details.get("bridgeVersion") == version):
                    recovery.update({"ok": True, "probe": ping})
                    try:
                        self.persist_bridge_marker(package_hash, ccx)
                    except OSError as exc:
                        recovery["marker_error"] = str(exc)
                    return recovery
                last_error = ping.get("error") or f"Bridge must return pong for version {version}"
            except Exception as exc:
                last_error = str(exc)
            if repair_at is not None and not repair_attempted and time.time() >= repair_at:
                repair_attempted = True
                repair = self.install_premiere_bridge(upia, ccx, package_hash, timeout, "repair_bridge")
                recovery["steps"].append(repair)
                if repair.get("ok"):
                    try:
                        launch_application(premiere)
                        recovery["steps"].append({"op": "relaunch_premiere_after_repair", "ok": True})
                    except Exception as exc:
                        recovery["steps"].append({"op": "relaunch_premiere_after_repair", "ok": False, "error": str(exc)})
                else:
                    last_error = repair.get("error") or repair.get("stderr") or last_error
            time.sleep(min(1, max(0, deadline - time.time())))
        recovery["error"] = last_error or "Premiere bridge did not connect before timeout"
        return recovery

    def crafting_executable(self, engine):
        if getattr(self, "editor_policy", None) == "adobe-only":
            raise ValueError("Adobe-only policy forbids Crafting Apps execution")
        executable = (self.env.get("tools") or {}).get(f"{engine}_cli")
        if not executable:
            raise ValueError(f"{engine}-cli executable unavailable")
        if not matches_trusted_cli(engine, executable, self.machine_state):
            raise ValueError(f"{engine}-cli path is not a verified managed executable or the current PATH selection")
        return executable

    def prepare_crafting_action(self, action):
        engine = action["engine"]
        executable = self.crafting_executable(engine)
        binary_digest = sha256_file(Path(executable))
        initial = self.capabilities.get("crafting_apps", {}).get(engine, {})
        if initial.get("binary_sha256") not in (None, binary_digest):
            raise ValueError(f"{engine}-cli changed since job initialization")
        observation = probe_crafting_cli(engine, executable)
        if not observation["available"] or sha256_file(Path(executable)) != binary_digest:
            raise ValueError(f"{engine} command catalog unavailable for the trusted executable")
        argv, inputs, outputs = prepare_command(engine, observation, action["op"], action["args"], self.job)
        return executable, binary_digest, argv, inputs, outputs, observation.get("version")

    def primitive(self, a, *, allow_activation=True, crafting=None):
        engine = a.get("engine")
        if engine in CRAFTING_ENGINES:
            if "op" in a:
                try:
                    executable, binary_digest, argv, _, _, version = crafting or self.prepare_crafting_action(a)
                    if sha256_file(Path(executable)) != binary_digest:
                        raise ValueError(f"{engine}-cli changed before dispatch")
                except (OSError, ValueError) as exc:
                    return {"ok": False, "outcome": "NOT_DISPATCHED", "error": str(exc)}
                result = run_crafting_cli(executable, argv, timeout=float(a.get("timeout", 3600)), cwd=str(self.job))
                if sha256_file(Path(executable)) != binary_digest:
                    raise ValueError(f"{engine}-cli changed during execution")
                return {**result, "command": a["op"], "version": version, "binarySha256": binary_digest}
            try:
                executable = self.crafting_executable(engine)
            except (OSError, ValueError) as exc:
                return {"ok": False, "outcome": "NOT_DISPATCHED", "error": str(exc)}
            argv = a.get("argv")
            if not isinstance(argv, list) or not argv or not all(
                isinstance(x, (str, int, float)) and not isinstance(x, bool) for x in argv
            ):
                return {"ok": False, "outcome": "NOT_DISPATCHED", "error": f"{engine} action requires a non-empty argv array"}
            return run_crafting_cli(
                executable,
                [str(x) for x in argv],
                timeout=float(a.get("timeout", 3600)),
                cwd=a.get("cwd"),
            )

        if engine == "premiere":
            timeout = float(a.get("timeout", 90))
            op = "projectState" if a["op"] == "getProjectState" else a["op"]
            try:
                first = asyncio.run(ws_call(self.control_uri, self.secret, op, a.get("args", {}), timeout))
            except Exception as exc:
                refused = premiere_connection_exception(exc)
                first = {
                    "ok": False, "error": str(exc),
                    "exceptionType": type(exc).__name__,
                    "outcome": "NOT_DISPATCHED" if refused else "UNKNOWN_OUTCOME",
                    "activationRequired": refused,
                    "errorCode": "CONNECTION_REFUSED" if refused else "TRANSPORT_ERROR",
                }
            if not allow_activation or not premiere_needs_activation(first):
                return first
            if first.get("outcome") != "NOT_DISPATCHED" and not is_read_only(a):
                return first
            activation = self.activate_premiere_fallback(
                min(timeout, 90), start_new_broker=first.get("errorCode") == "CONNECTION_REFUSED",
            )
            if not activation.get("ok"):
                return {**first, "adobeActivation": activation}
            try:
                result = asyncio.run(ws_call(self.control_uri, self.secret, op, a.get("args", {}), timeout))
                return {**result, "adobeActivation": activation}
            except Exception as exc:
                refused = premiere_connection_exception(exc)
                return {
                    "ok": False, "error": str(exc), "adobeActivation": activation,
                    "outcome": "NOT_DISPATCHED" if refused else "UNKNOWN_OUTCOME",
                }

        if engine == "after_effects":
            payload = {
                "undoGroup": a.get("undoGroup", "Autonomous Editor"),
                "actions": a.get("actions", [a.get("action")]),
                "jobRoot": str(self.job.resolve()),
            }
            if a.get("expectedProjectPath") is not None:
                payload["expectedProjectPath"] = a["expectedProjectPath"]
            afterfx = find_adobe_tool("afterfx")
            if not afterfx:
                return {"ok": False, "outcome": "NOT_DISPATCHED", "error": "After Effects executable unavailable"}
            tmp = self.job / "temp"
            tmp.mkdir(exist_ok=True)
            result = tmp / f"ae-exec-{uuid.uuid4().hex}.json"
            jsx = tmp / f"ae-exec-{uuid.uuid4().hex}.jsx"
            try:
                jsx.write_text(compile_jsx(payload, result), encoding="utf-8")
            except (ValueError, OSError) as exc:
                return {"ok": False, "outcome": "NOT_DISPATCHED", "error": str(exc)}
            return ae_dispatch(afterfx, jsx, result, float(a.get("timeout", 120)))

        if engine == "media_encoder":
            from ame_rpc import run as run_ame
            args = dict(a.get("args", {}))
            try:
                if args.get("output"):
                    args["output"] = str(job_path(self.job, args["output"]))
                receipt = run_ame(args, self.job, float(a.get("timeout", 300)))
            except (ValueError, OSError, subprocess.SubprocessError) as exc:
                return {"ok": False, "outcome": "UNKNOWN_OUTCOME", "error": str(exc)}
            return {**receipt, "outcome": "RESPONSE_RECEIVED" if receipt.get("ok") else "UNKNOWN_OUTCOME"}

        if engine == "artifact":
            path = job_path(self.job, a["path"])
            if path.is_relative_to(self.job / "runtime"):
                return {"ok": False, "error": "Runtime files are not job artifacts"}
            try:
                initial = path.stat()
            except FileNotFoundError:
                return {"ok": True, "path": str(path), "exists": False}
            if not stat.S_ISREG(initial.st_mode):
                return {"ok": False, "error": f"Expected a regular artifact: {path}"}
            with path.open("rb") as handle:
                row = {"ok": True, "path": str(path), "exists": True, "size": initial.st_size}
                if a.get("format") == "json":
                    raw = handle.read(16 * 1024 * 1024 + 1)
                    if len(raw) > 16 * 1024 * 1024:
                        return {"ok": False, "error": f"JSON artifact exceeds 16 MiB: {path}"}
                    row["data"] = json.loads(raw)
                    handle.seek(0)
                if a.get("sha256") or a.get("durable", True):
                    row["sha256"] = hash_stream(handle)
            if file_signature(path) != signature(initial):
                return {"ok": False, "error": f"Artifact changed during inspection: {path}"}
            return row

        if engine == "desktop":
            rows = run_steps(a.get("steps", []))
            return {"ok": all(x.get("ok") for x in rows), "results": rows}

        if engine == "analysis":
            out = evidence_paths(self.job, engine, a)[0]
            cmd = [sys.executable, str(self.skill / "runtime/analyze_media.py"), a["media"], "--out", str(out), "--environment", str(self.job / "analysis/environment.json")]
            if a.get("sceneThreshold") is not None:
                cmd += ["--scene-threshold", str(a["sceneThreshold"])]
            if a.get("minSilence") is not None:
                cmd += ["--min-silence", str(a["minSilence"])]
            p = subprocess.run(cmd, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=float(a.get("timeout", 1200)))
            return {"ok": p.returncode == 0, "returncode": p.returncode, "stdout": p.stdout, "stderr": p.stderr, "analysis": str(out)}

        if engine == "transcribe":
            backend = str(a.get("backend", "auto"))
            dependency = (
                ensure_transcription_runtime(self.skill)
                if backend in {"auto", "faster-whisper"}
                else {"ok": True, "installed": False, "skipped": True, "reason": f"{backend} does not use faster-whisper"}
            )
            if not dependency.get("ok") and backend == "faster-whisper":
                return {"ok": False, "error": "could not provision local transcription runtime", "dependency": dependency}
            out_dir = evidence_paths(self.job, engine, a)[0].parent
            cmd = [sys.executable, str(self.skill / "runtime/transcribe.py"), a["media"], "--out-dir", str(out_dir), "--model", str(a.get("model", "large-v3"))]
            for flag, key in [("--language", "language"), ("--device", "device"), ("--compute-type", "computeType"), ("--backend", "backend")]:
                if a.get(key) is not None:
                    cmd += [flag, str(a[key])]
            p = subprocess.run(cmd, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=float(a.get("timeout", 7200)))
            return {"ok": p.returncode == 0, "returncode": p.returncode, "stdout": p.stdout, "stderr": p.stderr, "outDir": str(out_dir), "dependency": dependency}

        if engine == "qc":
            out = evidence_paths(self.job, engine, a)[0]
            cmd = [sys.executable, str(self.skill / "scripts/qc.py"), a["media"], "--out", str(out), "--environment", str(self.job / "analysis/environment.json")]
            if a.get("spec"):
                cmd += ["--spec", str(a["spec"])]
            if a.get("strict"):
                cmd += ["--strict"]
            if a.get("captions"):
                cmd += ["--captions", str(a["captions"])]
            p = subprocess.run(cmd, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=float(a.get("timeout", 600)))
            return {"ok": p.returncode == 0, "returncode": p.returncode, "stdout": p.stdout, "stderr": p.stderr, "report": str(out)}

        if engine == "review":
            out_dir = evidence_paths(self.job, engine, a)[0].parent
            p = subprocess.run(
                [sys.executable, str(self.skill / "runtime/review_packet.py"), a["media"], "--out-dir", str(out_dir), "--frames", str(int(a.get("frames", 12))), "--environment", str(self.job / "analysis/environment.json")],
                text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=float(a.get("timeout", 600)),
            )
            return {"ok": p.returncode == 0, "returncode": p.returncode, "stdout": p.stdout, "stderr": p.stderr, "packet": str(out_dir / "review-packet.json")}

        if engine == "shell":
            if not self.allow_shell or self.editor_policy == "adobe-only":
                return {"ok": False, "outcome": "NOT_DISPATCHED", "error": "Shell engine is not authorized"}
            argv = a.get("argv")
            if not isinstance(argv, list) or not argv or not all(isinstance(value, str) for value in argv):
                return {"ok": False, "error": "shell action requires a non-empty string-only argv array"}
            try:
                p = subprocess.run(argv, cwd=a.get("cwd"), text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=float(a.get("timeout", 300)))
            except (FileNotFoundError, PermissionError, NotADirectoryError) as exc:
                return {"ok": False, "outcome": "NOT_DISPATCHED", "error": str(exc)}
            return {"ok": p.returncode == 0, "returncode": p.returncode, "stdout": p.stdout[-16000:], "stderr": p.stderr[-16000:]}

        raise RuntimeError(f"Unknown engine: {engine}")

    def verify(self, checks):
        verification = []
        for check in checks:
            verification.append(self.execute_action(check, probe=True))
        return verification

    def execute_action(self, action, depth=0, inherited_checks=(), on_verify=None, *, probe=False):
        if depth > 4:
            return {"ok": False, "outcome": "NOT_DISPATCHED", "error": "fallback nesting limit exceeded"}
        engine = action["engine"]
        acceptance = verification_actions(action, "acceptance")
        route_checks = verification_actions(action)
        checks = (*inherited_checks, *acceptance, *route_checks)
        mutation = not is_read_only(action)
        if mutation and engine not in EVIDENCE_ENGINES and not checks:
            return {"ok": False, "outcome": "NOT_DISPATCHED", "error": "mutation requires verification"}

        crafting = None
        required_artifacts = set()
        preflight_error = None
        try:
            required_artifact = premiere_output_path(self.job, action) if engine == "premiere" else None
            if engine == "media_encoder" and action.get("args", {}).get("operation") != "inspect":
                required_artifact = job_path(self.job, action["args"]["output"])
            if required_artifact is not None:
                required_artifacts.add(required_artifact)
            if engine in CRAFTING_ENGINES and "op" in action:
                crafting = self.prepare_crafting_action(action)
                required_artifacts.update(crafting[4])
                if crafting[4] and not any(
                    check["engine"] == engine and is_read_only(check) and check.get("assertions")
                    and check.get("args", {}).get("project")
                    and job_path(self.job, check["args"]["project"]) in required_artifacts
                    for check in checks
                ):
                    raise ValueError("Crafting checkpoints require a native inspection of the saved project")
            if any(not any(
                check["engine"] == "artifact" and check.get("durable", True)
                and job_path(self.job, check["path"]) == path for check in checks
            ) for path in required_artifacts):
                raise ValueError("Native output requires a durable artifact check of its exact output path")
        except (OSError, ValueError) as exc:
            preflight_error = str(exc)

        attempts = []
        retries = action.get("retries", 0)
        for attempt in range(retries + 1):
            started = time.monotonic()
            if preflight_error is not None:
                result = {"ok": False, "outcome": "NOT_DISPATCHED", "error": preflight_error}
                attempts.append({"attempt": attempt + 1, "elapsed": time.monotonic() - started, "result": result})
                break
            try:
                files = evidence_paths(self.job, engine, action) if engine in EVIDENCE_ENGINES else []
                before = {path: file_signature(path) for path in files}
                inputs = crafting[3] if crafting else evidence_inputs(action)
                input_stamps = [artifact_stamp(path) for path in inputs]
                output_candidates = {
                    str(path): artifact_stamp(path) for path in (
                        job_path(self.job, check["path"]) for check in checks
                        if check["engine"] == "artifact" and check.get("durable", True)
                    )
                } if mutation else {}
                if any(not stamp["exists"] for stamp in input_stamps):
                    raise ValueError("Evidence input media or specification is missing")
            except (OSError, ValueError) as exc:
                return {"ok": False, "outcome": "NOT_DISPATCHED", "error": str(exc), "attempts": attempts}
            try:
                kwargs = {"crafting": crafting} if crafting else {}
                result = self.primitive(action, allow_activation=not probe, **kwargs)
                if not isinstance(result, dict):
                    result = {"ok": False, "error": f"unexpected result type: {type(result).__name__}"}
                canonical_json(result)
                if result.get("ok") is True and engine in EVIDENCE_ENGINES:
                    if on_verify:
                        on_verify()
                    result = verify_evidence(engine, self.job, result, before, input_stamps)
                if result.get("ok") is True and (engine == "media_encoder" or crafting):
                    if any(artifact_stamp(Path(stamp["path"])) != stamp for stamp in input_stamps):
                        raise ValueError("Native operation input changed during execution")
                    result["inputDigests"] = input_stamps
                if result.get("ok") is True and action.get("assertions"):
                    assertions = assertion_results(result, action["assertions"])
                    result = {**result, "ok": all(row["ok"] for row in assertions), "assertions": assertions}
            except Exception as exc:
                result = {"ok": False, "error": str(exc), "exceptionType": type(exc).__name__}
            attempts.append({"attempt": attempt + 1, "elapsed": time.monotonic() - started, "result": result})
            if result.get("ok") is True:
                break
            if mutation and result.get("outcome") != "NOT_DISPATCHED":
                break
            if attempt < retries:
                time.sleep(action.get("retryDelay", min(5, 0.5 * (2 ** attempt))))

        if result.get("ok") is True:
            if checks and on_verify:
                on_verify()
            verification = self.verify(checks)
            verified = all(row.get("ok") is True for row in verification)
            observed = reviewed_artifacts(checks, verification) if verified else []
            if verified and required_artifacts:
                try:
                    for path in required_artifacts:
                        current = artifact_stamp(path)
                        if (not current["exists"] or path.stat().st_size == 0
                                or current == output_candidates[str(path)] or current not in observed):
                            verified = False
                            break
                except (OSError, ValueError):
                    verified = False
            if verified:
                evidence = {**result, "verification": verification} if verification else result
                produced = [stamp for stamp in observed if stamp["exists"] and stamp != output_candidates.get(stamp["path"])]
                return {
                    "ok": True, "outcome": "VERIFIED", "selected": "primary", "result": evidence, "attempts": attempts,
                    "durableArtifacts": result.get("artifactDigests", []) + observed,
                    "producedArtifacts": result.get("artifactDigests", []) + produced if mutation else [],
                    "durableInputs": result.get("inputDigests", []),
                    "durableChecks": [check for check in checks if check["engine"] != "artifact" and check.get("durable")],
                }
            result = {"ok": False, "error": "verification failed", "primary": result, "verification": verification}
        if mutation and result.get("outcome") != "NOT_DISPATCHED":
            return {"ok": False, "outcome": "UNKNOWN_OUTCOME", "result": result, "attempts": attempts}

        fallbacks = []
        shared_checks = (*inherited_checks, *(acceptance or route_checks))
        for index, fallback in enumerate(action.get("fallbacks", [])):
            candidate = self.execute_action(fallback, depth + 1, shared_checks, on_verify)
            fallbacks.append({"index": index, "result": candidate})
            if candidate.get("ok") is True:
                return {
                    "ok": True, "outcome": "VERIFIED", "selected": f"fallback[{index}]",
                    "result": candidate["result"], "attempts": attempts, "fallbacks": fallbacks,
                    "durableArtifacts": candidate["durableArtifacts"], "durableChecks": candidate["durableChecks"],
                    "durableInputs": candidate["durableInputs"], "producedArtifacts": candidate["producedArtifacts"],
                }
            if candidate.get("outcome") == "UNKNOWN_OUTCOME":
                return {
                    "ok": False, "outcome": "UNKNOWN_OUTCOME", "result": candidate,
                    "attempts": attempts, "fallbacks": fallbacks,
                }
        return {"ok": False, "outcome": "NOT_DISPATCHED", "result": result, "attempts": attempts, "fallbacks": fallbacks}


def premiere_output_path(job, action):
    op, args = action.get("op"), action.get("args", {})
    if op == "exportSequence":
        output = args.get("outputFile")
    elif op == "exportTimelineInterchange":
        output = args.get("path")
    elif op == "exportFrame":
        filename = Path(args["filename"])
        if filename.is_absolute() or len(filename.parts) != 1:
            raise ValueError("Premiere frame filename must be a single file name")
        output = Path(args["filepath"]) / filename
    else:
        return None
    if not output or not Path(output).is_absolute():
        raise ValueError("Premiere export requires an absolute output file in the job")
    return job_path(job, output)


def job_path(job, value):
    path = (job / value).resolve()
    if not path.is_relative_to(job.resolve()):
        raise ValueError(f"Path must be inside the job: {value}")
    return path


def _evidence_json(path):
    if not path.is_file() or path.stat().st_size <= 0:
        raise ValueError(f"Missing or empty evidence: {path}")
    document = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(document, dict):
        raise ValueError(f"Expected an evidence object in {path}")
    return document


def evidence_paths(job, engine, action):
    media = Path(action["media"])
    if engine == "analysis":
        return [job_path(job, action.get("out", job / "analysis" / (media.stem + ".analysis.json")))]
    if engine == "qc":
        return [job_path(job, action.get("out", job / "qc" / (media.name + ".json")))]
    if engine == "transcribe":
        directory = job_path(job, action.get("outDir", job / "analysis" / (media.stem + "-transcript")))
        return [directory / name for name in ("transcript.json", "transcript.srt", "transcript.vtt")]
    directory = job_path(job, action.get("outDir", job / "qc" / (media.stem + "-review")))
    return [directory / "review-packet.json"]


def signature(stat_result):
    return stat_result.st_ino, stat_result.st_ctime_ns, stat_result.st_mtime_ns, stat_result.st_size


def file_signature(path):
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return signature(stat)


def evidence_inputs(action):
    if action.get("engine") == "media_encoder":
        return [Path(value).resolve() for key, value in action.get("args", {}).items()
                if key in {"source", "preset", "project"}]
    if action.get("engine") not in EVIDENCE_ENGINES:
        return []
    keys = ("media", "spec", "captions") if action["engine"] == "qc" else ("media",)
    return [Path(action[key]).resolve() for key in keys if action.get(key)]


def verify_evidence(engine, job, result, before, input_stamps):
    path = next(iter(before))
    for artifact, initial in before.items():
        if not artifact.is_file() or file_signature(artifact) == initial:
            raise ValueError(f"Engine did not produce fresh evidence: {artifact}")
    document = _evidence_json(path)
    acceptance = document.get("summary", {}) if engine == "qc" else document
    if acceptance.get("ok") is not True:
        raise ValueError(f"Evidence did not meet {engine} acceptance: {path}")
    for artifact in before:
        if artifact.stat().st_size > 0:
            continue
        if engine == "transcribe" and artifact.suffix == ".srt" and (
            document.get("segments") == [] and document.get("subtitle_quality", {}).get("state") == "NOT_APPLICABLE"
        ):
            continue
        raise ValueError(f"Evidence is empty: {artifact}")
    if any(artifact_stamp(Path(stamp["path"])) != stamp for stamp in input_stamps):
        raise ValueError("Evidence input changed during measurement")
    outputs = list(before)
    if engine == "review":
        visuals = [frame["path"] for frame in document.get("frames", [])] + [document.get("contact_sheet"), document.get("waveform")]
        for visual in filter(None, visuals):
            member = job_path(job, visual)
            if not member.is_file() or member.stat().st_size <= 0:
                raise ValueError(f"Missing referenced review artifact: {member}")
            outputs.append(member)
    return {**result, "evidence": str(path), "artifactDigests": [artifact_stamp(artifact) for artifact in outputs],
            "inputDigests": input_stamps}


def hash_stream(handle):
    digest = hashlib.sha256()
    for block in iter(lambda: handle.read(1024 * 1024), b""):
        digest.update(block)
    return digest.hexdigest()


def artifact_stamp(path):
    if not path.is_file():
        return {"path": str(path), "exists": False, "sha256": None}
    initial = file_signature(path)
    digest = sha256_file(path)
    if file_signature(path) != initial:
        raise ValueError(f"Artifact changed during verification: {path}")
    return {"path": str(path), "exists": True, "sha256": digest}


def reviewed_artifacts(checks, evidence):
    stamps = []
    for check, item in zip(checks, evidence):
        if check["engine"] == "artifact" and check.get("durable", True):
            observed = item["result"]
            stamps.append({"path": observed["path"], "exists": observed["exists"], "sha256": observed.get("sha256")})
    return stamps


def verify_resumed_outcome(executor, action, result):
    try:
        if "durableArtifacts" not in result or "durableChecks" not in result:
            raise ValueError("Journal entry predates durable evidence")
        for stored in result["durableArtifacts"]:
            if artifact_stamp(job_path(executor.job, stored["path"])) != stored:
                raise ValueError(f"Artifact changed since verification: {stored['path']}")
        candidates = list(_walk_actions([action]))
        permitted_inputs = {path for candidate in candidates for path in evidence_inputs(candidate)}
        structured_crafting = any(candidate["engine"] in CRAFTING_ENGINES and "op" in candidate for candidate in candidates)
        stored_inputs = result.get("durableInputs")
        if stored_inputs is None and (permitted_inputs or structured_crafting):
            raise ValueError("Journal entry predates input integrity checks")
        for stored in stored_inputs or []:
            path = Path(stored["path"])
            if path not in permitted_inputs and not (
                structured_crafting and path.is_absolute() and job_path(executor.job, path) == path
            ):
                raise ValueError(f"Evidence input outside the operation scope: {path}")
            if artifact_stamp(path) != stored:
                raise ValueError(f"Evidence input changed since verification: {path}")
        reread = executor.verify(result["durableChecks"])
        if any(row.get("ok") is not True for row in reread):
            raise ValueError("A required native postcondition no longer passes")
    except (OSError, ValueError) as exc:
        return {"ok": False, "outcome": "STALE_EVIDENCE", "error": str(exc), "previous": result}
    return result


def _measured_absence(verification):
    return (
        bool(verification) and any(not row.get("ok") for row in verification)
        and all(row.get("attempts") and row["attempts"][-1]["result"].get("assertions") for row in verification)
    )


def measured_preflight_absence(job, action, checks, verification):
    if _measured_absence(verification):
        return True
    if action["engine"] not in CRAFTING_ENGINES or "op" not in action or len(checks) != len(verification):
        return False
    try:
        checkpoint = job_path(job, action["args"]["checkpoint"])
        missing_checkpoint = any(
            check["engine"] == "artifact" and job_path(job, check["path"]) == checkpoint
            and row.get("result", {}).get("exists") is False and not row.get("ok")
            for check, row in zip(checks, verification)
        )
        return missing_checkpoint and all(
            (row.get("attempts") and row["attempts"][-1]["result"].get("assertions"))
            or (check["engine"] == action["engine"] and is_read_only(check)
                and row.get("outcome") == "NOT_DISPATCHED"
                and job_path(job, check["args"]["project"]) == checkpoint)
            for check, row in zip(checks, verification)
        )
    except (KeyError, OSError, ValueError):
        return False


def reconciliation_input_stamps(executor, action):
    paths = set()
    for candidate in _walk_actions([action]):
        if candidate["engine"] in CRAFTING_ENGINES and "op" in candidate and not is_read_only(candidate):
            paths.update(executor.prepare_crafting_action(candidate)[3])
    stamps = [artifact_stamp(path) for path in sorted(paths)]
    if any(not stamp["exists"] for stamp in stamps):
        raise ValueError("Reconciliation requires readable declared Crafting inputs")
    return stamps


def reconciliation_inputs_match(job, stamps):
    try:
        return all(artifact_stamp(job_path(job, stamp["path"])) == stamp for stamp in stamps)
    except (OSError, ValueError):
        return False


def _unknown_outcome(previous):
    return {
        "ok": False, "outcome": "UNKNOWN_OUTCOME",
        "error": "Job has an unresolved operation intent; inspect the host state before repair",
        **({"previous": previous} if previous else {}),
    }


def run_plan(executor, plan, plan_path, output, policy):
    actions = plan["actions"]
    operations = operation_records(actions, plan_path, policy)
    payload = {"reportFormat": 1, "ok": False, "editorPolicy": policy, "results": [], "phaseHistory": []}

    def phase(status, operation_key=None):
        payload["status"] = status
        payload["phaseHistory"].append({
            "status": status, "at": time.time(), "operationKey": operation_key,
        })
        if status == "PLAN_VERIFIED":
            journal.record_verified_report(payload)
        atomic_report(output, payload)

    with Journal.open(executor.job) as journal:
        journal.validate_keys(operations)
        for index, (action, (key, fingerprint)) in enumerate(zip(actions, operations)):
            started = time.monotonic()
            sensitive = any(not is_read_only(candidate) for candidate in _walk_actions([action]))
            checks = (*verification_actions(action, "acceptance"), *verification_actions(action))
            existing = journal.lookup(key) if sensitive else None
            resumed = bool(existing and existing[1] == "VERIFIED")
            unresolved = journal.uncertain_operations() if sensitive else set()
            if resumed:
                phase("VERIFYING", key)
                result = verify_resumed_outcome(executor, action, json.loads(existing[2]))
            elif unresolved:
                previous = json.loads(existing[2]) if existing and existing[2] else None
                result = _unknown_outcome(previous)
                if unresolved == {key} and action.get("reconcileOnResume") and previous and measured_preflight_absence(
                    executor.job, action, checks, previous.get("before", []),
                ):
                    phase("VERIFYING", key)
                    after = executor.verify(checks)
                    input_stamps = previous.get("beforeInputs", [])
                    if all(row.get("ok") is True for row in after) and reconciliation_inputs_match(executor.job, input_stamps):
                        result = {
                            "ok": True, "outcome": "VERIFIED", "selected": "reconciled",
                            "before": previous["before"], "verification": after,
                            "durableArtifacts": reviewed_artifacts(checks, after),
                            "durableInputs": input_stamps, "producedArtifacts": [],
                            "durableChecks": [check for check in checks if check["engine"] != "artifact" and check.get("durable")],
                        }
                        journal.result(key, result["outcome"], result)
                        resumed = True
                    else:
                        result["verification"] = after
            else:
                phase("EXECUTING", key)
                baseline = {}
                if action.get("reconcileOnResume"):
                    prior = executor.verify(checks)
                    if not measured_preflight_absence(executor.job, action, checks, prior):
                        result = {
                            "ok": False, "outcome": "NOT_DISPATCHED",
                            "error": "Reconciliation requires a measured unsatisfied preflight postcondition",
                            "before": prior,
                        }
                        payload["results"].append({"index": index, "engine": action["engine"], "result": result})
                        break
                    try:
                        input_stamps = reconciliation_input_stamps(executor, action)
                    except (OSError, ValueError) as exc:
                        payload["results"].append({"index": index, "engine": action["engine"], "result": {
                            "ok": False, "outcome": "NOT_DISPATCHED", "error": str(exc),
                        }})
                        break
                    baseline.update(before=prior, beforeInputs=input_stamps)
                if sensitive:
                    journal.intent(key, fingerprint, baseline)
                result = executor.execute_action(action, on_verify=lambda: phase("VERIFYING", key))
                result = {**result, **baseline}
                if sensitive:
                    journal.result(key, result["outcome"], result)
            payload["results"].append({
                "index": index, "idempotencyKey": key, "engine": action["engine"],
                "elapsed": time.monotonic() - started, "resumed": resumed, "result": result,
            })
            atomic_report(output, payload)
            if result.get("outcome") == "UNKNOWN_OUTCOME" or (
                not result.get("ok") and not action.get("continueOnError", False)
            ):
                break
        rows = payload["results"]
        payload["ok"] = len(rows) == len(actions) and all(row["result"].get("ok") is True for row in rows)
        if payload["ok"]:
            phase("PLAN_VERIFIED")
        elif any(row["result"].get("outcome") == "UNKNOWN_OUTCOME" for row in rows):
            phase("UNKNOWN_OUTCOME")
        else:
            phase("FAILED")
    return payload


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("plan")
    ap.add_argument("--job-root", required=True)
    ap.add_argument("--skill-root", required=True)
    ap.add_argument("--control-uri", default="ws://127.0.0.1:8766")
    ap.add_argument("--allow-shell", action="store_true", help="Authorize trusted local shell actions under crafting-first")
    ap.add_argument("--allow-crafting-argv", action="store_true", help="Authorize legacy local Crafting CLI argument lists")
    ns = ap.parse_args()

    job = Path(ns.job_root).resolve()
    skill = Path(ns.skill_root).resolve()
    plan_path = Path(ns.plan)
    plan = load_plan(plan_path, skill)
    validate_plan(plan, strict=True)
    try:
        ex = Executor(job, skill, ns.control_uri, allow_shell=ns.allow_shell)
        editor_policy = validate_editor_policy(
            plan, ex.editor_policy, allow_shell=ns.allow_shell, allow_crafting_argv=ns.allow_crafting_argv,
        )
        out = job_path(job, plan.get("report", "logs/execution-report.json"))
        if not out.is_relative_to(job / "logs") or out == plan_path.resolve():
            raise ValueError("Execution report must be a JSON file under job logs, separate from the plan")
        if out.suffix.lower() != ".json":
            raise ValueError("Execution report must have a .json suffix")
        evidence_paths_in_plan = {
            path for action in _walk_actions(plan["actions"])
            for path in [*evidence_inputs(action), *(evidence_paths(job, action["engine"], action)
                         if action["engine"] in EVIDENCE_ENGINES else [])]
        }
        evidence_paths_in_plan.update(
            job_path(job, action["path"]) for action in _walk_actions(plan["actions"]) if action["engine"] == "artifact"
        )
        if out in evidence_paths_in_plan:
            raise ValueError("Execution report cannot overwrite action evidence or inputs")
        if out.exists():
            previous = _read_json(out)
            if previous.get("reportFormat") != 1 and not (
                previous.get("editorPolicy") in ("crafting-first", "adobe-only")
                and isinstance(previous.get("phaseHistory"), list)
                and isinstance(previous.get("results"), list)
            ):
                raise ValueError("Existing path is not an execution report")
        payload = run_plan(ex, plan, plan_path, out, editor_policy)
    except (OSError, ValueError, RuntimeError) as exc:
        raise SystemExit(f"Execution failed for job {job}: {exc}") from exc
    print(json.dumps(payload, indent=2, ensure_ascii=False))
    raise SystemExit(0 if payload["ok"] else 2)


if __name__ == "__main__":
    main()
