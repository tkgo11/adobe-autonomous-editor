#!/usr/bin/env python3
"""Deterministic render QC for Autonomous Adobe Editor.

Checks decode integrity, stream/spec conformance, black/freeze/silence events and
basic loudness. Semantic/visual edit quality remains a multimodal-agent check via
runtime/review_packet.py.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import tempfile
from fractions import Fraction
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))
from caption_quality import read_caption_file
from media_evidence import (LOCAL_INPUT, ensure_distinct_output, finite_float,
                            first_stream, nonempty_file, probe_media, stream_map, write_json)
from toolchain import restore_job_media_path


BLACK_RE = re.compile(r"black_start:(-?[0-9.]+) black_end:([0-9.]+) black_duration:([0-9.]+)")
FREEZE_START_RE = re.compile(r"freeze_start: (-?[0-9.]+)")
FREEZE_DURATION_RE = re.compile(r"freeze_duration: (-?[0-9.]+)")
SILENCE_START_RE = re.compile(r"silence_start: (-?[0-9.]+)")
SILENCE_END_RE = re.compile(r"silence_end: (-?[0-9.]+)")
LOUDNESS_I_RE = re.compile(r"I:\s*(-?[0-9.]+) LUFS")
PEAK_RE = re.compile(r"Peak:\s*(-?[0-9.]+|-inf) dBFS")


def run(cmd):
    p = subprocess.run(cmd, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return {"code": p.returncode, "stdout": p.stdout, "stderr": p.stderr}


def parse_black_events(stderr_text):
    return BLACK_RE.findall(stderr_text)


def parse_freeze(stderr_text):
    return FREEZE_START_RE.findall(stderr_text), FREEZE_DURATION_RE.findall(stderr_text)


def parse_silence(stderr_text):
    return SILENCE_START_RE.findall(stderr_text), SILENCE_END_RE.findall(stderr_text)


def parse_loudness(stderr_text):
    lufs_matches = LOUDNESS_I_RE.findall(stderr_text)
    peak_matches = PEAK_RE.findall(stderr_text)
    return (
        float(lufs_matches[-1]) if lufs_matches else None,
        ("-inf" if peak_matches[-1] == "-inf" else float(peak_matches[-1])) if peak_matches else None,
    )


def require(name):
    path = shutil.which(name)
    if not path:
        raise SystemExit(f"Required executable not found: {name}")
    return path


VIDEO_COLOR_FIELDS = {
    "colorPrimaries": "color_primaries",
    "colorTransfer": "color_transfer",
    "colorSpace": "color_space",
    "colorRange": "color_range",
}

VIDEO_MEASUREMENTS = {"frameCount", "constantFrameGrid", "minimumBitDepth", "alphaRequired", "decodedColor"}
AUDIO_MEASUREMENTS = {"audioSamplesPerChannel", "continuousAudioClock"}
VIDEO_FIELDS = {"width", "height", "aspectRatio", "fps", "videoCodec", "pixelFormat", "forbidBlackFrames", "forbidFreezeEvents"} | VIDEO_COLOR_FIELDS.keys() | VIDEO_MEASUREMENTS
AUDIO_FIELDS = {"audioCodec", "sampleRate", "audioChannels", "targetLufs", "maxTruePeakDbfs", "forbidSilenceEvents"} | AUDIO_MEASUREMENTS
CAPTION_LIMITS = [
    ("maxCaptionCharactersPerSecond", "caption_reading_speed", "characters_per_second"),
    ("maxCaptionLines", "caption_lines", "line_count"),
    ("maxCaptionCharactersPerLine", "caption_line_length", "max_line_characters"),
]


BOOLEAN_FIELDS = {"audioRequired", "videoRequired", "forbidSilenceEvents", "forbidBlackFrames",
                  "forbidFreezeEvents", "captionsRequired", "allowCaptionOverlap", "constantFrameGrid",
                  "alphaRequired", "decodedColor", "continuousAudioClock"}
INTEGER_FIELDS = {"width", "height", "sampleRate", "audioChannels", "maxCaptionLines", "maxCaptionCharactersPerLine",
                  "frameCount", "minimumBitDepth", "audioSamplesPerChannel"}
DURATION_FIELDS = {"duration", "minDuration", "maxDuration"}
TOLERANCE_FIELDS = {"fpsTolerance": "fps", "durationTolerance": "duration", "lufsTolerance": "targetLufs"}
STRING_FIELDS = {"videoCodec", "audioCodec", "pixelFormat"} | VIDEO_COLOR_FIELDS.keys()
LEVEL_FIELDS = {"targetLufs", "maxTruePeakDbfs"}
SPEC_FIELDS = BOOLEAN_FIELDS | INTEGER_FIELDS | DURATION_FIELDS | TOLERANCE_FIELDS.keys() | STRING_FIELDS | LEVEL_FIELDS | {
    "aspectRatio", "fps", "maxCaptionCharactersPerSecond",
}


def positive_ratio(value):
    if type(value) not in (str, int, float):
        return None
    try:
        ratio = Fraction(str(value).replace(":", "/"))
    except (ValueError, ZeroDivisionError):
        return None
    return ratio if ratio > 0 else None


def display_ratio(stream):
    if not stream:
        return None
    ratio = positive_ratio(stream.get("display_aspect_ratio"))
    if ratio is None:
        pixels = positive_ratio(stream.get("sample_aspect_ratio"))
        width, height = (stream.get(key) for key in ("width", "height"))
        if pixels and type(width) is int and type(height) is int and min(width, height) > 0:
            ratio = Fraction(width, height) * pixels
    if ratio is None:
        return None
    matrices = [row for row in stream.get("side_data_list", []) if row.get("side_data_type") == "Display Matrix"]
    rotation_value = matrices[0].get("rotation") if matrices else stream.get("tags", {}).get("rotate", 0)
    rotation = finite_float(rotation_value)
    if rotation is None or rotation % 90:
        return None
    return 1 / ratio if rotation % 180 == 90 else ratio


def filter_scan(ffmpeg, media, stream, *, vf=None, af=None):
    cmd = [ffmpeg, "-hide_banner", "-nostats", "-xerror", *LOCAL_INPUT, "-i", str(media), *stream_map(stream)]
    if vf:
        cmd += ["-vf", vf]
    if af:
        cmd += ["-af", af]
    return run([*cmd, "-f", "null", "-"])


def fps_value(value):
    try:
        return finite_float(Fraction(str(value)))
    except (ValueError, ZeroDivisionError):
        return None


def parse_fps(stream):
    return fps_value(stream.get("avg_frame_rate")) or fps_value(stream.get("r_frame_rate"))


def load_spec(path):
    if not path:
        return {}
    try:
        spec = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(spec, dict):
            raise ValueError("delivery spec must be a JSON object")
        unknown = spec.keys() - SPEC_FIELDS
        if unknown:
            raise ValueError(f"Unsupported delivery criteria: {', '.join(sorted(unknown))}")
        for name, value in spec.items():
            if name in BOOLEAN_FIELDS and type(value) is not bool:
                raise ValueError(f"{name} must be a boolean")
            if name in INTEGER_FIELDS and (type(value) is not int or value <= 0):
                raise ValueError(f"{name} must be a positive integer")
            if name in STRING_FIELDS and (not isinstance(value, str) or not value.strip()):
                raise ValueError(f"{name} must be a non-empty string")
            if name in {"aspectRatio", "fps", "maxCaptionCharactersPerSecond"} and positive_ratio(value) is None:
                raise ValueError(f"{name} must be a positive number or ratio")
            if name in DURATION_FIELDS | TOLERANCE_FIELDS.keys() | LEVEL_FIELDS | {"maxCaptionCharactersPerSecond"}:
                number = finite_float(value)
                if type(value) not in (str, int, float) or number is None or (name not in LEVEL_FIELDS and number < 0):
                    raise ValueError(f"{name} has an invalid measurement value")
            if name in TOLERANCE_FIELDS and TOLERANCE_FIELDS[name] not in spec:
                raise ValueError(f"{name} requires {TOLERANCE_FIELDS[name]}")
        if spec.get("constantFrameGrid") and "fps" not in spec:
            raise ValueError("constantFrameGrid requires fps")
        if spec.get("decodedColor") and not VIDEO_COLOR_FIELDS.keys() & spec.keys():
            raise ValueError("decodedColor requires at least one color criterion")
        return spec
    except (OSError, ValueError) as exc:
        raise SystemExit(f"Could not read delivery spec {path}: {exc}")


def add_check(checks, name, actual=None, expected=None, *, ok=None, state=None, required=True, detail=None):
    state = state or ("NOT_MEASURED" if ok is None else ("PASS" if ok else "FAIL"))
    checks.append({
        "name": name, "state": state, "required": required, "ok": state == "PASS",
        "actual": actual, "expected": expected, "severity": "error" if required else "info", "detail": detail,
    })


def requested_fields(spec, fields):
    return any(name in spec and (name not in BOOLEAN_FIELDS or spec[name]) for name in fields)


def spec_checks(probe, spec):
    checks = []
    data = probe.get("data", {})
    video = first_stream(data, "video")
    audio = first_stream(data, "audio")
    duration = finite_float(data.get("format", {}).get("duration"))
    if spec.get("videoRequired", True) or requested_fields(spec, VIDEO_FIELDS):
        add_check(checks, "video_stream_present", bool(video), True, ok=bool(video))
    if "audioRequired" in spec or requested_fields(spec, AUDIO_FIELDS):
        implied = requested_fields(spec, AUDIO_FIELDS)
        expected = implied or spec["audioRequired"]
        if implied and spec.get("audioRequired") is False:
            add_check(checks, "audio_policy_consistent", "audioRequired=false with audio checks", "consistent audio requirements", ok=False)
        add_check(checks, "audio_stream_present", bool(audio), expected, ok=bool(audio) == expected)

    for name, check_name, stream, key, convert in [
        ("width", "width", video, "width", finite_float),
        ("height", "height", video, "height", finite_float),
        ("videoCodec", "video_codec", video, "codec_name", str.casefold),
        ("pixelFormat", "pixel_format", video, "pix_fmt", str),
        ("audioCodec", "audio_codec", audio, "codec_name", str.casefold),
        ("sampleRate", "sample_rate", audio, "sample_rate", finite_float),
        ("audioChannels", "audio_channels", audio, "channels", finite_float),
    ]:
        if name in spec:
            actual = (stream or {}).get(key)
            target = spec[name]
            try:
                converted = convert(target)
                ok = None if actual is None else converted is not None and convert(actual) == converted
            except TypeError:
                ok = False
            add_check(checks, check_name, actual, target, ok=ok)

    for name, key in VIDEO_COLOR_FIELDS.items():
        if name in spec:
            tag = (video or {}).get(key)
            actual = tag if isinstance(tag, str) and tag not in ("", "unknown", "unspecified", "reserved") else None
            add_check(checks, key, actual, spec[name], ok=actual == spec[name] if actual is not None else None)

    if "aspectRatio" in spec:
        actual = display_ratio(video)
        expected = positive_ratio(spec["aspectRatio"])
        add_check(checks, "display_aspect_ratio", str(actual) if actual is not None else None, spec["aspectRatio"],
                  ok=actual == expected if actual is not None else None)
    if "fps" in spec:
        actual = parse_fps(video) if video else None
        target = fps_value(spec["fps"])
        tolerance = finite_float(spec.get("fpsTolerance", 0.02))
        ok = None if actual is None else target is not None and tolerance is not None and abs(actual - target) <= tolerance
        add_check(checks, "fps", actual, spec["fps"], ok=ok, detail=f"tolerance={tolerance}")
    if "duration" in spec:
        target = finite_float(spec["duration"])
        tolerance = finite_float(spec.get("durationTolerance", 0.25))
        ok = None if duration is None else target is not None and tolerance is not None and abs(duration - target) <= tolerance
        add_check(checks, "duration", duration, spec["duration"], ok=ok, detail=f"tolerance={tolerance}s")
    if "minDuration" in spec:
        target = finite_float(spec["minDuration"])
        add_check(checks, "min_duration", duration, spec["minDuration"], ok=None if duration is None else target is not None and duration >= target)
    if "maxDuration" in spec:
        target = finite_float(spec["maxDuration"])
        add_check(checks, "max_duration", duration, spec["maxDuration"], ok=None if duration is None else target is not None and duration <= target)
    return checks


def decoded_frames(ffprobe, media, stream, fields):
    """Yield compact decoder records without accumulating a project's frame metadata in memory."""
    with tempfile.TemporaryFile(mode="w+b") as frames, tempfile.TemporaryFile(mode="w+b") as errors:
        process = subprocess.run([
            ffprobe, "-v", "error", *LOCAL_INPUT, "-select_streams", str(stream["index"]),
            "-show_frames", "-show_entries", "frame=" + ",".join(fields),
            "-of", "compact", str(media),
        ], stdout=frames, stderr=errors)
        if process.returncode or errors.tell():
            errors.seek(max(0, errors.tell() - 2000))
            raise ValueError(errors.read().decode(errors="replace") or "Frame decoder failed")
        frames.seek(0)
        for raw in frames:
            record = raw.decode("utf-8").strip().split("|")
            if record[0] == "frame":
                yield dict(part.split("=", 1) for part in record[1:] if "=" in part)


def decoded_video_checks(ffprobe, media, video, spec, checks):
    requested = {key: spec[key] for key in VIDEO_MEASUREMENTS & spec.keys() if spec[key]}
    if not requested:
        return
    wants_formats = requested.keys() & {"minimumBitDepth", "alphaRequired"}
    color_targets = {field: spec[key] for key, field in VIDEO_COLOR_FIELDS.items() if key in spec}
    try:
        if video is None:
            raise ValueError("No video stream")
        formats = {}
        if wants_formats:
            response = run([ffprobe, "-v", "error", "-show_pixel_formats", "-of", "json"])
            if response["code"]:
                raise ValueError("FFprobe pixel format catalog unavailable")
            formats = {row["name"]: row for row in json.loads(response["stdout"])["pixel_formats"]}
        rate = positive_ratio(spec.get("fps")) if requested.get("constantFrameGrid") else None
        tick = Fraction(video["time_base"]) if rate else None
        frame_count, max_deviation, previous = 0, Fraction(0), None
        increasing, all_alpha = True, True
        minimum_depth = None
        raw_depth = str(video.get("bits_per_raw_sample", ""))
        declared_depth = int(raw_depth) if raw_depth.isdecimal() and int(raw_depth) > 0 else None
        mismatches = 0
        fields = ["best_effort_timestamp", "pix_fmt", *color_targets]
        for frame in decoded_frames(ffprobe, media, video, fields):
            if rate:
                stamp = int(frame["best_effort_timestamp"]) * tick
                max_deviation = max(max_deviation, abs(stamp - frame_count / rate))
                increasing &= previous is None or stamp > previous
                previous = stamp
            if wants_formats:
                pixel_format = formats[frame["pix_fmt"]]
                depth = min(row["bit_depth"] for row in pixel_format["components"])
                if declared_depth is not None:
                    depth = min(depth, declared_depth)
                minimum_depth = depth if minimum_depth is None else min(minimum_depth, depth)
                all_alpha &= pixel_format["flags"]["alpha"] == 1
            if requested.get("decodedColor") and any(frame.get(key) != value for key, value in color_targets.items()):
                mismatches += 1
            frame_count += 1
        if not frame_count:
            raise ValueError("No decoded video frames")
    except (KeyError, OSError, ValueError, ZeroDivisionError) as error:
        for name, expected in sorted(requested.items()):
            add_check(checks, name, expected=expected, state="BLOCKED", detail=str(error))
        return
    if "frameCount" in requested:
        add_check(checks, "frameCount", frame_count, spec["frameCount"], ok=frame_count == spec["frameCount"])
    if rate:
        tolerance = min(tick / 2, 1 / (4 * rate))
        add_check(checks, "constantFrameGrid", {"frames": frame_count, "maxDeviationSeconds": float(max_deviation)},
                  {"fps": str(rate), "toleranceSeconds": float(tolerance)}, ok=increasing and max_deviation <= tolerance)
    if "minimumBitDepth" in requested:
        add_check(checks, "minimumBitDepth", minimum_depth, spec["minimumBitDepth"], ok=minimum_depth >= spec["minimumBitDepth"])
    if "alphaRequired" in requested:
        add_check(checks, "alphaRequired", all_alpha, True, ok=all_alpha)
    if "decodedColor" in requested:
        add_check(checks, "decodedColor", {"frames": frame_count, "mismatches": mismatches}, color_targets, ok=mismatches == 0)


def decoded_audio_checks(ffprobe, media, audio, spec, checks):
    requested = {key: spec[key] for key in AUDIO_MEASUREMENTS & spec.keys() if spec[key]}
    if not requested:
        return
    try:
        if audio is None:
            raise ValueError("No audio stream")
        rate = int(audio["sample_rate"])
        tick = Fraction(audio["time_base"])
        samples, max_deviation = 0, Fraction(0)
        for frame in decoded_frames(ffprobe, media, audio, ["best_effort_timestamp", "nb_samples"]):
            if requested.get("continuousAudioClock"):
                stamp = int(frame["best_effort_timestamp"]) * tick
                max_deviation = max(max_deviation, abs(stamp - Fraction(samples, rate)))
            samples += int(frame["nb_samples"])
        if not samples:
            raise ValueError("No decoded audio samples")
    except (KeyError, OSError, ValueError, ZeroDivisionError) as error:
        for name, expected in sorted(requested.items()):
            add_check(checks, name, expected=expected, state="BLOCKED", detail=str(error))
        return
    if "audioSamplesPerChannel" in requested:
        expected = spec["audioSamplesPerChannel"]
        add_check(checks, "audioSamplesPerChannel", samples, expected, ok=samples == expected)
    if "continuousAudioClock" in requested:
        tolerance = tick / 2
        add_check(checks, "continuousAudioClock", {"sampleRate": rate, "samplesPerChannel": samples,
                                                  "maxDeviationSeconds": float(max_deviation)},
                  {"toleranceSeconds": float(tolerance)}, ok=max_deviation <= tolerance)


def scan_state(stream, scan):
    if stream is None:
        return "NOT_APPLICABLE"
    return "BLOCKED" if scan["code"] else "PASS"


def add_event_check(checks, name, scan, count, required):
    state = scan["state"]
    if count is None:
        add_check(checks, name, None, 0, state="NOT_MEASURED" if state == "NOT_APPLICABLE" and required else state, required=required)
    else:
        add_check(checks, name, count, 0, ok=count == 0, required=required)



def caption_checks(checks, path, probe, spec):
    required = bool(path) or spec.get("captionsRequired", False) or any(key in spec for key, _, _ in CAPTION_LIMITS)
    if not path:
        add_check(checks, "caption_file", state="NOT_MEASURED" if required else "NOT_APPLICABLE", required=required)
        return {"state": "NOT_MEASURED" if required else "NOT_APPLICABLE"}
    try:
        if not nonempty_file(path):
            raise ValueError("Caption input must be a nonempty regular file")
        evidence = read_caption_file(path)
    except (OSError, ValueError) as exc:
        add_check(checks, "caption_file", str(path), "readable SRT or WebVTT", ok=False, detail=str(exc))
        return {"state": "FAIL", "error": str(exc)}

    first_check = len(checks)
    cues = evidence["cues"]
    add_check(checks, "caption_file", len(cues), "at least one parsed cue", ok=True)
    out_of_order = [cue["cue"] for cue in cues if cue["out_of_order"]]
    add_check(checks, "caption_order", out_of_order, [], ok=not out_of_order)
    if not spec.get("allowCaptionOverlap", False):
        overlaps = [cue["cue"] for cue in cues if cue["overlaps_prior"]]
        add_check(checks, "caption_overlap", overlaps, [], ok=not overlaps)
    duration = finite_float(probe.get("data", {}).get("format", {}).get("duration"))
    end = max(cue["end_seconds"] for cue in cues)
    add_check(checks, "caption_media_range", end, duration, ok=None if duration is None else end <= duration)
    for spec_key, check_name, metric in CAPTION_LIMITS:
        if spec_key in spec:
            maximum = finite_float(spec[spec_key])
            actual = max(cue[metric] for cue in cues)
            add_check(checks, check_name, actual, spec[spec_key], ok=maximum is not None and 0 < maximum and actual <= maximum)
    states = {check["state"] for check in checks[first_check:]}
    state = "FAIL" if "FAIL" in states else ("NOT_MEASURED" if "NOT_MEASURED" in states else "PASS")
    return {"state": state, "path": str(path), **evidence}



def main():
    ap = argparse.ArgumentParser(description="Automated QC for rendered video")
    ap.add_argument("media")
    ap.add_argument("--out", default=None)
    ap.add_argument("--spec", help="JSON delivery spec")
    ap.add_argument("--captions", type=Path, help="SRT or WebVTT subtitles to validate against the media")
    ap.add_argument("--strict", action="store_true", help="fail on detected black/freeze/silence policy violations too")
    ap.add_argument("--environment", help="job analysis/environment.json (required outside the runtime wrapper)")
    args = ap.parse_args()

    media = Path(args.media).resolve()
    out = Path(args.out).absolute() if args.out else media.with_suffix(media.suffix + ".qc.json")
    ensure_distinct_output(media, out)
    if args.captions:
        ensure_distinct_output(args.captions.resolve(), out)
    if args.spec:
        ensure_distinct_output(Path(args.spec).resolve(), out)
    restore_job_media_path(args.environment)
    spec = load_spec(args.spec)
    ffmpeg = require("ffmpeg")
    ffprobe = require("ffprobe")
    probe = probe_media(ffprobe, media)
    video = first_stream(probe.get("data", {}), "video")
    audio = first_stream(probe.get("data", {}), "audio")
    checks = spec_checks(probe, spec)
    report = {"media": str(media), "probe": probe, "spec": spec, "checks": checks}
    decoded_video_checks(ffprobe, media, video, spec, checks)
    decoded_audio_checks(ffprobe, media, audio, spec, checks)

    add_check(checks, "file_nonempty", nonempty_file(media), True, ok=nonempty_file(media))
    add_check(checks, "container_valid", probe["ok"], True, state=probe["state"])
    if probe["ok"]:
        decode = run([ffmpeg, "-v", "error", "-xerror", *LOCAL_INPUT, "-i", str(media),
                      "-map", "0:V?", "-map", "0:a?", "-f", "null", "-"])
        report["decode"] = {"ok": decode["code"] == 0, "returncode": decode["code"], "errors": decode["stderr"]}
        add_check(checks, "decode_integrity", decode["code"], 0, ok=decode["code"] == 0)
    else:
        report["decode"] = {"ok": False, "reason": "input probe failed"}
        add_check(checks, "decode_integrity", state="BLOCKED")

    for name, stream, options, parse in [
        ("blackdetect", video, {"vf": "blackdetect=d=0.20:pix_th=0.10"},
         lambda stderr: {"events": parse_black_events(stderr)}),
        ("freezedetect", video, {"vf": "freezedetect=n=-50dB:d=2"},
         lambda stderr: dict(zip(("starts", "durations"), parse_freeze(stderr)))),
        ("silencedetect", audio, {"af": "silencedetect=noise=-45dB:d=1.0"},
         lambda stderr: dict(zip(("starts", "ends"), parse_silence(stderr)))),
    ]:
        scan = filter_scan(ffmpeg, media, stream, **options) if stream else None
        state = scan_state(stream, scan)
        report[name] = {"state": state, "returncode": scan["code"] if scan else None}
        if state == "PASS":
            report[name].update(parse(scan["stderr"]))
        elif scan:
            report[name]["error"] = scan["stderr"][-4000:]

    loud = filter_scan(ffmpeg, media, audio, af="ebur128=peak=true:framelog=verbose") if audio else None
    loud_state = scan_state(audio, loud)
    lufs, peak = parse_loudness(loud["stderr"][-16000:]) if loud_state == "PASS" else (None, None)
    if loud_state == "PASS" and (lufs is None or peak is None):
        loud_state = "NOT_MEASURED"
    report["ebur128"] = {
        "state": loud_state, "returncode": loud["code"] if loud else None,
        "integrated_lufs": lufs, "true_peak_dbfs": peak,
    }
    if loud_state == "BLOCKED":
        report["ebur128"]["error"] = loud["stderr"][-4000:]
    if "targetLufs" in spec:
        target = finite_float(spec["targetLufs"])
        tolerance = finite_float(spec.get("lufsTolerance", 1))
        ok = None if lufs is None else target is not None and tolerance is not None and abs(lufs - target) <= tolerance
        add_check(checks, "integrated_loudness", lufs, spec["targetLufs"], ok=ok,
                  state="BLOCKED" if loud_state == "BLOCKED" else None, detail=f"tolerance={tolerance} LU")
    if "maxTruePeakDbfs" in spec:
        target = finite_float(spec["maxTruePeakDbfs"])
        ok = None if peak is None else target is not None and (peak == "-inf" or peak <= target)
        add_check(checks, "true_peak", peak, f"<= {spec['maxTruePeakDbfs']}", ok=ok,
                  state="BLOCKED" if loud_state == "BLOCKED" else None)

    for filter_name, check_name, field, required in [
        ("blackdetect", "black_events", "events", spec.get("forbidBlackFrames") or (args.strict and video is not None)),
        ("freezedetect", "freeze_events", "starts", spec.get("forbidFreezeEvents") or (args.strict and video is not None)),
        ("silencedetect", "silence_events", "starts", spec.get("forbidSilenceEvents") or (args.strict and audio is not None)),
    ]:
        scan = report[filter_name]
        count = len(scan[field]) if field in scan else None
        add_event_check(checks, check_name, scan, count, required)

    report["captions"] = caption_checks(checks, args.captions, probe, spec)
    failures = [check for check in checks if check["required"] and not check["ok"]]
    report["summary"] = {
        "ok": not failures, "checks": len(checks), "failures": len(failures),
        "failed_checks": [check["name"] for check in failures],
    }
    write_json(out, report)
    print(out)
    return 0 if report["summary"]["ok"] else 2


if __name__ == "__main__":
    sys.exit(main())
