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
from aerender_project import render_project
from ame_rpc import run as run_ame
from managed_release import sha256_file
from media_evidence import (LOCAL_INPUT, MAX_DECODED_FRAMES as MAX_FRAMES, decoded_frame_count, first_stream,
                            probe_media, stream_map, write_json)
from platform_support import find_adobe_tool
from produce_multicut import MAX_SEGMENTS, MAX_SOURCES, load_edit_spec, normalize_spec, produce as produce_filmcraft, resolve_sources
from produce_single_camera import checked_directory
from reference_grade import fit_shots, native_levels
from reference_audio import infer_stem_mix
from reference_delivery import deliver, load_brief
from reference_retime import match_retime
from semantic_footage import semantic_matches
from separate_audio import separate_audio
from toolchain import restore_job_media_path
from verify_delivery import contained, read_object


SIGNATURE_WIDTH, SIGNATURE_HEIGHT = 12, 8
SIGNATURE_STRIDE = SIGNATURE_WIDTH * 3
SIGNATURE_SIZE = SIGNATURE_STRIDE * SIGNATURE_HEIGHT
MAX_AUDIO_SAMPLES = 14_400_000
AUDIO_RATE = 8000
BIN_WIDTH = 16
MAX_CANDIDATES = 4096
MAX_SEARCH_COMPARISONS = 250_000
MIN_RECOVERED_SHOT_FRAMES = 4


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
        "-an", "-vf", f"fps={rate}:start_time=0,scale={SIGNATURE_WIDTH}:{SIGNATURE_HEIGHT}:flags=area,format=rgb24",
        "-frames:v", str(MAX_FRAMES + 1), "-threads", "1", "-f", "rawvideo",
    ])
    frames, remainder = divmod(len(raw), SIGNATURE_SIZE)
    if not 0 < frames <= MAX_FRAMES or remainder:
        raise ValueError(f"Invalid or over-limit video frame count in {path}")
    view = memoryview(raw)
    return [view[i:i + SIGNATURE_SIZE] for i in range(0, len(view), SIGNATURE_SIZE)]


def distance(left, right):
    return sum(abs(a - b) for a, b in zip(left, right)) / len(left)


def mirrored(frame):
    return b"".join(frame[row + column:row + column + 3]
                    for row in range(0, SIGNATURE_SIZE, SIGNATURE_STRIDE)
                    for column in range(SIGNATURE_STRIDE - 3, -1, -3))


def flip_shots(reference, candidate, durations):
    if len(reference) != len(candidate) or sum(durations) != len(reference):
        return []
    start, flips = 0, []
    for index, duration in enumerate(durations, 1):
        if duration >= 8:
            errors = [(distance(reference[i], candidate[i]), distance(reference[i], mirrored(candidate[i])))
                      for i in range(start, start + duration, max(1, duration // 24))]
            if all(after <= before * 0.65 and before - after >= 8 for before, after in errors):
                flips.append(index)
        start += duration
    return flips


def color_bin(frame):
    pixels = len(frame) // 3
    return tuple(sum(frame[channel::3]) // (pixels * BIN_WIDTH) for channel in range(3))


def candidate_frames(frame, indexed, limit):
    center = color_bin(frame)
    radius = min(15, int(3 * limit // BIN_WIDTH) + 1)
    nearby = product(*(range(max(0, value - radius), min(15, value + radius) + 1) for value in center))
    for key in nearby:
        # Mean absolute RGB error bounds the error between the channel means.
        # Adjacent bins can touch, so their separation contributes zero.
        minimum = BIN_WIDTH * sum(max(0, abs(wanted - actual) - 1)
                                  for wanted, actual in zip(center, key))
        if minimum <= 3 * limit:
            yield from indexed.get(key, ())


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
    candidates = []
    offsets = set([0, anchor, len(shot) - 1, len(shot) // 4, len(shot) * 3 // 4])
    for ordinal, source_id, frames in candidate_frames(shot[anchor], indexed, limit):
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


def anchored_boundaries(shot, indexed, limit, remaining, *, reverse):
    """Find maximal contiguous source matches anchored at one end of the span."""
    direction = -1 if reverse else 1
    anchor = len(shot) - 1 if reverse else 0
    boundaries = defaultdict(set)
    for ordinal, source, frames in candidate_frames(shot[anchor], indexed, limit):
        available = ordinal + 1 if reverse else len(frames) - ordinal
        if available < MIN_RECOVERED_SHOT_FRAMES:
            continue
        length = 0
        for offset in range(min(available, len(shot))):
            if remaining[0] == 0:
                return None
            remaining[0] -= 1
            if distance(shot[anchor + direction * offset], frames[ordinal + direction * offset]) > limit:
                break
            length += 1
        boundary = len(shot) - length if reverse else length
        if MIN_RECOVERED_SHOT_FRAMES <= boundary <= len(shot) - MIN_RECOVERED_SHOT_FRAMES:
            boundaries[boundary].add((source, ordinal))
    return boundaries


def recover_cut(shot, indexed, limit, remaining):
    """Recover one low-contrast cut when both source trajectories support the same frame."""
    if len(shot) < 2 * MIN_RECOVERED_SHOT_FRAMES:
        return None, "NO_MATCH"
    left = anchored_boundaries(shot, indexed, limit, remaining, reverse=False)
    if left is None:
        return None, "SEARCH_LIMIT"
    if not left:
        return None, "NO_MATCH"
    right = anchored_boundaries(shot, indexed, limit, remaining, reverse=True)
    if right is None:
        return None, "SEARCH_LIMIT"
    recovered = None
    for boundary in sorted(left.keys() & right.keys()):
        before = match_span(shot[:boundary], indexed, limit, remaining)
        after = match_span(shot[boundary:], indexed, limit, remaining)
        states = {before["state"], after["state"]}
        if "SEARCH_LIMIT" in states:
            return None, "SEARCH_LIMIT"
        if "NO_MATCH" in states:
            continue
        if "AMBIGUOUS" in states:
            return None, "AMBIGUOUS"
        if ((before["source"], before["startFrame"]) not in left[boundary] or
                (after["source"], after["endFrame"] - 1) not in right[boundary]):
            continue
        if recovered is not None:
            return None, "AMBIGUOUS"
        recovered = boundary, before, after
    return recovered, "MATCHED" if recovered else "NO_MATCH"


def match_shots(frames, indexed, cut_threshold, match_threshold, budget):
    # Spend the shared budget on the normal pass first. Recovery cannot hide a
    # later coarse shot that the normal pass could already explain.
    coarse = [
        (start, end, delta, match_span(frames[start:end], indexed, match_threshold, budget))
        for start, end, delta in shot_spans(frames, cut_threshold)
    ]
    for start, end, delta, match in coarse:
        if match["state"] == "NO_MATCH":
            recovered, state = recover_cut(frames[start:end], indexed, match_threshold, budget)
            if recovered:
                offset, before, after = recovered
                boundary = start + offset
                boundary_delta = distance(frames[boundary - 1], frames[boundary])
                yield start, boundary, boundary_delta, before, "sourceEvidence"
                yield boundary, end, delta, after, None
                continue
            match = {"state": state}
        yield start, end, delta, match, None


def observation(path, info):
    video = first_stream(info, "video") or {}
    streams = [{key: value for key, value in stream.items() if key in {
        "index", "codec_type", "codec_name", "pix_fmt", "bits_per_raw_sample", "width", "height", "avg_frame_rate", "r_frame_rate",
        "time_base", "start_time", "duration", "sample_rate", "channels", "channel_layout",
        "color_space", "color_primaries", "color_transfer", "color_range", "sample_aspect_ratio",
        "field_order", "side_data_list",
    }} for stream in info["streams"]]
    return {"path": str(path), "sha256": sha256_file(path), "videoStream": video.get("index"), "width": video.get("width"),
            "height": video.get("height"), "streams": streams}


def analyze(ffmpeg, ffprobe, reference, sources, cut_threshold=42, match_threshold=10, *, semantic=None, retime=False):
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
    source_counts = []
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
        source_counts.append(len(source_frames))
        for ordinal, frame in enumerate(source_frames):
            indexed[color_bin(frame)].append((ordinal, source_id, source_frames))
    budget = [MAX_SEARCH_COMPARISONS]
    shots = []
    for start, end, delta, match, boundary_method in match_shots(
            frames, indexed, cut_threshold, match_threshold, budget):
        shot = {"startFrame": start, "endFrame": end, "boundaryRgbDelta": delta, "sourceMatch": match}
        if boundary_method:
            shot["boundaryMethod"] = boundary_method
        if retime and match["state"] == "NO_MATCH":
            shot["retimeMatch"] = match_retime(frames[start:end], indexed, candidate_frames, distance,
                                              match_threshold, budget)
        if match["state"] != "MATCHED" and shot.get("retimeMatch", {}).get("state") != "RETIMED":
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
    report = {"version": 1, "observed": {"reference": observed, "sources": source_details},
            "analysisGrid": {"rate": str(rate), "frames": len(frames), "sampling": "constant_rate_from_video_time_zero"},
            "inferred": {"shots": shots, "cutThresholdRgb": cut_threshold, "matchThresholdRgb": match_threshold},
            "limitations": ["The direct pass uses hard-cut candidates and contiguous 1x source matches; flashes and similar cuts can be misclassified.",
                            "Source evidence can recover one missed cut per unmatched coarse span with at least four frames on each side.",
                            "Lens, framing transforms, transitions, graphics, color grades, VFX, audio edits and native effect settings require independent inspection.",
                            "Variable-rate input is analyzed on the reported average-rate grid; inferred source offsets are not original packet timestamps."]}
    if semantic is not None:
        unmatched = [shot for shot in shots if shot.get("retimeMatch", {}).get("state") != "RETIMED"]
        report["inferred"]["semanticSearch"] = semantic_matches(
            decode, ffmpeg, observed, len(frames), list(zip(source_details, source_counts)), unmatched, rate, semantic)
        report["limitations"].append(
            "Semantic matches propose alternate 1x footage on a sampled grid. Cosine similarity does not certify "
            "an identical take, exact action timing, camera geometry or final fidelity."
        )
    return report


def cut_spec(report, *, allow_semantic=False):
    return reconstruction_plan(report, allow_semantic=allow_semantic)[0]


def reconstruction_plan(report, *, allow_semantic=False, allow_retime=False):
    shots = report["inferred"]["shots"]
    matches = []
    for shot in shots:
        direct = shot["sourceMatch"]
        alternative = shot.get("semanticMatch", {})
        retimed = shot.get("retimeMatch", {})
        if direct["state"] == "MATCHED":
            matches.append(direct)
        elif allow_retime and direct["state"] == "NO_MATCH" and retimed.get("state") == "RETIMED":
            matches.append(retimed)
        elif allow_semantic and direct["state"] == "NO_MATCH" and alternative.get("state") == "SUBSTITUTE":
            matches.append(alternative)
    if len(shots) > MAX_SEGMENTS or len(matches) != len(shots):
        raise ValueError("A complete editable cut requires an unambiguous source for every shot within the segment limit")
    rate = Fraction(report["analysisGrid"]["rate"])
    selected = sorted({match["source"] for match in matches})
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
    for match in matches:
        segments.append({"source": source_indices[match["source"]], "startFrame": match["startFrame"],
                         "endFrame": match["endFrame"]})
    edit = normalize_spec({"version": 1, "name": "Reference reconstruction",
                           "sources": sources, "segments": segments})
    return edit, {index: match["sourceFrames"] for index, match in enumerate(matches, 1)
                  if match["state"] == "RETIMED"}


def shot_durations(spec, retimes):
    return [len(retimes[index]) if index in retimes else row["endFrame"] - row["startFrame"]
            for index, row in enumerate(spec["segments"], 1)]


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


def render_linked_project(project, destination, preset, work, duration, timeout, receipt):
    pinned = work / "dynamic-link-master.epr"
    digest = sha256_file(preset)
    shutil.copyfile(preset, pinned)
    if sha256_file(pinned) != digest:
        raise ValueError("Dynamic Link preset changed while being packaged")
    receipt["dynamicLinkPresetSha256"] = digest
    inspected = run_ame({"operation": "inspect", "project": str(project)}, work, timeout)
    receipt["dynamicLinkDiscovery"] = inspected
    items = inspected.get("dynamicLinkItems")
    if not inspected["ok"] or inspected.get("sessionClosed") is not True:
        raise RuntimeError("AME did not confirm discovery and closure of the standalone session")
    if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], str) or not items[0]:
        raise ValueError("Dynamic Link must expose exactly one composition from the generated AEP")
    encoded = run_ame({"operation": "dynamic_link", "exclusiveSession": True, "source": str(project),
                       "itemGuid": items[0], "preset": str(pinned), "output": str(destination),
                       "workArea": {"start": 0, "end": duration}}, work, timeout)
    receipt["nativeRender"] = encoded
    if not encoded["ok"] or encoded.get("sessionClosed") is not True:
        receipt["status"] = encoded.get("state", "UNKNOWN_OUTCOME") if not encoded["ok"] else "UNKNOWN_OUTCOME"
        raise RuntimeError(f"AME Dynamic Link did not confirm a complete render: {encoded.get('error', encoded['state'])}")
    if sha256_file(destination) != encoded.get("outputSha256"):
        raise ValueError("Dynamic Link artifact changed after encode")


def native_cut(job, spec_path, reference, ffmpeg, ffprobe, output_template, extension, timeout, audio_plan=None,
               *, input_hashes=None, bits_per_channel=8, working_space="", grades=None, flips=(), retimes=None,
               render_engine="queue", dynamic_link_preset=None):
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
    aerender = find_adobe_tool("aerender") if render_engine == "aerender-serial" else None
    if render_engine == "aerender-serial" and not aerender:
        raise ValueError("The requested native aerender engine is unavailable")
    if render_engine == "ame-dynamic-link":
        if not dynamic_link_preset or output_template:
            raise ValueError("Dynamic Link requires --dynamic-link-preset in place of --output-template")
        dynamic_link_preset = dynamic_link_preset.resolve(strict=True)
        if not dynamic_link_preset.is_file() or dynamic_link_preset.suffix.casefold() != ".epr":
            raise ValueError("Dynamic Link requires a local Adobe Media Encoder EPR file")
    elif dynamic_link_preset or not output_template:
        raise ValueError("The After Effects render queue requires --output-template")
    reference, info = local_media(ffprobe, reference)
    reference_hash = sha256_file(reference)
    if input_hashes is not None and input_hashes.get(reference) != reference_hash:
        raise ValueError("Reference changed after analysis")
    video = first_stream(info, "video")
    rate = Fraction((video or {}).get("avg_frame_rate") or "0")
    if not 1 <= rate <= 99 or Fraction(video.get("r_frame_rate") or "0") != rate:
        raise ValueError("After Effects cut requires a matching nominal reference rate from 1 to 99 fps")
    spec = load_edit_spec(spec_path)
    if spec["transition"]:
        raise ValueError("This native cut builder accepts straight cuts only")
    sources = resolve_sources(spec, spec_path)
    retimes = retimes or {}
    durations = shot_durations(spec, retimes)
    timeline_end = sum(durations)
    timeline_duration = float(timeline_end / rate)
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
        if input_hashes is not None and input_hashes.get(path) != digest:
            raise ValueError(f"Source changed after analysis: {path}")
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
        if input_hashes is not None and input_hashes.get(path) != digest:
            raise ValueError(f"Audio source changed after analysis: {path}")
        if path.samefile(reference) or digest == reference_hash:
            raise ValueError("The reference itself cannot be used as source audio")
        source_rows[source] = (path, digest, True)
    for source in sorted({clip["source"] for clip in audio_clips or []}):
        path, _, _ = source_rows[source]
        _, source_info = local_media(ffprobe, path)
        audio = first_stream(source_info, "audio")
        duration = len(audio_samples(ffmpeg, path, audio)) / AUDIO_RATE if audio else 0
        if audio and audio.get("codec_name", "").startswith("pcm_") and audio.get("duration_ts"):
            exact_duration = float(Fraction(audio["duration_ts"]) * Fraction(audio["time_base"]))
            if abs(exact_duration - duration) <= 1 / AUDIO_RATE:
                duration = exact_duration
        required_end = max(clip["sourceStartSeconds"] + clip["durationSeconds"]
                           for clip in audio_clips if clip["source"] == source)
        if not audio or required_end > duration + 1e-7:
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
        color = {"workingSpace": working_space, "bitsPerChannel": bits_per_channel,
                 "linearizeWorkingSpace": False, "linearBlending": False}
        actions = [{"op": "newProject"}, {"op": "saveAs", "path": str(project)},
                   {"op": "setProjectColor", **color},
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
        elapsed, expected, repair_readbacks, repair_values, remap_values = 0, [], [], [], []
        for index, (row, duration) in enumerate(zip(spec["segments"], durations), 1):
            source, start = row["source"], row["startFrame"]
            name = f"Shot {index:03d}"
            remap = retimes.get(index)
            timing = {"startTime": 0 if remap else seconds(elapsed - start), "inPoint": seconds(elapsed),
                      "outPoint": seconds(elapsed + duration)}
            has_audio = source_rows[source][2] and audio_clips is None
            if remap and has_audio:
                raise ValueError("Retimed footage needs a separate audio plan when the source contains audio")
            actions.append({"op": "addFootageLayer", "comp": comp, "name": name, "item": f"Source {source + 1}"})
            if remap:
                actions.append({"op": "setTimeRemapFrames", "comp": comp, "name": name, "sourceFrames": remap,
                                "inPoint": timing["inPoint"], "outPoint": timing["outPoint"]})
                remap_values.append((name, [(seconds(elapsed + frame), seconds(source_frame))
                                            for frame, source_frame in enumerate(remap)]))
            else:
                actions.append({"op": "setLayerTiming", "comp": comp, "name": name, **timing})
            actions.append({"op": "setLayerSwitches", "comp": comp, "name": name, "audioEnabled": has_audio})
            if index in flips:
                target = {"comp": comp, "name": name, "path": ["ADBE Transform Group", "ADBE Scale"]}
                scale = [-100, 100, 100]
                actions.append({"op": "setProperty", **target, "value": scale})
                repair_readbacks.append({"op": "inspectProperty", **target})
                repair_values.append(scale)
            if grades and index in grades:
                effect, readback = native_levels(comp, name, grades[index])
                actions.extend(effect)
                repair_readbacks.extend(readback)
                repair_values.extend(row["value"] for row in effect[1:])
            expected.append({"name": name, "sourcePath": packaged[source], "audioEnabled": has_audio, **timing})
            elapsed += duration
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
        if retimes:
            write_json(work / "retime-plan.json", {"version": 1, "sourceFramesByShot": retimes})
        source_evidence = work / "source-evidence.json"
        write_json(source_evidence, {"referenceSha256": reference_hash, "sources": [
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

        project_info = {"op": "projectInfo"}
        remap_readbacks = [{"op": "inspectProperty", "comp": comp, "name": name, "path": ["ADBE Time Remapping"]}
                           for name, _ in remap_values]

        def verify_remaps(rows):
            if len(rows) != len(remap_values):
                raise ValueError("Missing native Time Remap property readback")
            for row, (name, values) in zip(rows, remap_values):
                keys = row["property"]["keys"]
                if len(keys) != len(values) or any(
                        abs(key["time"] - time) >= seconds(0.25) or abs(key["value"] - value) >= seconds(0.25)
                        for key, (time, value) in zip(keys, values)):
                    raise ValueError(f"Native Time Remap readback differs from the frame mapping: {name}")

        def verify_repairs(rows):
            if len(rows) != len(repair_values):
                raise ValueError("Missing native repair property readback")
            for row, expected in zip(rows, repair_values):
                actual = row["property"]["value"]
                matches = actual == expected if isinstance(expected, list) else math.isclose(
                    actual, expected, abs_tol=1e-5)
                if not matches:
                    raise ValueError(f"Native {row['property']['matchName']} readback {actual} differs from {expected}")

        readbacks = [*repair_readbacks, *remap_readbacks]
        build_end = [{"op": "closeProject"}] if aerender or dynamic_link_preset else []
        built = execute("build", [*actions, {"op": "save"}, inspection, project_info, *readbacks, *build_end])
        readback_index = len(actions) + 1
        prepared = built[readback_index]["composition"]
        repair_end = readback_index + 2 + len(repair_readbacks)
        verify_repairs(built[readback_index + 2:repair_end])
        verify_remaps(built[repair_end:len(built) - len(build_end)])
        verify(prepared)
        if dynamic_link_preset:
            render_linked_project(project, render, dynamic_link_preset, work, timeline_duration, timeout, receipt)
        elif aerender:
            rendered = render_project(aerender, ffmpeg, ffprobe, project, comp, output_template, extension,
                                      work, timeline_end, rate, (video["width"], video["height"]), timeout, serial=True)
            receipt["nativeRender"] = rendered
            if not rendered["ok"]:
                receipt["status"] = rendered["status"]
                raise RuntimeError(f"aerender: {rendered['error']}")
            render = Path(rendered["render"])
        else:
            render_start = ([{"op": "openProject", "path": str(project)}]
                            if os.environ.get("AAE_AFTERFX_DISPATCH") == "headless" else [])
            execute("render", [*render_start, {"op": "queueRender", "comp": comp, "outputPath": str(render),
                                "outputModuleTemplate": output_template},
                               {"op": "renderQueueRender", "serial": render_engine == "queue-serial"},
                               {"op": "save"}, {"op": "closeProject"}])
        reopened_actions = execute("reopen", [{"op": "openProject", "path": str(project)}, inspection,
                                              project_info, *readbacks, {"op": "closeProject"}])
        reopened = reopened_actions[1]["composition"]
        verify(reopened)
        if prepared != reopened:
            raise ValueError("Native composition readback changed after reopening")
        reopened_color = reopened_actions[2]["color"]
        if not working_space and reopened_color["workingSpace"] == "None":
            reopened_color = {**reopened_color, "workingSpace": ""}
        repair_end = 3 + len(repair_readbacks)
        verify_repairs(reopened_actions[3:repair_end])
        verify_remaps(reopened_actions[repair_end:-1])
        if reopened_color != color or reopened_actions[2]["color"] != built[readback_index + 1]["color"]:
            raise ValueError("Native project color settings differ after reopening")
        metrics = compare(ffmpeg, ffprobe, reference, render)
        if metrics["observed"]["reference"]["sha256"] != reference_hash:
            raise ValueError("Reference changed during production")
        write_json(work / "comparison.json", metrics)
        rendered = metrics["observed"]["candidate"]
        rendered_video = next(stream for stream in rendered["streams"] if stream["index"] == rendered["videoStream"])
        actual_frames = decoded_frame_count(ffprobe, render, rendered_video)
        if (actual_frames != timeline_end or metrics["video"]["candidateFrames"] != timeline_end or
                (rendered["width"], rendered["height"]) != (video["width"], video["height"]) or
                Fraction(rendered_video.get("avg_frame_rate") or "0") != rate or
                (metrics["audio"]["referencePresent"] and not metrics["audio"]["candidatePresent"])):
            raise ValueError("Render frame count, raster, rate or audio presence differs; see comparison.json")
        receipt.update(ok=True, status="NATIVE_CUT_VERIFIED", comparison="MEASURED", project=str(project),
                       projectSha256=sha256_file(project), render=str(render),
                       renderSha256=metrics["observed"]["candidate"]["sha256"], projectColor=reopened_color,
                       decodedVideoFrames=actual_frames, renderedVideoStream=rendered_video,
                       sourceEvidence=str(source_evidence), sourceEvidenceSha256=sha256_file(source_evidence))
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


def timing_repair(metrics, spec, source_details, audio_plan=None):
    """Propose one common shift for source audio when every sampled window agrees."""
    audio = metrics["audio"]
    layout = audio.get("channelLayout", {})
    if not layout or layout["referenceChannels"] != layout["candidateChannels"]:
        return None
    windows = audio.get("alignmentHypotheses", {}).get("windows", [])
    if not windows or any(row["state"] != "LOCAL_BEST" or (row["correlation"] or 0) < 0.95 for row in windows):
        return None
    lags = [row["candidateLagSamples"] for row in windows]
    if max(lags) - min(lags) > 1 or min(abs(lag) for lag in lags) < 2:
        return None
    shift = Fraction(-sorted(lags)[len(lags) // 2], AUDIO_RATE)
    rate = Fraction(metrics["video"]["rate"])
    timeline_end = Fraction(metrics["video"]["referenceFrames"], 1) / rate
    if audio_plan is not None:
        moved = []
        for clip in audio_plan["clips"]:
            shifted_start = Fraction(str(clip["timelineStartSeconds"])) + shift
            duration = Fraction(str(clip["durationSeconds"]))
            start = max(Fraction(0), shifted_start)
            end = min(timeline_end, shifted_start + duration)
            if end <= start:
                return None
            moved.append({**clip, "timelineStartSeconds": float(start),
                          "sourceStartSeconds": float(Fraction(str(clip["sourceStartSeconds"])) +
                                                      start - shifted_start),
                          "durationSeconds": float(end - start)})
        return {"shiftSeconds": float(shift), "supportingWindows": len(windows),
                "audioPlan": {**audio_plan, "clips": moved}}
    elapsed = Fraction(0)
    clips = []
    for row in spec["segments"]:
        duration = Fraction(row["endFrame"] - row["startFrame"], 1) / rate
        shifted_start = elapsed + shift
        start, end = max(Fraction(0), shifted_start), min(timeline_end, shifted_start + duration)
        source = row["source"]
        if end > start and source_details[Path(spec["sources"][source]["path"])]["hasAudio"]:
            clips.append({"source": source, "sourceStartSeconds": float(row["startFrame"] / rate + start - shifted_start),
                          "timelineStartSeconds": float(start), "durationSeconds": float(end - start)})
        elapsed += duration
    if clips:
        return {"shiftSeconds": float(shift), "supportingWindows": len(windows),
                "audioPlan": {"version": 1, "clips": clips}}
    return None


def fidelity_checks(metrics, max_frame_error, max_audio_error):
    video, audio = metrics["video"], metrics["audio"]
    layout = audio.get("channelLayout", {})
    channels = layout.get("perChannel", [])
    # At 8 kHz one sample represents the comparison's timestamp precision.
    audio_structure = (audio["referencePresent"] == audio["candidatePresent"] and
                       (not audio["referencePresent"] or
                        (channels and layout["referenceChannels"] == layout["candidateChannels"] and
                         all(abs(row["referenceSamples"] - row["candidateSamples"]) <= 1 for row in channels))))
    audio_error = max((row["overlapRmseFullScale"] for row in channels), default=None)
    return {"videoPassed": video["referenceFrames"] == video["candidateFrames"] and
                           video["overlapMaxRgbError"] <= max_frame_error,
            "audioPassed": bool(audio_structure and (audio_error is None or audio_error <= max_audio_error)),
            "audioStructurePassed": bool(audio_structure), "worstChannelRmse": audio_error}


def aligned_signatures(args, durations, ref_path, ref, output_path, output):
    rate = Fraction(ref["avg_frame_rate"])
    return (signature_frames(args.ffmpeg, ref_path, ref, rate),
            signature_frames(args.ffmpeg, output_path, output, rate), durations)


def repair_media(args, candidate):
    ref_path, ref_info = local_media(args.ffprobe, args.reference)
    output_path, output_info = local_media(args.ffprobe, candidate)
    return ref_path, first_stream(ref_info, "video"), output_path, first_stream(output_info, "video")


def grade_repair(args, durations, candidate):
    if args.working_space:
        return {}, "REQUIRES_PROJECT_WITHOUT_WORKING_SPACE_CONVERSION"
    ref_path, ref, output_path, output = repair_media(args, candidate)
    color_fields = ("color_transfer", "color_primaries", "color_space")
    tags = tuple(ref.get(key) for key in color_fields)
    if (tags not in {("bt709", "bt709", "bt709"), ("bt709", "smpte170m", "smpte170m")}
            or tags != tuple(output.get(key) for key in color_fields)):
        return {}, "REQUIRES_MATCHING_TAGGED_SDR"
    grades = fit_shots(*aligned_signatures(args, durations, ref_path, ref, output_path, output))
    return grades, "PROPOSED" if grades else "INSUFFICIENT_COLOR_EVIDENCE"


def reconstruct(args):
    """Analyze, build an editable AEP and review bounded native repair attempts."""
    work = Path(tempfile.mkdtemp(prefix="reference-run-", dir=checked_directory(args.job_root / "plans")))
    report = {"ok": False, "status": "ANALYZING", "workspace": str(work), "attempts": [],
              "limits": {"maxFrameRgbError": args.max_frame_rgb_error, "maxAudioRmse": args.max_audio_rmse},
              "creativeReview": "NOT_RUN"}
    evidence = work / "run.json"
    write_json(evidence, report)
    try:
        requested_brief = getattr(args, "delivery_brief", None)
        brief = load_brief(requested_brief) if requested_brief else None
        pq_delivery = brief and brief["qc"].get("colorTransfer") == "smpte2084"
        render_engine = getattr(args, "render_engine", None) or ("queue-serial" if pq_delivery else "queue")
        if pq_delivery and (args.working_space is None or args.bits_per_channel is None):
            args = argparse.Namespace(**vars(args))
            if args.working_space is None:
                args.working_space = "Rec.2100 PQ"
            if args.bits_per_channel is None:
                args.bits_per_channel = 32
        infer_retime = getattr(args, "infer_retime", False)
        analysis = analyze(args.ffmpeg, args.ffprobe, args.reference, args.source,
                           args.cut_threshold, args.match_threshold, semantic=semantic_options(args), retime=infer_retime)
        analysis_path = work / "analysis.json"
        write_json(analysis_path, analysis)
        report["analysis"] = str(analysis_path)
        report["status"] = "CUT_UNRESOLVED"
        spec, retimes = reconstruction_plan(analysis, allow_semantic=getattr(args, "allow_semantic_substitutions", False),
                                            allow_retime=infer_retime)
        spec_path = work / "cut.json"
        write_json(spec_path, spec)
        report["cutSpec"] = str(spec_path)
        durations = shot_durations(spec, retimes)
        if retimes:
            retime_path = work / "retime-plan.json"
            write_json(retime_path, {"version": 1, "sourceFramesByShot": retimes})
            report["retimePlan"] = str(retime_path)
        source_details = {Path(row["path"]): row for row in analysis["observed"]["sources"]}
        identities = {path: row["sha256"] for path, row in source_details.items()}
        reference = analysis["observed"]["reference"]
        identities[Path(reference["path"])] = reference["sha256"]

        def render(audio_plan=None, grades=None, flips=()):
            report["status"] = "RENDERING"
            write_json(evidence, report)
            try:
                receipt = native_cut(args.job_root, spec_path, args.reference, args.ffmpeg, args.ffprobe,
                                     args.output_template, args.extension, args.timeout, audio_plan,
                                     input_hashes=identities, bits_per_channel=args.bits_per_channel or 8,
                                     working_space=args.working_space or "", grades=grades, flips=flips, retimes=retimes,
                                     render_engine=render_engine, dynamic_link_preset=getattr(args, "dynamic_link_preset", None))
            except (OSError, ValueError, ArithmeticError, subprocess.SubprocessError) as exc:
                receipt = {"ok": False, "status": "NATIVE_PREFLIGHT_FAILED", "error": str(exc)}
            attempt = {"native": receipt}
            report["attempts"].append(attempt)
            if not receipt["ok"]:
                return attempt, None
            metrics_path = Path(receipt["workspace"]) / "comparison.json"
            metrics = json.loads(metrics_path.read_text(encoding="utf-8"))
            attempt.update(comparison=str(metrics_path), comparisonSha256=sha256_file(metrics_path),
                           **fidelity_checks(metrics, args.max_frame_rgb_error, args.max_audio_rmse))
            return attempt, metrics

        inferred_mix = None
        separation_checkpoint = getattr(args, "audio_separation_checkpoint", None)
        if getattr(args, "audio_source", None) or separation_checkpoint:
            report["status"] = "ANALYZING_STEMS"
            write_json(evidence, report)
            reference_path, reference_details = local_media(args.ffprobe, args.reference)
            rate = Fraction(first_stream(reference_details, "video")["avg_frame_rate"])
            duration = sum(durations) / rate
            if separation_checkpoint:
                inferred_mix, mix_evidence, stem_hashes = separate_audio(
                    args.ffmpeg, args.ffprobe, reference_path, separation_checkpoint, work,
                    first_source=len(spec["sources"]), timeline_duration=float(duration),
                    max_residual_rmse=args.max_separation_residual_rmse,
                )
            else:
                inferred_mix, mix_evidence, stem_hashes = infer_stem_mix(
                    args.ffmpeg, reference_path, first_stream(reference_details, "audio"), args.audio_source,
                    len(spec["sources"]), duration, AUDIO_RATE, lambda path: local_media(args.ffprobe, path),
                    audio_channel_samples, sha256_file,
                )
            if sha256_file(reference_path) != identities[reference_path]:
                raise ValueError("Reference changed after footage analysis")
            if any(path in identities and identities[path] != digest for path, digest in stem_hashes.items()):
                raise ValueError("A source changed between footage and stem analysis")
            identities.update(stem_hashes)
            write_json(work / "stem-analysis.json", mix_evidence)
            report["stemAnalysis"] = str(work / "stem-analysis.json")
            if inferred_mix is None:
                report["status"] = "AUDIO_UNRESOLVED"
                write_json(evidence, report)
                return report

        baseline, metrics = render(inferred_mix)
        chosen = baseline
        flips = []

        def visual_improvement(after, before):
            if after is None or after["audio"] != before["audio"]:
                return False
            before_errors, after_errors = (row["video"]["frameRgbErrors"] for row in (before, after))
            return (len(after_errors) == len(before_errors) and
                    all(new <= old + 0.5 for old, new in zip(before_errors, after_errors)) and
                    after["video"]["overlapMaxRgbError"] < before["video"]["overlapMaxRgbError"])

        if metrics is not None and not chosen["videoPassed"] and getattr(args, "repair_framing", False):
            media = repair_media(args, chosen["native"]["render"])
            flips = flip_shots(*aligned_signatures(args, durations, *media))
            report["framingCorrection"] = {"status": "PROPOSED" if flips else "INSUFFICIENT_FLIP_EVIDENCE",
                                           "horizontallyFlippedShots": flips}
            if flips:
                framed, after = render(inferred_mix, flips=flips)
                if visual_improvement(after, metrics):
                    chosen, metrics = framed, after
                    report["framingCorrection"]["status"] = "IMPROVED"
                else:
                    flips = []
                    report["framingCorrection"]["status"] = "REJECTED_BY_READBACK" if after else "NATIVE_RETRY_FAILED"

        if metrics is not None and not chosen["videoPassed"] and getattr(args, "repair_grade", False):
            candidate = chosen["native"]["render"]
            grades, status = grade_repair(args, durations, candidate)
            report["gradeCorrection"] = {"status": status, "shotControls": grades}
            if grades:
                graded, after = render(inferred_mix, grades, flips)
                if visual_improvement(after, metrics):
                    chosen, metrics = graded, after
                    report["gradeCorrection"]["status"] = "IMPROVED"
                else:
                    grades = None
                    report["gradeCorrection"]["status"] = "REJECTED_BY_READBACK" if after else "NATIVE_RETRY_FAILED"
        else:
            grades = None
        if metrics is not None and chosen["videoPassed"] and not chosen["audioPassed"]:
            repair = None if retimes else timing_repair(metrics, spec, source_details, inferred_mix)
            if repair is None:
                report["correction"] = {"status": "UNSUPPORTED_WITH_RETIMING" if retimes else "INSUFFICIENT_TIMING_EVIDENCE"}
            else:
                report["correction"] = {"status": "PROPOSED", **repair}
                retry, after = render(repair["audioPlan"], grades, flips)
                if (after is not None and retry["audioStructurePassed"] and retry["videoPassed"] and
                        after["video"]["frameRgbErrors"] == metrics["video"]["frameRgbErrors"] and
                        all(new["overlapRmseFullScale"] <= old["overlapRmseFullScale"]
                            for old, new in zip(metrics["audio"]["channelLayout"]["perChannel"],
                                                after["audio"]["channelLayout"]["perChannel"])) and
                        retry["worstChannelRmse"] < chosen["worstChannelRmse"]):
                    chosen = retry
                    report["correction"]["status"] = "IMPROVED"
                else:
                    report["correction"]["status"] = "REJECTED_BY_READBACK" if after else "NATIVE_RETRY_FAILED"
        if chosen["native"]["ok"]:
            report["selectedAttempt"] = report["attempts"].index(chosen) + 1
            report["ok"] = chosen["videoPassed"] and chosen["audioPassed"]
            report["status"] = "FIDELITY_LIMITS_MET" if report["ok"] else "FIDELITY_LIMITS_UNMET"
            write_json(evidence, report)
            if report["ok"] and brief is not None:
                report = finish_delivery(args, brief, report)
        else:
            report["status"] = chosen["native"]["status"]
    except (OSError, ValueError, RuntimeError, ArithmeticError, subprocess.SubprocessError) as exc:
        report.update(error=str(exc), status="CUT_UNRESOLVED" if report["status"] == "CUT_UNRESOLVED" else "FAILED")
    write_json(evidence, report)
    return report


def finish_delivery(args, brief, reconstruction):
    report = {**reconstruction}
    try:
        result = deliver(args.job_root, brief, reconstruction, args.ffmpeg, args.ffprobe, args.timeout)
    except (OSError, ValueError, ArithmeticError, KeyError, subprocess.SubprocessError) as exc:
        result = {"ok": False, "status": "DELIVERY_UNMET", "error": str(exc)}
    report.update(ok=result["ok"], status=result["status"], delivery=result)
    return report


def reconstruct_filmcraft(args):
    """Use the measured straight-cut plan to build and assess an editable timeline."""
    job = args.job_root.resolve(strict=True)
    plans = checked_directory(job / "plans")
    state = read_object(contained(job, plans / "init_state.json"))
    if state.get("editor_priority") != "crafting-first":
        raise ValueError("FilmCraft reference reconstruction requires crafting-first")
    brief = load_brief(args.delivery_brief) if args.delivery_brief else None
    analysis = analyze(args.ffmpeg, args.ffprobe, args.reference, args.source,
                       args.cut_threshold, args.match_threshold, semantic=semantic_options(args))
    report = {"ok": False, "status": "RECONSTRUCTION_UNRESOLVED", "engine": "filmcraft",
              "analysis": analysis, "creativeReview": "NOT_RUN", "attempts": []}
    try:
        edit = cut_spec(analysis, allow_semantic=args.allow_semantic_substitutions)
        source_data = {row["path"]: row for row in analysis["observed"]["sources"]}
        selected = [source_data[row["path"]] for row in edit["sources"]]
        reference = analysis["observed"]["reference"]
        for item in [reference, *selected]:
            video = next(stream for stream in item["streams"] if stream["index"] == item["videoStream"])
            if (item["width"], item["height"]) != (reference["width"], reference["height"]):
                raise ValueError("FilmCraft reconstruction requires source rasters matching the reference")
            if video.get("color_transfer") in {"smpte2084", "arib-std-b67"}:
                raise ValueError("FilmCraft reference assembly currently delivers SDR ProRes/PCM")
        if brief and (brief["qc"].get("colorTransfer") in {"smpte2084", "arib-std-b67"}
                      or brief["qc"].get("alphaRequired") is True):
            raise ValueError("Select a render path supporting the requested HDR or alpha master")
    except ValueError as exc:
        return {**report, "reason": str(exc)}

    work = Path(tempfile.mkdtemp(prefix="reference-filmcraft-", dir=plans))
    spec_path = work / "edit-spec.json"
    write_json(spec_path, edit)
    attempt = {"engine": "filmcraft", "cutSpec": str(spec_path)}
    report["attempts"].append(attempt)
    cut = produce_filmcraft(job, spec_path, args.timeout, master_format="prores",
                            intermediate_evidence=tuple(args.intermediate_evidence))
    production_evidence = Path(cut["workspace"]) / "production-evidence.json"
    attempt["production"] = str(production_evidence)
    if not cut["ok"]:
        attempt["error"] = cut["error"]
        return report

    # Cross-check the source bytes used to infer frame offsets against those
    # actually copied into the project, then measure the decoded render.
    for row in cut["sources"]:
        if row["sha256"] != source_data[row["original"]]["sha256"]:
            return {**report, "reason": "A selected source changed after reference analysis"}
    if sha256_file(Path(reference["path"])) != reference["sha256"]:
        return {**report, "reason": "Reference changed after analysis"}
    project, render = (Path(cut[key]) for key in ("project", "render"))
    render_digest = next(row["sha256"] for row in cut["artifacts"] if row["path"] == str(render))
    project_digest = next(row["sha256"] for row in cut["artifacts"] if row["path"] == str(project))
    metrics = compare(args.ffmpeg, args.ffprobe, args.reference, render)
    comparison = work / "comparison.json"
    write_json(comparison, metrics)
    attempt.update(comparison=str(comparison), comparisonSha256=sha256_file(comparison),
                   **fidelity_checks(metrics, args.max_frame_rgb_error, args.max_audio_rmse))
    if (sha256_file(render) != render_digest or sha256_file(project) != project_digest
            or sha256_file(Path(reference["path"])) != reference["sha256"]):
        return {**report, "reason": "An input or output changed during reference comparison"}
    attempt["native"] = {
        "status": "NATIVE_CUT_VERIFIED", "engine": "filmcraft", "project": str(project), "render": str(render),
        "projectSha256": project_digest, "renderSha256": render_digest,
        "sourceEvidence": str(production_evidence), "sourceEvidenceSha256": sha256_file(production_evidence),
        "decodedVideoFrames": cut["timeline"]["durationFrames"],
    }
    report["limitations"] = ["The editable FilmCraft recipe assembles contiguous 1x cuts and their linked source audio.",
                             "The delivery candidate uses SDR ProRes HQ and PCM. Creative, grade and multitrack audio repair remain separate."]
    if attempt["videoPassed"] and attempt["audioPassed"]:
        report.update(ok=True, status="FIDELITY_LIMITS_MET", selectedAttempt=1)
        if brief:
            return finish_delivery(args, brief, report)
    return report


def semantic_options(args):
    checkpoint = getattr(args, "semantic_checkpoint", None)
    if checkpoint is None:
        if getattr(args, "allow_semantic_substitutions", False):
            raise ValueError("--allow-semantic-substitutions requires --semantic-checkpoint")
        return None
    if not 0 < args.semantic_min_similarity <= 1 or not 0 < args.semantic_min_margin <= 2:
        raise ValueError("Semantic cosine thresholds must be in (0,1] for similarity and (0,2] for margin")
    return {"checkpoint": checkpoint, "model": args.semantic_model,
            "minimum": args.semantic_min_similarity, "margin": args.semantic_min_margin}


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
    analysis.add_argument("--infer-retime", action="store_true",
                          help="Report corroborated forward frame mappings alongside the straight-cut analysis")
    comparison = commands.add_parser("compare")
    comparison.add_argument("reference", type=Path)
    comparison.add_argument("candidate", type=Path)
    native = commands.add_parser("render-ae")
    native.add_argument("reference", type=Path)
    native.add_argument("--cut-spec", type=Path, required=True)
    native.add_argument("--audio-plan", type=Path, help="Explicit source audio ranges, timeline positions and stereo dB gains")
    loop = commands.add_parser("reconstruct-ae", help="Infer, render, inspect and attempt measured corrections")
    loop.add_argument("reference", type=Path)
    loop.add_argument("--source", type=Path, action="append", required=True)
    audio = loop.add_mutually_exclusive_group()
    audio.add_argument("--audio-source", type=Path, action="append",
                      help="Stereo source stem to align and mix on a separate editable layer; repeat for each stem")
    audio.add_argument("--audio-separation-checkpoint", type=Path,
                       help="Separate the reference mix into editable stems with local HDemucs weights")
    loop.add_argument("--max-separation-residual-rmse", type=float, default=0.03)
    loop.add_argument("--infer-retime", action="store_true",
                      help="Try a corroborated forward frame mapping when no direct shot match qualifies")
    loop.add_argument("--delivery-brief", type=Path, help="Structured Adobe encoder and technical delivery targets")
    loop.add_argument("--repair-grade", action="store_true",
                      help="Try a native per-shot Levels correction on matching tagged SDR material")
    loop.add_argument("--repair-framing", action="store_true",
                      help="Try an editable horizontal flip when ordered visual samples support it")
    loop.add_argument("--cut-threshold", type=float, default=42)
    loop.add_argument("--match-threshold", type=float, default=10)
    loop.add_argument("--max-frame-rgb-error", type=float, required=True)
    loop.add_argument("--max-audio-rmse", type=float, required=True)
    film = commands.add_parser("reconstruct-filmcraft", help="Infer, assemble and compare a FilmCraft straight-cut timeline")
    film.add_argument("reference", type=Path)
    film.add_argument("--source", type=Path, action="append", required=True)
    film.add_argument("--job-root", type=Path, required=True)
    film.add_argument("--timeout", type=float, default=600)
    film.add_argument("--delivery-brief", type=Path)
    film.add_argument("--intermediate-evidence", type=Path, action="append", default=[],
                      help="Verified same-job interchange receipt for an included source")
    film.add_argument("--cut-threshold", type=float, default=42)
    film.add_argument("--match-threshold", type=float, default=10)
    film.add_argument("--max-frame-rgb-error", type=float, required=True)
    film.add_argument("--max-audio-rmse", type=float, required=True)
    resume = commands.add_parser("resume-delivery", help="Deliver an unchanged, previously verified native master")
    resume.add_argument("receipt", type=Path)
    resume.add_argument("--job-root", type=Path, required=True)
    resume.add_argument("--delivery-brief", type=Path, required=True)
    resume.add_argument("--timeout", type=float, default=600)
    for command in (analysis, loop, film):
        command.add_argument("--semantic-checkpoint", type=Path, help="Local OpenCLIP .safetensors weights")
        command.add_argument("--semantic-model", default="ViT-B-32")
        command.add_argument("--semantic-min-similarity", type=float, default=0.82)
        command.add_argument("--semantic-min-margin", type=float, default=0.03)
        command.add_argument("--allow-semantic-substitutions", action="store_true",
                             help="Allow qualified alternate footage in an editable cut")
    for command in (native, loop):
        command.add_argument("--job-root", type=Path, required=True)
        command.add_argument("--output-template")
        command.add_argument("--extension", choices=(".avi", ".mov", ".mp4"), required=True)
        command.add_argument("--timeout", type=float, default=600)
        command.add_argument("--bits-per-channel", type=int, choices=(8, 16, 32))
        command.add_argument("--working-space", help="Exact native AE working color profile name")
        command.add_argument("--render-engine", choices=("queue", "queue-serial", "aerender-serial", "ame-dynamic-link"))
        command.add_argument("--dynamic-link-preset", type=Path, help="Local EPR for ame-dynamic-link")
    for command in (analysis, comparison, loop, film, resume):
        command.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.command in {"render-ae", "reconstruct-ae", "reconstruct-filmcraft", "resume-delivery"}:
            if not math.isfinite(args.timeout) or not 0 < args.timeout <= 3600:
                raise ValueError("Timeout must be within (0,3600] seconds")
            restore_job_media_path(args.job_root / "analysis/environment.json")
            args.ffmpeg, args.ffprobe = args.ffmpeg or shutil.which("ffmpeg"), args.ffprobe or shutil.which("ffprobe")
        if args.command == "render-ae":
            receipt = native_cut(args.job_root, args.cut_spec, args.reference, args.ffmpeg, args.ffprobe,
                                 args.output_template, args.extension, args.timeout,
                                 json.loads(args.audio_plan.read_text(encoding="utf-8")) if args.audio_plan else None,
                                 bits_per_channel=args.bits_per_channel or 8, working_space=args.working_space or "",
                                 render_engine=args.render_engine or "queue", dynamic_link_preset=args.dynamic_link_preset)
            print(json.dumps(receipt, ensure_ascii=False))
            return 0 if receipt["ok"] else 2
        if not args.ffmpeg or not args.ffprobe:
            raise ValueError("FFmpeg and FFprobe are required")
        outputs = [args.out] + ([args.cut_spec] if args.command == "analyze" and args.cut_spec else [])
        if len({path.resolve() for path in outputs}) != len(outputs) or any(path.exists() or path.is_symlink() for path in outputs):
            raise ValueError("Use separate, new output paths")
        if args.command == "resume-delivery":
            report = finish_delivery(args, load_brief(args.delivery_brief),
                                     read_object(contained(args.job_root.resolve(strict=True), args.receipt.absolute())))
            publish_new(args.out, report)
            print(json.dumps({"ok": report["ok"], "status": report["status"], "report": str(args.out)}))
            return 0 if report["ok"] else 2
        if args.command in {"analyze", "reconstruct-ae", "reconstruct-filmcraft"}:
            if not 0 < args.cut_threshold <= 255 or not 0 < args.match_threshold <= 16:
                raise ValueError("Cut threshold must be in (0,255] and match threshold in (0,16]")
        if args.command in {"reconstruct-ae", "reconstruct-filmcraft"}:
            if not 0 <= args.max_frame_rgb_error <= 255 or not 0 <= args.max_audio_rmse <= 2:
                raise ValueError("Fidelity limits must be within [0,255] for RGB and [0,2] for audio")
            report = reconstruct_filmcraft(args) if args.command == "reconstruct-filmcraft" else reconstruct(args)
            publish_new(args.out, report)
            print(json.dumps({"ok": report["ok"], "status": report["status"], "report": str(args.out)}))
            return 0 if report["ok"] else 2
        if args.command == "analyze":
            report = analyze(args.ffmpeg, args.ffprobe, args.reference, args.source,
                             args.cut_threshold, args.match_threshold, semantic=semantic_options(args),
                             retime=args.infer_retime)
            publish_new(args.out, report)
            if args.cut_spec:
                publish_new(args.cut_spec, cut_spec(report, allow_semantic=args.allow_semantic_substitutions))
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
