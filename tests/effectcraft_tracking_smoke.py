#!/usr/bin/env python3
"""Verify measured similarity transforms across an occlusion in EffectCraft."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

import cv2
import numpy as np


ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--work-dir", type=Path)
    args = parser.parse_args()
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        parser.error("FFmpeg is required")
    job = Path(tempfile.mkdtemp(prefix="effectcraft-tracking-smoke-", dir=args.work_dir))
    (job / "plans").mkdir()
    (job / "plans/init_state.json").write_text(
        json.dumps({"editor_priority": "crafting-first", "machine_state_dir": str(args.state_dir.resolve())}),
        encoding="utf-8",
    )
    rng = np.random.default_rng(17)
    target = cv2.GaussianBlur(rng.integers(32, 224, size=(95, 120), dtype="uint8"), (3, 3), 0)
    frames = []
    for index in range(16):
        frame = np.full((180, 320), 100, dtype="uint8")
        if index not in (7, 8, 9):
            x, y = 60 + index * 2, 35 + index
            frame[y:y + 95, x:x + 120] = target
        frames.append(frame.tobytes())
    plate, evidence = job / "plate.mp4", job / "measured.json"
    subprocess.run([
        ffmpeg, "-v", "error", "-f", "rawvideo", "-pix_fmt", "gray", "-s", "320x180", "-r", "12",
        "-i", "-", "-pix_fmt", "yuv420p", "-c:v", "libx264", str(plate),
    ], input=b"".join(frames), check=True, timeout=30)
    result = subprocess.run([
        sys.executable, str(ROOT / "runtime/track_motion.py"), str(plate), "--mode", "similarity",
        "--roi", "64", "37", "120", "95", "--start", "2", "--count", "14", "--out", str(evidence),
        "--effectcraft-job", str(job),
    ], capture_output=True, text=True, timeout=180)
    print(result.stdout or result.stderr, end="")
    measurements = json.loads(evidence.read_text(encoding="utf-8"))
    native = measurements["effectCraft"]
    if (result.returncode != 2 or measurements["state"] != "PARTIAL"
            or measurements["observedSpans"] != [[2, 7], [10, 16]]
            or native["status"] != "REOPENED_PROPERTIES_VERIFIED"
            or native["editableSpans"] != 2 or native["editableKeys"] != 33):
        raise RuntimeError(f"Unexpected track or native verification result: {native}")
    for row in measurements["samples"]:
        index = row["sourceFrame"]
        if index not in (7, 8, 9):
            x, y = row["points"][4]
            if abs(x - (120 + 2 * index)) > 1 or abs(y - (82.5 + index)) > 1:
                raise RuntimeError(f"Incorrect measured position at frame {index}")
    print(json.dumps(native))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
