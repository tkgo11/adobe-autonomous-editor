#!/usr/bin/env python3
"""Build and verify an editable multi-segment FilmCraft cut from a local cut list.

The edit specification selects source frame ranges (start inclusive, end exclusive)
and an optional cross dissolve at every cut. Sources must share one video/audio
format so the sequence settings come from a single conform target. The producer
reopens the editable project, verifies every clip identity and source range, renders
H.264/AAC or ProRes HQ/PCM, and measures the deliverable with the shared QC engine.
"""

from __future__ import annotations

import argparse
from fractions import Fraction
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

from crafting_apps import discover, run_cli
from managed_release import job_machine_state, sha256_file
from media_evidence import first_stream, probe_media, write_json
from prepare_intermediate import verified_handoff
from produce_single_camera import checked_directory, run_qc, source_properties
from toolchain import restore_job_media_path

MAX_SPEC_BYTES = 1024 * 1024
MAX_SOURCES = 32
MAX_SEGMENTS = 256
TRANSITION_TYPES = ("cross_dissolve",)


def _positive_int(value, label, *, minimum=1):
    if type(value) is not int or value < minimum:
        raise ValueError(f"{label} must be an integer of at least {minimum}")
    return value


def _nonempty_text(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be nonempty text")
    return value


def load_edit_spec(spec_path: Path) -> dict:
    """Read and validate a cut-list JSON document from a regular local file."""
    spec_path = Path(spec_path)
    if spec_path.is_symlink() or not spec_path.is_file():
        raise ValueError("Edit specification must be a regular local file")
    with spec_path.open("rb") as handle:
        raw = handle.read(MAX_SPEC_BYTES + 1)
    if len(raw) > MAX_SPEC_BYTES:
        raise ValueError("Edit specification exceeds its size limit")
    try:
        document = json.loads(raw)
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError(f"Edit specification is not valid JSON: {exc}") from exc
    return normalize_spec(document)


def normalize_spec(document) -> dict:
    """Validate the cut-list structure independent of the media files."""
    if not isinstance(document, dict):
        raise ValueError("Edit specification must be a JSON object")
    unknown = set(document) - {"version", "name", "sources", "segments", "transition"}
    if unknown:
        raise ValueError(f"Unknown edit specification fields: {', '.join(sorted(unknown))}")
    if document.get("version") != 1:
        raise ValueError("Edit specification version must be 1")
    name = document.get("name", "multicut")
    _nonempty_text(name, "name")
    sources = document.get("sources")
    if not isinstance(sources, list) or not 1 <= len(sources) <= MAX_SOURCES:
        raise ValueError(f"sources must contain between 1 and {MAX_SOURCES} entries")
    normalized_sources = []
    for index, source in enumerate(sources):
        if not isinstance(source, dict) or set(source) != {"path"}:
            raise ValueError(f"sources[{index}] must be an object with only a path")
        normalized_sources.append({"path": _nonempty_text(source["path"], f"sources[{index}].path")})
    segments = document.get("segments")
    if not isinstance(segments, list) or not 1 <= len(segments) <= MAX_SEGMENTS:
        raise ValueError(f"segments must contain between 1 and {MAX_SEGMENTS} entries")
    normalized_segments = []
    for index, segment in enumerate(segments):
        if not isinstance(segment, dict) or set(segment) != {"source", "startFrame", "endFrame"}:
            raise ValueError(f"segments[{index}] must contain source, startFrame and endFrame only")
        source_index = segment["source"]
        if type(source_index) is not int or not 0 <= source_index < len(normalized_sources):
            raise ValueError(f"segments[{index}].source is outside the declared sources")
        start = _positive_int(segment["startFrame"], f"segments[{index}].startFrame", minimum=0)
        end = _positive_int(segment["endFrame"], f"segments[{index}].endFrame", minimum=1)
        if end <= start:
            raise ValueError(f"segments[{index}].endFrame must follow startFrame")
        normalized_segments.append({"source": source_index, "startFrame": start, "endFrame": end})
    transition = document.get("transition")
    normalized_transition = None
    if transition is not None:
        if not isinstance(transition, dict) or set(transition) != {"type", "frames"}:
            raise ValueError("transition must contain type and frames only")
        if transition["type"] not in TRANSITION_TYPES:
            raise ValueError("transition.type must be cross_dissolve")
        frames = _positive_int(transition["frames"], "transition.frames", minimum=2)
        if frames % 2:
            raise ValueError("transition.frames must be even for a centered cross dissolve")
        if len(normalized_segments) < 2:
            raise ValueError("A transition requires at least two segments")
        for index in range(1, len(normalized_segments)):
            left = normalized_segments[index - 1]
            right = normalized_segments[index]
            limit = min(left["endFrame"] - left["startFrame"], right["endFrame"] - right["startFrame"])
            if frames > limit:
                raise ValueError(
                    f"transition.frames ({frames}) exceeds segment {index - 1}/{index} length ({limit})"
                )
        normalized_transition = {"type": transition["type"], "frames": frames}
    return {"version": 1, "name": name, "sources": normalized_sources,
            "segments": normalized_segments, "transition": normalized_transition}


def resolve_sources(spec: dict, spec_path: Path) -> list[Path]:
    """Resolve each source relative to the specification directory and require regular files."""
    base = Path(spec_path).resolve().parent
    resolved = []
    for index, entry in enumerate(spec["sources"]):
        raw = Path(entry["path"])
        candidate = raw if raw.is_absolute() else base / raw
        if candidate.is_symlink() or not candidate.is_file():
            raise ValueError(f"Source {index} must be a regular local file")
        if candidate.suffix.lower() not in (".mp4", ".mov"):
            raise ValueError(f"Source {index} must use an MP4 or MOV container")
        resolved.append(candidate.resolve(strict=True))
    return resolved


def measure_source(ffprobe: str, filmcraft_probe: dict, media: Path) -> dict:
    """Validate one source against the shared delivery contract and FilmCraft's own probe."""
    width, height, rate, tick = source_properties(ffprobe, media)
    probe = probe_media(ffprobe, media)
    audio = first_stream(probe["data"], "audio")
    sample_rate = audio.get("sample_rate")
    if sample_rate is None:
        raise ValueError("Source audio sample rate is unavailable")
    sample_rate = int(sample_rate)
    video = filmcraft_probe.get("video") if isinstance(filmcraft_probe, dict) else None
    if not isinstance(video, dict) or not isinstance(filmcraft_probe.get("audio_streams"), list):
        raise ValueError("FilmCraft returned no source probe details")
    observed_rate = video.get("frame_rate") or {}
    try:
        filmcraft_rate = Fraction(int(observed_rate["num"]), int(observed_rate["den"]))
    except (KeyError, TypeError, ValueError, ZeroDivisionError) as exc:
        raise ValueError("FilmCraft reported an invalid source frame rate") from exc
    if filmcraft_rate != rate or (video.get("width"), video.get("height")) != (width, height):
        raise ValueError("FilmCraft probe disagrees with the source dimensions or frame rate")
    if video.get("par") not in (None, [1, 1]):
        raise ValueError("Anamorphic sources need a separate delivery contract")
    audio_streams = filmcraft_probe["audio_streams"]
    if len(audio_streams) != 1 or audio_streams[0].get("sample_rate") != sample_rate:
        raise ValueError("FilmCraft audio probe disagrees with the source audio sample rate")
    duration = filmcraft_probe.get("duration")
    if type(duration) is not int or duration <= 0 or duration % tick:
        raise ValueError("Source duration does not resolve to whole FilmCraft frames")
    frames = duration // tick
    return {"frames": frames, "width": width, "height": height, "rate": rate, "tick": tick,
            "sampleRate": sample_rate}


def build_segments(spec: dict, sources: list[dict]) -> list[dict]:
    """Bind each requested range to its imported item and validate source bounds."""
    result = []
    for index, segment in enumerate(spec["segments"]):
        source = sources[segment["source"]]
        if segment["endFrame"] > source["frames"]:
            raise ValueError(
                f"segments[{index}] ends at frame {segment['endFrame']} beyond source "
                f"{segment['source']} ({source['frames']} frames)"
            )
        result.append({
            "index": index,
            "item": source["item"],
            "sourceIndex": segment["source"],
            "sourceStartFrame": segment["startFrame"],
            "sourceEndFrame": segment["endFrame"],
            "durationFrames": segment["endFrame"] - segment["startFrame"],
            "startFrame": sum(row["durationFrames"] for row in result),
        })
    return result


def verify_timeline(timeline: dict, *, segments: list[dict], ticks_per_frame: int,
                    transition: dict | None = None) -> dict:
    """Verify reopened timeline clips, links, source ranges and transitions."""
    video_tracks = timeline.get("video")
    audio_tracks = timeline.get("audio")
    if not isinstance(video_tracks, list) or len(video_tracks) != 1 or not isinstance(audio_tracks, list) or len(audio_tracks) != 1:
        raise ValueError("Timeline must contain exactly one video and one audio track")
    vclips = video_tracks[0].get("items") or []
    aclips = audio_tracks[0].get("items") or []
    if len(vclips) != len(segments) or len(aclips) != len(segments):
        raise ValueError("Reopened timeline clip count differs from the edit specification")
    total = sum(segment["durationFrames"] for segment in segments)
    if timeline.get("durationFrames") != total:
        raise ValueError("Reopened sequence duration differs from the edit specification")
    seen_clips, seen_links, summary = set(), set(), []
    for segment, vclip, aclip in zip(segments, vclips, aclips):
        start, end = segment["startFrame"], segment["startFrame"] + segment["durationFrames"]
        source_in = segment["sourceStartFrame"] * ticks_per_frame
        source_out = segment["sourceEndFrame"] * ticks_per_frame
        if vclip.get("item") != segment["item"] or aclip.get("item") != segment["item"]:
            raise ValueError("Reopened clip references a different source item")
        if vclip.get("link") != aclip.get("link") or vclip.get("link") in (None, 0):
            raise ValueError("Reopened timeline must contain linked video/audio pairs")
        for clip in (vclip, aclip):
            key = clip.get("clip")
            if key in (None, 0) or key in seen_clips:
                raise ValueError("Reopened timeline contains duplicate clip identities")
            seen_clips.add(key)
            if (clip.get("startFrame"), clip.get("endFrame")) != (start, end):
                raise ValueError("Reopened clip timeline range differs from the specification")
            if (clip.get("sourceIn"), clip.get("sourceOut")) != (source_in, source_out):
                raise ValueError("Reopened clip source range differs from the specification")
            if clip.get("durationFrames") != segment["durationFrames"] or clip.get("speed") != 1.0:
                raise ValueError("Reopened clip duration or speed differs from the specification")
        if vclip["link"] in seen_links:
            raise ValueError("Reopened timeline reuses a link identity")
        seen_links.add(vclip["link"])
        summary.append({
            "index": segment["index"], "item": segment["item"],
            "startFrame": start, "endFrame": end,
            "sourceStartFrame": segment["sourceStartFrame"], "sourceEndFrame": segment["sourceEndFrame"],
            "videoClipId": vclip["clip"], "audioClipId": aclip["clip"], "linkId": vclip["link"],
        })
    video_transitions = video_tracks[0].get("transitions") or []
    audio_transitions = audio_tracks[0].get("transitions") or []
    if audio_transitions:
        raise ValueError("Audio transitions were not requested")
    if transition is None:
        if video_transitions:
            raise ValueError("Unexpected video transitions in reopened timeline")
    else:
        frames = transition["frames"]
        duration_ticks = frames * ticks_per_frame
        if len(video_transitions) != len(segments) - 1:
            raise ValueError("Reopened timeline transition count differs from the specification")
        for index in range(len(segments) - 1):
            row = video_transitions[index]
            boundary = segments[index + 1]["startFrame"] * ticks_per_frame
            if (row.get("effect") != transition["type"] or row.get("from") != vclips[index]["clip"] or
                    row.get("to") != vclips[index + 1]["clip"] or row.get("duration") != duration_ticks or
                    row.get("align") != "center" or row.get("start") != boundary - duration_ticks // 2 or
                    row.get("reverse") is not False):
                raise ValueError("Reopened transition does not match the requested cut boundary")
    return {"durationFrames": total, "segments": summary,
            "transition": transition, "transitions": video_transitions}


def _source_signature(properties: dict) -> tuple:
    return (properties["width"], properties["height"], properties["rate"], properties["sampleRate"])


def produce(job: Path, spec_path: Path, timeout: float = 600, *, master_format: str = "h264",
            intermediate_evidence: tuple[Path, ...] = ()) -> dict:
    formats = {
        "h264": (".mp4", "aac", []),
        "prores": (".mov", "pcm_s24le", ["--preset", "Apple ProRes 422 HQ"]),
    }
    if master_format not in formats:
        raise ValueError(f"Unsupported FilmCraft master format: {master_format}")
    extension, audio_codec, export_settings = formats[master_format]
    job = Path(job).resolve(strict=True)
    spec_path = Path(spec_path)
    spec = load_edit_spec(spec_path)
    plans = checked_directory(job / "plans")
    plan_state = plans / "init_state.json"
    if plan_state.is_symlink() or not plan_state.is_file():
        raise ValueError("An initialized local job is required")
    state = json.loads(plan_state.read_text(encoding="utf-8"))
    if state.get("editor_priority") != "crafting-first":
        raise ValueError("Multi-cut FilmCraft production requires crafting-first")
    original_sources = resolve_sources(spec, spec_path)
    handoffs = [verified_handoff(job, path) for path in intermediate_evidence]
    handoff_inputs = {Path(row["output"]["path"]): row for row in handoffs}
    if len(handoff_inputs) != len(handoffs) or not handoff_inputs.keys() <= set(original_sources):
        raise ValueError("Provide one interchange receipt per included handoff source")
    restore_job_media_path(job / "analysis/environment.json")
    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        raise ValueError("FFmpeg and FFprobe must be available")
    cli = discover("filmcraft", job_machine_state(job))
    if not cli or Path(cli).is_relative_to(job):
        raise ValueError("A trusted FilmCraft CLI outside the job directory is required")

    projects = checked_directory(job / "projects", create=True)
    filmcraft_projects = checked_directory(projects / "filmcraft", create=True)
    work = Path(tempfile.mkdtemp(prefix="multicut-", dir=filmcraft_projects))
    media_dir = checked_directory(work / "media", create=True)
    evidence = work / "production-evidence.json"
    project = work / "cut.fcproj"
    output = work / ("render" + extension)
    spec_copy = work / "edit-spec.json"
    spec_out = work / "delivery-spec.json"
    qc_path = work / "qc.json"
    record = {"ok": False, "status": "EXECUTING", "workspace": str(work),
              "creativeReview": "NOT_RUN", "adobeNativeProject": "NOT_PRODUCED", "commands": []}
    if handoffs:
        record["interchangeInputs"] = handoffs
    write_json(evidence, record)
    write_json(spec_copy, spec)

    def invoke(*arguments, json_result=True):
        record["commands"].append(list(arguments))
        write_json(evidence, record)
        result = run_cli(cli, list(arguments), timeout=timeout, cwd=str(work))
        if result["ok"] is not True:
            detail = result.get("stderr", "").strip() or result.get("error")
            raise RuntimeError(f"FilmCraft command failed: {detail[-4000:]}")
        if not json_result:
            return result["stdout"].strip()
        if not isinstance(result["json"], dict):
            raise ValueError("FilmCraft returned no operation evidence")
        return result["json"]

    try:
        source_hashes = {str(path): sha256_file(path) for path in original_sources}
        for path, handoff in handoff_inputs.items():
            if source_hashes[str(path)] != handoff["output"]["sha256"]:
                raise ValueError("Handoff media changed before FilmCraft assembly")
        packaged, sources, properties_rows = [], [], []
        for index, source in enumerate(original_sources):
            saved = media_dir / f"source-{index + 1:02d}{source.suffix.lower()}"
            shutil.copyfile(source, saved)
            if sha256_file(saved) != source_hashes[str(source)]:
                raise ValueError("Packaged source differs from the original")
            packaged.append(saved)
        record["filmcraft"] = {"version": invoke("--version", json_result=False), "sha256": sha256_file(Path(cli))}
        data_dir = ("--data-dir", str(work / "filmcraft-data"))
        opened = (*data_dir, "--project", str(project))
        for index, saved in enumerate(packaged):
            filmcraft_probe = invoke("probe", str(saved))
            properties = measure_source(ffprobe, filmcraft_probe, saved)
            if master_format == "prores" and properties["sampleRate"] != 48000:
                raise ValueError("The FilmCraft ProRes master preset requires 48 kHz sources")
            if properties_rows and _source_signature(properties) != _source_signature(properties_rows[0]):
                raise ValueError("All sources must share resolution, frame rate and audio sample rate")
            properties_rows.append(properties)
            sources.append({"original": str(original_sources[index]), "packaged": str(saved),
                            "sha256": source_hashes[str(original_sources[index])], **{
                                "frames": properties["frames"], "width": properties["width"],
                                "height": properties["height"], "frameRate": str(properties["rate"]),
                                "sampleRate": properties["sampleRate"], "ticksPerFrame": properties["tick"],
                            }})
        tick = properties_rows[0]["tick"]
        rate = properties_rows[0]["rate"]
        for index, saved in enumerate(packaged):
            if index == 0:
                imported = invoke(*data_dir, "--save-as", str(project), "import", str(saved))
            else:
                imported = invoke(*opened, "--save", "import", str(saved))
            if imported.get("errors") or len(imported.get("items") or []) != 1:
                raise ValueError("FilmCraft did not import exactly one item per source")
            sources[index]["item"] = imported["items"][0]
        record["sources"] = sources
        segments = build_segments(spec, sources)
        record["segments"] = segments
        record["transition"] = spec["transition"]
        write_json(evidence, record)

        first = segments[0]
        created = invoke(*opened, "--save", "exec", "file.newSequenceFromClip",
                         json.dumps({"items": [first["item"]]}))
        sequence = created.get("sequence")
        if type(sequence) is not int or not created.get("clips"):
            raise ValueError("FilmCraft did not create the initial sequence")
        initial_timeline = invoke(*opened, "inspect", "sequence")
        initial_segments = [{"index": 0, "item": first["item"], "startFrame": 0,
                             "durationFrames": sources[first["sourceIndex"]]["frames"],
                             "sourceStartFrame": 0, "sourceEndFrame": sources[first["sourceIndex"]]["frames"]}]
        initial = verify_timeline(initial_timeline, segments=initial_segments, ticks_per_frame=tick)
        if initial_timeline.get("id") != sequence:
            raise ValueError("Created sequence is not the active sequence")
        settings = initial_timeline.get("settings") or {}
        frame_rate = settings.get("frame_rate") or {}
        if (Fraction(int(frame_rate.get("num", 0)), int(frame_rate.get("den", 1))) != rate or
                (settings.get("width"), settings.get("height")) != (properties_rows[0]["width"], properties_rows[0]["height"])):
            raise ValueError("Sequence settings differ from the source format")
        video_clip = initial["segments"][0]["videoClipId"]
        for edge, delta in (("out", first["sourceEndFrame"] - sources[first["sourceIndex"]]["frames"]),
                            ("in", first["sourceStartFrame"])):
            if delta:
                trimmed = invoke(*opened, "--save", "exec", "timeline.trim",
                                 json.dumps({"clip": video_clip, "edge": edge, "mode": "ripple",
                                             "deltaFrames": delta, "linked": True}))
                if trimmed.get("delta") != delta * tick:
                    raise ValueError("FilmCraft did not apply the requested trim distance")

        for index, segment in enumerate(segments[1:], start=1):
            placed = invoke(*opened, "--save", "exec", "timeline.place", json.dumps({
                "item": segment["item"], "track": "V1", "audioTrack": "A1",
                "frame": segment["startFrame"], "sourceIn": {"frame": segment["sourceStartFrame"]},
                "duration": {"frame": segment["durationFrames"]},
            }))
            if len(placed.get("clips") or []) != 2:
                raise ValueError(f"Placement of segment {index} did not create a linked video/audio pair")
            verify_timeline(invoke(*opened, "inspect", "sequence"), segments=segments[:index + 1],
                            ticks_per_frame=tick)

        transition_ids = []
        if spec["transition"] is not None:
            partial = verify_timeline(invoke(*opened, "inspect", "sequence"), segments=segments,
                                      ticks_per_frame=tick)
            for index in range(1, len(segments)):
                applied = invoke(*opened, "--save", "exec", "sequence.applyVideoTransition", json.dumps({
                    "clip": partial["segments"][index]["videoClipId"], "effect": spec["transition"]["type"],
                    "frames": spec["transition"]["frames"], "edge": "in", "align": "center",
                }))
                if type(applied.get("transition")) is not int:
                    raise ValueError("FilmCraft did not confirm the transition identity")
                transition_ids.append(applied["transition"])

        reopened = invoke(*opened, "inspect", "project")
        items = reopened.get("root", {}).get("children") or []
        if Path(reopened.get("path", "")).resolve() != project or reopened.get("activeSequence") != sequence:
            raise ValueError("Reopened editable project did not preserve its path and sequence")
        for source_index, source in enumerate(sources):
            if not any(row.get("item") == source["item"] and row.get("name") == Path(source["packaged"]).name
                       for row in items):
                raise ValueError("Reopened editable project did not preserve a source item")
        final_timeline = invoke(*opened, "inspect", "sequence")
        record["timeline"] = verify_timeline(final_timeline, segments=segments, ticks_per_frame=tick,
                                             transition=spec["transition"])
        record["timeline"]["sequenceId"] = sequence
        record["timeline"]["transitionIds"] = transition_ids

        total_frames = record["timeline"]["durationFrames"]
        rendered = invoke(*opened, "export", str(output), "--format", master_format, "--gpu-rendering", "off", *export_settings)
        if rendered.get("offlineMedia") != [] or (rendered.get("result") or {}).get("frames") != total_frames:
            raise ValueError("Render has offline media or an incorrect native frame count")
        spec_out_data = {"videoRequired": True, "audioRequired": True, "videoCodec": master_format, "audioCodec": audio_codec,
                         "width": properties_rows[0]["width"], "height": properties_rows[0]["height"],
                         "fps": str(rate), "fpsTolerance": 0,
                         "duration": float(Fraction(total_frames) / rate),
                         "durationTolerance": max(0.035, float(1 / rate)),
                         "sampleRate": properties_rows[0]["sampleRate"]}
        if master_format == "prores":
            spec_out_data.update(frameCount=total_frames, constantFrameGrid=True,
                                 minimumBitDepth=10, continuousAudioClock=True)
            sample_count = Fraction(total_frames * properties_rows[0]["sampleRate"]) / rate
            if sample_count.denominator == 1:
                spec_out_data["audioSamplesPerChannel"] = sample_count.numerator
        write_json(spec_out, spec_out_data)
        qc = run_qc(output, spec_out, qc_path, timeout)
        video = first_stream(qc["probe"]["data"], "video")
        if int(video.get("nb_frames", -1)) != total_frames:
            raise ValueError("Decoded video container reports a different frame count")
        for source in sources:
            if sha256_file(Path(source["original"])) != source["sha256"]:
                raise ValueError("Original source content changed during production")
            if sha256_file(Path(source["packaged"])) != source["sha256"]:
                raise ValueError("Packaged source content changed during production")
        if sha256_file(Path(cli)) != record["filmcraft"]["sha256"]:
            raise ValueError("FilmCraft executable changed during production")
        for handoff in handoffs:
            if verified_handoff(job, Path(handoff["receipt"])) != handoff:
                raise ValueError("An upstream asset or receipt changed during FilmCraft assembly")
        artifacts = (project, *packaged, output, spec_out, qc_path, spec_copy)
        record.update(ok=True, status="TECHNICAL_DELIVERY_VERIFIED", project=str(project),
                      render=str(output), qc=str(qc_path),
                      artifacts=[{"path": str(path), "sha256": sha256_file(path)} for path in artifacts])
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, ZeroDivisionError, IndexError,
            subprocess.TimeoutExpired) as exc:
        record.update(status="FAILED", error=str(exc))
    write_json(evidence, record)
    return record


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--job-root", type=Path, required=True)
    parser.add_argument("--spec", type=Path, required=True)
    parser.add_argument("--timeout", type=float, default=600)
    parser.add_argument("--master-format", choices=("h264", "prores"), default="h264")
    parser.add_argument("--intermediate-evidence", type=Path, action="append", default=[])
    args = parser.parse_args()
    try:
        record = produce(args.job_root, args.spec, args.timeout, master_format=args.master_format,
                         intermediate_evidence=tuple(args.intermediate_evidence))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        record = {"ok": False, "status": "NOT_DISPATCHED", "error": str(exc)}
    print(json.dumps(record, ensure_ascii=False, indent=2))
    return 0 if record["ok"] else 2


if __name__ == "__main__":
    sys.exit(main())
