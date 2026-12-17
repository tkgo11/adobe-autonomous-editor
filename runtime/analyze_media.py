#!/usr/bin/env python3
"""Fast deterministic content analysis for edit planning.

Uses ffprobe/ffmpeg only: stream metadata, scene-change timestamps, silence ranges,
black ranges and coarse loudness. The agent can combine this with transcript and
multimodal frame inspection for editorial decisions.
"""
from __future__ import annotations

import argparse
import re
import shutil
import subprocess
from pathlib import Path

from media_evidence import (LOCAL_INPUT, ensure_distinct_output, finite_float,
                            first_stream, nonempty_file, probe_media, stream_map, write_json)
from toolchain import restore_job_media_path


SCENE_RE = re.compile(r"pts_time:([0-9.]+)")
SILENCE_START_RE = re.compile(r"silence_start: (-?[0-9.]+)")
SILENCE_END_RE = re.compile(r"silence_end: (-?[0-9.]+)")
BLACK_RE = re.compile(r"black_start:([0-9.]+) black_end:([0-9.]+) black_duration:([0-9.]+)")
LOUDNESS_I_RE = re.compile(r"I:\s*(-?[0-9.]+) LUFS")
PEAK_RE = re.compile(r"Peak:\s*(-?[0-9.]+|-inf) dBFS")


def run(cmd):
    p = subprocess.run(cmd, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return p.returncode, p.stdout, p.stderr


def parse_scenes(stderr_text):
    return [float(x) for x in SCENE_RE.findall(stderr_text)]


def parse_silence(stderr_text):
    # silencedetect may report a negative start when the media begins silent.
    starts = [float(x) for x in SILENCE_START_RE.findall(stderr_text)]
    ends = [float(x) for x in SILENCE_END_RE.findall(stderr_text)]
    return [{"start": a, "end": ends[i] if i < len(ends) else None} for i, a in enumerate(starts)]


def parse_black(stderr_text):
    return [
        {"start": float(a), "end": float(b), "duration": float(d)}
        for a, b, d in BLACK_RE.findall(stderr_text)
    ]


def parse_loudness(stderr_text):
    im = LOUDNESS_I_RE.findall(stderr_text)
    pm = PEAK_RE.findall(stderr_text)
    return {
        "integrated_lufs": float(im[-1]) if im else None,
        "true_peak_dbfs": ("-inf" if pm[-1] == "-inf" else float(pm[-1])) if pm else None,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("media")
    ap.add_argument("--out", required=True)
    ap.add_argument("--scene-threshold", type=float, default=0.35)
    ap.add_argument("--min-silence", type=float, default=0.5)
    ap.add_argument("--environment", help="job analysis/environment.json (required outside the runtime wrapper)")
    ns = ap.parse_args()
    media = Path(ns.media).resolve()
    if not nonempty_file(media):
        ap.error(f"Input must be a nonempty regular file: {media}")
    if finite_float(ns.scene_threshold) is None or not 0 <= ns.scene_threshold <= 1:
        ap.error("--scene-threshold must be between 0 and 1")
    if finite_float(ns.min_silence) is None or ns.min_silence <= 0:
        ap.error("--min-silence must be finite and positive")
    dst = Path(ns.out).absolute()
    ensure_distinct_output(media, dst)
    restore_job_media_path(ns.environment)
    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        raise SystemExit("ffmpeg and ffprobe are required")
    probe = probe_media(ffprobe, media)
    if not probe["ok"]:
        write_json(dst, {"ok": False, "media": str(media), "probe": probe})
        print(dst)
        return 2

    video = first_stream(probe["data"], "video")
    audio = first_stream(probe["data"], "audio")
    measurements = {}
    cmd = [ffmpeg, "-hide_banner", "-nostats", "-xerror", *LOCAL_INPUT, "-i", str(media)]

    def measure(name, stream, options, parser):
        if stream is None:
            measurements[name] = {"state": "NOT_APPLICABLE", "reason": "stream absent"}
            return None
        code, _, stderr = run([*cmd, *stream_map(stream), *options, "-f", "null", "-"])
        if code:
            measurements[name] = {"state": "BLOCKED", "returncode": code, "error": stderr[-4000:]}
            return None
        result = parser(stderr)
        measurements[name] = {"state": "PASS", "returncode": code}
        return result

    scene_expr = f"select='gt(scene,{ns.scene_threshold})',showinfo"
    scenes = measure("scenes", video, ["-vf", scene_expr], parse_scenes)
    black = measure("black", video, ["-vf", "blackdetect=d=0.15:pix_th=0.10"], parse_black)
    silence = measure("silence", audio, ["-af", f"silencedetect=noise=-42dB:d={ns.min_silence}"], parse_silence)
    loudness = measure("loudness", audio, ["-af", "ebur128=peak=true:framelog=verbose"], parse_loudness)
    if loudness is not None and any(value is None for value in loudness.values()):
        measurements["loudness"]["state"] = "NOT_MEASURED"
        measurements["loudness"]["reason"] = "FFmpeg did not report all loudness metrics"

    ok = all(entry["state"] in {"PASS", "NOT_APPLICABLE"} for entry in measurements.values())
    payload = {
        "ok": ok, "media": str(media), "probe": probe, "measurements": measurements,
        "scene_threshold": ns.scene_threshold, "scene_changes": scenes or [],
        "silence_ranges": silence or [], "black_ranges": black or [],
        "audio": loudness or {"integrated_lufs": None, "true_peak_dbfs": None},
    }
    write_json(dst, payload)
    print(dst)
    return 0 if ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
