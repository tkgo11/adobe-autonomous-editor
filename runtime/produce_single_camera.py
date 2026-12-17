#!/usr/bin/env python3
"""Build and verify an editable FilmCraft cut of a local single-camera recording."""

from __future__ import annotations

import argparse
from fractions import Fraction
import json
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile

from crafting_apps import discover, run_cli
from managed_release import job_machine_state, sha256_file
from media_evidence import first_stream, probe_media, write_json
from toolchain import restore_job_media_path


TICKS_PER_SECOND = 254016000000
SKILL_ROOT = Path(__file__).resolve().parents[1]


def checked_directory(path, *, create=False):
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError(f"Expected a real directory: {path.name}")
    return path


def source_properties(ffprobe, source):
    probe = probe_media(ffprobe, source)
    if not probe["ok"]:
        raise ValueError(f"Source probe failed: {probe['error']}")
    data = probe["data"]
    video, audio = (first_stream(data, kind) for kind in ("video", "audio"))
    if not video or not audio or [stream["codec_type"] for stream in data["streams"]].count("video") != 1 or [
        stream["codec_type"] for stream in data["streams"]
    ].count("audio") != 1:
        raise ValueError("A source must contain exactly one video and one audio stream")
    if "mp4" not in data["format"]["format_name"].split(","):
        raise ValueError("Expected an MP4 or MOV container")
    width, height = video["width"], video["height"]
    if min(width, height) < 2 or width % 2 or height % 2:
        raise ValueError("Source dimensions must be positive and even")
    if video.get("sample_aspect_ratio") not in (None, "1:1"):
        raise ValueError("Anamorphic sources need a separate delivery contract")
    if any(float(side.get("rotation", 0)) % 360 for side in video.get("side_data_list", [])):
        raise ValueError("Rotated sources need a separate framing workflow")
    try:
        rate = Fraction(video["avg_frame_rate"])
        nominal_rate = Fraction(video["r_frame_rate"])
    except (KeyError, ValueError, ZeroDivisionError) as exc:
        raise ValueError("Could not measure source frame rate") from exc
    if rate <= 0 or rate != nominal_rate:
        raise ValueError("Average and nominal frame rates must agree")
    tick = TICKS_PER_SECOND / rate
    if tick.denominator != 1:
        raise ValueError("Frame duration does not resolve to integer FilmCraft ticks")
    return width, height, rate, int(tick)


def verify_timeline(timeline, *, item, sequence, source_in, source_out, ticks_per_frame):
    video, audio = ([clip for track in timeline[kind] for clip in track["items"]] for kind in ("video", "audio"))
    if len(video) != 1 or len(audio) != 1 or not video[0]["link"] or video[0]["link"] != audio[0]["link"]:
        raise ValueError("Reopened sequence must contain one linked video/audio pair")
    frames = source_out - source_in
    expected = (item, 0, frames, source_in * ticks_per_frame, source_out * ticks_per_frame)
    if timeline["id"] != sequence or timeline["durationFrames"] != frames or any(
        tuple(clip[key] for key in ("item", "startFrame", "endFrame", "sourceIn", "sourceOut")) != expected
        for clip in (video[0], audio[0])
    ):
        raise ValueError("Reopened timeline does not match the requested source range")
    return {"durationFrames": frames, "sourceFrameRange": [source_in, source_out],
            "sequenceId": sequence, "sourceItemId": item, "videoClipId": video[0]["clip"],
            "audioClipId": audio[0]["clip"], "linkId": video[0]["link"]}


def run_qc(output, spec, report, timeout):
    proc = subprocess.run(
        [sys.executable, str(SKILL_ROOT / "scripts/qc.py"), str(output), "--spec", str(spec), "--out", str(report)],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", timeout=timeout,
    )
    if proc.returncode or not report.is_file():
        raise ValueError(f"Render QC rejected the output: {proc.stderr.strip()[-1000:] or proc.returncode}")
    data = json.loads(report.read_text(encoding="utf-8"))
    if data["summary"]["ok"] is not True or data["decode"]["ok"] is not True:
        raise ValueError("Render QC did not establish successful full decoding")
    return data


def produce(job, source, start=0, end=None, timeout=600):
    job = job.resolve(strict=True)
    plans = checked_directory(job / "plans")
    plan_state = plans / "init_state.json"
    if plan_state.is_symlink() or not plan_state.is_file():
        raise ValueError("An initialized local job is required")
    state = json.loads(plan_state.read_text(encoding="utf-8"))
    if state.get("editor_priority") != "crafting-first":
        raise ValueError("Single-camera FilmCraft production requires crafting-first")
    if start < 0 or end is not None and end <= start:
        raise ValueError("Frame range must satisfy 0 <= start < end")
    if source.is_symlink() or not source.is_file() or source.suffix.lower() not in (".mp4", ".mov"):
        raise ValueError("Supply one regular local .mp4 or .mov source file")
    source = source.resolve(strict=True)
    restore_job_media_path(job / "analysis/environment.json")
    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        raise ValueError("FFmpeg and FFprobe must be available")
    width, height, rate, tick = source_properties(ffprobe, source)
    cli = discover("filmcraft", job_machine_state(job))
    if not cli or Path(cli).is_relative_to(job):
        raise ValueError("A trusted FilmCraft CLI outside the job directory is required")

    projects = checked_directory(job / "projects", create=True)
    filmcraft_projects = checked_directory(projects / "filmcraft", create=True)
    work = Path(tempfile.mkdtemp(prefix="single-camera-", dir=filmcraft_projects))
    media_dir = checked_directory(work / "media", create=True)
    saved_source = media_dir / ("source" + source.suffix.lower())
    evidence = work / "production-evidence.json"
    project = work / "cut.fcproj"
    output = work / "render.mp4"
    spec_path = work / "delivery-spec.json"
    qc_path = work / "qc.json"
    record = {"ok": False, "status": "EXECUTING", "workspace": str(work),
              "creativeReview": "NOT_RUN", "adobeNativeProject": "NOT_PRODUCED", "commands": []}
    write_json(evidence, record)

    def invoke(*arguments, json_result=True):
        record["commands"].append(list(arguments))
        write_json(evidence, record)
        result = run_cli(cli, list(arguments), timeout=timeout, cwd=str(work))
        if result["ok"] is not True:
            raise RuntimeError(f"FilmCraft command failed: {result.get('error') or result.get('stderr')}")
        if not json_result:
            return result["stdout"].strip()
        if not isinstance(result["json"], dict):
            raise ValueError("FilmCraft returned no operation evidence")
        return result["json"]

    try:
        source_hash = sha256_file(source)
        shutil.copyfile(source, saved_source)
        if sha256_file(saved_source) != source_hash:
            raise ValueError("Packaged source differs from the original")
        record["sourceSha256"] = source_hash
        cli_hash = sha256_file(Path(cli))
        record["filmcraft"] = {"version": invoke("--version", json_result=False), "sha256": cli_hash}
        data_dir = ("--data-dir", str(work / "filmcraft-data"))
        opened = (*data_dir, "--project", str(project))
        imported = invoke(*data_dir, "--save-as", str(project), "import", str(saved_source))
        if imported["errors"] or len(imported["items"]) != 1:
            raise ValueError("FilmCraft did not import exactly one source")
        item = imported["items"][0]
        created = invoke(*opened, "--save", "exec", "file.newSequenceFromClip", json.dumps({"items": [item]}))
        sequence = created["sequence"]
        original = invoke(*opened, "inspect", "sequence")
        original_frames = original["durationFrames"]
        if type(original_frames) is not int or original_frames <= start:
            raise ValueError("Selected range starts beyond the available video")
        if end is None:
            end = original_frames
        if end > original_frames:
            raise ValueError("Selected range ends beyond the available video")
        initial = verify_timeline(original, item=item, sequence=sequence,
                                  source_in=0, source_out=original_frames, ticks_per_frame=tick)
        frame_rate = original["settings"]["frame_rate"]
        if Fraction(frame_rate["num"], frame_rate["den"]) != rate or (
            original["settings"]["width"], original["settings"]["height"]
        ) != (width, height):
            raise ValueError("Sequence dimensions or frame rate differ from the source")

        for edge, delta in (("out", end - original_frames), ("in", start)):
            if delta:
                trim = {"clip": initial["videoClipId"], "edge": edge, "mode": "ripple",
                        "deltaFrames": delta, "linked": True}
                trimmed = invoke(*opened, "--save", "exec", "timeline.trim", json.dumps(trim))
                if trimmed["delta"] != delta * tick:
                    raise ValueError("FilmCraft did not apply the requested trim distance")
        reopened = invoke(*opened, "inspect", "project")
        items = reopened["root"]["children"]
        if Path(reopened["path"]).resolve() != project or reopened["activeSequence"] != sequence or not any(
            row["item"] == item and row["name"] == saved_source.name for row in items
        ):
            raise ValueError("Reopened editable project did not preserve the source and sequence")
        record["timeline"] = verify_timeline(invoke(*opened, "inspect", "sequence"), item=item, sequence=sequence,
                                             source_in=start, source_out=end, ticks_per_frame=tick)
        rendered = invoke(*opened, "export", str(output), "--format", "h264", "--gpu-rendering", "off")
        if rendered["offlineMedia"] != [] or rendered["result"]["frames"] != end - start:
            raise ValueError("Render has offline media or an incorrect native frame count")
        spec = {"videoRequired": True, "audioRequired": True, "videoCodec": "h264", "audioCodec": "aac",
                "width": width, "height": height, "fps": str(rate), "fpsTolerance": 0,
                "duration": float(Fraction(end - start) / rate),
                "durationTolerance": max(0.035, float(1 / rate)),
                "sampleRate": original["settings"]["sample_rate"]}
        write_json(spec_path, spec)
        qc = run_qc(output, spec_path, qc_path, timeout)
        video = first_stream(qc["probe"]["data"], "video")
        if int(video["nb_frames"]) != end - start:
            raise ValueError("Decoded video container reports a different frame count")
        if sha256_file(source) != source_hash or sha256_file(saved_source) != source_hash:
            raise ValueError("Source content changed during production")
        if sha256_file(Path(cli)) != cli_hash:
            raise ValueError("FilmCraft executable changed during production")
        artifacts = (project, saved_source, output, spec_path, qc_path)
        record.update(ok=True, status="TECHNICAL_DELIVERY_VERIFIED", project=str(project),
                      render=str(output), qc=str(qc_path),
                      artifacts=[{"path": str(path), "sha256": sha256_file(path)} for path in artifacts])
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, ZeroDivisionError,
            subprocess.TimeoutExpired) as exc:
        record.update(status="FAILED", error=str(exc))
    write_json(evidence, record)
    return record


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--job-root", type=Path, required=True)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--start-frame", type=int, default=0)
    parser.add_argument("--end-frame", type=int)
    args = parser.parse_args()
    try:
        record = produce(args.job_root, args.source, args.start_frame, args.end_frame)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        record = {"ok": False, "status": "NOT_DISPATCHED", "error": str(exc)}
    print(json.dumps(record, ensure_ascii=False, indent=2))
    return 0 if record["ok"] else 2


if __name__ == "__main__":
    sys.exit(main())
