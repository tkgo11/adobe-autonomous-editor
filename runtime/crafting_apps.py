#!/usr/bin/env python3
"""Install, discover, probe, and invoke the video-related Crafting Apps CLIs.

Only FilmCraft (video editing) and EffectCraft (motion graphics/VFX) are in
scope.  Releases are downloaded from the official ``storytold`` GitHub
repositories and must match the published SHA256SUMS.txt before extraction.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import platform
import re
import shutil
import stat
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

# Commands can only be managed once their side effects and path arguments are
# understood. The full vendor catalog is retained independently of this policy.
READ_ONLY_COMMANDS = {
    "filmcraft": frozenset({"project.inspect", "sequence.inspect"}),
    "effectcraft": frozenset({"project.summary", "comp.info", "effect.list", "prop.get", "roto.models"}),
}
PROJECT_EDITS = {
    "filmcraft": frozenset({"file.newProject", "file.newSequence", "file.newBin", "file.import",
                            "clip.rename", "clip.setTimeInterpolation"}),
    "effectcraft": frozenset({"file.newProject", "comp.new", "layer.newSolid", "layer.addItem", "effect.apply",
                              "layer.addMask", "prop.set"}),
}
MANAGED_COMMANDS = {app: READ_ONLY_COMMANDS[app] | PROJECT_EDITS[app] for app in APPS}
_INTEGER = {"type": "integer"}
_NUMBER = {"type": "number"}
_STRING = {"type": "string"}
_BOOLEAN = {"type": "boolean"}
_SELECTOR = {"type": ["integer", "string"]}
_VECTOR_2 = {"type": "array", "items": _NUMBER, "minItems": 2, "maxItems": 2}
_COLOR = {"anyOf": [
    {"type": "string", "pattern": "^#[0-9a-fA-F]{6}$"},
    {"type": "array", "items": {"type": "number", "minimum": 0, "maximum": 1}, "minItems": 3, "maxItems": 3},
]}
# EffectCraft's generated JSON Schema often contains only descriptions.
# These constraints cover the scoped values reviewed against the native implementation.
_EFFECTCRAFT_FIELDS = {
    "comp.info": {"comp": _SELECTOR},
    "effect.list": {"filter": _STRING},
    "comp.new": {"name": _STRING, "width": _INTEGER, "height": _INTEGER, "frameRate": _NUMBER,
                 "duration": _NUMBER, "startTime": _NUMBER, "background": _COLOR,
                 "pixelAspect": _NUMBER, "shutterAngle": _NUMBER, "shutterPhase": _NUMBER,
                 "motionBlurSamples": _INTEGER, "adaptiveSampleLimit": _INTEGER, "preserveFrameRate": _BOOLEAN,
                 "preserveResolution": _BOOLEAN, "renderer": {"enum": ["classic3D", "advanced3D"]}, "open": _BOOLEAN},
    "layer.newSolid": {"name": _STRING, "color": _COLOR, "width": _INTEGER, "height": _INTEGER,
                       "pixelAspect": _NUMBER},
    "layer.addItem": {"item": _SELECTOR, "time": _NUMBER, "index": _INTEGER, "position": _VECTOR_2,
                      "duration": _NUMBER, "in": _NUMBER, "out": _NUMBER, "anchor": _VECTOR_2},
    "effect.apply": {"effect": _STRING, "layers": {"type": "array", "items": _SELECTOR}},
    "layer.addMask": {"layer": _SELECTOR, "shape": {"enum": ["rect", "ellipse", "rounded", "polygon", "star"]},
                      "rect": {"type": "array", "items": _NUMBER, "minItems": 4, "maxItems": 4},
                      "fitToLayer": _BOOLEAN, "roundness": _NUMBER, "mode": _STRING},
    "prop.get": {"layer": _SELECTOR, "path": _STRING, "prop": _STRING, "time": _NUMBER},
    "prop.set": {"layer": _SELECTOR, "path": _STRING, "prop": _STRING, "time": _NUMBER,
                 "timeBase": {"enum": ["layer", "comp"]}, "value": {"anyOf": [
                     {"type": ["number", "boolean"]},
                     {"type": "array", "items": _NUMBER, "minItems": 1, "maxItems": 4},
                 ]}},
}
_FILMCRAFT_SELECTORS = {"bin", "parent", "item", "fromItem", "fromItems", "clip", "clips"}
_MEDIA_SUFFIXES = {".mp4", ".mov", ".mxf", ".mkv", ".wav", ".aiff", ".aif", ".flac",
                   ".mp3", ".m4a", ".png", ".jpg", ".jpeg", ".tif", ".tiff", ".exr", ".webp"}


def is_crafting_read_only(app: str, op: str) -> bool:
    return op in READ_ONLY_COMMANDS.get(app, ())


def _is_typed(schema: dict) -> bool:
    if "type" in schema:
        return schema["type"] != "array" or _is_typed(schema.get("items", {}))
    return "enum" in schema or "const" in schema or bool(schema.get("anyOf")) and all(
        _is_typed(branch) for branch in schema["anyOf"]
    )


def validate_command_params(app: str, capability: dict, op: str, params: dict) -> None:
    """Validate vendor constraints and reject values without an understood type."""
    from jsonschema import Draft202012Validator

    entry = capability.get("catalog_probe", {}).get("commands", {}).get(op, {})
    schema = entry.get("input_schema")
    if not capability.get("available") or not isinstance(schema, dict) or schema.get("type") != "object":
        raise ValueError(f"{app} {op} has no usable parameter schema")
    if not isinstance(params, dict):
        raise ValueError("Crafting params must be an object")
    json.dumps(params, allow_nan=False)
    properties = schema.get("properties", {})
    for name, value in params.items():
        if name not in properties:
            raise ValueError(f"{op}.{name} is absent from the active catalog")
        field = properties[name]
        if app == "effectcraft" and name in _EFFECTCRAFT_FIELDS.get(op, {}):
            field = {"allOf": [field, _EFFECTCRAFT_FIELDS[op][name]]}
        elif app == "filmcraft" and name in _FILMCRAFT_SELECTORS and not _is_typed(field):
            field = {"type": "array", "items": _SELECTOR} if name in {"fromItems", "clips"} else _SELECTOR
        elif not _is_typed(field):
            raise ValueError(f"{op}.{name} has no supported type contract")
        error = next(Draft202012Validator(field).iter_errors(value), None)
        if error:
            raise ValueError(f"{op}.{name}: {error.message}")
    missing = set(schema.get("required", ())) - params.keys()
    if missing:
        raise ValueError(f"{op} requires {', '.join(sorted(missing))}")


def _job_file(job: Path, value: object, *, fresh: bool = False) -> Path:
    if not isinstance(value, str) or not value or "\x00" in value or ":" in Path(value).name:
        raise ValueError("Crafting paths must be local job files")
    path = Path(value)
    if not path.is_absolute():
        path = job / path
    if job not in path.parents or ".." in path.parts:
        raise ValueError(f"Crafting path is outside the job: {path}")
    if fresh:
        if path.parent != job:
            contained_path(path.parent, job)
        if os.path.lexists(path):
            raise ValueError(f"Crafting checkpoint already exists: {path}")
    else:
        contained_path(path, job)
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError(f"Crafting input must be a standalone file: {path}")
    return path


def prepare_command(app: str, capability: dict, op: str, args: dict, job: Path) -> tuple[list[str], list[Path], list[Path]]:
    """Compile audited commands into a headless invocation and its file footprint."""
    if op not in MANAGED_COMMANDS.get(app, ()):
        raise ValueError(f"{app} {op} has no managed operation contract")
    if not isinstance(args, dict) or args.keys() - {"params", "project", "checkpoint"}:
        raise ValueError("Crafting args may contain params, project and checkpoint")
    params = args.get("params", {})
    validate_command_params(app, capability, op, params)
    params = dict(params)
    root = Path(job).resolve(strict=True)
    project_dir = root / "projects" / app
    suffix = ".fcproj" if app == "filmcraft" else ".ecproj"
    inputs, outputs = [], []
    options = []
    if "project" in args:
        project = _job_file(root, args["project"])
        if project_dir not in project.parents or project.suffix.lower() != suffix:
            raise ValueError(f"{app} project must be a {suffix} in projects/{app}")
        inputs.append(project)
        options.extend(("--project", str(project)))
    elif app == "effectcraft":
        options.append("--empty")
    if app == "filmcraft":
        options.extend(("--data-dir", str(contained_path(project_dir, root))))
    if op == "file.import":
        paths = [_job_file(root, value) for value in params["paths"]]
        if not paths or any(path.suffix.lower() not in _MEDIA_SUFFIXES for path in paths) or params.get("imageSequence"):
            raise ValueError("Managed import requires explicit local media files without sequence expansion")
        inputs.extend(paths)
        params["paths"] = [str(path) for path in paths]
    if is_crafting_read_only(app, op):
        if "checkpoint" in args:
            raise ValueError("Read-only Crafting actions cannot save a checkpoint")
    else:
        checkpoint = _job_file(root, args.get("checkpoint"), fresh=True)
        if project_dir not in checkpoint.parents or checkpoint.suffix.lower() != suffix:
            raise ValueError(f"{app} checkpoint must be a {suffix} in projects/{app}")
        outputs.append(checkpoint)
        options.extend(("--save-as", str(checkpoint)))
    payload = json.dumps(params, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    return ["exec", op, payload, *options, "--json"], inputs, outputs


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
    return discover_probe(app, state_dir)["path"]


def discover_probe(app: str, state_dir: Path | None = None) -> dict:
    """Return the first working executable and its capability snapshot in one pass."""
    rejected = []
    for candidate in _trusted_candidates(app, state_dir):
        checked = probe(app, str(candidate))
        if checked["available"]:
            return checked
        rejected.append({"path": str(candidate), "detail": checked.get("error") or checked.get("catalog_probe", {}).get("error")})
    return {"app": app, "role": APPS[app]["role"], "path": None, "available": False, "version": None,
            "error": "No working trusted CLI found", "rejected": rejected}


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


def _catalog_entries(catalog: dict | list) -> dict[str, dict]:
    while isinstance(catalog, dict):
        wrapper = next((key for key in ("commands", "schemas", "result") if key in catalog), None)
        if wrapper is None:
            break
        catalog = catalog[wrapper]
    if isinstance(catalog, list):
        names = [row.get("id") or row.get("name") or row.get("command") if isinstance(row, dict) else row for row in catalog]
        rows = catalog
    elif isinstance(catalog, dict):
        metadata = {"ok", "success", "status", "version", "error", "errors", "description"}
        commands = {key: value for key, value in catalog.items() if key not in metadata}
        if not all(isinstance(row, dict) for row in commands.values()):
            raise ValueError("Catalog command definitions must be objects")
        names = list(commands)
        rows = list(commands.values())
    else:
        raise ValueError("Catalog must contain a command array or object")
    if not names or not all(isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.:/-]*", name) for name in names):
        raise ValueError("Catalog contains missing or invalid command identifiers")
    if len(set(names)) != len(names):
        raise ValueError("Catalog contains duplicate command identifiers")
    return {name: row if isinstance(row, dict) else {"id": name} for name, row in zip(names, rows)}


def _filmcraft_type(hint: str) -> dict:
    if hint.startswith("[") and hint.endswith("]"):
        return {"type": "array", "items": _filmcraft_type(hint[1:-1])}
    if hint.startswith('"') and hint.endswith('"'):
        return {"enum": hint[1:-1].split("|")}
    if hint == "str":
        return {"type": "string"}
    if hint == "bool":
        return {"type": "boolean"}
    if hint in {"f32", "f64"}:
        return {"type": "number"}
    if hint in {"u32", "u64", "n", "i32", "i64"}:
        bits = 32 if hint.endswith("32") else 64
        signed = hint.startswith("i")
        minimum = -(2 ** (bits - 1)) if signed else 0
        return {"type": "integer", "minimum": minimum, "maximum": 2 ** (bits - signed) - 1}
    bounds = re.fullmatch(r"(-?\d+)\.\.(-?\d+)", hint)
    if bounds:
        return {"type": "integer", "minimum": int(bounds[1]), "maximum": int(bounds[2])}
    return {"description": hint}


def _filmcraft_schema(hint: object) -> dict | None:
    """Translate the unambiguous subset of v0.21's parameter notation."""
    if not isinstance(hint, str) or not hint.startswith("{") or not hint.endswith("}"):
        return None
    properties, required = {}, []
    items = hint[1:-1]
    if items:
        # Complex or undocumented notation stays in the native catalog as-is.
        for field in items.split(","):
            match = re.fullmatch(r'\s*"([A-Za-z0-9_]+)"\s*:\s*("[^"\r\n]+"|\[[\w]+\]|[\w.\-]+)(\?|=[^,]+)?\s*', field)
            if not match or match[1] in properties:
                return None
            properties[match[1]] = _filmcraft_type(match[2])
            if match[3] is None:
                required.append(match[1])
    return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}


def _catalog_probe(app: str, path: str) -> dict:
    args = ["commands", "--json"] if app == "filmcraft" else ["exec", "--list", "--schemas", "--json"]
    run = run_cli(path, args, timeout=30)
    if not run["ok"]:
        return {**run, "args": args}
    try:
        native = _catalog_entries(run["json"])
        commands = {}
        for name, row in native.items():
            schema = row.get("schema")
            if schema is None and app == "filmcraft":
                schema = _filmcraft_schema(row.get("params"))
            commands[name] = {
                "native": row, "input_schema": schema, "advertised": True,
                "enabled_in_probe_context": row.get("enabled"),
                "managed": name in MANAGED_COMMANDS[app], "independently_verified": False,
            }
        canonical = json.dumps(native, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return {"ok": True, "args": args, "command_count": len(native), "command_names": list(native),
                "catalog_sha256": hashlib.sha256(canonical.encode("utf-8")).hexdigest(), "commands": commands}
    except ValueError as exc:
        return {"ok": False, "args": args, "error": str(exc)}


def probe(app: str, path: str | None) -> dict:
    result = {"app": app, "role": APPS[app]["role"], "path": path, "available": False, "version": None}
    if not path:
        result["error"] = "CLI not found"
        return result
    try:
        binary_sha = sha256_file(Path(path))
        run = subprocess.run([path, "--version"], text=True, encoding="utf-8", stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20)
        output = (run.stdout or run.stderr).strip()
        version_ok = run.returncode == 0 and bool(output)
        catalog = _catalog_probe(app, path) if version_ok else {"ok": False, "error": "version probe failed"}
        result.update({
            "available": bool(version_ok and catalog.get("ok") and binary_sha == sha256_file(Path(path))),
            "binary_sha256": binary_sha,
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
            checked = discover_probe(app, state_dir)
            if checked["available"]:
                return {"app": app, "ok": True, "installed": False, "reused": True, "path": checked["path"], "probe": checked}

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
    return {app: discover_probe(app, state_dir) for app in APPS}


async def native_mcp_inspection(app: str, executable: str, job: Path, project: str | None = None,
                                *, desktop: bool = False, desktop_port: int | None = None) -> dict:
    """Discover native tool schemas and, when requested, inspect a project via stdio."""
    from mcp import ClientSession, StdioServerParameters, types
    from mcp.client.stdio import stdio_client

    job = Path(job).resolve(strict=True)
    if desktop and project is not None:
        raise ValueError("Desktop inspection requires a project already open in the app")
    help_run = run_cli(executable, ["--help"], timeout=20)
    if not help_run["ok"] or not help_run.get("stdout"):
        raise ValueError("Native CLI help is unavailable")
    help_text = help_run["stdout"]
    if not re.search(r"(?m)^\s*mcp(?:\s|$)", help_text):
        raise ValueError("This installed version does not advertise an MCP server")
    server_args = ["mcp"]
    environment = {}
    if desktop:
        if desktop_port is not None:
            if app != "filmcraft" or not 1 <= desktop_port <= 65535 or "--bridge" not in help_text:
                raise ValueError("An explicit desktop port requires the FilmCraft loopback bridge")
            token = os.environ.get("FILMCRAFT_CONTROL_TOKEN")
            if not token:
                raise ValueError("Set the vendor control token in the desktop and caller environments")
            environment["FILMCRAFT_CONTROL_TOKEN"] = token
            server_args += ["--bridge", f"127.0.0.1:{desktop_port}"]
        elif "--when-closed" in help_text:
            server_args += ["--when-closed", "error"]
        else:
            raise ValueError("This FilmCraft release needs an explicit authenticated loopback desktop port")
    elif "--headless" in help_text:
        server_args.append("--headless")
    elif app != "filmcraft" or "MCP server on stdio (headless" not in help_text:
        raise ValueError("Headless MCP mode is unavailable for this version")
    if app == "effectcraft" and not desktop:
        if not all(flag in help_text for flag in ("--automation-read-root", "--automation-write-root")):
            raise ValueError("This EffectCraft release lacks the MCP job-root controls")
        server_args += ["--automation-read-root", str(job), "--automation-write-root", str(job)]
    if app == "filmcraft" and not desktop:
        if "--data-dir" not in help_text:
            raise ValueError("This FilmCraft release lacks the local data-directory flag")
        server_args += ["--data-dir", str(contained_path(job / "projects/filmcraft", job))]
    if project is not None:
        path = _job_file(job, project)
        suffix = ".fcproj" if app == "filmcraft" else ".ecproj"
        if job / "projects" / app not in path.parents or path.suffix.lower() != suffix:
            raise ValueError(f"MCP inspection requires a {suffix} under projects/{app}")
        server_args += ["--project", str(path)]
    server = StdioServerParameters(command=executable, args=server_args, env=environment, cwd=str(job),
                                   encoding_error_handler="strict")
    async with asyncio.timeout(45):
        async with stdio_client(server) as (reader, writer):
            async with ClientSession(reader, writer, read_timeout_seconds=20) as client:
                initialized = await client.initialize()
                cursor = None
                tools = {}
                for _ in range(16):
                    result = await client.list_tools(params=types.PaginatedRequestParams(cursor=cursor) if cursor else None)
                    for tool in result.tools:
                        if tool.name in tools:
                            raise ValueError(f"Duplicate native MCP tool: {tool.name}")
                        tools[tool.name] = tool.model_dump(mode="json", by_alias=True, exclude_none=True)
                    cursor = result.next_cursor
                    if cursor is None:
                        break
                else:
                    raise ValueError("Native MCP tool list exceeded the page limit")
                response = {"ok": True, "mode": "desktop-requested" if desktop else "headless",
                            "server": initialized.server_info.model_dump(mode="json", by_alias=True),
                            "protocol_version": initialized.protocol_version, "tools": tools}
                if desktop:
                    # Some vendor versions fall back to a headless session when
                    # user settings disable agents, even with --when-closed error.
                    # Establish the live surface before inspecting its document.
                    live_tool = "ui_inspect"
                    if live_tool not in tools or (await client.call_tool(live_tool, {})).is_error:
                        raise ValueError("Native MCP did not confirm an enabled desktop agent session")
                    response["mode"] = "desktop"
                if project is not None or desktop:
                    tool = "doc_inspect" if app == "filmcraft" else "get_project"
                    if tool not in tools:
                        raise ValueError(f"Native MCP server lacks {tool}")
                    inspected = await client.call_tool(tool, {})
                    if inspected.is_error:
                        raise ValueError(f"Native MCP {tool} failed")
                    response["project"] = inspected.model_dump(mode="json", by_alias=True, exclude_none=True)
                return response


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


def _exception_detail(exc: Exception) -> str:
    if isinstance(exc, ExceptionGroup):
        return "; ".join(_exception_detail(error) for error in exc.exceptions)
    return str(exc) or type(exc).__name__


def main() -> None:
    parser = argparse.ArgumentParser(description="Manage FilmCraft and EffectCraft command-line tools")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("status", "install"):
        p = sub.add_parser(name)
        p.add_argument("--state-dir", required=True)
        if name == "install":
            p.add_argument("--force", action="store_true")
            p.add_argument("--app", choices=[*APPS, "all"], default="all")
    mcp = sub.add_parser("inspect-mcp", help="inspect official native MCP schemas and optionally a project")
    mcp.add_argument("--state-dir", required=True)
    mcp.add_argument("--app", choices=APPS, required=True)
    mcp.add_argument("--job-root", required=True, type=Path)
    mcp.add_argument("--project")
    mcp.add_argument("--desktop", action="store_true", help="inspect an existing session via official agent authentication")
    mcp.add_argument("--desktop-port", type=int, help="connect the authenticated FilmCraft loopback bridge")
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
    elif ns.command == "inspect-mcp":
        try:
            root = ns.job_root.resolve(strict=True)
            init = json.loads(contained_path(root / "plans/init_state.json", root).read_text(encoding="utf-8"))
            if init.get("editor_priority") != "crafting-first":
                raise ValueError("Native MCP requires an initialized crafting-first job")
            path = discover(ns.app, state_dir)
            if not path:
                raise ValueError(f"{ns.app}-cli not available")
            payload = asyncio.run(native_mcp_inspection(ns.app, path, root, ns.project,
                                                        desktop=ns.desktop or ns.desktop_port is not None,
                                                        desktop_port=ns.desktop_port))
        except Exception as exc:
            payload = {"ok": False, "error": _exception_detail(exc)}
    else:
        path = discover(ns.app, state_dir)
        payload = run_cli(path, ns.args[1:] if ns.args[:1] == ["--"] else ns.args, ns.timeout) if path else {"ok": False, "error": f"{APPS[ns.app]['cli']} not found"}
    print(json.dumps(payload, indent=2, ensure_ascii=False))
    raise SystemExit(0 if payload_succeeded(payload) else 2)


if __name__ == "__main__":
    main()
