#!/usr/bin/env python3
"""Shared helpers for launching and inspecting the loopback orchestrator."""
from __future__ import annotations

import json
import platform
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlparse

from job_files import open_job_log, write_text_atomically


def read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {} if default is None else default


def local_control_uri(uri: str) -> str:
    parsed = urlparse(uri)
    if (
        parsed.scheme != "ws"
        or parsed.hostname not in {"127.0.0.1", "localhost"}
        or not parsed.port
        or parsed.port == 8765
        or parsed.username is not None
        or parsed.path not in ("", "/")
        or parsed.params
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("Control URI must be a loopback ws:// origin with an explicit control port")
    return f"ws://127.0.0.1:{parsed.port}"


def broker_command(skill: Path, secret_file: Path, state: Path, control_uri: str | None = None) -> list[str]:
    command = [sys.executable, str(skill / "runtime/orchestrator.py"), "--secret-file", str(secret_file), "--state", str(state)]
    if control_uri:
        parsed = urlparse(local_control_uri(control_uri))
        command.extend(["--host", "127.0.0.1", "--control-port", str(parsed.port)])
    return command


def start_broker(
    skill: Path,
    job: Path,
    secret_file: Path | None = None,
    control_uri: str | None = None,
) -> subprocess.Popen:
    secret_file = secret_file or (job / "runtime/bridge-secret.txt")
    state = job / "runtime/broker-state.json"
    log_path = job / "logs/broker.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log = open_job_log(log_path)
    kwargs = {}
    if platform.system() == "Windows":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    with log:
        proc = subprocess.Popen(
            broker_command(skill, secret_file, state, control_uri),
            stdout=log,
            stderr=log,
            **kwargs,
        )
    write_text_atomically(job / "runtime/broker.pid", str(proc.pid))
    return proc

def broker_start_allowed(status):
    return (status.get("ok") is False and status.get("outcome") == "NOT_DISPATCHED"
            and status.get("errorCode") == "CONNECTION_REFUSED")


def premiere_launch_allowed(status, ping):
    return (status.get("ok") is True and not ping.get("ok")
            and (status.get("result") or {}).get("premiere_connected") is False)
