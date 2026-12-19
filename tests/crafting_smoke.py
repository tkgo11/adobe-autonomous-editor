#!/usr/bin/env python3
"""Opt-in smoke test for trusted local Crafting CLIs with disposable media."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def run(root, tool, *args):
    result = subprocess.run(
        [str(tool), *args], cwd=root, stdin=subprocess.DEVNULL, capture_output=True, timeout=90,
    )
    if result.returncode:
        diagnostic = result.stderr.decode(errors="replace").strip()
        raise RuntimeError(f"{tool.name} {args[0]} failed ({result.returncode}): {diagnostic[-1000:]}")
    return result.stdout


def run_json(root, tool, *args):
    return json.loads(run(root, tool, *args))


def existing_tool(path):
    tool = path.expanduser().resolve(strict=True)
    require(tool.is_file(), f"Executable must be a file: {tool}")
    return tool


def digest(path):
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def filmcraft_test(root, filmcraft, ffmpeg, ffprobe):
    media = root / "synthetic.mp4"
    project = root / "synthetic.fcproj"
    export = root / "filmcraft-export.mp4"
    data_dir = ("--data-dir", str(root / "filmcraft-data"))
    open_project = (*data_dir, "--project", str(project))
    run(
        root, ffmpeg, "-v", "error", "-f", "lavfi", "-i", "color=c=red:s=160x90:r=25:d=1",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=1", "-c:v", "libx264",
        "-pix_fmt", "yuv420p", "-c:a", "aac", str(media),
    )
    imported = run_json(root, filmcraft, *data_dir, "--save-as", str(project), "import", str(media))
    require(not imported["errors"] and len(imported["items"]) == 1, "Expected one imported media item")
    item_id = imported["items"][0]
    saved_project = run_json(root, filmcraft, *open_project, "inspect", "project")
    items = saved_project["root"]["children"]
    require(
        len(items) == 1 and items[0]["item"] == item_id and items[0]["name"] == media.name,
        "Reopened project did not contain the imported media",
    )

    sequence_parameters = json.dumps({"items": [item_id]})
    run(root, filmcraft, *open_project, "--save", "exec", "file.newSequenceFromClip", sequence_parameters)
    sequence = run_json(root, filmcraft, *open_project, "inspect", "sequence")
    require(sequence["durationFrames"] == 25, "Reopened sequence duration differs from the fixture")
    require(sequence["settings"]["frame_rate"] == {"num": 25, "den": 1}, "Unexpected sequence frame rate")
    audio = [item for track in sequence["audio"] for item in track["items"]]
    video = [item for track in sequence["video"] for item in track["items"]]
    require(len(audio) == 1 and len(video) == 1, "Expected one persisted clip of each media type")
    require(audio[0]["item"] == video[0]["item"] == item_id, "Timeline clips do not reference the imported media")
    require(bool(audio[0]["link"]) and audio[0]["link"] == video[0]["link"], "Persisted clips lost A/V linkage")
    require(
        (audio[0]["startFrame"], audio[0]["endFrame"]) == (video[0]["startFrame"], video[0]["endFrame"]) == (0, 25),
        "Persisted A/V clip bounds disagree with the fixture",
    )

    run(root, filmcraft, *open_project, "export", str(export), "--format", "h264", "--gpu-rendering", "off")
    probe = run_json(
        root, ffprobe, "-v", "error", "-show_entries",
        "format=duration:stream=codec_type,codec_name,width,height,r_frame_rate,sample_rate", "-of", "json", str(export),
    )
    require(len(probe["streams"]) == 2, "Export does not contain exactly two A/V streams")
    streams = {row["codec_type"]: row for row in probe["streams"]}
    expected_video = {"codec_type": "video", "codec_name": "h264", "width": 160, "height": 90, "r_frame_rate": "25/1"}
    require(streams["video"] == expected_video, "Incorrect FilmCraft video export format")
    require(
        streams["audio"]["codec_name"] == "aac" and streams["audio"]["sample_rate"] == "48000",
        "Incorrect FilmCraft audio export format",
    )
    duration = float(probe["format"]["duration"])
    require(abs(duration - 1) <= 0.04, "Export duration differs by more than a frame")
    run(root, ffmpeg, "-v", "error", "-xerror", "-i", str(export), "-f", "null", "-")
    return {
        "frames": sequence["durationFrames"], "linked_av": True,
        "full_decode": True, "media": probe, "sha256": digest(export),
    }


def effectcraft_test(root, effectcraft, ffmpeg, ffprobe):
    project = root / "synthetic.ecproj"
    frame = root / "effectcraft-frame.png"
    run(
        root, effectcraft, "run", "comp.new",
        json.dumps({"name": "Synthetic", "width": 160, "height": 90, "frameRate": 25, "duration": 1}),
        "layer.newSolid", json.dumps({"name": "Patch", "width": 160, "height": 90, "color": [1, 0, 0]}),
        "--empty", "--save-as", str(project), "--json",
    )
    info = run_json(root, effectcraft, "info", "--project", str(project), "--json")
    comp = info["activeComp"]
    require(
        comp["name"] == "Synthetic" and (comp["width"], comp["height"]) == (160, 90)
        and (comp["frameRate"], comp["duration"]) == (25, 1),
        "Reopened composition differs from the fixture",
    )
    require(
        [(layer["name"], layer["type"]) for layer in comp["layers"]] == [("Patch", "Solid")],
        "Reopened composition did not contain the solid color layer",
    )
    rendered = run_json(
        root, effectcraft, "render-frame", "--project", str(project), "--comp", "Synthetic",
        "--frame", "12", "--out", str(frame), "--json",
    )
    require(
        rendered["comp"] == comp["id"] and abs(rendered["time"] - 12 / 25) <= 1e-6,
        "Frame result points at a different composition or time",
    )
    probe = run_json(
        root, ffprobe, "-v", "error", "-show_entries", "stream=codec_name,width,height", "-of", "json", str(frame),
    )
    require(probe["streams"] == [{"codec_name": "png", "width": 160, "height": 90}], "Incorrect EffectCraft PNG format")
    pixel = run(
        root, ffmpeg, "-v", "error", "-i", str(frame), "-vf", "crop=1:1:80:45,format=rgb24",
        "-frames:v", "1", "-f", "rawvideo", "-",
    )
    require(pixel == bytes((255, 0, 0)), "Unexpected rendered pixel at the center of the solid layer")
    return {"frame": 12, "center_pixel_rgb": list(pixel), "media": probe, "sha256": digest(frame)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--filmcraft", required=True, type=Path, help="locally trusted FilmCraft CLI executable")
    parser.add_argument("--effectcraft", required=True, type=Path, help="locally trusted EffectCraft CLI executable")
    parser.add_argument("--scratch-root", type=Path, default=Path.cwd(), help="existing directory for disposable fixtures")
    args = parser.parse_args()
    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        parser.error("ffmpeg (with libx264/AAC) and ffprobe must be installed on PATH")

    filmcraft = existing_tool(args.filmcraft)
    effectcraft = existing_tool(args.effectcraft)
    ffmpeg = existing_tool(Path(ffmpeg))
    ffprobe = existing_tool(Path(ffprobe))
    scratch_root = args.scratch_root.resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="crafting-smoke-", dir=scratch_root) as directory:
        root = Path(directory)
        report = {
            "filmcraft": filmcraft_test(root, filmcraft, ffmpeg, ffprobe),
            "effectcraft": effectcraft_test(root, effectcraft, ffmpeg, ffprobe),
        }
        for name, cli in (("filmcraft", filmcraft), ("effectcraft", effectcraft)):
            report[name]["cli_version"] = run(root, cli, "--version").decode().strip()
        print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
