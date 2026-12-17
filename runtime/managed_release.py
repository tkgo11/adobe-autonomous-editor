"""Integrity checks for executables installed by this application."""
from __future__ import annotations

import getpass
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def private_state_directory(path: Path) -> Path:
    path = Path(os.path.abspath(path))
    info = path.stat()
    if path != path.resolve(strict=True) or not stat.S_ISDIR(info.st_mode) or (
        getattr(path.lstat(), "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise ValueError("Machine state must be a directory without symlink components")
    if hasattr(os, "getuid") and (info.st_uid != os.getuid() or info.st_mode & 0o077):
        raise ValueError("Machine state must be private to the current user")
    return path


def fallback_state_directory() -> Path:
    if hasattr(os, "getuid"):
        identity = f"uid-{os.getuid()}"
    else:
        identity = "user-" + "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in getpass.getuser())
    # Some macOS system temp roots have a platform-managed symlink prefix.
    return Path(tempfile.gettempdir()).resolve() / f"adobe-autonomous-editor-{identity}"


def job_machine_state(job_root: Path) -> Path | None:
    """Check job state against installer-owned locations or local configuration."""
    try:
        job_root = Path(job_root).resolve(strict=True)
        path = contained_path(job_root / "plans/init_state.json", job_root)
        init_state = json.loads(path.read_text(encoding="utf-8"))
        recorded = Path(init_state["machine_state_dir"])
        if not recorded.is_absolute() or recorded == job_root or job_root in recorded.parents:
            return None
        custom = os.environ.get("AAE_STATE_DIR")
        allowed = (Path(custom).expanduser().absolute(),) if custom else (
            Path.home().resolve() / ".adobe-autonomous-editor", fallback_state_directory(),
        )
        return private_state_directory(recorded) if recorded in allowed else None
    except (OSError, ValueError, TypeError, KeyError):
        return None


def contained_path(path: Path, root: Path) -> Path:
    """Require an existing strict descendant with no symlink traversal."""
    if not path.is_absolute() or root not in path.parents or path != path.resolve(strict=True):
        raise ValueError(f"Path is outside its trusted directory or is a symlink: {path}")
    relative = path.relative_to(root)
    current = root
    for part in relative.parts:
        current /= part
        attributes = getattr(current.lstat(), "st_file_attributes", 0)
        if current.is_symlink() or attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError(f"Path contains a link or reparse point: {current}")
    return path


def release_hashes(release: Path) -> dict[str, str]:
    """Hash every regular file, including DLLs and bundled interpreters."""
    files = {}
    for path in release.rglob("*"):
        contained_path(path, release)
        if path.is_dir():
            continue
        if not stat.S_ISREG(path.lstat().st_mode):
            raise ValueError(f"Release contains a non-regular file: {path}")
        files[path.relative_to(release).as_posix()] = sha256_file(path)
    return files


def verified_release(root: Path, release: Path, hashes: dict) -> Path:
    contained_path(release, root / "releases")
    if not isinstance(hashes, dict) or not hashes or not all(
        isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) for value in hashes.values()
    ):
        raise ValueError("Managed release has no valid file digests")
    if release_hashes(release) != hashes:
        raise ValueError("Managed release files differ from the verified installation")
    return release


def write_manifest(path: Path, payload: dict) -> None:
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as temp:
        temporary = Path(temp.name)
        try:
            json.dump(payload, temp, indent=2)
            temp.flush()
            os.fsync(temp.fileno())
            temp.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
