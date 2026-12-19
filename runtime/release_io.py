"""Bounded downloads and extraction for official GitHub releases."""
from __future__ import annotations

import os
from pathlib import Path, PureWindowsPath
import shutil
import stat
import tarfile
import tempfile
import time
import urllib.request
from urllib.parse import urlsplit
import zipfile


MAX_ARTIFACT_BYTES = 512 * 1024 * 1024
MAX_EXPANDED_BYTES = 2 * 1024 * 1024 * 1024
MAX_MEMBERS = 10_000
BLOCK_SIZE = 1024 * 1024
RELEASE_HOSTS = frozenset({
    "github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com",
    "github-releases.githubusercontent.com",
})


def _check_release_url(url: str) -> None:
    target = urlsplit(url)
    if (target.scheme != "https" or target.hostname not in RELEASE_HOSTS or target.port not in (None, 443)
            or target.username is not None or target.password is not None):
        raise ValueError("Release requests require an approved GitHub HTTPS origin")


class _ReleaseRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        _check_release_url(newurl)
        return super().redirect_request(request, fp, code, msg, headers, newurl)


def open_release(url: str, user_agent: str, timeout: float, method: str = "GET"):
    _check_release_url(url)
    request = urllib.request.Request(url, headers={"User-Agent": user_agent}, method=method)
    return urllib.request.build_opener(_ReleaseRedirect()).open(request, timeout=timeout)


def read_release_metadata(url: str, user_agent: str, timeout: float) -> str:
    limit = 2 * 1024 * 1024
    with open_release(url, user_agent, timeout) as source:
        data = source.read(limit + 1)
    if len(data) > limit:
        raise RuntimeError("Release metadata exceeds its size limit")
    return data.decode("utf-8")


def download_release(url: str, destination: Path, user_agent: str, timeout: float, max_bytes: int = MAX_ARTIFACT_BYTES) -> None:
    deadline = time.monotonic() + timeout
    with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as output:
        partial = Path(output.name)
        try:
            with open_release(url, user_agent, min(timeout, 30)) as response:
                length = response.headers.get("Content-Length")
                if length is not None and int(length) > max_bytes:
                    raise RuntimeError("Release download exceeds its size limit")
                written = 0
                for data in iter(lambda: response.read(BLOCK_SIZE), b""):
                    written += len(data)
                    if written > max_bytes or time.monotonic() > deadline:
                        raise RuntimeError("Release download exceeded its size or time limit")
                    output.write(data)
                if length is not None and written != int(length):
                    raise RuntimeError("Release download ended before its declared content length")
            output.close()
            partial.replace(destination)
        finally:
            partial.unlink(missing_ok=True)


def _member_path(destination: Path, name: str) -> Path:
    normalized = name.replace("\\", "/")
    parts = [part for part in normalized.split("/") if part and part != "."]
    if not parts or normalized.startswith("/") or any(
        part in {"..", " "} or ":" in part or "\x00" in part or (
            os.name == "nt" and (part.endswith((".", " ")) or PureWindowsPath(part).is_reserved())
        ) for part in parts
    ):
        raise RuntimeError(f"unsafe archive member: {name}")
    target = destination.joinpath(*parts)
    if target.resolve() != target:
        raise RuntimeError(f"unsafe archive link destination: {name}")
    return target


def extract_release(archive: Path, destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    destination = destination.resolve(strict=True)
    total = 0
    seen = set()

    def prepare(name: str, size: int, directory: bool) -> Path:
        nonlocal total
        if len(seen) >= MAX_MEMBERS:
            raise RuntimeError("Release archive has too many members")
        total += size
        if size < 0 or total > MAX_EXPANDED_BYTES:
            raise RuntimeError("Release archive exceeds its extracted size limit")
        target = _member_path(destination, name)
        key = os.path.normcase(str(target))
        if key in seen:
            raise RuntimeError(f"duplicate archive member: {name}")
        seen.add(key)
        (target if directory else target.parent).mkdir(parents=True, exist_ok=True)
        return target

    if archive.suffix == ".zip":
        with zipfile.ZipFile(archive) as bundle:
            for member in bundle.infolist():
                mode = member.external_attr >> 16 if member.create_system == 3 else 0
                directory = member.is_dir()
                kind = stat.S_IFMT(mode)
                if kind not in (0, stat.S_IFDIR if directory else stat.S_IFREG):
                    raise RuntimeError(f"Archive contains a link or special member: {member.filename}")
                target = prepare(member.filename, member.file_size, directory)
                if not directory:
                    with bundle.open(member) as source, target.open("xb") as output:
                        shutil.copyfileobj(source, output, length=BLOCK_SIZE)
                    if mode:
                        target.chmod(mode & 0o755)
        return

    if not archive.name.endswith((".tar.gz", ".tar.xz")):
        raise RuntimeError(f"Unsupported release archive: {archive.name}")
    with tarfile.open(archive, "r|*") as bundle:
        for member in bundle:
            if not (member.isdir() or member.isfile()) or member.issparse():
                raise RuntimeError(f"Archive contains a link or special member: {member.name}")
            target = prepare(member.name, member.size, member.isdir())
            if member.isfile():
                source = bundle.extractfile(member)
                if source is None:
                    raise RuntimeError(f"Could not read archive member: {member.name}")
                with source, target.open("xb") as output:
                    shutil.copyfileobj(source, output, length=BLOCK_SIZE)
                target.chmod(member.mode & 0o755)
