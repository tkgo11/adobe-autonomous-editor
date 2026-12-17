#!/usr/bin/env python3
"""Install and expose routine local media tools without system-wide changes."""
from __future__ import annotations

import html
import json
import os
import platform
import re
import shutil
import subprocess
import tempfile
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

from managed_release import contained_path, job_machine_state, private_state_directory, release_hashes, sha256_file, verified_release, write_manifest
from release_io import download_release, extract_release as _extract, open_release, read_release_metadata


USER_AGENT = "adobe-autonomous-editor-toolchain/1"


def _sha256(path: Path) -> str:
    return sha256_file(path)


def _probe(path: str) -> dict:
    try:
        run = subprocess.run(
            [path, "-version"], text=True, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, timeout=20,
        )
        first = (run.stdout or run.stderr).splitlines()
        return {
            "ok": run.returncode == 0 and bool(first and re.match(r"^(ffmpeg|ffprobe) version \S+", first[0])),
            "returncode": run.returncode,
            "version": first[0] if first else None,
            "stderr": run.stderr[-2000:],
        }
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def _prepend(path: Path) -> None:
    value = str(path.resolve())
    entries = os.environ.get("PATH", "").split(os.pathsep)
    os.environ["PATH"] = os.pathsep.join([value, *(entry for entry in entries if entry != value)])


def _download(url: str, destination: Path) -> None:
    download_release(url, destination, USER_AGENT, timeout=300)


def _is_musl_linux(system: str | None = None, libc: str | None = None) -> bool:
    system = system or platform.system()
    if system != "Linux":
        return False
    if libc is not None:
        return "musl" in libc.lower()
    detected_libc = platform.libc_ver()[0].lower()
    if "musl" in detected_libc:
        return True
    if any(Path("/lib").glob("ld-musl-*.so.1")):
        return True
    try:
        run = subprocess.run(["ldd", "--version"], text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5)
        return "musl" in (run.stdout + run.stderr).lower()
    except Exception:
        return False


def _btbn_asset(system: str | None = None, machine: str | None = None, libc: str | None = None) -> str | None:
    system = system or platform.system()
    machine = (machine or platform.machine()).lower()
    arch = "64" if machine in {"x86_64", "amd64", "x64"} else "arm64" if machine in {"arm64", "aarch64"} else None
    if not arch:
        return None
    if system == "Windows":
        return f"ffmpeg-master-latest-win{arch}-gpl.zip"
    if system == "Linux" and not _is_musl_linux(system, libc):
        return f"ffmpeg-master-latest-linux{arch}-gpl.tar.xz"
    return None


def _release_digest(asset: str, repo: str = "BtbN/FFmpeg-Builds", tag: str = "latest") -> str:
    url = f"https://github.com/{repo}/releases/expanded_assets/{tag}"
    page = read_release_metadata(url, USER_AGENT, timeout=60)
    pattern = rf'aria-label="Copy to clipboard digest for {re.escape(html.escape(asset))}"[^>]*value="sha256:([0-9a-fA-F]{{64}})"'
    match = re.search(pattern, page)
    if not match:
        raise RuntimeError(f"GitHub release metadata did not publish a SHA-256 digest for {asset}")
    return match.group(1).lower()


def _latest_release_tag(repo: str) -> str:
    with open_release(f"https://github.com/{repo}/releases/latest", USER_AGENT, timeout=60) as response:
        final = urlsplit(response.geturl())
    match = re.fullmatch(rf"/{re.escape(repo)}/releases/tag/([0-9A-Za-z][0-9A-Za-z._-]*)", final.path, re.IGNORECASE)
    if not match or final.hostname != "github.com":
        raise RuntimeError(f"could not resolve a safe release tag for {repo}")
    return match.group(1)


def _find_binary(root: Path, name: str) -> Path | None:
    suffix = ".exe" if platform.system() == "Windows" else ""
    hits = sorted(root.rglob(name + suffix), key=lambda item: (len(item.parts), str(item)))
    return contained_path(hits[0], root) if hits else None


def _install_btbn(root: Path, asset: str) -> tuple[str, str, dict]:
    expected = _release_digest(asset)
    archive = root / "downloads" / asset
    archive.parent.mkdir(parents=True, exist_ok=True)
    contained_path(archive.parent, root)
    if archive.is_symlink() or not archive.is_file() or _sha256(archive) != expected:
        _download(f"https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/{asset}", archive)
    contained_path(archive, root)
    actual = _sha256(archive)
    if actual != expected:
        raise RuntimeError(f"checksum mismatch for {asset}: expected {expected}, got {actual}")
    parent = root / "releases"
    parent.mkdir(parents=True, exist_ok=True)
    contained_path(parent, root)
    release = parent / f"{expected[:16]}-{uuid.uuid4().hex}"
    with tempfile.TemporaryDirectory(prefix=".ffmpeg-", dir=str(parent)) as temp_raw:
        temp = Path(temp_raw)
        _extract(archive, temp)
        ffmpeg = _find_binary(temp, "ffmpeg")
        ffprobe = _find_binary(temp, "ffprobe")
        if not ffmpeg or not ffprobe:
            raise RuntimeError(f"{asset} did not contain ffmpeg and ffprobe")
        if platform.system() != "Windows":
            ffmpeg.chmod(ffmpeg.stat().st_mode | 0o700)
            ffprobe.chmod(ffprobe.stat().st_mode | 0o700)
        temp.replace(release)
    paths = [str(release / path.relative_to(temp)) for path in (ffmpeg, ffprobe)]
    return paths[0], paths[1], {"asset": asset, "archive_sha256": actual, "expected_sha256": expected, "release": str(release)}


def _static_asset_names(system: str, machine: str | None = None) -> tuple[str, str]:
    machine = (machine or platform.machine()).lower()
    arch = "arm64" if machine in {"arm64", "aarch64"} else "x64" if machine in {"x86_64", "amd64", "x64"} else None
    if not arch:
        raise RuntimeError(f"no managed ffmpeg-static distribution for {system}/{machine}")
    os_name = {"Darwin": "darwin", "Linux": "linux"}.get(system)
    if not os_name:
        raise RuntimeError(f"no managed ffmpeg-static distribution for {system}/{machine}")
    return f"ffmpeg-{os_name}-{arch}", f"ffprobe-{os_name}-{arch}"


def _mac_asset_names(machine: str | None = None) -> tuple[str, str]:
    return _static_asset_names("Darwin", machine)


def _install_static(root: Path, system: str) -> tuple[str, str, dict]:
    repo = "eugeneware/ffmpeg-static"
    tag = _latest_release_tag(repo)
    assets = _static_asset_names(system)
    releases = root / "releases"
    releases.mkdir(parents=True, exist_ok=True)
    contained_path(releases, root)
    target = releases / f"{tag}-{uuid.uuid4().hex}"
    downloads = root / "downloads" / tag
    downloads.mkdir(parents=True, exist_ok=True)
    contained_path(downloads, root)
    paths = []
    digests = {}
    with tempfile.TemporaryDirectory(prefix=".ffmpeg-", dir=releases) as temp_raw:
        temp = Path(temp_raw)
        for asset in assets:
            expected = _release_digest(asset, repo, tag)
            downloaded = downloads / asset
            if downloaded.is_symlink() or not downloaded.is_file() or _sha256(downloaded) != expected:
                _download(f"https://github.com/{repo}/releases/download/{tag}/{asset}", downloaded)
            contained_path(downloaded, downloads)
            installed = temp / asset.split("-", 1)[0]
            shutil.copyfile(downloaded, installed)
            actual = _sha256(installed)
            if actual != expected:
                raise RuntimeError(f"checksum mismatch for {asset}: expected {expected}, got {actual}")
            installed.chmod(0o755)
            paths.append(str(target / installed.name))
            digests[asset] = actual
        temp.replace(target)
    return paths[0], paths[1], {"provider": repo, "tag": tag, "sha256": digests, "release": str(target)}


def _install_macos(root: Path) -> tuple[str, str, dict]:
    return _install_static(root, "Darwin")


def probe_system_media_tools(excluded_root: Path | None = None) -> dict:
    """Return system media paths only after both executables pass probes."""
    paths = {"ffmpeg": shutil.which("ffmpeg"), "ffprobe": shutil.which("ffprobe")}
    result = {"ok": False, "installed": False, "source": "system", "probes": {}}
    if not all(path and Path(path).is_absolute() and (
        excluded_root is None or excluded_root.resolve() not in Path(path).resolve().parents
    ) for path in paths.values()):
        result["error"] = "ffmpeg and ffprobe were not both found on PATH"
        return result
    probes = {name: _probe(path) for name, path in paths.items()}
    result["probes"] = probes
    if not all(item.get("ok") for item in probes.values()):
        result["error"] = f"system media tools failed version probes: {probes}"
        return result
    result.update({"ok": True, **paths})
    return result


def ensure_media_tools(state_dir: Path) -> dict:
    """Return verified ffmpeg/ffprobe paths, installing a local copy if needed.

    Windows/Linux use the SHA-256 published in BtbN's GitHub release metadata.
    macOS uses eugeneware/ffmpeg-static assets and GitHub-published SHA-256 digests.
    Every bundle lives under machine state, never a system directory, and both
    executables must pass a real version probe before use.
    """
    state_dir = Path(state_dir).absolute()
    root = state_dir / "toolchain/ffmpeg"
    system_tools = probe_system_media_tools(root)
    if system_tools["ok"]:
        return system_tools

    manifest_path = root / "manifest.json"
    try:
        paths = {name: str(path) for name, path in _managed_media_paths(state_dir).items()}
        probes = {name: _probe(paths[name]) for name in ("ffmpeg", "ffprobe")}
        if all(item["ok"] for item in probes.values()):
            _prepend(Path(paths["ffmpeg"]).parent)
            return {
                "ok": True, "installed": False, "reused": True, "source": "managed",
                **paths, "probes": probes, "manifest": str(manifest_path),
            }
    except (OSError, ValueError, TypeError, KeyError):
        pass

    result = {"ok": False, "installed": False, "source": "managed", "error": None}
    try:
        state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        private_state_directory(state_dir)
        root.mkdir(parents=True, exist_ok=True)
        contained_path(root, state_dir)
        existed = manifest_path.exists()
        asset = _btbn_asset()
        if asset:
            ffmpeg, ffprobe, provenance = _install_btbn(root, asset)
        elif platform.system() == "Darwin":
            ffmpeg, ffprobe, provenance = _install_macos(root)
        elif _is_musl_linux():
            # BtbN Linux releases require glibc. The ffmpeg-static project
            # publishes fully static Linux binaries and SHA-256 digests, so it
            # is safe to use on musl distributions such as Alpine.
            ffmpeg, ffprobe, provenance = _install_static(root, "Linux")
        else:
            raise RuntimeError(f"no managed ffmpeg distribution for {platform.system()}/{platform.machine()}")
        paths = {"ffmpeg": str(Path(ffmpeg).resolve()), "ffprobe": str(Path(ffprobe).resolve())}
        release = Path(provenance["release"])
        files_sha256 = release_hashes(release)
        _check_media_executables(paths, release)
        probes = {name: _probe(path) for name, path in paths.items()}
        if not all(item["ok"] for item in probes.values()):
            raise RuntimeError(f"managed media tools failed version probes: {probes}")
        if release_hashes(release) != files_sha256:
            raise RuntimeError("Managed FFmpeg release files changed during validation")
        manifest = {
            "schema_version": 2,
            "source": "BtbN/FFmpeg-Builds" if asset else "eugeneware/ffmpeg-static",
            "provenance": provenance,
            "installed_at": time.time(),
            "paths": paths,
            "release": str(release),
            "files_sha256": files_sha256,
            "sha256": {name: _sha256(Path(path)) for name, path in paths.items()},
            "probes": probes,
        }
        write_manifest(manifest_path, manifest)
        _prepend(Path(paths["ffmpeg"]).parent)
        result.update({
            "ok": True, "installed": not existed, **paths,
            "probes": probes, "manifest": str(manifest_path),
        })
    except Exception as exc:
        result["error"] = str(exc)
    return result


def _check_media_executables(paths: dict, release: Path) -> dict[str, Path]:
    suffix = ".exe" if os.name == "nt" else ""
    binaries = {}
    for name in ("ffmpeg", "ffprobe"):
        binary = contained_path(Path(paths[name]), release)
        if binary.name != name + suffix or not binary.is_file() or not os.access(binary, os.X_OK):
            raise ValueError(f"Verified release is missing its {name} executable")
        binaries[name] = binary
    if binaries["ffmpeg"].parent != binaries["ffprobe"].parent:
        raise ValueError("Verified FFmpeg and FFprobe must share an executable directory")
    return binaries


def _managed_media_paths(state_dir: Path) -> dict[str, Path]:
    state_dir = private_state_directory(state_dir)
    tool_root = contained_path(state_dir / "toolchain/ffmpeg", state_dir)
    manifest_path = contained_path(tool_root / "manifest.json", tool_root)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or manifest.get("schema_version") != 2:
        raise ValueError("Managed FFmpeg needs a verified installation manifest")
    release = verified_release(tool_root, Path(manifest["release"]), manifest["files_sha256"])
    return _check_media_executables(manifest["paths"], release)


def _validated_job_media_paths(environment: dict, job_root: Path) -> dict[str, Path]:
    """Return only hash-verified binaries from a private machine-state cache."""
    state_dir = job_machine_state(job_root)
    if state_dir is None:
        return {}
    try:
        validated = _managed_media_paths(state_dir)
        configured = environment.get("tools", {})
        if not all(Path(configured[name]) == binary for name, binary in validated.items()):
            return {}
        return validated
    except (OSError, ValueError, TypeError, KeyError):
        return {}


def restore_media_path(environment: dict, job_root: Path | None = None) -> None:
    """Expose only hash-verified media binaries from a validated job cache."""
    if job_root is None:
        return
    paths = _validated_job_media_paths(environment, job_root)
    if len(paths) == 2:
        _prepend(paths["ffmpeg"].parent)


def restore_job_media_path(environment_path=None, anchors=()) -> str | None:
    """Restore managed media tools for a standalone job command.

    Initializers cannot mutate the parent shell's environment. Standalone
    commands use an explicitly supplied environment, AAE_ENVIRONMENT, or the
    AAE_JOB_ROOT set by the supported runtime wrappers. Media and output paths
    are deliberately not searched for environment files.
    """
    candidates: list[tuple[Path, Path]] = []
    if environment_path:
        candidate = Path(environment_path).expanduser()
        if candidate.name == "environment.json" and candidate.parent.name == "analysis":
            candidates.append((candidate, candidate.parent.parent))
    if os.environ.get("AAE_ENVIRONMENT"):
        candidate = Path(os.environ["AAE_ENVIRONMENT"]).expanduser()
        if candidate.name == "environment.json" and candidate.parent.name == "analysis":
            candidates.append((candidate, candidate.parent.parent))
    if os.environ.get("AAE_JOB_ROOT"):
        job_root = Path(os.environ["AAE_JOB_ROOT"]).expanduser()
        candidates.append((job_root / "analysis/environment.json", job_root))

    seen = set()
    for candidate, job_root in candidates:
        resolved_root = job_root.resolve(strict=False)
        resolved = candidate.resolve(strict=False)
        if resolved in seen or resolved != resolved_root / "analysis/environment.json":
            continue
        seen.add(resolved)
        try:
            environment = json.loads(resolved.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            continue
        if isinstance(environment, dict):
            restore_media_path(environment, resolved_root)
            return str(resolved)
    return None
