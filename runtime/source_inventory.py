#!/usr/bin/env python3
from __future__ import annotations
import argparse, hashlib, mimetypes, os, shutil, stat, subprocess
from pathlib import Path

from media_evidence import ensure_distinct_output, probe_media, write_json
from toolchain import restore_job_media_path

def run(cmd, timeout=None):
    try:
        p=subprocess.run(cmd,text=True,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=timeout)
    except subprocess.TimeoutExpired:
        return 124,"","timed out"
    return p.returncode,p.stdout,p.stderr

def fingerprint(path: Path, chunk=2 * 1024 * 1024):
    """Hash all bytes and reject detectable changes during the read."""
    if chunk < 1:
        raise ValueError("Fingerprint chunk size must be positive")
    digest = hashlib.sha256()
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as source:
        before = os.fstat(source.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise ValueError(f"Source is not a regular file: {path}")
        for block in iter(lambda: source.read(chunk), b""):
            digest.update(block)
        after = os.fstat(source.fileno())
    if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (after.st_size, after.st_mtime_ns, after.st_ctime_ns):
        raise OSError(f"Source changed while fingerprinting: {path}")
    if not os.path.samestat(after, path.stat(follow_symlinks=False)):
        raise OSError(f"Source path changed while fingerprinting: {path}")
    return "sha256:" + digest.hexdigest()


def probe(ffprobe, path):
    return probe_media(ffprobe, path)

# mimetypes is platform/registry dependent and misses professional camera and
# post-production formats (.mxf, .mts/.m2ts, .r3d, .braw, .crm, .vob, .ts, ...),
# so common AV extensions are classified explicitly before falling back to MIME.
VIDEO_EXT={".mp4",".m4v",".mov",".qt",".mxf",".mts",".m2ts",".ts",".mkv",".webm",".avi",
    ".wmv",".asf",".flv",".f4v",".vob",".mpg",".mpeg",".m2v",".mpe",".mpv",".3gp",".3g2",
    ".r3d",".braw",".crm",".ari",".arx",".divx",".ogv",".m2p",".m4s",".insv",".mod",".tod"}
AUDIO_EXT={".wav",".aif",".aiff",".aifc",".mp3",".m4a",".aac",".flac",".ogg",".opus",
    ".wma",".alac",".caf",".bwf",".mid",".midi"}
IMAGE_EXT={".png",".jpg",".jpeg",".jpe",".tif",".tiff",".bmp",".gif",".webp",".heic",
    ".heif",".exr",".dpx",".cin",".svg",".psd",".ai",".eps",".indd",".ico",".avif",".jxl"}
PROJECT_EXT={".prproj",".aep",".aepx",".prfpset"}
SUBTITLE_EXT={".srt",".vtt",".ass",".ssa",".sub",".sbv",".stl"}
KIND_BY_EXT={}
for _e in VIDEO_EXT: KIND_BY_EXT[_e]="video"
for _e in AUDIO_EXT: KIND_BY_EXT[_e]="audio"
for _e in IMAGE_EXT: KIND_BY_EXT[_e]="image"
for _e in PROJECT_EXT: KIND_BY_EXT[_e]="project"
for _e in SUBTITLE_EXT: KIND_BY_EXT[_e]="subtitle"
for _e,k in {".mogrt":"mogrt",".cube":"lut",".look":"lut",".ttf":"font",".otf":"font",
             ".prproj":"project",".aep":"project",".aepx":"project"}.items():
    KIND_BY_EXT[_e]=k

def kind(path):
    ext=path.suffix.lower()
    if ext in KIND_BY_EXT:return KIND_BY_EXT[ext]
    mime=mimetypes.guess_type(path.name)[0] or ""
    if mime.startswith("video/"):return "video"
    if mime.startswith("audio/"):return "audio"
    if mime.startswith("image/"):return "image"
    return "asset"

def is_path_link(path: Path):
    """Include Windows junctions and other reparse points."""
    info = path.lstat()
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def iter_files(root: Path, errors=None):
    """Enumerate regular descendants without following symlinks or junctions."""
    root = root.resolve(strict=True)
    seen, stack = set(), [root]
    while stack:
        directory = stack.pop()
        try:
            real = directory.resolve(strict=True)
            if not real.is_relative_to(root) or real in seen or is_path_link(directory):
                continue
            seen.add(real)
            with os.scandir(directory) as entries:
                children = sorted(entries, key=lambda item: item.name)
            for entry in children:
                path = Path(entry.path)
                try:
                    if is_path_link(path):
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(path)
                    elif entry.is_file(follow_symlinks=False) and path.resolve(strict=True).is_relative_to(root):
                        yield path
                except OSError as exc:
                    if errors is not None:
                        errors.append(str(exc))
        except OSError as exc:
            if errors is not None:
                errors.append(str(exc))


MEDIA_KINDS = {"video", "audio", "image"}
SOURCE_KINDS = MEDIA_KINDS | {"project", "subtitle", "mogrt"}


def inspect_source(path, ffprobe, output):
    exists = path.exists()
    row = {"path": str(path), "exists": exists, "kind": kind(path), "validation_state": "FAIL"}
    try:
        if is_path_link(path) or not path.is_file():
            raise ValueError("Source must be a regular file without a symbolic link or reparse point")
        ensure_distinct_output(path, output)
        info = path.stat()
        if not info.st_size:
            raise ValueError("Source file is empty")
        row.update({
            "name": path.name, "extension": path.suffix.lower(), "size": info.st_size,
            "mtime": info.st_mtime, "fingerprint": fingerprint(path),
        })
        if row["kind"] in MEDIA_KINDS:
            result = probe(ffprobe, path)
            row.update({"probe": result, "validation_state": result["state"], "validation_scope": "ffprobe_and_sha256"})
        else:
            row.update({"validation_state": "PASS", "validation_scope": "file_presence_and_sha256"})
    except (OSError, ValueError) as exc:
        row["error"] = str(exc)
    return row


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("paths", nargs="+")
    ap.add_argument("--out", required=True)
    ap.add_argument("--environment", help="job analysis/environment.json (for managed FFmpeg tooling)")
    ns = ap.parse_args()
    restore_job_media_path(ns.environment)
    ffprobe = shutil.which("ffprobe")
    out = Path(ns.out).absolute()
    rows, errors, seen = [], [], set()
    for raw in ns.paths:
        path = Path(raw).expanduser().absolute()
        if path.is_symlink() or (path.exists() and is_path_link(path)):
            errors.append(f"Skipped symbolic link or reparse point: {path}")
            continue
        path = path.resolve()
        files = iter_files(path, errors) if path.is_dir() else [path]
        for item in files:
            if item in seen:
                continue
            if item == out.resolve() or (out.exists() and item.exists() and out.samefile(item)):
                if item == path:
                    ap.error("Inventory output would overwrite a supplied source file")
                continue
            seen.add(item)
            rows.append(inspect_source(item, ffprobe, out))
    ready = [row for row in rows if row["validation_state"] == "PASS" and row["kind"] in SOURCE_KINDS]
    failures = [row for row in rows if row["validation_state"] != "PASS"]
    write_json(out, {
        "sources": rows, "errors": errors,
        "summary": {"ok": bool(ready) and not failures and not errors, "ready": len(ready), "failures": len(failures)},
    })
    print(out)


if __name__ == "__main__":
    main()
