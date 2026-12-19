#!/usr/bin/env python3
"""Create and verify compact visual/audio evidence for multimodal review."""
from __future__ import annotations

import argparse
import math
import shutil
import subprocess
import tempfile
from pathlib import Path

from media_evidence import (LOCAL_INPUT, ensure_distinct_output, finite_float,
                            first_stream, nonempty_file, probe_media, stream_map, write_json)
from toolchain import restore_job_media_path


def run(cmd):
    result = subprocess.run(cmd, text=True, capture_output=True)
    return result.returncode, result.stdout, result.stderr


def render_image(ffmpeg, command, output):
    code, _, error = run([ffmpeg, "-hide_banner", "-nostdin", "-v", "error", "-xerror", *command, str(output)])
    if code or not nonempty_file(output):
        output.unlink(missing_ok=True)
        return None, error[-4000:] or "FFmpeg produced no image"
    code, _, error = run([
        ffmpeg, "-hide_banner", "-nostdin", "-v", "error", "-xerror", *LOCAL_INPUT, "-i", str(output),
        "-map", "0:v:0", "-f", "null", "-",
    ])
    if code:
        output.unlink(missing_ok=True)
        return None, error[-4000:] or "Rendered image failed validation"
    return str(output), None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("media")
    parser.add_argument("--out-dir", required=True)
    parser.add_argument("--frames", type=int, default=12)
    parser.add_argument("--environment", help="job analysis/environment.json (for managed FFmpeg tooling)")
    args = parser.parse_args()
    if not 1 <= args.frames <= 240:
        parser.error("--frames must be between 1 and 240")
    restore_job_media_path(args.environment)
    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        parser.error("ffmpeg and ffprobe are required")

    media = Path(args.media).resolve()
    out = Path(args.out_dir).resolve()
    manifest = out / "review-packet.json"
    ensure_distinct_output(media, manifest)
    probe = probe_media(ffprobe, media)
    payload = {
        "ok": False, "media": str(media), "probe": probe, "duration": None, "frames": [],
        "contact_sheet": None, "contact_sheet_state": "NOT_MEASURED",
        "waveform": None, "waveform_state": "NOT_MEASURED", "errors": [],
    }
    if not probe["ok"]:
        payload["errors"].append(probe["error"])
        write_json(manifest, payload)
        print(manifest)
        return 2

    video = first_stream(probe["data"], "video")
    audio = first_stream(probe["data"], "audio")
    duration = finite_float((video or {}).get("duration"))
    if duration is None:
        duration = finite_float(probe["data"]["format"].get("duration"))
    payload["duration"] = duration
    out.mkdir(parents=True, exist_ok=True)
    evidence = Path(tempfile.mkdtemp(prefix="evidence-", dir=out))
    visual_input = [*LOCAL_INPUT, "-i", str(media)]

    if video is None or duration is None or duration <= 0:
        payload["errors"].append("Review frames require a video stream with positive duration")
    else:
        for index in range(args.frames):
            # The left edge avoids seeking beyond the last frame in short clips.
            timestamp = duration * index / args.frames
            frame, error = render_image(ffmpeg, [
                "-ss", f"{timestamp:.6f}", *visual_input, *stream_map(video),
                "-frames:v", "1", "-q:v", "2", "-update", "1",
            ], evidence / f"frame-{index:03d}.jpg")
            payload["frames"].append({"time": timestamp, "path": frame, "ok": frame is not None, "error": error})
        if all(frame["ok"] for frame in payload["frames"]):
            columns = min(args.frames, 4)
            rows = math.ceil(args.frames / columns)
            contact, error = render_image(ffmpeg, [
                *LOCAL_INPUT, "-f", "image2", "-start_number", "0", "-i", str(evidence / "frame-%03d.jpg"),
                "-vf", f"scale=320:-1,tile={columns}x{rows}:nb_frames={args.frames}",
                "-frames:v", "1", "-q:v", "3", "-update", "1",
            ], evidence / "contact-sheet.jpg")
            payload["contact_sheet"] = contact
            payload["contact_sheet_state"] = "PASS" if contact else "BLOCKED"
            if error:
                payload["errors"].append(f"Contact sheet: {error}")
        else:
            payload["errors"].append("One or more requested review frames could not be generated and decoded")

    if audio is None:
        payload["waveform_state"] = "NOT_APPLICABLE"
    else:
        waveform, error = render_image(ffmpeg, [
            *visual_input, "-filter_complex", f"[0:{audio['index']}]showwavespic=s=1600x320:split_channels=1[wave]",
            "-map", "[wave]", "-frames:v", "1", "-update", "1",
        ], evidence / "waveform.png")
        payload["waveform"] = waveform
        payload["waveform_state"] = "PASS" if waveform else "BLOCKED"
        if error:
            payload["errors"].append(f"Waveform: {error}")

    payload["ok"] = not payload["errors"]
    write_json(manifest, payload)
    print(manifest)
    return 0 if payload["ok"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
