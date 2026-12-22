"""Render and independently verify one existing After Effects composition."""
from __future__ import annotations

import argparse
from fractions import Fraction
import json
from pathlib import Path
import shutil
import subprocess
import tempfile

from managed_release import sha256_file
from media_evidence import LOCAL_INPUT, decoded_frame_count, first_stream, probe_media, stream_map, write_json
from platform_support import find_adobe_tool


def render_project(aerender, ffmpeg, ffprobe, project, comp, template, extension,
                   directory, expected_frames, expected_rate, expected_raster, timeout, *, serial=False):
    source = project.resolve(strict=True)
    if source.suffix.lower() != ".aep" or not source.is_file():
        raise ValueError("An existing native .aep file is required")
    if not extension.startswith(".") or not extension[1:].isascii() or not extension[1:].isalnum():
        raise ValueError("Expected one single-file output extension")
    if not comp.strip() or not template.strip() or expected_frames <= 0 or expected_rate <= 0:
        raise ValueError("Composition, output module, decoded frame count and frame rate are required")
    if min(expected_raster) <= 0 or not 0 < timeout <= 86400:
        raise ValueError("Raster dimensions and timeout must be positive")
    source_hash = sha256_file(source)
    workspace = Path(tempfile.mkdtemp(prefix="aerender-", dir=directory.resolve(strict=True)))
    artifact = workspace / ("render" + extension.lower())
    log = workspace / "aerender.log"
    receipt = {"ok": False, "status": "RENDERING", "workspace": str(workspace),
               "project": str(source), "projectSha256": source_hash, "log": str(log),
               "multiFrameRendering": "OFF" if serial else "HOST_DEFAULT"}
    evidence = workspace / "receipt.json"
    write_json(evidence, receipt)
    command = [aerender, "-project", str(source), "-comp", comp, "-OMtemplate", template,
               "-output", str(artifact), "-close", "DO_NOT_SAVE_CHANGES"]
    if serial:
        command.extend(("-mfr", "OFF", "100"))
    try:
        with log.open("xb") as handle:
            result = subprocess.run(command, stdout=handle, stderr=subprocess.STDOUT, timeout=timeout)
        if result.returncode:
            raise ValueError(f"aerender exited with status {result.returncode}")
        if not artifact.is_file() or artifact.is_symlink() or not artifact.stat().st_size:
            raise ValueError("aerender did not write the exact requested single-file output")
        if sha256_file(source) != source_hash:
            raise ValueError("Project changed during render")
        probe = probe_media(ffprobe, artifact)
        if not probe["ok"]:
            raise ValueError(f"Cannot inspect the rendered artifact: {probe['error']}")
        details = probe["data"]
        video = first_stream(details, "video")
        if (not video or (video["width"], video["height"]) != expected_raster or
                any(Fraction(video.get(field) or "0") != expected_rate for field in ("avg_frame_rate", "r_frame_rate"))):
            raise ValueError("Decoded raster or frame rate differs from the request")
        frames = decoded_frame_count(ffprobe, artifact, video)
        if frames != expected_frames:
            raise ValueError(f"Decoded frame count is {frames}, expected {expected_frames}")
        audio = first_stream(details, "audio")
        result = subprocess.run([ffmpeg, "-nostdin", "-v", "error", "-xerror", *LOCAL_INPUT, "-i", str(artifact),
                                 *stream_map(video), *(stream_map(audio) if audio else []), "-f", "null", "-"],
                                capture_output=True, timeout=timeout)
        if result.returncode or result.stderr.strip():
            raise ValueError("Independent audiovisual decode failed: " + result.stderr.decode(errors="replace")[-2000:])
        receipt.update(ok=True, status="VERIFIED", render=str(artifact), renderSha256=sha256_file(artifact),
                       decodedVideoFrames=frames, video=video, audio=audio)
    except subprocess.TimeoutExpired as exc:
        receipt.update(status="UNKNOWN_OUTCOME", error=str(exc))
    except (OSError, ValueError, ArithmeticError, subprocess.SubprocessError) as exc:
        receipt.update(status="FAILED", error=str(exc))
    write_json(evidence, receipt)
    return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", type=Path)
    parser.add_argument("--comp", required=True)
    parser.add_argument("--output-template", required=True)
    parser.add_argument("--extension", required=True)
    parser.add_argument("--output-directory", required=True, type=Path)
    parser.add_argument("--frames", required=True, type=int)
    parser.add_argument("--fps", required=True, type=Fraction)
    parser.add_argument("--raster", required=True, nargs=2, type=int, metavar=("WIDTH", "HEIGHT"))
    parser.add_argument("--timeout", type=float, default=600)
    parser.add_argument("--serial", action="store_true", help="Disable multi-frame rendering for this native render")
    args = parser.parse_args()
    executables = (find_adobe_tool("aerender"), shutil.which("ffmpeg"), shutil.which("ffprobe"))
    if not all(executables):
        parser.error("aerender, FFmpeg and FFprobe are required")
    try:
        receipt = render_project(*executables, args.project, args.comp, args.output_template, args.extension,
                                 args.output_directory, args.frames, args.fps, tuple(args.raster), args.timeout,
                                 serial=args.serial)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    print(json.dumps(receipt, ensure_ascii=True, indent=2))
    raise SystemExit(0 if receipt["ok"] else 2)


if __name__ == "__main__":
    main()
