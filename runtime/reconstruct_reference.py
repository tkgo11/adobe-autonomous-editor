#!/usr/bin/env python3
"""Infer an editable source cut from a local reference and compare successive renders."""
from __future__ import annotations

import argparse
from array import array
from collections import defaultdict
from fractions import Fraction
from itertools import product
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

from ae_rpc import compile_jsx, dispatch
from managed_release import sha256_file
from media_evidence import LOCAL_INPUT, first_stream, probe_media, stream_map, write_json
from platform_support import find_adobe_tool
from produce_multicut import MAX_SEGMENTS, MAX_SOURCES, load_edit_spec, normalize_spec, resolve_sources
from produce_single_camera import checked_directory
from toolchain import restore_job_media_path


SIGNATURE_SIZE = 12 * 8 * 3
MAX_FRAMES = 108_000
MAX_AUDIO_SAMPLES = 14_400_000
AUDIO_RATE = 8000
BIN_WIDTH = 16
MAX_CANDIDATES = 4096
MAX_SEARCH_COMPARISONS = 250_000


def local_media(ffprobe, raw):
    path = Path(raw).resolve(strict=True)
    result = probe_media(ffprobe, path)
    if not result["ok"]:
        raise ValueError(f"Cannot inspect {path}: {result['error']}")
    return path, result["data"]


def decode(ffmpeg, path, stream, options):
    return subprocess.run(
        [ffmpeg, "-nostdin", "-v", "error", "-xerror", *LOCAL_INPUT, "-i", str(path),
         *stream_map(stream), *options, "pipe:1"],
        check=True, capture_output=True, timeout=600,
    ).stdout


def signature_frames(ffmpeg, path, stream, rate):
    if not stream:
        raise ValueError(f"No video stream in {path}")
    raw = decode(ffmpeg, path, stream, [
        "-an", "-vf", f"fps={rate}:start_time=0,scale=12:8:flags=area,format=rgb24",
        "-frames:v", str(MAX_FRAMES + 1), "-threads", "1", "-f", "rawvideo",
    ])
    frames, remainder = divmod(len(raw), SIGNATURE_SIZE)
    if not 0 < frames <= MAX_FRAMES or remainder:
        raise ValueError(f"Invalid or over-limit video frame count in {path}")
    view = memoryview(raw)
    return [view[i:i + SIGNATURE_SIZE] for i in range(0, len(view), SIGNATURE_SIZE)]


def distance(left, right):
    return sum(abs(a - b) for a, b in zip(left, right)) / len(left)


def color_bin(frame):
    pixels = len(frame) // 3
    return tuple(sum(frame[channel::3]) // (pixels * BIN_WIDTH) for channel in range(3))


def shot_spans(frames, threshold):
    start = 0
    for boundary in range(1, len(frames)):
        delta = distance(frames[boundary - 1], frames[boundary])
        if delta >= threshold:
            yield start, boundary, delta
            start = boundary
    yield start, len(frames), None


def match_span(shot, indexed, limit, remaining):
    # Sample the middle, then check candidate offsets at the beginning/end as well.
    # A bounded search is reported as inconclusive rather than guessing among aliases.
    anchor = len(shot) // 2
    center = color_bin(shot[anchor])
    nearby = product(*(range(max(0, value - 1), min(15, value + 1) + 1) for value in center))
    candidates = []
    offsets = set([0, anchor, len(shot) - 1, len(shot) // 4, len(shot) * 3 // 4])
    for key in nearby:
        for ordinal, source_id, frames in indexed.get(key, ()):
            start = ordinal - anchor
            if start < 0 or start + len(shot) > len(frames):
                continue
            if remaining[0] < len(offsets):
                return {"state": "SEARCH_LIMIT"}
            remaining[0] -= len(offsets)
            error = max(distance(shot[offset], frames[start + offset]) for offset in offsets)
            if error <= limit:
                candidates.append((error, source_id, start, frames))
                if len(candidates) > MAX_CANDIDATES:
                    return {"state": "AMBIGUOUS"}
    candidates.sort(key=lambda row: row[:3])
    best = None
    runner_up = math.inf
    for _, source_id, start, frames in candidates:
        if remaining[0] < len(shot):
            return {"state": "SEARCH_LIMIT"}
        remaining[0] -= len(shot)
        errors = [distance(frame, frames[start + offset]) for offset, frame in enumerate(shot)]
        if max(errors) > limit:
            continue
        result = {"state": "MATCHED", "source": source_id, "startFrame": start,
                  "endFrame": start + len(shot), "meanRgbError": sum(errors) / len(errors)}
        if best is None or result["meanRgbError"] < best["meanRgbError"]:
            if best is not None:
                runner_up = best["meanRgbError"]
            best = result
        else:
            runner_up = min(runner_up, result["meanRgbError"])
    if best is not None and runner_up - best["meanRgbError"] <= 0.5:
        return {"state": "AMBIGUOUS"}
    return best or {"state": "NO_MATCH"}


def observation(path, info):
    video = first_stream(info, "video") or {}
    streams = [{key: value for key, value in stream.items() if key in {
        "index", "codec_type", "codec_name", "width", "height", "avg_frame_rate", "r_frame_rate",
        "time_base", "start_time", "duration", "sample_rate", "channels", "channel_layout",
        "color_space", "color_primaries", "color_transfer", "color_range", "sample_aspect_ratio",
        "field_order", "side_data_list",
    }} for stream in info["streams"]]
    return {"path": str(path), "sha256": sha256_file(path), "videoStream": video.get("index"), "width": video.get("width"),
            "height": video.get("height"), "streams": streams}


def analyze(ffmpeg, ffprobe, reference, sources, cut_threshold=42, match_threshold=10):
    if len(sources) > MAX_SOURCES:
        raise ValueError(f"At most {MAX_SOURCES} sources are supported")
    reference, info = local_media(ffprobe, reference)
    observed = observation(reference, info)
    video = first_stream(info, "video")
    rate = Fraction((video or {}).get("avg_frame_rate") or "0")
    if not 1 <= rate <= 120:
        raise ValueError("Reference must have a reported video frame rate between 1 and 120 fps")
    frames = signature_frames(ffmpeg, reference, video, rate)
    indexed = defaultdict(list)
    source_details = []
    total_source_frames = 0
    for source_id, source in enumerate(sources):
        path, details = local_media(ffprobe, source)
        fingerprint = observation(path, details)
        if path.samefile(reference) or fingerprint["sha256"] == observed["sha256"]:
            raise ValueError("The reference itself cannot be used as a reconstruction source")
        source_frames = signature_frames(ffmpeg, path, first_stream(details, "video"), rate)
        total_source_frames += len(source_frames)
        if total_source_frames > MAX_FRAMES:
            raise ValueError("Combined source frame count exceeds the analysis limit")
        if sha256_file(path) != fingerprint["sha256"]:
            raise ValueError(f"Source changed during analysis: {path}")
        fingerprint["hasAudio"] = first_stream(details, "audio") is not None
        source_details.append(fingerprint)
        for ordinal, frame in enumerate(source_frames):
            indexed[color_bin(frame)].append((ordinal, source_id, source_frames))
    budget = [MAX_SEARCH_COMPARISONS]
    shots = []
    for start, end, delta in shot_spans(frames, cut_threshold):
        match = match_span(frames[start:end], indexed, match_threshold, budget)
        shot = {"startFrame": start, "endFrame": end, "boundaryRgbDelta": delta, "sourceMatch": match}
        if match["state"] != "MATCHED":
            shot["reshoot"] = {
                "referenceTimeSeconds": [float(start / rate), float(end / rate)],
                "minimumActionFrames": end - start, "targetFrameRate": str(rate),
                "targetRaster": [video["width"], video["height"]],
                "captureInstructions": [
                    "Use the linked reference range to block action and match the first and last frame.",
                    "Capture at least one second of clean handles on each end and record isolated production audio.",
                    "Verify subject framing, movement, lighting, lens perspective and sound against the reference before ingest.",
                ],
                "reason": match["state"],
            }
        shots.append(shot)
    if sha256_file(reference) != observed["sha256"]:
        raise ValueError("Reference changed during analysis")
    return {"version": 1, "observed": {"reference": observed, "sources": source_details},
            "analysisGrid": {"rate": str(rate), "frames": len(frames), "sampling": "constant_rate_from_video_time_zero"},
            "inferred": {"shots": shots, "cutThresholdRgb": cut_threshold, "matchThresholdRgb": match_threshold},
            "limitations": ["Hard-cut candidates and direct 1x contiguous source matches only; flashes and similar cuts can be misclassified.",
                            "Lens, framing transforms, transitions, graphics, color grades, VFX, audio edits and native effect settings require independent inspection.",
                            "Variable-rate input is analyzed on the reported average-rate grid; inferred source offsets are not original packet timestamps."]}


def cut_spec(report):
    shots = report["inferred"]["shots"]
    if len(shots) > MAX_SEGMENTS or any(shot["sourceMatch"]["state"] != "MATCHED" for shot in shots):
        raise ValueError("A complete editable cut requires an unambiguous source for every shot within the segment limit")
    rate = Fraction(report["analysisGrid"]["rate"])
    selected = sorted({shot["sourceMatch"]["source"] for shot in shots})
    sources = []
    for index in selected:
        source = report["observed"]["sources"][index]
        video = next(stream for stream in source["streams"] if stream["index"] == source["videoStream"])
        if any(Fraction(video.get(key) or "0") != rate for key in ("avg_frame_rate", "r_frame_rate")):
            raise ValueError(f"Source rate must match the reference grid before exporting a cut: {source['path']}")
        if Fraction(video.get("start_time") or "0") != 0:
            raise ValueError(f"Source video must start at zero before exporting a frame-indexed cut: {source['path']}")
        sources.append({"path": source["path"]})
    source_indices = {old: new for new, old in enumerate(selected)}
    segments = []
    for shot in shots:
        match = shot["sourceMatch"]
        segments.append({"source": source_indices[match["source"]], "startFrame": match["startFrame"],
                         "endFrame": match["endFrame"]})
    return normalize_spec({"version": 1, "name": "Reference reconstruction",
                           "sources": sources, "segments": segments})


def audio_samples(ffmpeg, path, stream):
    samples = array("h", decode(ffmpeg, path, stream, [
        "-vn", "-af", "aresample=8000:first_pts=0", "-ac", "1", "-t", str(MAX_AUDIO_SAMPLES / AUDIO_RATE + 1),
        "-f", "s16le",
    ]))
    if sys.byteorder != "little":
        samples.byteswap()
    if not 0 < len(samples) <= MAX_AUDIO_SAMPLES:
        raise ValueError(f"Invalid or over-limit audio sample count in {path}")
    return samples


def audio_channel_samples(ffmpeg, path, stream):
    """Decode each channel separately to the comparison rate for diagnostics."""
    channels = int(stream.get("channels") or 0)
    if not 1 <= channels <= 32:
        raise ValueError(f"Unsupported audio channel count in {path}")
    raw = decode(ffmpeg, path, stream, ["-af", f"aresample={AUDIO_RATE}:first_pts=0", "-ac", str(channels),
                                        "-t", str(MAX_AUDIO_SAMPLES / AUDIO_RATE + 1), "-f", "s16le"])
    interleaved = array("h", raw)
    if sys.byteorder != "little":
        interleaved.byteswap()
    frames, remainder = divmod(len(interleaved), channels)
    if not 0 < frames <= MAX_AUDIO_SAMPLES or remainder:
        raise ValueError(f"Invalid or over-limit multichannel audio in {path}")
    return [array("h", interleaved[channel::channels]) for channel in range(channels)]


def audio_alignment_windows(reference, candidate):
    """Measure local alignment hypotheses without altering the timeline metric."""
    common = min(len(reference), len(candidate))
    window_count = (common + AUDIO_RATE - 1) // AUDIO_RATE
    selected = sorted({index * max(0, window_count - 1) // min(31, max(1, window_count - 1))
                       for index in range(min(32, window_count))})
    reports = []
    for window in selected:
        start = window * AUDIO_RATE
        end = min(start + AUDIO_RATE, common)
        stride = max(1, (end - start) // 512)
        scores = []
        for lag in range(-400, 401):
            lo, hi = max(start, -lag), min(end, len(candidate) - lag)
            if hi - lo < (end - start) * 0.9:
                continue
            error = sum((reference[i] - candidate[i + lag]) ** 2 for i in range(lo, hi, stride))
            scores.append((error / len(range(lo, hi, stride)), lag))
        scores.sort()
        # Recheck finalists at every sample to avoid accepting stride aliases.
        finalists = []
        for _, offset in scores[:16]:
            lo, hi = max(start, -offset), min(end, len(candidate) - offset)
            error = sum((reference[i] - candidate[i + offset]) ** 2 for i in range(lo, hi))
            finalists.append((error / (hi - lo), offset))
        scores = sorted(finalists)
        best_error, lag = scores[0]
        lo, hi = max(start, -lag), min(end, len(candidate) - lag)
        reference_power = sum(reference[i] ** 2 for i in range(lo, hi))
        candidate_power = sum(candidate[i + lag] ** 2 for i in range(lo, hi))
        dot = sum(reference[i] * candidate[i + lag] for i in range(lo, hi))
        error = sum((reference[i] - candidate[i + lag]) ** 2 for i in range(lo, hi))
        alternatives = [offset for score, offset in scores
                        if abs(offset - lag) > 2 and score <= best_error * 1.1 + 1]
        reports.append({
            "referenceStartSample": start, "referenceEndSample": end,
            "candidateLagSamples": lag, "candidateLagSeconds": lag / AUDIO_RATE,
            "alignedOverlapSamples": hi - lo,
            "alignedRmseFullScale": math.sqrt(error / (hi - lo)) / 32768,
            "candidateGainToReference": dot / candidate_power if candidate_power else None,
            "correlation": dot / math.sqrt(reference_power * candidate_power)
            if reference_power and candidate_power else None,
            "state": "AMBIGUOUS" if alternatives or not reference_power or not candidate_power else "LOCAL_BEST",
            "alternativeLagSamples": alternatives[:8],
        })
    return {"sampleRate": AUDIO_RATE, "searchRadiusSamples": 400,
            "searchStridePerWindow": "at most approximately 512 samples per lag",
            "lagConvention": "reference[i] compared with candidate[i + candidateLagSamples]",
            "windows": reports, "correctionApplied": False}


def compare(ffmpeg, ffprobe, reference, candidate):
    reference, expected = local_media(ffprobe, reference)
    candidate, actual = local_media(ffprobe, candidate)
    if reference.samefile(candidate):
        raise ValueError("Reference and candidate must be distinct files")
    expected_observed, actual_observed = observation(reference, expected), observation(candidate, actual)
    if expected_observed["sha256"] == actual_observed["sha256"]:
        raise ValueError("A byte-for-byte copy of the reference is not a reconstructed render")
    left, right = first_stream(expected, "video"), first_stream(actual, "video")
    rate = Fraction((left or {}).get("avg_frame_rate") or "0")
    if not 1 <= rate <= 120:
        raise ValueError("Invalid reference frame rate")
    original = signature_frames(ffmpeg, reference, left, rate)
    rendered = signature_frames(ffmpeg, candidate, right, rate)
    errors = [distance(a, b) for a, b in zip(original, rendered)]
    worst = sorted(range(len(errors)), key=lambda index: errors[index], reverse=True)[:12]
    left_audio, right_audio = first_stream(expected, "audio"), first_stream(actual, "audio")
    audio = {"referencePresent": bool(left_audio), "candidatePresent": bool(right_audio)}
    if left_audio and right_audio:
        before = audio_samples(ffmpeg, reference, left_audio)
        after = audio_samples(ffmpeg, candidate, right_audio)
        common = min(len(before), len(after))
        squared_error = sum((a - b) ** 2 for a, b in zip(before, after))
        audio.update({"referenceSamples": len(before), "candidateSamples": len(after), "sampleRate": AUDIO_RATE,
                      "overlapRmseFullScale": math.sqrt(squared_error / common) / 32768})
        audio["alignmentHypotheses"] = audio_alignment_windows(before, after)
        reference_channels = audio_channel_samples(ffmpeg, reference, left_audio)
        candidate_channels = audio_channel_samples(ffmpeg, candidate, right_audio)
        channel_reports = []
        for channel_index, (reference_channel, candidate_channel) in enumerate(zip(reference_channels, candidate_channels)):
            overlap = min(len(reference_channel), len(candidate_channel))
            squared = sum((a - b) ** 2 for a, b in zip(reference_channel, candidate_channel))
            channel_reports.append({"channel": channel_index, "referenceSamples": len(reference_channel),
                                    "candidateSamples": len(candidate_channel),
                                    "overlapRmseFullScale": math.sqrt(squared / overlap) / 32768})
        audio["channelLayout"] = {"referenceChannels": len(reference_channels),
                                  "candidateChannels": len(candidate_channels),
                                  "channelsCompared": len(channel_reports),
                                  "perChannel": channel_reports,
                                  "allChannelCountsMatch": len(reference_channels) == len(candidate_channels) and
                                  all(row["referenceSamples"] == row["candidateSamples"] for row in channel_reports)}
    if sha256_file(reference) != expected_observed["sha256"] or sha256_file(candidate) != actual_observed["sha256"]:
        raise ValueError("Comparison input changed during measurement")
    return {"version": 1, "observed": {"reference": expected_observed, "candidate": actual_observed},
            "video": {"signatureRaster": [12, 8], "rate": str(rate), "referenceFrames": len(original),
                      "candidateFrames": len(rendered), "overlapMeanRgbError": sum(errors) / len(errors),
                      "overlapMaxRgbError": max(errors), "frameRgbErrors": errors,
                      "worstFrames": [{"frame": index, "timeSeconds": float(index / rate), "rgbError": errors[index]}
                                      for index in worst]},
            "audio": audio, "limitations": ["Fixed timeline alignment; offsets increase error and are not automatically repaired.",
                                             "Metrics cover first video and first audio stream, including mono and discrete channel-index comparisons at 8 kHz; channel remapping and other streams require independent review.",
                                            "Overlap metrics exclude missing/extra tails; compare frame and sample counts separately."]}


def native_audio_plan(document, source_count, timeline_duration):
    """Validate explicit source-based audio edits independently of inferred video cuts."""
    if (not isinstance(document, dict) or set(document) - {"version", "clips", "sources"} or
            not {"version", "clips"} <= set(document) or document["version"] != 1):
        raise ValueError("Audio plan requires version 1 and clips")
    sources = document.get("sources", [])
    if not isinstance(sources, list) or len(sources) > MAX_SOURCES or any(
        not isinstance(source, dict) or set(source) != {"path"} or
        not isinstance(source["path"], str) or not source["path"].strip() for source in sources
    ):
        raise ValueError("Audio sources must be a bounded array of nonempty file paths")
    if not isinstance(document["clips"], list) or len(document["clips"]) > MAX_SEGMENTS:
        raise ValueError("Audio plan clips must be a bounded array")
    clips = []
    for clip in document["clips"]:
        if not isinstance(clip, dict) or set(clip) - {"source", "sourceStartSeconds", "timelineStartSeconds", "durationSeconds", "gainDb"}:
            raise ValueError("Audio clip contains unsupported fields")
        source = clip.get("source")
        if type(source) is not int or not 0 <= source < source_count:
            raise ValueError("Audio clip source is outside the cut source list")
        for field in ("sourceStartSeconds", "timelineStartSeconds", "durationSeconds"):
            if type(clip.get(field)) not in (int, float) or not math.isfinite(clip[field]):
                raise ValueError(f"Audio clip {field} must be finite")
        if min(clip["sourceStartSeconds"], clip["timelineStartSeconds"]) < 0 or clip["durationSeconds"] <= 0:
            raise ValueError("Audio clip ranges must be positive and nonnegative")
        if clip["timelineStartSeconds"] + clip["durationSeconds"] > timeline_duration + 1e-7:
            raise ValueError("Audio clip exceeds the composition duration")
        gain = clip.get("gainDb", [0, 0])
        if not isinstance(gain, list) or len(gain) != 2 or any(
            type(value) not in (int, float) or not math.isfinite(value) or not -192 <= value <= 12 for value in gain
        ):
            raise ValueError("Audio clip gainDb must contain two values within [-192, 12]")
        clips.append({**clip, "gainDb": gain})
    return clips


def resolve_audio_sources(document, spec_path):
    """Resolve additional audio assets relative to the cut specification."""
    sources = document.get("sources", [])
    resolved = []
    for source in sources:
        raw = Path(source["path"])
        path = raw if raw.is_absolute() else spec_path.resolve().parent / raw
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"Audio source must be a regular local file: {path}")
        resolved.append(path.resolve(strict=True))
    return resolved


def native_cut(job, spec_path, reference, ffmpeg, ffprobe, output_template, extension, timeout, audio_plan=None):
    """Create a new job-owned AEP, render, reopen and independently compare."""
    job = job.resolve(strict=True)
    state_path = checked_directory(job / "plans") / "init_state.json"
    if state_path.is_symlink() or not state_path.is_file():
        raise ValueError("An initialized local job is required")
    state = json.loads(state_path.read_text(encoding="utf-8"))
    policy = state.get("editor_priority")
    if policy not in {"adobe-only", "crafting-first"}:
        raise ValueError("An initialized job with a supported editor policy is required")
    if not ffmpeg or not ffprobe:
        raise ValueError("FFmpeg and FFprobe are required")
    executable = find_adobe_tool("afterfx")
    if not executable:
        raise ValueError("No installed After Effects executable was discovered")
    reference, info = local_media(ffprobe, reference)
    reference_hash = sha256_file(reference)
    video = first_stream(info, "video")
    rate = Fraction((video or {}).get("avg_frame_rate") or "0")
    if not 1 <= rate <= 99 or Fraction(video.get("r_frame_rate") or "0") != rate:
        raise ValueError("After Effects cut requires a matching nominal reference rate from 1 to 99 fps")
    spec = load_edit_spec(spec_path)
    if spec["transition"]:
        raise ValueError("This native cut builder accepts straight cuts only")
    sources = resolve_sources(spec, spec_path)
    timeline_duration = float(sum(row["endFrame"] - row["startFrame"] for row in spec["segments"]) / rate)
    audio_clips = None
    if audio_plan is not None:
        additional_sources = audio_plan.get("sources", []) if isinstance(audio_plan, dict) else []
        additional_count = len(additional_sources) if isinstance(additional_sources, list) else 0
        audio_clips = native_audio_plan(audio_plan, len(sources) + additional_count, timeline_duration)
    resolved_audio = resolve_audio_sources(audio_plan, spec_path) if audio_plan is not None else []
    combined_sources = sources + resolved_audio
    last_frame = defaultdict(int)
    for row in spec["segments"]:
        last_frame[row["source"]] = max(last_frame[row["source"]], row["endFrame"])
    if audio_clips:
        for clip in audio_clips:
            if clip["source"] < len(sources):
                last_frame.setdefault(clip["source"], 0)
    source_rows = {}
    for index in sorted(last_frame):
        path, source_info = local_media(ffprobe, sources[index])
        source_video = first_stream(source_info, "video")
        digest = sha256_file(path)
        if path.samefile(reference) or digest == reference_hash:
            raise ValueError("The reference itself cannot be used as footage")
        if not source_video or any(Fraction(source_video.get(key) or "0") != rate for key in
                                   ("avg_frame_rate", "r_frame_rate")):
            raise ValueError(f"Source frame rate differs from the native composition: {path}")
        if Fraction(source_video.get("start_time") or "0") != 0:
            raise ValueError(f"Source video must start at zero for frame-indexed import: {path}")
        if ((source_video["width"], source_video["height"]) != (video["width"], video["height"]) or
                source_video.get("sample_aspect_ratio") not in {None, "N/A", "1:1"} or
                any(row.get("rotation") for row in source_video.get("side_data_list", []))):
            raise ValueError(f"Source requires framing or pixel aspect conform: {path}")
        if len(signature_frames(ffmpeg, path, source_video, rate)) < last_frame[index]:
            raise ValueError(f"Source range exceeds decoded footage: {path}")
        source_rows[index] = (path, digest, bool(first_stream(source_info, "audio")))
    for source in sorted({clip["source"] for clip in audio_clips or [] if clip["source"] >= len(sources)}):
        path = combined_sources[source]
        digest = sha256_file(path)
        if path.samefile(reference) or digest == reference_hash:
            raise ValueError("The reference itself cannot be used as source audio")
        source_rows[source] = (path, digest, True)
    for source in sorted({clip["source"] for clip in audio_clips or []}):
        path, _, _ = source_rows[source]
        _, source_info = local_media(ffprobe, path)
        audio = first_stream(source_info, "audio")
        duration = len(audio_samples(ffmpeg, path, audio)) / AUDIO_RATE if audio else 0
        required_end = max(clip["sourceStartSeconds"] + clip["durationSeconds"]
                           for clip in audio_clips if clip["source"] == source)
        if not audio or required_end > duration:
            raise ValueError(f"Audio range exceeds available source audio: {path}")
    if (video.get("sample_aspect_ratio") not in {None, "N/A", "1:1"} or
            any(row.get("rotation") for row in video.get("side_data_list", []))):
        raise ValueError("Native cut requires an unrotated square-pixel reference")

    projects = checked_directory(job / "projects", create=True)
    work = Path(tempfile.mkdtemp(prefix="reference-ae-", dir=projects))
    project, render = work / "reconstruction.aep", work / f"render{extension}"
    receipt_path = work / "production-evidence.json"
    receipt = {"ok": False, "status": "EXECUTING", "workspace": str(work), "editorPolicy": policy,
               "creativeReview": "NOT_RUN", "comparison": "NOT_RUN"}
    write_json(receipt_path, receipt)

    def execute(stage, actions):
        plan = {"jobRoot": str(work), "undoGroup": "Reference reconstruction", "actions": actions}
        result, jsx = work / f"{stage}.json", work / f"{stage}.jsx"
        jsx.write_text(compile_jsx(plan, result), encoding="utf-8")
        response = dispatch(executable, jsx, result, timeout)
        write_json(work / f"{stage}.receipt.json", response)
        if not response["ok"]:
            receipt["status"] = response.get("outcome", "UNKNOWN_OUTCOME")
            raise RuntimeError(f"{stage}: {response.get('error')}")
        return response["actions"]

    def seconds(frames):
        return float(frames / rate)

    try:
        comp = "Reference reconstruction"
        timeline_end = sum(row["endFrame"] - row["startFrame"] for row in spec["segments"])
        actions = [{"op": "newProject"}, {"op": "saveAs", "path": str(project)},
                   {"op": "setProjectColor", "workingSpace": "", "bitsPerChannel": 8,
                    "linearizeWorkingSpace": False, "linearBlending": False},
                   {"op": "createComp", "name": comp, "width": video["width"], "height": video["height"],
                    "fps": float(rate), "duration": seconds(timeline_end)}]
        packaged = {}
        for index, (path, digest, has_audio) in source_rows.items():
            name = f"Source {index + 1}"
            copy = work / f"source-{index + 1}{path.suffix.lower()}"
            shutil.copyfile(path, copy)
            if sha256_file(copy) != digest:
                raise ValueError(f"Source changed before packaging: {path}")
            packaged[index] = copy
            actions.append({"op": "importFile", "path": str(copy), "name": name})
        elapsed, expected = 0, []
        for index, row in enumerate(spec["segments"], 1):
            source, start, end = row["source"], row["startFrame"], row["endFrame"]
            name = f"Shot {index:03d}"
            timing = {"startTime": seconds(elapsed - start), "inPoint": seconds(elapsed),
                      "outPoint": seconds(elapsed + end - start)}
            has_audio = source_rows[source][2] and audio_clips is None
            actions.extend([{"op": "addFootageLayer", "comp": comp, "name": name, "item": f"Source {source + 1}"},
                            {"op": "setLayerTiming", "comp": comp, "name": name, **timing},
                            {"op": "setLayerSwitches", "comp": comp, "name": name, "audioEnabled": has_audio}])
            expected.append({"name": name, "sourcePath": packaged[source], "audioEnabled": has_audio, **timing})
            elapsed += end - start
        for index, clip in enumerate(audio_clips or [], 1):
            name = f"Audio {index:03d}"
            source = clip["source"]
            timing = {"startTime": clip["timelineStartSeconds"] - clip["sourceStartSeconds"],
                      "inPoint": clip["timelineStartSeconds"],
                      "outPoint": clip["timelineStartSeconds"] + clip["durationSeconds"]}
            actions.extend([
                {"op": "addFootageLayer", "comp": comp, "name": name, "item": f"Source {source + 1}"},
                {"op": "setLayerTiming", "comp": comp, "name": name, **timing},
                {"op": "setLayerSwitches", "comp": comp, "name": name, "audioEnabled": True, "videoEnabled": False},
                {"op": "setProperty", "comp": comp, "name": name,
                 "path": ["ADBE Audio Group", "ADBE Audio Levels"], "value": list(reversed(clip["gainDb"]))},
            ])
            expected.append({"name": name, "sourcePath": packaged[source], "audioEnabled": True,
                             "videoEnabled": False, "gainDb": clip["gainDb"], **timing})
        if audio_clips is not None:
            write_json(work / "audio-plan.json", {"version": 1, "clips": audio_clips,
                       "sources": [{"path": str(path)} for path in resolved_audio]})
        write_json(work / "edit-spec.json", spec)
        write_json(work / "source-evidence.json", {"referenceSha256": reference_hash, "sources": [
            {"original": str(path), "packaged": str(packaged[index]), "sha256": digest,
             "audioAvailable": has_audio}
            for index, (path, digest, has_audio) in source_rows.items()]})
        inspection = {"op": "inspectComp", "comp": comp}

        def verify(snapshot):
            layers = snapshot["layers"]
            if ((snapshot["width"], snapshot["height"]) != (video["width"], video["height"]) or
                    abs(snapshot["frameDuration"] - seconds(1)) > 1e-7 or
                    abs(snapshot["duration"] - seconds(timeline_end)) >= seconds(0.25) or
                    len(layers) != len(expected)):
                raise ValueError("Native composition raster, timing or layer count differs from the requested cut")
            for layer, target in zip(layers, reversed(expected)):
                gain = target.get("gainDb")
                actual_gain = layer.get("audioGainDb")
                gain_matches = gain is None or (isinstance(actual_gain, list) and len(actual_gain) == 2 and
                                                all(abs(a - b) <= 1e-5 for a, b in zip(gain, actual_gain)))
                if (layer["name"] != target["name"] or not layer.get("sourcePath") or
                        Path(layer["sourcePath"]).resolve() != target["sourcePath"] or
                        layer["enabled"] != target.get("videoEnabled", True) or
                        layer.get("audioEnabled") != target["audioEnabled"] or
                        not gain_matches or
                        any(abs(layer[key] - target[key]) >= seconds(0.25) for key in ("startTime", "inPoint", "outPoint"))):
                    raise ValueError(f"Native layer timing or source mismatch: {target['name']}")

        prepared = execute("build", [*actions, {"op": "save"}, inspection])[-1]["composition"]
        verify(prepared)
        execute("render", [{"op": "queueRender", "comp": comp, "outputPath": str(render),
                            "outputModuleTemplate": output_template}, {"op": "renderQueueRender"},
                           {"op": "save"}, {"op": "closeProject"}])
        reopened = execute("reopen", [{"op": "openProject", "path": str(project)}, inspection,
                                      {"op": "closeProject"}])[1]["composition"]
        verify(reopened)
        if prepared != reopened:
            raise ValueError("Native composition readback changed after reopening")
        metrics = compare(ffmpeg, ffprobe, reference, render)
        if metrics["observed"]["reference"]["sha256"] != reference_hash:
            raise ValueError("Reference changed during production")
        write_json(work / "comparison.json", metrics)
        rendered = metrics["observed"]["candidate"]
        rendered_video = next(stream for stream in rendered["streams"] if stream["index"] == rendered["videoStream"])
        if (metrics["video"]["candidateFrames"] != timeline_end or
                (rendered["width"], rendered["height"]) != (video["width"], video["height"]) or
                Fraction(rendered_video.get("avg_frame_rate") or "0") != rate or
                (metrics["audio"]["referencePresent"] and not metrics["audio"]["candidatePresent"])):
            raise ValueError("Render frame count, raster, rate or audio presence differs; see comparison.json")
        receipt.update(ok=True, status="NATIVE_CUT_VERIFIED", comparison="MEASURED", project=str(project),
                       projectSha256=sha256_file(project), render=str(render),
                       renderSha256=metrics["observed"]["candidate"]["sha256"])
    except (OSError, ValueError, RuntimeError, ArithmeticError, subprocess.SubprocessError) as exc:
        if receipt["status"] == "EXECUTING":
            receipt["status"] = "FAILED"
        receipt["error"] = str(exc)
    write_json(receipt_path, receipt)
    return receipt


def publish_new(path, report):
    """Publish complete evidence atomically without replacing a concurrent writer."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".reference-", dir=path.parent) as directory:
        complete = Path(directory) / "evidence.json"
        write_json(complete, report)
        os.link(complete, path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ffmpeg", default=shutil.which("ffmpeg"))
    parser.add_argument("--ffprobe", default=shutil.which("ffprobe"))
    commands = parser.add_subparsers(dest="command", required=True)
    analysis = commands.add_parser("analyze")
    analysis.add_argument("reference", type=Path)
    analysis.add_argument("--source", type=Path, action="append", default=[])
    analysis.add_argument("--cut-spec", type=Path)
    analysis.add_argument("--cut-threshold", type=float, default=42)
    analysis.add_argument("--match-threshold", type=float, default=10)
    comparison = commands.add_parser("compare")
    comparison.add_argument("reference", type=Path)
    comparison.add_argument("candidate", type=Path)
    native = commands.add_parser("render-ae")
    native.add_argument("reference", type=Path)
    native.add_argument("--job-root", type=Path, required=True)
    native.add_argument("--cut-spec", type=Path, required=True)
    native.add_argument("--output-template", required=True)
    native.add_argument("--extension", choices=(".avi", ".mov", ".mp4"), required=True)
    native.add_argument("--timeout", type=float, default=600)
    native.add_argument("--audio-plan", type=Path, help="Explicit source audio ranges, timeline positions and stereo dB gains")
    for command in (analysis, comparison):
        command.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.command == "render-ae":
            if not math.isfinite(args.timeout) or not 0 < args.timeout <= 3600:
                raise ValueError("After Effects timeout must be within (0,3600] seconds")
            restore_job_media_path(args.job_root / "analysis/environment.json")
            receipt = native_cut(args.job_root, args.cut_spec, args.reference, args.ffmpeg or shutil.which("ffmpeg"),
                                 args.ffprobe or shutil.which("ffprobe"), args.output_template, args.extension, args.timeout,
                                 json.loads(args.audio_plan.read_text(encoding="utf-8")) if args.audio_plan else None)
            print(json.dumps(receipt, ensure_ascii=False))
            return 0 if receipt["ok"] else 2
        if not args.ffmpeg or not args.ffprobe:
            raise ValueError("FFmpeg and FFprobe are required")
        outputs = [args.out] + ([args.cut_spec] if args.command == "analyze" and args.cut_spec else [])
        if len({path.resolve() for path in outputs}) != len(outputs) or any(path.exists() or path.is_symlink() for path in outputs):
            raise ValueError("Use separate, new output paths")
        if args.command == "analyze":
            if not 0 < args.cut_threshold <= 255 or not 0 < args.match_threshold <= 16:
                raise ValueError("Cut threshold must be in (0,255] and match threshold in (0,16]")
            report = analyze(args.ffmpeg, args.ffprobe, args.reference, args.source, args.cut_threshold, args.match_threshold)
            publish_new(args.out, report)
            if args.cut_spec:
                publish_new(args.cut_spec, cut_spec(report))
        else:
            report = compare(args.ffmpeg, args.ffprobe, args.reference, args.candidate)
            publish_new(args.out, report)
    except (OSError, ValueError, ArithmeticError, subprocess.SubprocessError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 2
    print(json.dumps({"ok": True, "report": str(args.out)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
