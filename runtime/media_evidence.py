"""Shared validation and publication for deterministic media evidence."""
from __future__ import annotations

import json
import math
import os
import subprocess
import tempfile
from pathlib import Path

# The supplied inputs are local paths. Prevent a demuxer from fetching a URL
# embedded inside a local container or playlist.
LOCAL_INPUT = ("-protocol_whitelist", "file")
MAX_DECODED_FRAMES = 108_000


def nonempty_file(path: Path) -> bool:
    return path.is_file() and path.stat().st_size > 0


def finite_float(value):
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def probe_media(ffprobe, media: Path):
    if not nonempty_file(media):
        return {"ok": False, "error": "Input must be a nonempty regular file", "state": "FAIL"}
    if not ffprobe:
        return {"ok": False, "error": "ffprobe is unavailable", "state": "BLOCKED"}
    try:
        result = subprocess.run(
            [ffprobe, "-v", "error", *LOCAL_INPUT, "-show_format", "-show_streams", "-of", "json", str(media)],
            capture_output=True, text=True, timeout=120,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"ok": False, "error": str(exc), "state": "BLOCKED"}
    if result.returncode or result.stderr.strip():
        return {"ok": False, "error": result.stderr[-4000:], "state": "FAIL"}
    try:
        data = json.loads(result.stdout)
        if not isinstance(data, dict) or not isinstance(data.get("format"), dict):
            raise ValueError("ffprobe did not report a container")
        if first_stream(data, "video") is None and first_stream(data, "audio") is None:
            raise ValueError("ffprobe did not report a supported audio or video stream")
    except (TypeError, ValueError) as exc:
        return {"ok": False, "error": str(exc), "state": "FAIL"}
    return {"ok": True, "data": data, "state": "PASS"}


def first_stream(data, kind):
    streams = data.get("streams", [])
    if not isinstance(streams, list):
        return None
    return next((
        stream for stream in streams
        if isinstance(stream, dict) and stream.get("codec_type") == kind
        and isinstance(stream.get("index"), int)
        and (kind != "video" or not stream_disposition(stream, "attached_pic"))
    ), None)


def stream_disposition(stream, name):
    fields = stream.get("disposition")
    return fields.get(name) if isinstance(fields, dict) else None


def stream_map(stream):
    return ["-map", f"0:{stream['index']}"]


def decoded_frame_count(ffprobe, path, stream):
    result = subprocess.run([ffprobe, "-v", "error", *LOCAL_INPUT, "-select_streams", str(stream["index"]),
                             "-count_frames", "-show_entries", "stream=nb_read_frames",
                             "-of", "default=nw=1:nk=1", str(path)],
                            check=True, capture_output=True, text=True, timeout=600)
    count = result.stdout.strip()
    if result.stderr.strip() or not count.isdecimal() or not 0 < int(count) <= MAX_DECODED_FRAMES:
        raise ValueError(f"Cannot verify decoded video frame count in {path}: {result.stderr.strip()[-2000:]}")
    return int(count)


def ensure_distinct_output(media: Path, output: Path):
    if media == output.resolve() or (output.exists() and media.exists() and output.samefile(media)):
        raise ValueError("Output would overwrite the supplied media file")


def write_json(path: Path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as handle:
            temporary = Path(handle.name)
            json.dump(payload, handle, indent=2, ensure_ascii=False, allow_nan=False)
            handle.write("\n")
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
