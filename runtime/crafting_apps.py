#!/usr/bin/env python3
"""Install, discover, probe, and invoke the video-related Crafting Apps CLIs.

Only FilmCraft (video editing) and EffectCraft (motion graphics/VFX) are in
scope.  Releases are downloaded from the official ``storytold`` GitHub
repositories and must match the published SHA256SUMS.txt before extraction.
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import re
import shutil
import subprocess
import tempfile
import uuid
from pathlib import Path
from urllib.parse import urlsplit

from managed_release import contained_path, private_state_directory, release_hashes, sha256_file, verified_release, write_manifest
from release_io import MAX_ARTIFACT_BYTES, download_release, extract_release as _extract, open_release


APPS = {
    "filmcraft": {
        "cli": "filmcraft-cli",
        "repo": "storytold/filmcraft",
        "role": "nonlinear video editing, color, sound, captions, and delivery",
    },
    "effectcraft": {
        "cli": "effectcraft-cli",
        "repo": "storytold/effectcraft",
        "role": "motion graphics, compositing, visual effects, and animation",
    },
}
USER_AGENT = "autonomous-video-editor-crafting-apps/1"


def _arch() -> str:
    machine = platform.machine().lower()
    if machine in {"x86_64", "amd64", "x64"}:
        return "x86_64"
    if machine in {"aarch64", "arm64"}:
        return "aarch64"
    if machine in {"x86", "i386", "i686"}:
        return "x86"
    return machine


def release_asset(app: str, version: str, system: str | None = None, arch: str | None = None) -> str:
    """Return the official release artifact containing the requested CLI."""
    system = system or platform.system()
    arch = arch or _arch()
    if system == "Darwin":
        return f"{app}-cli-{version}-macos-universal.zip"
    if system == "Windows":
        win_arch = {"x86_64": "x64", "aarch64": "arm64", "x86": "x86"}.get(arch)
        if not win_arch:
            raise RuntimeError(f"Unsupported Windows architecture: {arch}")
        return f"{app}-{version}-windows-{win_arch}-portable.zip"
    if system == "Linux":
        linux_arch = {"x86_64": "x86_64", "aarch64": "aarch64"}.get(arch)
        if not linux_arch:
            raise RuntimeError(f"Unsupported Linux architecture: {arch}")
        return f"{app}-{version}-linux-{linux_arch}.tar.gz"
    if system == "FreeBSD" and arch == "x86_64":
        return f"{app}-{version}-freebsd-x86_64.tar.gz"
    raise RuntimeError(f"No official {app} CLI release for {system}/{arch}")


def latest_version(repo: str, timeout: float = 30) -> str:
    """Resolve GitHub's /releases/latest redirect without requiring the API."""
    url = f"https://github.com/{repo}/releases/latest"
    with open_release(url, USER_AGENT, timeout, "HEAD") as response:
        final = urlsplit(response.geturl())
    match = re.fullmatch(rf"/{re.escape(repo)}/releases/tag/v?([^/?#]+)", final.path, re.IGNORECASE)
    if not match or final.hostname != "github.com":
        raise RuntimeError(f"Could not resolve latest release tag for {repo}")
    version = match.group(1)
    if version in {".", ".."} or not re.fullmatch(r"[0-9A-Za-z][0-9A-Za-z._-]*", version):
        raise RuntimeError(f"Unsafe release tag for {repo}: {version}")
    return version


def _download(url: str, destination: Path, timeout: float = 120) -> None:
    limit = 2 * 1024 * 1024 if destination.name == "SHA256SUMS.txt" else MAX_ARTIFACT_BYTES
    download_release(url, destination, USER_AGENT, timeout, max_bytes=limit)


def _sha256(path: Path) -> str:
    return sha256_file(path)


def _expected_checksum(checksums: str, artifact: str) -> str:
    matches = []
    for line in checksums.splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and re.fullmatch(r"[0-9a-fA-F]{64}", parts[0]):
            name = parts[-1].lstrip("*")
            if name == artifact:
                matches.append(parts[0].lower())
    if len(matches) != 1:
        raise RuntimeError(f"Expected one checksum for {artifact} in SHA256SUMS.txt")
    return matches[0]


def _binary_name(app: str) -> str:
    suffix = ".exe" if platform.system() == "Windows" else ""
    return APPS[app]["cli"] + suffix


def _find_in_tree(root: Path, app: str) -> Path | None:
    if not root.exists():
        return None
    candidates = sorted(root.rglob(_binary_name(app)), key=lambda p: (len(p.parts), str(p)))
    return contained_path(candidates[0], root) if candidates else None


def _managed_binary(app: str, state_dir: Path) -> Path:
    state = private_state_directory(state_dir)
    root = contained_path(state / "crafting-apps" / app, state)
    manifest_path = contained_path(root / "install.json", root)
    manifest = _parse_json_object_or_array(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or manifest.get("schema_version") != 2 or manifest.get("app") != app:
        raise ValueError("Managed Crafting CLI needs a verified installation manifest")
    release = verified_release(root, Path(manifest["release"]), manifest["files_sha256"])
    binary = contained_path(Path(manifest["path"]), release)
    if binary.name != _binary_name(app) or not binary.is_file() or not os.access(binary, os.X_OK):
        raise ValueError("Verified release is missing its CLI executable")
    return binary


def _trusted_candidates(app: str, state_dir: Path | None):
    managed_root = None
    if state_dir is not None:
        managed_root = (Path(state_dir) / "crafting-apps").resolve()
        try:
            yield _managed_binary(app, state_dir)
        except (OSError, ValueError, TypeError, KeyError):
            pass
    path = shutil.which(APPS[app]["cli"])
    if path and Path(path).is_absolute():
        system_path = Path(path).resolve()
        if managed_root is None or managed_root not in system_path.parents:
            yield system_path


def discover(app: str, state_dir: Path | None = None) -> str | None:
    """Find a working managed release first, then a working CLI on PATH."""
    for candidate in _trusted_candidates(app, state_dir):
        if probe(app, str(candidate)).get("available"):
            return str(candidate)
    return None


def matches_trusted_cli(app: str, executable: str, state_dir: Path | None) -> bool:
    """Recheck initialized executable against machine state or the local PATH."""
    try:
        requested = Path(executable)
        return requested.is_absolute() and any(requested == path for path in _trusted_candidates(app, state_dir))
    except (OSError, TypeError, ValueError):
        return False


def _parse_json_object_or_array(text: str) -> dict | list:
    def unique_members(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"Duplicate JSON member: {key}")
            result[key] = value
        return result

    def reject_constant(value):
        raise ValueError(f"Invalid JSON constant: {value}")

    payload = json.loads(text, object_pairs_hook=unique_members, parse_constant=reject_constant)
    if not isinstance(payload, (dict, list)):
        raise ValueError("Expected a JSON object or array")
    return payload


def _payload_error(payload: dict | list) -> str | None:
    if isinstance(payload, list):
        return next((error for row in payload if isinstance(row, dict) and (error := _payload_error(row))), None)
    for key in ("ok", "success"):
        if key in payload and payload[key] is not True:
            return f"Crafting CLI reported unsuccessful {key} status"
    if payload.get("error") or payload.get("errors") or payload.get("status") in ("failed", "error", "failure"):
        return "Crafting CLI reported an application error"
    result = payload.get("result")
    return _payload_error(result) if isinstance(result, (dict, list)) else None


def _catalog_names(catalog: dict | list) -> list[str]:
    while isinstance(catalog, dict):
        wrapper = next((key for key in ("commands", "schemas", "result") if key in catalog), None)
        if wrapper is None:
            break
        catalog = catalog[wrapper]
    if isinstance(catalog, list):
        names = [row.get("id") or row.get("name") or row.get("command") if isinstance(row, dict) else row for row in catalog]
    elif isinstance(catalog, dict):
        metadata = {"ok", "success", "status", "version", "error", "errors", "description"}
        commands = {key: value for key, value in catalog.items() if key not in metadata}
        if not all(isinstance(row, dict) for row in commands.values()):
            raise ValueError("Catalog command definitions must be objects")
        names = list(commands)
    else:
        raise ValueError("Catalog must contain a command array or object")
    if not names or not all(isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.:/-]*", name) for name in names):
        raise ValueError("Catalog contains missing or invalid command identifiers")
    if len(set(names)) != len(names):
        raise ValueError("Catalog contains duplicate command identifiers")
    return names


def _catalog_probe(app: str, path: str) -> dict:
    args = ["commands", "--json"] if app == "filmcraft" else ["exec", "--list", "--schemas", "--json"]
    run = run_cli(path, args, timeout=30)
    if not run["ok"]:
        return {**run, "args": args}
    try:
        names = _catalog_names(run["json"])
        return {"ok": True, "args": args, "command_count": len(names), "command_names": names}
    except ValueError as exc:
        return {"ok": False, "args": args, "error": str(exc)}


def probe(app: str, path: str | None) -> dict:
    result = {"app": app, "role": APPS[app]["role"], "path": path, "available": False, "version": None}
    if not path:
        result["error"] = "CLI not found"
        return result
    try:
        run = subprocess.run([path, "--version"], text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20)
        output = (run.stdout or run.stderr).strip()
        version_ok = run.returncode == 0 and bool(output)
        catalog = _catalog_probe(app, path) if version_ok else {"ok": False, "error": "version probe failed"}
        result.update({
            "available": version_ok and catalog.get("ok", False),
            "returncode": run.returncode,
            "version": output.splitlines()[0] if output else None,
            "stdout": run.stdout[-4000:],
            "stderr": run.stderr[-4000:],
            "catalog_probe": catalog,
        })
    except Exception as exc:
        result["error"] = str(exc)
    return result


def install(app: str, state_dir: Path, force: bool = False, timeout: float = 300) -> dict:
    """Install one official CLI release under a machine-local state directory."""
    result = {"app": app, "ok": False, "installed": False, "reused": False, "path": None}
    try:
        state_dir = Path(state_dir).absolute()
        state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        state_dir = private_state_directory(state_dir)
        root = state_dir / "crafting-apps" / app
        root.mkdir(parents=True, exist_ok=True)
        contained_path(root, state_dir)
        if not force:
            existing = discover(app, state_dir)
            if existing:
                return {"app": app, "ok": True, "installed": False, "reused": True, "path": existing, "probe": probe(app, existing)}

        version = latest_version(APPS[app]["repo"])
        artifact = release_asset(app, version)
        tag = f"v{version}"
        base = f"https://github.com/{APPS[app]['repo']}/releases/download/{tag}"
        downloads = root / "downloads" / version
        archive = downloads / artifact
        checksums = downloads / "SHA256SUMS.txt"
        downloads.mkdir(parents=True, exist_ok=True)
        contained_path(downloads, root)
        # Always obtain the expected digest from the publisher before deciding
        # whether cached archive bytes can be reused.
        _download(f"{base}/SHA256SUMS.txt", checksums, min(timeout, 120))
        expected = _expected_checksum(checksums.read_text(encoding="utf-8"), artifact)
        if force or archive.is_symlink() or not archive.is_file() or _sha256(archive) != expected:
            _download(f"{base}/{artifact}", archive, timeout)
        contained_path(archive, downloads)
        actual = _sha256(archive)
        if actual != expected:
            raise RuntimeError(f"Checksum mismatch for {artifact}: expected {expected}, got {actual}")

        releases = root / "releases"
        releases.mkdir(parents=True, exist_ok=True)
        contained_path(releases, root)
        final = releases / f"{version}-{actual[:12]}-{uuid.uuid4().hex}"
        with tempfile.TemporaryDirectory(prefix=f".{app}-{version}-stage-", dir=str(releases)) as temp_raw:
            staged = Path(temp_raw)
            _extract(archive, staged)
            binary = _find_in_tree(staged, app)
            if not binary:
                raise RuntimeError(f"{_binary_name(app)} was not present in {artifact}")
            if platform.system() != "Windows":
                binary.chmod(binary.stat().st_mode | 0o700)
            binary_relative = binary.relative_to(staged)
            files_sha256 = release_hashes(staged)
            checked = probe(app, str(binary))
            if not checked.get("available"):
                raise RuntimeError(f"Installed CLI failed a capability probe: {checked}")
            if release_hashes(staged) != files_sha256:
                raise RuntimeError("Crafting CLI release files changed during validation")
            Path(temp_raw).replace(final)
        binary = final / binary_relative
        manifest = {
            "schema_version": 2,
            "app": app,
            "repo": APPS[app]["repo"],
            "version": version,
            "artifact": artifact,
            "sha256": actual,
            "path": str(binary),
            "release": str(final),
            "files_sha256": files_sha256,
        }
        write_manifest(root / "install.json", manifest)
        checked["path"] = str(binary)
        result.update({"ok": True, "installed": True, "version": version, "artifact": artifact, "sha256": actual, "path": str(binary), "probe": checked})
    except Exception as exc:
        result["error"] = str(exc)
    return result


def install_video_clis(state_dir: Path, force: bool = False) -> dict:
    results = {app: install(app, state_dir, force=force) for app in APPS}
    return {"ok": all(row.get("ok") for row in results.values()), "apps": results}


def status(state_dir: Path | None = None) -> dict:
    return {app: probe(app, discover(app, state_dir)) for app in APPS}


def run_cli(path: str, argv: list[str], timeout: float = 3600, cwd: str | None = None) -> dict:
    try:
        result = subprocess.run([path, *argv], cwd=cwd, text=True, encoding="utf-8", errors="strict",
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    except (subprocess.TimeoutExpired, UnicodeError) as exc:
        return {"ok": False, "outcome": "UNKNOWN_OUTCOME", "error": str(exc)}
    except (OSError, ValueError) as exc:
        return {"ok": False, "outcome": "NOT_DISPATCHED", "error": str(exc)}

    parsed = None
    error = f"Crafting CLI exited with status {result.returncode}" if result.returncode else None
    output = result.stdout.lstrip()
    if "--json" in argv or output.startswith(("{", "[")):
        try:
            parsed = _parse_json_object_or_array(output)
            error = error or _payload_error(parsed)
        except (ValueError, RecursionError) as exc:
            error = error or f"Invalid Crafting CLI JSON: {exc}"
    response = {
        "ok": error is None,
        "returncode": result.returncode,
        "stdout": result.stdout[-32000:],
        "stderr": result.stderr[-32000:],
        "json": parsed,
    }
    if error:
        response.update(outcome="UNKNOWN_OUTCOME", error=error)
    return response


def payload_succeeded(payload: dict) -> bool:
    """Interpret both action payloads and the per-app status payload."""
    if "ok" in payload:
        return bool(payload["ok"])
    return bool(payload) and all(isinstance(row, dict) and row.get("available") for row in payload.values())


def main() -> None:
    parser = argparse.ArgumentParser(description="Manage FilmCraft and EffectCraft command-line tools")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("status", "install"):
        p = sub.add_parser(name)
        p.add_argument("--state-dir", required=True)
        if name == "install":
            p.add_argument("--force", action="store_true")
            p.add_argument("--app", choices=[*APPS, "all"], default="all")
    run = sub.add_parser("run")
    run.add_argument("--state-dir", required=True)
    run.add_argument("--app", choices=APPS, required=True)
    run.add_argument("--timeout", type=float, default=3600)
    run.add_argument("args", nargs=argparse.REMAINDER)
    ns = parser.parse_args()
    state_dir = Path(ns.state_dir).expanduser().resolve()
    if ns.command == "status":
        payload = status(state_dir)
    elif ns.command == "install":
        payload = install_video_clis(state_dir, ns.force) if ns.app == "all" else install(ns.app, state_dir, ns.force)
    else:
        path = discover(ns.app, state_dir)
        payload = run_cli(path, ns.args[1:] if ns.args[:1] == ["--"] else ns.args, ns.timeout) if path else {"ok": False, "error": f"{APPS[ns.app]['cli']} not found"}
    print(json.dumps(payload, indent=2, ensure_ascii=False))
    raise SystemExit(0 if payload_succeeded(payload) else 2)


if __name__ == "__main__":
    main()
