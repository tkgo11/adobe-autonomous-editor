#!/usr/bin/env python3
"""Recover measured image tracks and camera poses from a local shot."""
from __future__ import annotations

import argparse
from fractions import Fraction
import json
import math
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

from crafting_apps import discover, probe, run_cli
from managed_release import fallback_state_directory, sha256_file
from infer_camera_intrinsics import infer_intrinsics
from media_evidence import LOCAL_INPUT, ensure_distinct_output, first_stream, probe_media, stream_map, write_json
from platform_support import find_adobe_tool
from produce_single_camera import checked_directory

MAX_FRAMES = 600
MAX_DIMENSION = 960
MIN_MATCHES = 12
REPROJECTION_LIMIT = 2.0


def decode_window(ffmpeg, ffprobe, path, start, count, np):
    inspected = probe_media(ffprobe, path)
    if not inspected["ok"]:
        raise ValueError(inspected["error"])
    stream = first_stream(inspected["data"], "video")
    if not stream:
        raise ValueError("Tracking requires a video stream")
    if stream.get("sample_aspect_ratio", "1:1") not in ("1:1", "N/A"):
        raise ValueError("Tracking requires a square-pixel raster")
    if (stream.get("tags", {}).get("rotate", "0") != "0"
            or any(float(side.get("rotation", 0)) != 0 for side in stream.get("side_data_list", []))):
        raise ValueError("Normalize video rotation before tracking")
    width, height = stream["width"], stream["height"]
    rate = Fraction(stream.get("avg_frame_rate", "0/1"))
    if not 0 < rate <= 240 or min(width, height) < 32:
        raise ValueError("Unsupported frame rate or raster")
    scale = min(1.0, MAX_DIMENSION / max(width, height))
    dw, dh = round(width * scale), round(height * scale)
    if min(dw, dh) < 32:
        raise ValueError("Tracking raster is too narrow after analysis scaling")
    result = subprocess.run([
        ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "info", "-xerror", "-noautorotate",
        *LOCAL_INPUT, "-i", str(path), *stream_map(stream), "-an", "-sn", "-dn",
        "-vf", f"trim=start_frame={start}:end_frame={start+count},setpts=PTS-STARTPTS,"
               f"scale={dw}:{dh}:flags=area,format=gray,showinfo",
        "-fps_mode", "passthrough", "-frames:v", str(count), "-threads:v", "1",
        "-f", "rawvideo", "pipe:1",
    ], capture_output=True, timeout=600)
    log = result.stderr.decode(errors="replace")
    if result.returncode:
        raise ValueError(f"FFmpeg tracking decode failed: {log[-3000:]}")
    base = re.search(r"config in time_base:\s*(\d+/\d+)", log)
    pts = [int(pts) for pts in re.findall(r"\bn:\s*\d+\s+pts:\s*(-?\d+)\s+pts_time:", log)]
    if len(pts) != count or len(result.stdout) != dw * dh * count or not base:
        raise ValueError("The requested tracking window did not decode completely")
    timebase = Fraction(base.group(1))
    if timebase <= 0 or any(abs(timebase * pts[i] - i / rate) > min(timebase, 1 / (8 * rate))
                             for i in range(count)):
        raise ValueError("Tracking window is not aligned to the reported constant frame grid")
    frames = np.frombuffer(result.stdout, dtype=np.uint8).reshape(count, dh, dw)
    return frames, width, height, rate


def anchor_matches(cv, np, reference, current):
    left, ld = reference
    right, rd = current
    if ld is None or rd is None or min(len(ld), len(rd)) < 2:
        empty = np.empty((0, 2), np.float64)
        return empty, empty, np.empty(0, dtype=int)
    matcher = cv.BFMatcher(cv.NORM_L2)

    def distinctive(first, second):
        return {m.queryIdx: m.trainIdx for m, n in matcher.knnMatch(first, second, k=2)
                if m.distance < 0.75 * n.distance}

    forward = distinctive(ld, rd)
    backward = distinctive(rd, ld)
    indices = np.array([i for i, j in forward.items() if backward.get(j) == i], dtype=int)
    destinations = [forward[i] for i in indices]
    return (np.array([left[i].pt for i in indices], dtype=float).reshape(-1, 2),
            np.array([right[i].pt for i in destinations], dtype=float).reshape(-1, 2),
            indices)


def hull_area(cv, np, points):
    return cv.contourArea(cv.convexHull(np.asarray(points, dtype=np.float32)))


def project(np, matrix, points):
    transformed = np.column_stack((points, np.ones(len(points)))) @ matrix.T
    divisors = transformed[:, 2]
    if (not np.isfinite(transformed).all() or np.min(np.abs(divisors)) < 1e-8
            or np.min(divisors) * np.max(divisors) <= 0):
        return None
    return transformed[:, :2] / divisors[:, None]


def image_track(cv, np, mode, source, target, corners):
    if len(source) < MIN_MATCHES:
        return None
    if mode == "planar":
        matrix, inliers = cv.findHomography(source, target, cv.RANSAC, REPROJECTION_LIMIT)
    else:
        affine, inliers = cv.estimateAffinePartial2D(
            source, target, method=cv.RANSAC, ransacReprojThreshold=REPROJECTION_LIMIT)
        matrix = np.vstack((affine, [0, 0, 1])) if affine is not None else None
    if matrix is None or inliers is None:
        return None
    keep = inliers.ravel().astype(bool)
    if keep.sum() < MIN_MATCHES or keep.mean() < .6:
        return None
    area = hull_area(cv, np, corners)
    if hull_area(cv, np, source[keep]) < .12 * area:
        return None
    mapped = project(np, matrix, np.vstack((corners, corners.mean(axis=0))))
    predicted = project(np, matrix, source[keep])
    if mapped is None or predicted is None:
        return None
    relative_area = hull_area(cv, np, mapped[:4]) / area
    if not .08 <= relative_area <= 12 or np.max(np.abs(mapped)) > 8 * MAX_DIMENSION:
        return None
    if not cv.isContourConvex(mapped[[0, 1, 3, 2]].astype(np.float32)):
        return None
    if cv.contourArea(mapped[[0, 1, 3, 2]].astype(np.float32), oriented=True) <= 0:
        return None
    error = np.linalg.norm(predicted - target[keep], axis=1)
    if np.percentile(error, 90) > REPROJECTION_LIMIT:
        return None
    return {
        "points": mapped.tolist(), "matrixInAnalysisPixels": matrix.tolist(), "inliers": int(keep.sum()),
        "matches": len(source), "p90AnalysisReprojectionPx": float(np.percentile(error, 90)),
    }


def camera_bootstrap(cv, np, calibration, source, target, indices):
    if len(source) < 2 * MIN_MATCHES:
        return None
    _, plane = cv.findHomography(source, target, cv.RANSAC, REPROJECTION_LIMIT)
    if plane is not None and plane.mean() >= .9:
        return None
    essential, mask = cv.findEssentialMat(
        source, target, calibration, method=cv.RANSAC, prob=.999, threshold=1.0)
    if essential is None or essential.shape != (3, 3):
        return None
    _, rotation, translation, passed = cv.recoverPose(
        essential, source, target, calibration, mask=mask)
    passed = passed.ravel().astype(bool)
    if passed.sum() < 2 * MIN_MATCHES or passed.mean() < .55:
        return None
    a, b, indices = source[passed], target[passed], indices[passed]
    p0 = calibration @ np.column_stack((np.eye(3), np.zeros(3)))
    p1 = calibration @ np.column_stack((rotation, translation))
    homogeneous = cv.triangulatePoints(p0, p1, a.T, b.T).T
    finite = np.abs(homogeneous[:, 3]) > 1e-9
    points = homogeneous[finite, :3] / homogeneous[finite, 3, None]
    a, b, indices = a[finite], b[finite], indices[finite]
    a3 = points
    b3 = (rotation @ points.T + translation).T
    ray_b = b3 @ rotation
    rays = (a3 * ray_b).sum(axis=1) / (np.linalg.norm(a3, axis=1) * np.linalg.norm(ray_b, axis=1))
    angle = np.degrees(np.arccos(np.clip(rays, -1, 1)))
    with np.errstate(divide="ignore", invalid="ignore"):
        a_uv = a3 @ calibration.T
        b_uv = b3 @ calibration.T
        errors = np.maximum(np.linalg.norm(a_uv[:, :2] / a_uv[:, 2, None] - a, axis=1),
                            np.linalg.norm(b_uv[:, :2] / b_uv[:, 2, None] - b, axis=1))
    keep = (a3[:, 2] > 0) & (b3[:, 2] > 0) & (errors <= REPROJECTION_LIMIT) & (angle >= 1.0)
    if keep.sum() < 2 * MIN_MATCHES or float(np.median(angle[keep])) < 1.5:
        return None
    sv = np.linalg.svd(points[keep] - points[keep].mean(axis=0), compute_uv=False)
    if sv[-1] < .03 * sv[0]:
        return None
    return {int(i): p for i, p in zip(indices[keep], points[keep])}


def camera_pose(cv, np, points, targets, calibration, raster_area):
    if len(points) < MIN_MATCHES:
        return None
    ok, rotation_vec, translation, inliers = cv.solvePnPRansac(
        points, targets, calibration, None, iterationsCount=300,
        reprojectionError=REPROJECTION_LIMIT, confidence=.999, flags=cv.SOLVEPNP_EPNP)
    if not ok or inliers is None or len(inliers) < max(MIN_MATCHES, .6 * len(points)):
        return None
    keep = inliers.ravel()
    if hull_area(cv, np, targets[keep]) < .025 * raster_area:
        return None
    rotation_vec, translation = cv.solvePnPRefineLM(
        points[keep], targets[keep], calibration, None, rotation_vec, translation)
    rotation, _ = cv.Rodrigues(rotation_vec)
    if ((rotation @ points[keep].T + translation)[2] <= 0).any():
        return None
    predicted, _ = cv.projectPoints(points[keep], rotation_vec, translation, calibration, None)
    p90 = float(np.percentile(np.linalg.norm(predicted.reshape(-1, 2) - targets[keep], axis=1), 90))
    if not math.isfinite(p90) or p90 > REPROJECTION_LIMIT:
        return None
    return {"state": "MEASURED", "rotationWorldToCamera": rotation.tolist(),
            "centerWorld": (-rotation.T @ translation).ravel().tolist(),
            "translationWorldToCamera": translation.ravel().tolist(),
            "matches": len(points), "inliers": len(keep), "p90AnalysisReprojectionPx": p90}


def track(cv, np, frames, width, height, mode, roi=None, intrinsics=None, *, inference=None):
    _, dh, dw = frames.shape
    fx, fy = dw / width, dh / height
    pixel_scale = np.array([fx, fy])
    mask = None
    if roi is not None:
        x, y, w, h = roi
        if not (0 <= x < width and 0 <= y < height and w >= 32 and h >= 32
                and x + w <= width and y + h <= height):
            raise ValueError("ROI must be inside the source raster and at least 32x32 pixels")
        corners = np.array([[x, y], [x+w, y], [x, y+h], [x+w, y+h]]) * pixel_scale
        mask = np.zeros((dh, dw), dtype=np.uint8)
        mask[math.ceil(y * fy):math.floor((y + h) * fy),
             math.ceil(x * fx):math.floor((x + w) * fx)] = 255
    detector = cv.SIFT_create(nfeatures=2500)
    reference = detector.detectAndCompute(frames[0], mask)
    if reference[1] is None or len(reference[1]) < MIN_MATCHES:
        raise ValueError("Anchor lacks sufficient distinctive texture")
    result = []
    bootstrap_frame = None
    if mode == "camera":
        if (intrinsics is None) == (inference is None):
            raise ValueError("Camera tracking requires exactly one intrinsics source")
        passes = [None] + [anchor_matches(cv, np, reference, detector.detectAndCompute(frame, None))
                           for frame in frames[1:]]
        if inference is not None:
            intrinsics, evidence = infer_intrinsics(cv, np, passes, width, height, dw, dh)
            inference.update(evidence, intrinsics=intrinsics)
            if intrinsics is None:
                return [None] * len(frames), None
        focal_x, focal_y, center_x, center_y = intrinsics
        if not all(map(math.isfinite, intrinsics)) or not (focal_x > 0 and focal_y > 0
                and 0 <= center_x <= width and 0 <= center_y <= height):
            raise ValueError("Camera calibration must give positive focal lengths and an in-frame principal point")
        calibration = np.array([[fx*focal_x, 0, fx*center_x], [0, fy*focal_y, fy*center_y], [0, 0, 1]])
        landmarks = None
        for i, pair in enumerate(passes[1:], start=1):
            landmarks = camera_bootstrap(cv, np, calibration, *pair)
            if landmarks:
                bootstrap_frame = i
                break
        if landmarks is None:
            return [None] * len(frames), None
        anchors = {}
        for index, point in landmarks.items():
            x, y = reference[0][index].pt
            tile = (int(4 * x / dw), int(4 * y / dh))
            entry = {"positionWorld": point.tolist(), "anchorImagePoint": [x / fx, y / fy],
                     "response": float(reference[0][index].response)}
            if tile not in anchors or entry["response"] > anchors[tile]["response"]:
                anchors[tile] = entry
        result.append({"rotationWorldToCamera": np.eye(3).tolist(), "centerWorld": [0, 0, 0],
                       "translationWorldToCamera": [0, 0, 0], "landmarks": len(landmarks),
                       "sceneAnchors": [anchors[tile] for tile in sorted(anchors)],
                       "state": "WORLD_ORIGIN"})
        for _, targets, indices in passes[1:]:
            pairs = [(landmarks[i], target) for i, target in zip(indices, targets) if i in landmarks]
            if len(pairs) < MIN_MATCHES:
                result.append(None)
                continue
            points, targets = zip(*pairs)
            result.append(camera_pose(cv, np, np.array(points), np.array(targets), calibration, dw * dh))
        return result, bootstrap_frame
    for i, frame in enumerate(frames):
        if i == 0:
            points = np.array([point.pt for point in reference[0]], dtype=float)
            measured = image_track(cv, np, mode, points, points, corners)
        else:
            source, target, _ = anchor_matches(cv, np, reference, detector.detectAndCompute(frame, None))
            measured = image_track(cv, np, mode, source, target, corners)
        if measured:
            measured["points"] = (np.asarray(measured["points"]) / pixel_scale).tolist()
            if mode == "similarity":
                upper_left, upper_right, lower_left, *_ = measured["points"]
                horizontal = [b - a for a, b in zip(upper_left, upper_right)]
                vertical = [b - a for a, b in zip(upper_left, lower_left)]
                measured["rotationDegrees"] = math.degrees(math.atan2(horizontal[1], horizontal[0]))
                measured["scalePercent"] = [100 * math.hypot(*horizontal) / w,
                                            100 * math.hypot(*vertical) / h]
            measured["state"] = "MEASURED"
        result.append(measured)
    if not result[0]:
        raise ValueError("Anchor texture is not distributed well enough across the ROI")
    return result, None

def observed_segments(rows):
    segments = []
    current = []
    for index, row in enumerate(rows):
        if row is not None:
            current.append((index, row))
        elif current:
            segments.append(current)
            current = []
    if current:
        segments.append(current)
    return segments


def effectcraft_similarity(job, source, digest, start, count, rate, width, height, segments, timeout):
    """Write native transform keys for measured spans in an isolated project."""
    workspace = Path(tempfile.mkdtemp(prefix="similarity-ec-", dir=checked_directory(job / "projects", create=True)))
    status_path = workspace / "tracking-evidence.json"
    project = workspace / "measured-motion.ecproj"
    status = {"status": "EXECUTING", "project": str(project), "receipt": str(status_path),
              "sourceSha256": digest, "transport": "headless CLI", "measuredBy": "OpenCV similarity"}
    write_json(status_path, status)

    def step(command, **params):
        return {"command": command, "params": params}

    def run(stage, steps, *args):
        path = workspace / f"{stage}.commands.json"
        write_json(path, steps)
        reply = run_cli(executable, ["run", "--commands", str(path), *args, "--json"],
                        cwd=str(workspace), timeout=timeout)
        write_json(workspace / f"{stage}.receipt.json", reply)
        if not reply["ok"]:
            status["status"] = reply.get("outcome", "UNKNOWN_OUTCOME")
            raise RuntimeError(f"{stage}: {reply.get('error')}")
        rows = reply["json"]
        if isinstance(rows, dict):
            rows = rows["result"]
        return [row["result"] for row in rows]

    try:
        state_file = checked_directory(job / "plans") / "init_state.json"
        if state_file.is_symlink() or not state_file.is_file():
            raise ValueError("An initialized local job is required")
        state = json.loads(state_file.read_text(encoding="utf-8"))
        if state.get("editor_priority") != "crafting-first":
            raise ValueError("EffectCraft tracking requires a crafting-first job")
        state_dir = Path(state["machine_state_dir"]) if state.get("machine_state_dir") else fallback_state_directory()
        executable = discover("effectcraft", state_dir)
        capability = probe("effectcraft", executable)
        required = {"engine.batch", "file.import", "comp.new", "comp.info", "layer.addItem", "layer.newNull",
                    "layer.timing", "prop.addKey", "prop.get", "footage.check"}
        if not required.issubset(capability.get("catalog_probe", {}).get("command_names", [])):
            raise ValueError("A trusted EffectCraft CLI with the editable tracking commands is required")
        help_reply = run_cli(executable, ["--help"], timeout=20)
        if not help_reply["ok"] or "--commands FILE" not in help_reply["stdout"]:
            raise ValueError("The installed EffectCraft version lacks a bounded command-file interface")
        status["version"] = capability["version"]

        copied = workspace / ("plate" + source.suffix.lower())
        shutil.copyfile(source, copied)
        if sha256_file(copied) != digest:
            raise ValueError("Source changed during EffectCraft packaging")
        duration = float(count / rate)
        name = "Measured motion"
        build = [step("engine.batch", atomic=True, steps=[
            step("file.import", paths=[copied.name]),
            step("comp.new", name=name, width=width, height=height, frameRate=float(rate), duration=duration),
            step("layer.addItem", item="$1.items.0", time=-float(start / rate), **{"in": 0, "out": duration}),
        ])]
        expected = []
        follow = {}
        for number, segment in enumerate(segments, start=1):
            layer = f"Measured transform {number}"
            bounds = (float(segment[0][0] / rate), float((segment[-1][0] + 1) / rate))
            follow[layer] = bounds
            build.extend([step("layer.newNull", name=layer),
                          step("layer.timing", layers=[layer], **{"in": bounds[0], "out": bounds[1]})])
            rotation = None
            paths = ["transform/position", "transform/rotation", "transform/scale"]
            keys = {path: [] for path in paths}
            for frame, sample in segment:
                angle = sample["rotationDegrees"]
                rotation = angle if rotation is None else angle + 360 * round((rotation - angle) / 360)
                for path, value in zip(paths, ([*sample["points"][4], 0], rotation, [*sample["scalePercent"], 100])):
                    time = float(frame / rate)
                    build.append(step("prop.addKey", layer=layer, path=path, value=value, time=time, timeBase="comp"))
                    keys[path].append((time, value))
            expected.extend((layer, path, keys[path]) for path in paths)
        build.append(step("comp.info", comp=name))
        constructed = run("build", build, "--empty", "--save-as", str(project))
        readback = [step("footage.check", wait=True), step("comp.info", comp=name)]
        readback.extend(step("prop.get", layer=layer, path=path) for layer, path, _ in expected)
        reopened = run("reopen", readback, "--project", str(project))
        footage, composition = reopened[:2]
        if footage["missing"] or footage.get("errors") or footage.get("unverified") or composition != constructed[-1]:
            raise ValueError("Reopened EffectCraft tracking project changed or footage is unavailable")
        if ((composition["width"], composition["height"]) != (width, height)
                or abs(composition["frameRate"] - float(rate)) > 1e-7 or abs(composition["duration"] - duration) > 1e-6):
            raise ValueError("Reopened EffectCraft track raster or cadence changed")
        native_layers = {row["name"]: row for row in composition["layers"]}
        for layer, (first, end) in {**follow, copied.name: (0, duration)}.items():
            row = native_layers[layer]
            if abs(row["in"] - first) > 1e-6 or abs(row["out"] - end) > 1e-6:
                raise ValueError(f"Reopened EffectCraft track range changed: {layer}")
        if abs(native_layers[copied.name]["start"] + float(start / rate)) > 1e-6 or sha256_file(copied) != digest:
            raise ValueError("Tracked plate source range or packaged bytes changed")
        stored = json.loads(project.read_text(encoding="utf-8"))["items"]
        plate = next(row for row in stored[str(composition["id"])]["kind"]["layers"]
                     if row["id"] == native_layers[copied.name]["id"])
        linked_path = stored[str(plate["source"]["item"])]["kind"]["path"]
        if (workspace / linked_path).resolve() != copied:
            raise ValueError("Reopened EffectCraft track references a different plate")

        def matches(actual, value):
            if isinstance(value, list):
                return isinstance(actual, list) and len(actual) == len(value) and all(
                    matches(a, b) for a, b in zip(actual, value))
            return isinstance(actual, (int, float)) and abs(actual - value) <= 1e-5

        for (layer, path, wanted), actual in zip(expected, reopened[2:], strict=True):
            if len(actual["keys"]) != len(wanted) or any(
                not matches(key["compTime"], time) or not matches(key["value"], value)
                for key, (time, value) in zip(actual["keys"], wanted)
            ):
                raise ValueError(f"Reopened EffectCraft keys changed: {layer} {path}")
        status.update(status="REOPENED_PROPERTIES_VERIFIED", projectSha256=sha256_file(project),
                      editableSpans=len(follow), editableKeys=sum(len(keys) for _, _, keys in expected))
    except (OSError, KeyError, TypeError, ValueError, RuntimeError, StopIteration) as exc:
        if status["status"] == "EXECUTING":
            status["status"] = "REJECTED"
        status["error"] = str(exc)
    write_json(status_path, status)
    return status


def camera_ae_transform(sample, width, height, baseline_px, previous_angles=None):
    rotation = sample["rotationWorldToCamera"]
    # Transpose to camera-to-world and decompose Rz @ Ry @ Rx, using the
    # individual Rotation controls with zero Orientation and no auto-orientation.
    pitch_cosine = math.hypot(rotation[0][0], rotation[0][1])
    if pitch_cosine < 1e-5:
        raise ValueError("Camera pose is too close to a singular native Euler rotation")
    radians = (math.atan2(rotation[1][2], rotation[2][2]),
               math.atan2(-rotation[0][2], pitch_cosine),
               math.atan2(rotation[0][1], rotation[0][0]))
    angles = [math.degrees(value) for value in radians]
    if previous_angles is not None:
        angles = [value + 360 * round((previous - value) / 360)
                  for value, previous in zip(angles, previous_angles)]
    origin = [width / 2, height / 2, 0]
    position = [zero + baseline_px * coordinate for zero, coordinate in zip(origin, sample["centerWorld"])]
    return position, angles


def ae_plan(input_path, project, start, rate, width, height, mode, rows, overlay=None, intrinsics=None,
            baseline_px=1000):
    if mode == "camera":
        fx, fy, cx, cy = intrinsics
        if abs(fx - fy) > .01 or abs(cx - width / 2) > .01 or abs(cy - height / 2) > .01:
            raise ValueError("Native AE camera export requires centered principal point and equal fx/fy")
    comp = "Measured motion"
    duration = float(len(rows) / rate)
    actions = [
        {"op": "newProject"},
        {"op": "importFile", "path": str(input_path), "name": "Tracked plate source"},
        {"op": "createComp", "name": comp, "width": width, "height": height,
         "duration": duration, "fps": float(rate)},
        {"op": "addFootageLayer", "comp": comp, "item": "Tracked plate source", "name": "Tracked plate"},
        {"op": "setLayerTiming", "comp": comp, "name": "Tracked plate", "startTime": -float(start / rate),
         "inPoint": 0, "outPoint": duration},
    ]
    if overlay:
        actions.append({"op": "importFile", "path": str(overlay), "name": "Insert artwork source"})
    readback = []
    pos = ["ADBE Transform Group", "ADBE Position"]
    if mode == "camera":
        origin = [width / 2, height / 2, 0]
        for index, anchor in enumerate(rows[0].get("sceneAnchors", []), start=1):
            name = f"Reconstructed scene anchor {index}"
            position = [offset + baseline_px * coordinate for offset, coordinate in zip(origin, anchor["positionWorld"])]
            actions.extend([
                {"op": "addNullLayer", "comp": comp, "name": name},
                {"op": "setLayerSwitches", "comp": comp, "name": name, "threeDLayer": True},
                {"op": "setProperty", "comp": comp, "name": name, "path": pos, "value": position},
            ])
            readback.append({"op": "inspectProperty", "comp": comp, "name": name, "path": pos})
    corners = ["Upper left", "Upper right", "Lower left", "Lower right"]
    for number, segment in enumerate(observed_segments(rows), start=1):
        first, last = segment[0][0], segment[-1][0]
        interval = {"inPoint": float(first / rate), "outPoint": float((last + 1) / rate)}
        pin = ["ADBE Effect Parade", "Measured Corner Pin"]
        if mode == "camera":
            name = f"Measured camera {number}"
            transform = ["ADBE Transform Group"]
            zoom = ["ADBE Camera Options Group", "ADBE Camera Zoom"]
            actions.extend([
                {"op": "addCamera", "comp": comp, "name": name, "oneNode": True},
                {"op": "setLayerTiming", "comp": comp, "name": name, **interval},
                {"op": "setProperty", "comp": comp, "name": name, "path": zoom, "value": intrinsics[0]},
                {"op": "setProperty", "comp": comp, "name": name,
                 "path": transform + ["ADBE Orientation"], "value": [0, 0, 0]},
            ])
            paths = [pos] + [transform + [f"ADBE Rotate {axis}"] for axis in "XYZ"]
            angles = None
            for frame, sample in segment:
                position, angles = camera_ae_transform(sample, width, height, baseline_px, angles)
                for prop, value in zip(paths, (position, *angles)):
                    actions.append({"op": "addKeyframe", "comp": comp, "name": name, "path": prop,
                                    "time": float(frame / rate), "value": value})
            readback.extend({"op": "inspectProperty", "comp": comp, "name": name, "path": prop}
                            for prop in [*paths, zoom])
            continue
        if overlay:
            name = f"Insert {number}"
            actions.extend([
                {"op": "addFootageLayer", "comp": comp, "name": name, "item": "Insert artwork source"},
                {"op": "setLayerTiming", "comp": comp, "name": name, **interval},
                {"op": "setTransform", "comp": comp, "name": name, "anchorPoint": [0, 0], "position": [0, 0]},
                {"op": "addEffect", "comp": comp, "name": name, "matchName": "ADBE Corner Pin",
                 "effectName": "Measured Corner Pin"},
            ])
            properties = [(name, pin + [f"ADBE Corner Pin-{i + 1:04}"], i) for i in range(4)]
        else:
            labels = corners + ["Center"] if mode == "planar" else ["Center"]
            indices = range(5) if mode == "planar" else [4]
            properties = []
            for label, point_index in zip(labels, indices):
                name = f"{label} {number}"
                actions.extend([
                    {"op": "addNullLayer", "comp": comp, "name": name},
                    {"op": "setLayerTiming", "comp": comp, "name": name, **interval},
                ])
                properties.append((name, pos, point_index))
        for name, prop, point_index in properties:
            for frame, sample in segment:
                actions.append({"op": "addKeyframe", "comp": comp, "name": name, "path": prop,
                                "time": float(frame / rate), "value": sample["points"][point_index]})
            readback.append({"op": "inspectProperty", "comp": comp, "name": name, "path": prop})
        if mode == "similarity":
            name = f"Center {number}"
            rotation = None
            for frame, sample in segment:
                angle = sample["rotationDegrees"]
                rotation = angle if rotation is None else angle + 360 * round((rotation - angle) / 360)
                for path, value in (("ADBE Rotate Z", rotation), ("ADBE Scale", [*sample["scalePercent"], 100])):
                    actions.append({"op": "addKeyframe", "comp": comp, "name": name,
                                    "path": ["ADBE Transform Group", path],
                                    "time": float(frame / rate), "value": value})
            readback.extend({"op": "inspectProperty", "comp": comp, "name": name,
                             "path": ["ADBE Transform Group", path]} for path in ("ADBE Rotate Z", "ADBE Scale"))
    actions.extend([{"op": "saveAs", "path": str(project)}, {"op": "closeProject"},
                    {"op": "openProject", "path": str(project)}, {"op": "inspectComp", "comp": comp}, *readback])
    return {"undoGroup": "Measured motion tracking", "actions": actions}


def verify_reopened_properties(plan, receipt):
    def matches(actual, expected):
        if isinstance(expected, list):
            return isinstance(actual, list) and len(actual) == len(expected) and all(
                matches(a, b) for a, b in zip(actual, expected)
            )
        return isinstance(actual, (int, float)) and math.isclose(actual, expected, rel_tol=6e-8, abs_tol=1e-5)

    values, keys = {}, {}
    for action in plan["actions"]:
        if action["op"] == "setProperty":
            values[action["name"], tuple(action["path"])] = action["value"]
        elif action["op"] == "addKeyframe":
            keys.setdefault((action["name"], tuple(action["path"])), []).append((action["time"], action["value"]))
    for action, result in zip(plan["actions"], receipt["actions"], strict=True):
        if action["op"] != "inspectProperty":
            continue
        identity = action["name"], tuple(action["path"])
        prop = result["property"]
        actual = [(row["time"], row["value"]) for row in prop["keys"]]
        if identity in keys:
            expected = keys[identity]
            if len(actual) == len(expected) and all(
                abs(when - expected_time) < 1e-6 and matches(value, expected_value)
                for (when, value), (expected_time, expected_value) in zip(actual, expected)
            ):
                continue
        elif not actual and matches(prop["value"], values[identity]):
            continue
        raise ValueError(f"Tracking property did not survive reopening: {identity}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--mode", required=True, choices=["similarity", "planar", "camera"])
    parser.add_argument("--roi", type=int, nargs=4, metavar=("X", "Y", "WIDTH", "HEIGHT"))
    calibration = parser.add_mutually_exclusive_group()
    calibration.add_argument("--intrinsics", type=float, nargs=4, metavar=("FX", "FY", "CX", "CY"),
                             help="Calibrated pixel intrinsics for an already undistorted pinhole plate")
    calibration.add_argument("--infer-intrinsics", action="store_true",
                             help="Estimate a fixed centered focal length from observable camera motion")
    parser.add_argument("--start", type=int, default=0, help="Zero-based anchor frame in decoded source order")
    parser.add_argument("--count", type=int, required=True, help=f"Length of one shot segment (2–{MAX_FRAMES} frames)")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--ae-plan", type=Path)
    parser.add_argument("--ae-project", type=Path)
    parser.add_argument("--execute-ae", action="store_true", help="Execute and verify the native plan in a disposable host")
    parser.add_argument("--effectcraft-job", type=Path, help="Save editable similarity keys inside a crafting-first job")
    parser.add_argument("--effectcraft-timeout", type=float, default=240)
    parser.add_argument("--ae-timeout", type=float, default=240)
    parser.add_argument("--camera-baseline-px", type=float, default=1000,
                        help="AE scene units per unit of the recovered relative camera baseline")
    parser.add_argument("--overlay", type=Path, help="Optional square-pixel PNG to attach using native Corner Pin")
    parser.add_argument("--ffmpeg", default=shutil.which("ffmpeg"))
    parser.add_argument("--ffprobe", default=shutil.which("ffprobe"))
    args = parser.parse_args(argv)
    try:
        if not args.ffmpeg or not args.ffprobe:
            raise ValueError("FFmpeg and ffprobe are required")
        if not (0 <= args.start <= 108_000 and 2 <= args.count <= MAX_FRAMES):
            raise ValueError("Frame range is outside the supported tracking window")
        if args.mode == "camera":
            if args.roi or not (args.intrinsics or args.infer_intrinsics):
                raise ValueError("Camera mode requires --intrinsics or --infer-intrinsics and uses no ROI")
            if not math.isfinite(args.camera_baseline_px) or not 0 < args.camera_baseline_px <= 100_000:
                raise ValueError("Camera baseline scale must be positive and at most 100000")
        elif not args.roi or args.intrinsics or args.infer_intrinsics:
            raise ValueError("Image tracking requires a reference-frame ROI and uses no camera intrinsics")
        if bool(args.ae_plan) != bool(args.ae_project):
            raise ValueError("AE plan and project paths must be supplied together")
        if args.execute_ae and (not args.ae_plan or not 0 < args.ae_timeout <= 3600):
            raise ValueError("Native execution requires an AE plan, new project and a timeout within (0,3600]")
        if args.effectcraft_job and (args.ae_plan or args.mode != "similarity"
                                     or not 0 < args.effectcraft_timeout <= 3600):
            raise ValueError("EffectCraft export requires similarity mode and its own timeout within (0,3600]")
        executable = find_adobe_tool("afterfx") if args.execute_ae else None
        if args.execute_ae and not executable:
            raise ValueError("Native execution requires an installed After Effects host")
        if args.overlay and (args.mode != "planar" or not args.ae_plan):
            raise ValueError("An overlay requires a planar AE plan")
        source = args.source.resolve(strict=True)
        overlay = args.overlay.resolve(strict=True) if args.overlay else None
        if overlay and (overlay.suffix.lower() != ".png" or not overlay.is_file()):
            raise ValueError("Overlay must be a local still PNG")
        outputs = [args.out.resolve()]
        if args.ae_plan:
            project = args.ae_project.resolve()
            if project.suffix.lower() != ".aep" or project.exists():
                raise ValueError("The AE project must use a new .aep path")
            outputs.extend((args.ae_plan.resolve(), project))
        if len(set(outputs)) != len(outputs):
            raise ValueError("Tracking outputs must have distinct destinations")
        for output in outputs:
            ensure_distinct_output(source, output)
            if overlay:
                ensure_distinct_output(overlay, output)
        try:
            import cv2 as cv
            import numpy as np
        except ImportError as exc:
            raise ValueError("Install runtime/requirements-tracking.txt for OpenCV analysis") from exc
        digest = sha256_file(source)
        overlay_digest = sha256_file(overlay) if overlay else None
        frames, width, height, rate = decode_window(args.ffmpeg, args.ffprobe, source, args.start, args.count, np)
        inference = {} if args.infer_intrinsics else None
        try:
            rows, bootstrap = track(cv, np, frames, width, height, args.mode, args.roi, args.intrinsics,
                                    inference=inference)
        except (cv.error, np.linalg.LinAlgError) as exc:
            raise ValueError(f"Tracking geometry failed: {exc}") from exc
        if digest != sha256_file(source):
            raise ValueError("Source changed during tracking")
        segments = observed_segments(rows)
        accepted = sum(row is not None for row in rows)
        intrinsics = inference["intrinsics"] if inference is not None else args.intrinsics
        report = {
            "mode": args.mode, "source": str(source), "sourceSha256": digest, "rate": str(rate),
            "frameSize": [width, height], "analysisSize": [frames.shape[2], frames.shape[1]],
            "startFrame": args.start, "frameCount": len(rows),
            "state": "COMPLETE" if accepted == len(rows) else "PARTIAL" if accepted >= 2 else "UNRESOLVED",
            "roi": args.roi, "intrinsics": intrinsics,
            "samples": [{"sourceFrame": args.start + i, **(row or {"state": "UNRESOLVED"})}
                        for i, row in enumerate(rows)],
            "observedSpans": [[args.start + part[0][0], args.start + part[-1][0] + 1] for part in segments],
            "reacquisitions": [args.start + part[0][0] for part in segments[1:]],
        }
        if args.mode == "camera":
            report["unitBaselineFrame"] = args.start + bootstrap if bootstrap is not None else None
            if inference is not None:
                report["intrinsicsInference"] = {**inference,
                    "eligibleFrames": [args.start + i for i in inference["eligibleFrames"]],
                    "trainingFrames": [args.start + i for i in inference.get("trainingFrames", [])],
                    "heldOutFrames": [{**row, "frame": args.start + row["frame"]}
                                      for row in inference.get("heldOutFrames", [])]}
        if args.ae_plan and accepted >= 2:
            plan = ae_plan(source, project, args.start, rate, width, height, args.mode, rows, overlay,
                           intrinsics, args.camera_baseline_px)
            from ae_rpc import compile_jsx
            compile_jsx(plan, args.ae_plan.resolve().with_suffix(".receipt.json"))
            write_json(args.ae_plan.resolve(), plan)
            report["afterEffects"] = {"status": "PLAN_COMPILED", "plan": str(args.ae_plan.resolve()),
                                     "project": str(project)}
            if args.mode == "camera":
                report["afterEffects"]["sceneUnitsPerBaseline"] = args.camera_baseline_px
            if args.execute_ae:
                from ae_rpc import dispatch
                work = Path(tempfile.mkdtemp(prefix="track-ae-", dir=args.ae_plan.resolve().parent))
                result, jsx = work / "result.json", work / "track.jsx"
                jsx.write_text(compile_jsx(plan, result), encoding="utf-8")
                receipt = dispatch(executable, jsx, result, args.ae_timeout)
                native = report["afterEffects"]
                native["receipt"] = str(work / "dispatch.json")
                write_json(Path(native["receipt"]), receipt)
                try:
                    if not receipt["ok"]:
                        raise ValueError(receipt["error"])
                    verify_reopened_properties(plan, receipt)
                    if sha256_file(source) != digest or (overlay and sha256_file(overlay) != overlay_digest):
                        raise ValueError("Tracking inputs changed during native execution")
                    native.update(status="REOPENED_PROPERTIES_VERIFIED", projectSha256=sha256_file(project))
                except (ValueError, KeyError, OSError) as exc:
                    native.update(status=receipt.get("outcome", "FAILED"), error=str(exc))
        if args.effectcraft_job and accepted >= 2:
            report["effectCraft"] = effectcraft_similarity(args.effectcraft_job.resolve(strict=True), source, digest,
                                                            args.start, len(rows), rate, width, height, segments,
                                                            args.effectcraft_timeout)
        write_json(outputs[0], report)
        fields = ("state", "frameCount", "observedSpans", "reacquisitions", "effectCraft")
        print(json.dumps({key: report[key] for key in fields if key in report}, ensure_ascii=False))
        native_ok = not args.execute_ae or report.get("afterEffects", {}).get("status") == "REOPENED_PROPERTIES_VERIFIED"
        if args.effectcraft_job:
            native_ok = report.get("effectCraft", {}).get("status") == "REOPENED_PROPERTIES_VERIFIED"
        return 0 if report["state"] == "COMPLETE" and native_ok else 2
    except (OSError, ValueError, KeyError, RuntimeError, ZeroDivisionError, subprocess.SubprocessError) as exc:
        print(json.dumps({"state": "ERROR", "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
