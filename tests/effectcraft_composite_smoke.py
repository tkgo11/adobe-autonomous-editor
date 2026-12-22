#!/usr/bin/env python3
"""Exercise the real native EffectCraft chroma-key workflow with moving footage."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, required=True, help="Machine state containing the managed EffectCraft release")
    parser.add_argument("--work-dir", type=Path, help="Parent directory where fixtures and receipts are retained")
    args = parser.parse_args()
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        parser.error("FFmpeg is required")

    work = Path(tempfile.mkdtemp(prefix="effectcraft-composite-smoke-", dir=args.work_dir))
    job = work / "job"
    (job / "plans").mkdir(parents=True)
    (job / "plans/init_state.json").write_text(
        json.dumps({"editor_priority": "crafting-first", "machine_state_dir": str(args.state_dir.resolve())}),
        encoding="utf-8",
    )
    foreground, background = work / "fg.mp4", work / "bg.mp4"
    common = [ffmpeg, "-v", "error", "-f", "lavfi"]
    encode = ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest"]
    subprocess.run([
        *common, "-i", "color=lime:s=160x90:r=12:d=1", "-f", "lavfi", "-i", "color=red:s=60x50:r=12:d=1",
        "-f", "lavfi", "-i", "sine=f=440:r=48000:d=1", "-filter_complex", "[0:v][1:v]overlay=x=25+36*t:y=20",
        "-map", "2:a", *encode, str(foreground),
    ], check=True, timeout=30)
    subprocess.run([
        *common, "-i", "color=gray:s=160x90:r=12:d=1", "-f", "lavfi", "-i", "sine=f=880:r=48000:d=1",
        *encode, str(background),
    ], check=True, timeout=30)

    run = subprocess.run([
        sys.executable, str(ROOT / "runtime/composite_green_screen.py"), str(foreground), str(background),
        "--job-root", str(job), "--extension", ".mov",
    ], capture_output=True, text=True, check=False, timeout=180)
    print(run.stdout or run.stderr, end="")
    if run.returncode:
        return run.returncode
    result = json.loads(run.stdout)
    if result["engine"] != "effectcraft" or result["frames"] != 12 or not result["ok"]:
        raise RuntimeError("Expected an editable EffectCraft project and verified 12-frame composite")

    def pcm(path):
        return subprocess.run([
            ffmpeg, "-v", "error", "-ss", "0.1", "-i", path, "-map", "0:a:0", "-t", "0.8",
            "-ac", "1", "-ar", "48000", "-f", "s16le", "-",
        ], check=True, capture_output=True, timeout=30).stdout

    def samples(path):
        return [frame[0] for frame in struct.iter_unpack("<h", pcm(path))]

    source = samples(str(foreground))
    composite = samples(result["render"])
    if len(source) != 38400 or len(composite) != len(source):
        raise RuntimeError("Decoded audio is missing prescribed samples")
    peak = sum(x * y for x, y in zip(source, composite, strict=True))
    scale = (sum(x * x for x in source) * sum(y * y for y in composite)) ** 0.5
    if not scale or peak / scale < 0.995:
        raise RuntimeError("Composite audio does not match the foreground at the same sample offsets")
    print(json.dumps({"foregroundAudioSimilarity": peak / scale, "sampleRate": 48000, "decodedSamples": len(composite)}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
