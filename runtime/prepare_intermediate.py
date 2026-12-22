"""Publish a job-local, decoded-verified MOV handoff from an existing render."""
from __future__ import annotations

import argparse
from fractions import Fraction
import hashlib
import json
import math
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile

from managed_release import contained_path, sha256_file
from media_evidence import LOCAL_INPUT, stream_map, write_json
from produce_single_camera import checked_directory
from toolchain import restore_job_media_path


PROJECT_ENGINES = {".aep": "after-effects", ".prproj": "premiere", ".ecproj": "effectcraft", ".fcproj": "filmcraft"}
RENDER_INPUT = (*LOCAL_INPUT, "-format_whitelist", "mov,matroska,webm,avi,mxf")
VIDEO_FIELDS = ("codec_name", "width", "height", "pix_fmt", "bits_per_raw_sample", "sample_aspect_ratio",
                "field_order", "color_primaries", "color_transfer", "color_space", "color_range", "chroma_location")
AUDIO_FIELDS = ("codec_name", "sample_rate", "channels", "channel_layout", "sample_fmt", "bits_per_raw_sample")


def verified_handoff(job: Path, evidence: Path) -> dict:
    """Revalidate all recorded files before a downstream engine consumes the handoff."""
    evidence = contained_path(job / evidence, job)
    if job / "interchange" not in evidence.parents or evidence.stat().st_size > 1024 * 1024:
        raise ValueError("Expected a job-local interchange receipt")
    digest = sha256_file(evidence)
    record = json.loads(evidence.read_text(encoding="utf-8"))
    if record.get("version") != 1 or record.get("ok") is not True or record.get("status") != "VERIFIED":
        raise ValueError("Interchange receipt did not pass verification")
    assets = [record["sources"][key] for key in ("project", "render")] + [record["output"]]
    for asset in assets:
        path = contained_path(Path(asset["path"]), job)
        if not path.is_file() or sha256_file(path) != asset["sha256"]:
            raise ValueError(f"Interchange asset changed: {path}")
    source_engine = PROJECT_ENGINES.get(Path(assets[0]["path"]).suffix.lower())
    if source_engine is None or source_engine != record.get("sourceEngine"):
        raise ValueError("Interchange project format differs from the receipt")
    if Path(assets[-1]["path"]).parent != evidence.parent or sha256_file(evidence) != digest:
        raise ValueError("Interchange receipt or output is inconsistent")
    return {"receipt": str(evidence), "receiptSha256": digest, "sourceEngine": source_engine,
            "output": assets[-1], "conversionLosses": record["conversionLosses"]}


def _run(arguments, timeout, *, stdout=None):
    result = subprocess.run(arguments, stdin=subprocess.DEVNULL, stdout=stdout or subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", timeout=timeout)
    if result.returncode or result.stderr.strip():
        raise ValueError(f"{Path(arguments[0]).name} failed: {result.stderr.strip()[-2000:]}")
    return result.stdout


def _streams(ffprobe, path, timeout):
    streams = json.loads(_run([ffprobe, "-v", "error", *RENDER_INPUT, "-show_streams", "-of", "json", str(path)],
                              timeout))["streams"]
    if not streams or any((stream["codec_type"] not in {"audio", "video"} and not _timecode(stream)) or
                          stream.get("disposition", {}).get("attached_pic") for stream in streams):
        raise ValueError("The render must contain only ordinary video and audio streams")
    return streams


def _timecode(stream):
    return stream["codec_type"] == "data" and stream.get("codec_tag_string") == "tmcd"


def _timecode_evidence(ffprobe, path, stream, timeout):
    entry = json.loads(_run([ffprobe, "-v", "error", *RENDER_INPUT, "-select_streams", str(stream["index"]),
                             "-show_packets", "-show_data_hash", "sha256", "-show_entries",
                             "packet=pts,duration,data_hash", "-of", "json", str(path)], timeout))
    tick = Fraction(stream["time_base"])
    label = stream.get("tags", {}).get("timecode")
    packets = entry.get("packets")
    if not label or not packets:
        raise ValueError(f"Unreadable timecode track in {path.name}")
    return {"label": label, "packets": [{"at": str(Fraction(packet["pts"]) * tick),
                                        "duration": str(Fraction(packet["duration"]) * tick),
                                        "dataHash": packet["data_hash"]} for packet in packets]}


def _stream_digest(ffmpeg, path, stream, timeout):
    if stream["codec_type"] == "video":
        # No format conversion is allowed. Every native pixel, including alpha, contributes.
        options = ["-c:v", "rawvideo", "-pix_fmt", "+" + stream["pix_fmt"], "-fps_mode", "passthrough", "-threads:v", "1"]
    else:
        # Double precision is exact for normal integer PCM through 32 bits and IEEE float samples.
        if stream["sample_fmt"].rstrip("p") == "s64":
            options = ["-c:a", "pcm_s64le"]
        else:
            options = ["-c:a", "pcm_f64le"]
    digest = _run([ffmpeg, "-v", "error", "-xerror", "-noautorotate", "-threads", "2", *RENDER_INPUT, "-i", str(path),
                   *stream_map(stream), *options, "-f", "hash", "-hash", "sha256", "-"], timeout).strip()
    if not digest.startswith("SHA256=") or len(digest) != 71:
        raise ValueError("Missing decoded stream digest")
    return digest[7:]


def _timing(ffprobe, path, stream, timeout):
    # Frame reports are streamed through a temporary file to bound memory on long jobs.
    is_video = stream["codec_type"] == "video"
    tick = Fraction(stream["time_base"])
    rate = None if is_video else int(stream["sample_rate"])
    cadence = hashlib.sha256()
    count = 0
    origin = previous = None
    with tempfile.TemporaryFile(mode="w+t", encoding="utf-8") as scan:
        _run([ffprobe, "-v", "error", *RENDER_INPUT, "-select_streams", str(stream["index"]), "-show_frames",
              "-show_entries", "frame=best_effort_timestamp,nb_samples", "-of", "compact=p=0:nk=0", str(path)],
             timeout, stdout=scan)
        scan.seek(0)
        for line in scan:
            # Some codecs print a separate side data line. Timestamp stays on the frame line.
            if not line.startswith("best_effort_timestamp="):
                continue
            fields = dict(field.split("=", 1) for field in line.strip().split("|") if "=" in field)
            stamp = Fraction(fields["best_effort_timestamp"]) * tick
            if origin is None:
                origin = stamp
            if is_video:
                if previous is not None and stamp <= previous:
                    raise ValueError(f"Nonmonotonic video timestamps in {path.name}")
                cadence.update(f"{stamp}\n".encode("ascii"))
                previous = stamp
                count += 1
            else:
                if abs(stamp - (origin + Fraction(count, rate))) > min(tick, Fraction(1, rate)) / 2:
                    raise ValueError(f"Discontinuous audio clock in {path.name}")
                samples = int(fields["nb_samples"])
                if samples <= 0:
                    raise ValueError(f"Invalid audio frame in {path.name}")
                count += samples
    if not count:
        raise ValueError(f"No decoded frames in {path.name}")
    duration = str(Fraction(stream["duration_ts"]) * tick) if "duration_ts" in stream else None
    if is_video:
        return {"frames": count, "startSeconds": str(origin), "lastFrameSeconds": str(previous),
                "durationSeconds": duration, "timestampsSha256": cadence.hexdigest()}
    return {"samplesPerChannel": count, "startSeconds": str(origin), "sampleRate": rate}


def prepare(job: Path, project: Path, render: Path, *, reason: str, timeout: float = 3600) -> dict:
    """Remux every A/V stream. Publish only if decoded contents and clocks agree."""
    if not reason.strip():
        raise ValueError("State why native interchange is unavailable for this handoff")
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("The process timeout must be positive and finite")
    job = job.resolve(strict=True)
    project, render = (contained_path(path.absolute(), job) for path in (project, render))
    engine = PROJECT_ENGINES.get(project.suffix.lower())
    if not engine or any(not stat.S_ISREG(path.stat().st_mode) or not path.stat().st_size for path in (project, render)):
        raise ValueError("An existing native project and a job-local render are required")
    if project.samefile(render):
        raise ValueError("Project and render must be distinct files")
    restore_job_media_path(job / "analysis/environment.json")
    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if not ffmpeg or not ffprobe or any(job in Path(tool).resolve().parents for tool in (ffmpeg, ffprobe)):
        raise ValueError("FFmpeg and FFprobe outside the job directory are required")

    root = checked_directory(job / "interchange", create=True)
    work = Path(tempfile.mkdtemp(prefix="render-", dir=root))
    candidate = work / "candidate.mov"
    output = work / "intermediate.mov"
    evidence = work / "intermediate-evidence.json"
    inputs = {"project": {"path": str(project), "sha256": sha256_file(project)},
              "render": {"path": str(render), "sha256": sha256_file(render)}}
    report = {"version": 1, "ok": False, "status": "EXECUTING", "nativeInterchangeUnavailable": reason,
              "sourceEngine": engine, "sources": inputs, "evidence": str(evidence)}
    write_json(evidence, report)
    try:
        source_streams = _streams(ffprobe, render, timeout)
        _run([ffmpeg, "-v", "error", "-xerror", "-copyts", *RENDER_INPUT, "-i", str(render), "-map", "0",
              "-c", "copy", "-n", "-movflags", "+write_colr", "-avoid_negative_ts", "disabled", str(candidate)], timeout)
        target_streams = _streams(ffprobe, candidate, timeout)
        if len(source_streams) != len(target_streams):
            raise ValueError("The intermediate changed the number of streams")
        measured = []
        losses = []
        timecode_labels = {stream.get("tags", {}).get("timecode") for stream in source_streams if _timecode(stream)}
        for left, right in zip(source_streams, target_streams):
            if _timecode(left) and _timecode(right):
                timecode = _timecode_evidence(ffprobe, render, left, timeout)
                if timecode != _timecode_evidence(ffprobe, candidate, right, timeout):
                    raise ValueError("The intermediate changed the timecode track")
                measured.append({"sourceStream": left["index"], "targetStream": right["index"], "timecode": timecode})
                continue
            is_video = left["codec_type"] == "video"
            fields = VIDEO_FIELDS if is_video else AUDIO_FIELDS
            technical = {key: left.get(key) for key in ("codec_type", *fields, "side_data_list", "disposition")}
            differences = [key for key, value in technical.items() if right.get(key) != value]
            inferred_layout = {1: "mono", 2: "stereo"}.get(left.get("channels"))
            if (not is_video and "channel_layout" in differences and left.get("channel_layout") in (None, "unknown")
                    and inferred_layout and right.get("channel_layout") == inferred_layout):
                differences.remove("channel_layout")
                losses.append({"stream": left["index"], "field": "channel_layout",
                               "sourceValue": left.get("channel_layout"), "targetValue": inferred_layout,
                               "detail": "MOV muxer labeled an unspecified layout. Decoded channel order and samples matched."})
            for key in ("timecode", "alpha_mode", "language"):
                before = left.get("tags", {}).get(key)
                after = right.get("tags", {}).get(key)
                if before == after:
                    continue
                if key == "language" and {before, after} == {None, "und"}:
                    losses.append({"stream": left["index"], "field": key, "sourceValue": before,
                                   "detail": "MOV muxer normalized the unspecified language label."})
                    continue
                if key == "timecode" and not is_video and before and before in timecode_labels and after is None:
                    losses.append({"stream": left["index"], "field": key, "sourceValue": before,
                                   "detail": "Duplicate audio stream label omitted. Verified MOV timecode track retained."})
                    continue
                differences.append(key)
            if differences:
                raise ValueError(f"Stream {left['index']} changed metadata: {', '.join(differences)}")
            clocks = _timing(ffprobe, render, left, timeout)
            if clocks != _timing(ffprobe, candidate, right, timeout):
                raise ValueError(f"Stream {left['index']} changed its decoded timing")
            digest = _stream_digest(ffmpeg, render, left, timeout)
            if digest != _stream_digest(ffmpeg, candidate, right, timeout):
                raise ValueError(f"Stream {left['index']} changed its decoded samples or pixels")
            technical.update({key: left.get("tags", {}).get(key) for key in ("timecode", "alpha_mode", "language")})
            measured.append({"sourceStream": left["index"], "targetStream": right["index"], "technical": technical,
                             "decodedSha256": digest, "clock": clocks})
        if any(sha256_file(Path(row["path"])) != row["sha256"] for row in inputs.values()):
            raise ValueError("The native project or the source render changed during verification")
        candidate.rename(output)
        report.update(ok=True, status="VERIFIED", output={"path": str(output), "sha256": sha256_file(output)},
                      streams=measured, conversionLosses=losses, conversionLossScope="decoded media and measured stream metadata",
                      editablePropertiesCarried=False,
                      sourceProjectRenderLinkVerified=False, targetHostImportVerified=False)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        report.update(status="FAILED", error=str(exc), candidate=str(candidate) if candidate.is_file() else None)
    write_json(evidence, report)
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("job", type=Path)
    parser.add_argument("project", type=Path)
    parser.add_argument("render", type=Path)
    parser.add_argument("--reason", required=True, help="Why this handoff cannot use editable native interchange")
    parser.add_argument("--timeout", type=float, default=3600, help="Per-process limit in seconds")
    args = parser.parse_args()
    try:
        result = prepare(args.job, args.project, args.render, reason=args.reason, timeout=args.timeout)
    except (OSError, ValueError) as exc:
        parser.exit(2, f"{exc}\n")
    print(json.dumps(result, indent=2))
    raise SystemExit(0 if result["ok"] else 1)


if __name__ == "__main__":
    main()
