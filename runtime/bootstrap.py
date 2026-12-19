#!/usr/bin/env python3
"""Create an isolated runtime, install its dependencies, then initialize a job.

This file intentionally uses only the Python standard library.  It is the
supported Python entry point on a machine that has the skill but none of its
Python packages yet.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path


def _venv_python(venv: Path) -> Path:
    return venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _run(command: list[str], **kwargs) -> subprocess.CompletedProcess:
    result = subprocess.run(command, text=True, **kwargs)
    if result.returncode:
        raise RuntimeError(f"Command failed ({result.returncode}): {' '.join(command)}")
    return result


def _venv_ready(python: Path) -> bool:
    """A partial venv can contain Python before pip is available."""
    if not python.is_file():
        return False
    # sys.prefix differs from sys.base_prefix even when the venv was created
    # with --system-site-packages. Require an explicit isolated configuration.
    venv_root = python.parents[1]
    try:
        config = (venv_root / "pyvenv.cfg").read_text(encoding="utf-8")
    except OSError:
        return False
    include_system = re.search(r"^\s*include-system-site-packages\s*=\s*(true|false)\s*$", config, re.I | re.M)
    if not include_system or include_system.group(1).lower() != "false":
        return False
    try:
        interpreter = subprocess.run(
            [str(python), "-c", "import sys; assert sys.prefix != sys.base_prefix"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30,
        )
        if interpreter.returncode:
            return False
        pip = subprocess.run(
            [str(python), "-m", "pip", "--version"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30,
        )
        return pip.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _runtime_imports(platform_name: str | None = None) -> tuple[str, ...]:
    imports = ["websockets", "jsonschema", "psutil"]
    if (platform_name or os.name) == "nt":
        imports.extend(("pywinauto", "pyautogui"))
    return tuple(imports)


def _regular_entry(path: Path, kind) -> bool:
    metadata = path.lstat()
    return kind(metadata.st_mode) and not (
        getattr(metadata, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _read_previous_bootstrap(state_path: Path) -> dict:
    try:
        if _regular_entry(state_path, stat.S_ISREG):
            prior = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(prior, dict):
                return prior
    except (OSError, ValueError):
        pass
    return {}


def _can_probe_cached_venv(python: Path, prior: dict) -> bool:
    if (
        prior.get("isolated") is not True
        or prior.get("python") != str(python)
        or prior.get("base_python") != sys.executable
    ):
        return False
    try:
        if not (
            _regular_entry(python.parent, stat.S_ISDIR)
            and _regular_entry(python.parents[1] / "pyvenv.cfg", stat.S_ISREG)
        ):
            return False
        if os.name != "nt":
            base = Path(sys._base_executable).resolve(strict=True)
            if not python.samefile(base) and (
                not _regular_entry(python, stat.S_ISREG) or _digest(python) != _digest(base)
            ):
                return False
        elif not _regular_entry(python, stat.S_ISREG):
            return False
    except OSError:
        return False
    return _venv_ready(python)


def _publish_state(path: Path, state: dict) -> None:
    staged = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as handle:
            staged = Path(handle.name)
            json.dump(state, handle, indent=2)
        staged.replace(path)
    finally:
        if staged:
            staged.unlink(missing_ok=True)


def prepare_runtime(job: Path, skill: Path) -> tuple[Path, dict]:
    requirements = skill / "runtime/requirements.txt"
    if not requirements.is_file():
        raise RuntimeError(f"Missing runtime requirements: {requirements}")

    runtime_dir = job.resolve() / "runtime"
    runtime_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not _regular_entry(runtime_dir, stat.S_ISDIR):
        raise ValueError("Runtime directory must be a real directory inside the job")
    venv = runtime_dir / "venv"
    python = _venv_python(venv)
    state_path = runtime_dir / "bootstrap-state.json"
    wanted = _digest(requirements)
    prior = _read_previous_bootstrap(state_path)
    exists = os.path.lexists(venv)
    if exists and not _regular_entry(venv, stat.S_ISDIR):
        raise ValueError("Job virtual environment must be a real directory")
    rebuilt = not exists or not _can_probe_cached_venv(python, prior)
    if rebuilt:
        if exists:
            venv.rename(runtime_dir / f"venv-quarantined-{uuid.uuid4().hex}")
        _run([sys.executable, "-m", "venv", str(venv)])
        if not _venv_ready(python):
            raise RuntimeError(f"Virtual environment did not provide a pip-enabled Python: {python}")
    install_needed = rebuilt or prior.get("requirements_sha256") != wanted
    if not install_needed:
        imports = ",".join(_runtime_imports())
        probe = subprocess.run(
            [str(python), "-c", f"import {imports}"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        install_needed = probe.returncode != 0
    if install_needed:
        _run([
            str(python), "-m", "pip", "install", "--disable-pip-version-check",
            "--requirement", str(requirements),
        ])

    state = {
        "schema_version": 1,
        "python": str(python.absolute()),
        "base_python": sys.executable,
        "requirements": str(requirements.resolve()),
        "requirements_sha256": wanted,
        "installed_at": time.time(),
        "isolated": True,
    }
    _publish_state(state_path, state)
    return python, state


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Provision the job-local runtime and run initialize.py",
        add_help=False,
    )
    parser.add_argument("--job-root", required=True)
    parser.add_argument("--skill-root", required=True)
    ns, _ = parser.parse_known_args()
    job = Path(ns.job_root).expanduser().resolve()
    skill = Path(ns.skill_root).expanduser().resolve()
    python, _ = prepare_runtime(job, skill)
    env = os.environ.copy()
    env["AAE_BOOTSTRAPPED"] = "1"
    command = [str(python), str(skill / "runtime/initialize.py"), *sys.argv[1:]]
    raise SystemExit(subprocess.call(command, env=env))


if __name__ == "__main__":
    main()
