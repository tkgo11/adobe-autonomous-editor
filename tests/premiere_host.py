#!/usr/bin/env python3
"""Opt-in Premiere UXP integration using a new disposable project and synthetic media."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit

RUNTIME = Path(__file__).resolve().parents[1] / "runtime"
sys.path.insert(0, str(RUNTIME))
from rpc_client import call  # noqa: E402


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def checked_process(command, *, timeout=120):
    return subprocess.run(command, check=True, capture_output=True, text=True, timeout=timeout).stdout


def wait_for_artifact(path, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.is_file() and path.stat().st_size > 0:
            return
        time.sleep(0.25)
    raise RuntimeError(f"Missing or empty artifact: {path}")


def inspect_media(path, ffmpeg, ffprobe, *, size=None, require_audio=False):
    data = json.loads(checked_process([ffprobe, "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)]))
    videos = [stream for stream in data["streams"] if stream["codec_type"] == "video"]
    require(len(videos) == 1, f"Expected one video stream in {path}")
    if size:
        require((videos[0]["width"], videos[0]["height"]) == size, f"Unexpected frame size in {path}")
    if require_audio:
        require(any(stream["codec_type"] == "audio" for stream in data["streams"]), f"Missing audio in {path}")
    checked_process([ffmpeg, "-hide_banner", "-v", "error", "-xerror", "-i", str(path), "-f", "null", "-"])
    return data


def write_report(directory, report):
    temporary = directory / "evidence.json.tmp"
    temporary.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, directory / "evidence.json")


async def verify_premiere(args, work, report):
    ffmpeg = shutil.which(args.ffmpeg)
    ffprobe = shutil.which(args.ffprobe)
    require(ffmpeg and ffprobe, "FFmpeg and FFprobe are required")
    secret = args.secret_file.read_text(encoding="utf-8").strip()
    require(bool(secret), "The broker secret file is empty")
    source = work / "synthetic-source.mp4"
    checked_process([
        ffmpeg, "-hide_banner", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=30",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-t", "4",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(source)
    ])
    report["synthetic_media"] = inspect_media(source, ffmpeg, ffprobe, size=(320, 180), require_audio=True)
    write_report(work, report)

    async def rpc(operation, *, timeout=45, **parameters):
        response = await call(args.uri, secret, operation, parameters, timeout)
        report["operations"].append({
            "operation": operation, "parameters": parameters,
            "ok": response.get("ok"), "outcome": response.get("outcome"),
            "error": response.get("error"), "result": response.get("result")
        })
        write_report(work, report)
        require(response.get("ok") is True, f"{operation} failed [{response.get('outcome')}]: {response.get('error')}")
        return response["result"]

    report["host"] = await rpc("hostInfo")
    require(bool(report["host"].get("premiereVersion")), "Premiere version missing from host response")
    report["discovered_api"] = await rpc("capabilities")
    original = work / "synthetic.prproj"
    project = await rpc("createProject", path=str(original))
    require(Path(project["path"]).samefile(original), "Premiere opened a different project path")
    project_target = {"projectGuid": project["guid"]}
    imported = await rpc("importFiles", **project_target, paths=[str(source)])
    require(len(imported["items"]) == 1, "Expected one imported source")
    source_id = imported["items"][0]["projectItemId"]
    sequence = await rpc("createSequence", **project_target, name="Disposable UXP integration")
    target = {**project_target, "sequenceGuid": sequence["guid"]}
    await rpc("insertProjectItem", **target, projectItemId=source_id, timeSeconds=0,
              videoTrackIndex=0, audioTrackIndex=0, requireVideo=True, requireAudio=True)

    timeline = await rpc("listTimeline", **target)
    video = timeline["videoTracks"][0]["items"]
    audio = timeline["audioTracks"][0]["items"]
    require(len(video) == len(audio) == 1, "Expected one clip on both target tracks")
    require(video[0]["projectItemId"] == audio[0]["projectItemId"] == source_id, "Inserted A/V source IDs differ")
    require(video[0]["times"]["start"]["ticks"] == audio[0]["times"]["start"]["ticks"] == "0",
            "Inserted A/V timeline starts differ")
    sequence_end_ticks = video[0]["times"]["end"]["ticks"]
    await rpc("insertProjectItem", **target, projectItemId=source_id, timeTicks=sequence_end_ticks,
              videoTrackIndex=0, audioTrackIndex=0, requireVideo=True, requireAudio=True, mode="insert")
    timeline = await rpc("listTimeline", **target)
    require(timeline["videoTracks"][0]["items"][1]["times"]["start"]["ticks"] == sequence_end_ticks and
            timeline["audioTracks"][0]["items"][1]["times"]["start"]["ticks"] == sequence_end_ticks,
            "Insert mode did not preserve the exact native sequence edge")
    second_edge_ticks = timeline["videoTracks"][0]["items"][1]["times"]["end"]["ticks"]
    await rpc("insertProjectItem", **target, projectItemId=source_id, timeTicks=second_edge_ticks,
              videoTrackIndex=0, audioTrackIndex=0, requireVideo=True, requireAudio=True, mode="overwrite")
    timeline = await rpc("listTimeline", **target)
    require(timeline["videoTracks"][0]["items"][2]["times"]["start"]["ticks"] == second_edge_ticks and
            timeline["audioTracks"][0]["items"][2]["times"]["start"]["ticks"] == second_edge_ticks,
            "Overwrite mode did not preserve the exact native sequence edge")
    inserted_items = [
        {"mediaType": media_type, **clip["itemSelector"]}
        for media_type, tracks in (("video", timeline["videoTracks"]), ("audio", timeline["audioTracks"]))
        for clip in tracks[0]["items"][1:]
    ]
    await rpc("removeTrackItems", **target, items=inserted_items, ripple=False)
    timeline = await rpc("listTimeline", **target)
    video = timeline["videoTracks"][0]["items"]
    audio = timeline["audioTracks"][0]["items"]
    require(len(video) == len(audio) == 1, "Insertion scenario cleanup left unexpected clips")
    linked_items = [
        {"mediaType": "video", **video[0]["itemSelector"], "endTicks": video[0]["times"]["end"]["ticks"]},
        {"mediaType": "audio", **audio[0]["itemSelector"], "endTicks": audio[0]["times"]["end"]["ticks"]},
    ]
    moved = await rpc("editTrackItems", **target, items=linked_items, moveBySeconds=0.5)
    require(len(moved["items"]) == 2 and all(item["startTicks"] == "127008000000" for item in moved["items"]),
            "Linked A/V batch move did not produce the requested native ranges")
    timeline = await rpc("listTimeline", **target)
    video, audio = timeline["videoTracks"][0]["items"], timeline["audioTracks"][0]["items"]
    require(video[0]["times"]["start"]["ticks"] == audio[0]["times"]["start"]["ticks"],
            "Linked A/V batch move produced different start ticks")
    require(video[0]["start"] == audio[0]["start"] == 0.5, "Linked A/V start time differs from the requested offset")
    track_clip = {"itemSelector": video[0]["itemSelector"]}
    renamed = await rpc("editTrackItem", **target, **track_clip, name="합성 시험")
    require(renamed["name"] == "합성 시험", "Korean clip name failed read-back")
    await rpc("addMarker", **target, name="검증", comments="Synthetic media only", startSeconds=1.0)
    markers = await rpc("listMarkers", **target)
    require(any(row["name"] == "검증" and row["start"]["seconds"] == 1 for row in markers), "Marker missing from sequence")
    cloned = await rpc("duplicateSequence", **target)
    require(cloned["guid"] != sequence["guid"], "Cloned sequence reused original GUID")

    if args.video_effect:
        inventory = await rpc("listVideoEffects")
        require(args.video_effect in inventory["matchNames"], "Requested video effect is unavailable")
        effect = await rpc("addEffect", **target, **track_clip, matchName=args.video_effect)
        require(any(row["matchName"] == args.video_effect for row in effect["components"]), "Effect missing from clip")
    else:
        report["not_run"]["video_effect"] = "Supply an installed effect match name with --video-effect."

    frame = work / "preview.png"
    await rpc("exportFrame", **target, filename=frame.name, filepath=str(work), timeSeconds=1.0, width=320, height=180)
    wait_for_artifact(frame, 30)
    report["preview_probe"] = inspect_media(frame, ffmpeg, ffprobe, size=(320, 180))
    if args.video_preset:
        preset = args.video_preset.resolve(strict=True)
        require(preset.is_file() and preset.suffix.lower() == ".epr", "An Adobe .epr encoder preset is required")
        output = work / "render.mp4"
        await rpc("exportSequence", **target, timeout=240, outputFile=str(output), presetFile=str(preset))
        wait_for_artifact(output, 240)
        data = inspect_media(output, ffmpeg, ffprobe, require_audio=True)
        require(float(data["format"]["duration"]) >= 3.8, "Rendered duration is shorter than the synthetic source")
        report["render_probe"] = data
    else:
        report["not_run"]["video_render"] = "Supply a local H.264 + AAC .epr with --video-preset."

    saved = await rpc("saveProject", **project_target)
    require(Path(saved["path"]).samefile(original), "Saved path changed")
    wait_for_artifact(original, 20)
    copy = work / "reopen.prproj"
    copy_result = await rpc("saveProjectAs", **project_target, path=str(copy))
    wait_for_artifact(copy, 20)
    await rpc("closeProject", projectGuid=copy_result["guid"], expectedPath=str(copy))
    reopened = await rpc("openProject", path=str(copy))
    state = await rpc("projectState", projectGuid=reopened["guid"])
    reopened_sequences = [row for row in state["sequences"] if row["name"] == sequence["name"]]
    require(len(reopened_sequences) == 1, "Original sequence missing or ambiguous in reopened project")
    reopened_timeline = await rpc("listTimeline", projectGuid=reopened["guid"], sequenceGuid=reopened_sequences[0]["guid"])
    require(reopened_timeline["videoTracks"][0]["items"][0]["name"] == "합성 시험", "Edited native timeline did not survive reopen")
    require(len(reopened_timeline["audioTracks"][0]["items"]) == 1, "Audio clip did not survive reopen")
    require(reopened_timeline["videoTracks"][0]["items"][0]["times"]["start"]["ticks"] ==
            reopened_timeline["audioTracks"][0]["items"][0]["times"]["start"]["ticks"],
            "Linked A/V batch move did not survive native project reopen")
    require(reopened_timeline["videoTracks"][0]["items"][0]["start"] ==
            reopened_timeline["audioTracks"][0]["items"][0]["start"] == 0.5,
            "Reopened linked clips lost the requested half-second offset")
    await rpc("closeProject", projectGuid=reopened["guid"], expectedPath=str(copy))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-disposable-host-tests", action="store_true")
    parser.add_argument("--output-root", type=Path)
    parser.add_argument("--secret-file", type=Path)
    parser.add_argument("--uri", default="ws://127.0.0.1:8766")
    parser.add_argument("--ffmpeg", default="ffmpeg")
    parser.add_argument("--ffprobe", default="ffprobe")
    parser.add_argument("--video-effect", help="Installed Premiere video effect match name")
    parser.add_argument("--video-preset", type=Path, help="Local H.264/AAC Adobe encoder preset (.epr)")
    args = parser.parse_args()
    if not args.run_disposable_host_tests:
        print("NOT_RUN: pass --run-disposable-host-tests in a licensed Windows or macOS host session.")
        return 2
    if sys.platform not in {"win32", "darwin"}:
        print(f"BLOCKED: Premiere Pro native host integration is unavailable on {sys.platform}.")
        return 2
    uri = urlsplit(args.uri)
    if uri.scheme != "ws" or uri.hostname not in {"127.0.0.1", "localhost", "::1"} or uri.username or uri.password:
        parser.error("--uri must name a local loopback WebSocket broker")
    if not args.output_root or not args.secret_file:
        parser.error("--output-root and --secret-file are required")
    root = args.output_root.resolve(strict=True)
    if not root.is_dir():
        parser.error("--output-root must be an existing directory")
    work = Path(tempfile.mkdtemp(prefix="premiere-host-", dir=root)).resolve()
    report = {
        "status": "RUNNING",
        "operations": [],
        "not_run": {
            "linked_selection_identity": "Track continuity is verified separately for audio and video; native link identity is pending.",
            "split_trim_move_delete_and_ripple": "Paired move and inward trim, paired ripple removal, and exact-edge Insert/Overwrite modes are verified by dedicated host evidence. Split/roll/slip/slide and automatic native link discovery still require expanded fixtures.",
            "keyframes_and_ame": "Animated effect round trips, AME completion and cancellation require expanded fixtures.",
            "remaining_capabilities": "Scope is limited to the operations and media checks recorded in this harness."
        }
    }
    write_report(work, report)
    try:
        asyncio.run(verify_premiere(args, work, report))
        report["status"] = "PASS_FOR_EXECUTED_CHECKS"
    except (OSError, KeyError, IndexError, RuntimeError, subprocess.SubprocessError, ValueError) as error:
        report["status"] = "FAIL"
        report["error"] = str(error)
    finally:
        write_report(work, report)
        print(f"{report['status']}: {work / 'evidence.json'}")
    return 0 if report["status"] == "PASS_FOR_EXECUTED_CHECKS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
