#!/usr/bin/env python3
"""Estimate a fixed camera's intrinsics and lens distortion from a filmed checkerboard."""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import shutil
import subprocess

from managed_release import sha256_file
from reconstruct_reference import publish_new
from track_motion import decode_window


MAX_FRAMES = 360
MAX_VIEWS = 60
MIN_VIEWS = 12


def board_observations(cv, np, frames, columns, rows, step):
    views = []
    for index in range(0, len(frames), step):
        found, corners = cv.findChessboardCornersSB(frames[index], (columns, rows), cv.CALIB_CB_ACCURACY)
        if not found:
            continue
        pixels = corners.reshape(-1, 2)
        diagonal = cv.norm(pixels[0], pixels[-1], cv.NORM_L2)
        if diagonal < 0.12 * min(frames[index].shape):
            continue
        # A repeated view adds no independent geometric constraint. The detector
        # may reverse the indexing of the same symmetric board.
        if any(min(np.sqrt(np.mean((pixels - old) ** 2)), np.sqrt(np.mean((pixels[::-1] - old) ** 2))) < 3
               for _, old in views):
            continue
        views.append((index, pixels))
    return views


def held_out_errors(cv, np, world, images, matrix, distortion, parity):
    result = []
    for index, pixels in images:
        ok, rotation, translation = cv.solvePnP(world[parity], pixels[parity], matrix, distortion,
                                               flags=cv.SOLVEPNP_ITERATIVE)
        if not ok:
            raise ValueError(f"Could not solve held-out frame pose at relative frame {index}")
        predicted = cv.projectPoints(world[~parity], rotation, translation, matrix, distortion)[0].reshape(-1, 2)
        residuals = np.linalg.norm(predicted - pixels[~parity], axis=1)
        result.append({"frame": index, "rmsPx": float(np.sqrt(np.mean(residuals ** 2))),
                       "maxPx": float(residuals.max())})
    return result


def fit_lens(cv, np, views, raster, columns, rows, square_mm, max_error):
    width, height = raster
    world = np.zeros((columns * rows, 3), np.float32)
    grid = np.mgrid[0:columns, 0:rows].T.reshape(-1, 2)
    world[:, :2] = grid * square_mm
    train = [pixels for i, (_, pixels) in enumerate(views) if i % 4 != 3]
    validation = [view for i, view in enumerate(views) if i % 4 == 3]
    points = np.concatenate(train)
    hull_coverage = cv.contourArea(cv.convexHull(points)) / (width * height)
    if len(views) < MIN_VIEWS or hull_coverage < 0.30:
        raise ValueError("Capture at least 12 distinct board poses that cover the raster")
    parity = grid.sum(axis=1) % 2 == 0
    candidates = []
    for model, flags in [
        ("brown_conrady_k1_k2_p1_p2", cv.CALIB_FIX_K3),
        ("pinhole", cv.CALIB_FIX_K3 | cv.CALIB_FIX_K2 | cv.CALIB_FIX_K1 | cv.CALIB_ZERO_TANGENT_DIST),
    ]:
        rms, matrix, distortion, rotations, _ = cv.calibrateCamera(
            [world] * len(train), train, raster, None, None, flags=flags,
        )
        if not all(np.isfinite(x).all() for x in (rms, matrix, distortion)):
            continue
        fx, fy, cx, cy = matrix[0, 0], matrix[1, 1], matrix[0, 2], matrix[1, 2]
        if not (min(fx, fy) > min(width, height) / 8 and 0 < cx < width and 0 < cy < height
                and 0.8 < fx / fy < 1.2):
            continue
        normals = np.array([cv.Rodrigues(rotation)[0][:, 2] for rotation in rotations])
        if np.linalg.eigvalsh(np.cov(normals[:, :2].T))[0] < 0.005:
            continue
        errors = held_out_errors(cv, np, world, validation, matrix, distortion, parity)
        mean = math.sqrt(sum(row["rmsPx"] ** 2 for row in errors) / len(errors))
        candidates.append({"model": model, "intrinsics": matrix.tolist(), "coefficients": distortion.ravel().tolist(),
                           "trainingRmsPx": float(rms), "heldOutRmsPx": mean, "heldOutFrames": errors})
    if not candidates:
        raise ValueError("Lens fit was degenerate; vary checkerboard tilt on both axes and keep the same lens settings")
    candidates.sort(key=lambda row: row["heldOutRmsPx"])
    best = candidates[0]
    if len(candidates) == 2 and best["model"] != "pinhole" and candidates[1]["heldOutRmsPx"] - best["heldOutRmsPx"] < 0.05:
        best = candidates[1]
    if (not math.isfinite(best["heldOutRmsPx"]) or best["heldOutRmsPx"] > max_error
            or any(row["rmsPx"] > max_error * 2 for row in best["heldOutFrames"])):
        raise ValueError("Held-out board points exceed the requested reprojection tolerance")
    return best, candidates, hull_coverage


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("video", type=Path)
    parser.add_argument("--inner-corners", type=int, nargs=2, metavar=("COLUMNS", "ROWS"), required=True)
    parser.add_argument("--square-mm", type=float, required=True)
    parser.add_argument("--start-frame", type=int, default=0)
    parser.add_argument("--frame-count", type=int, required=True)
    parser.add_argument("--sample-step", type=int, default=4)
    parser.add_argument("--max-reprojection-px", type=float, default=1.0)
    parser.add_argument("--ffmpeg", default=shutil.which("ffmpeg"))
    parser.add_argument("--ffprobe", default=shutil.which("ffprobe"))
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    try:
        if not args.ffmpeg or not args.ffprobe:
            raise ValueError("FFmpeg and FFprobe are required")
        if (not 0 <= args.start_frame or not 1 <= args.frame_count <= MAX_FRAMES or not 1 <= args.sample_step
                or not MIN_VIEWS <= math.ceil(args.frame_count / args.sample_step) <= MAX_VIEWS):
            raise ValueError(f"Use a window of at most {MAX_FRAMES} frames and sample {MIN_VIEWS}–{MAX_VIEWS} views")
        columns, rows = args.inner_corners
        if (not all(4 <= count <= 20 for count in (columns, rows)) or not 0.1 <= args.square_mm <= 1000
                or not 0.05 <= args.max_reprojection_px <= 10):
            raise ValueError("Check the board dimensions, physical square size and reprojection tolerance")
        try:
            import cv2 as cv
            import numpy as np
        except ImportError as exc:
            raise ValueError("Lens calibration requires OpenCV and NumPy") from exc
        video = args.video.resolve(strict=True)
        digest = sha256_file(video)
        frames, width, height, rate = decode_window(args.ffmpeg, args.ffprobe, video, args.start_frame,
                                                    args.frame_count, np)
        if sha256_file(video) != digest:
            raise ValueError("Calibration footage changed during analysis")
        raster = (frames.shape[2], frames.shape[1])
        views = board_observations(cv, np, frames, columns, rows, args.sample_step)
        if len(views) < MIN_VIEWS:
            raise ValueError(f"Detected only {len(views)} usable board views; need at least {MIN_VIEWS}")
        try:
            best, candidates, coverage = fit_lens(cv, np, views, raster, columns, rows, args.square_mm,
                                                  args.max_reprojection_px * max(raster[0] / width, raster[1] / height))
        except cv.error as exc:
            raise ValueError(f"OpenCV could not calibrate the sampled checkerboard poses: {exc}") from exc
        matrix = np.asarray(best["intrinsics"]) * np.array([width / raster[0], height / raster[1], 1])[:, None]
        evidence = {
            "ok": True, "status": "CALIBRATION_VALIDATED", "path": str(video), "sha256": digest,
            "sourceRaster": [width, height], "analysisRaster": list(raster), "sourceRate": str(rate),
            "firstFrame": args.start_frame, "sampleStepFrames": args.sample_step,
            "validBoardFrames": [args.start_frame + index for index, _ in views], "trainingHullCoverage": coverage,
            "board": {"innerCorners": [columns, rows], "squareMm": args.square_mm},
            "model": best["model"], "cameraMatrixPx": matrix.tolist(),
            "distortionCoefficientOrder": ["k1", "k2", "p1", "p2", "k3"], "distortion": best["coefficients"],
            "modelValidationAnalysisPixels": candidates,
            "validFor": "Fixed focus, zoom, raster and stabilization settings used in the calibration footage",
        }
        publish_new(args.out, evidence)
        print(json.dumps({"ok": True, "report": str(args.out)}))
        return 0
    except (OSError, ValueError, ArithmeticError, subprocess.SubprocessError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
