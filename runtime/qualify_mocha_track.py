"""Check reopened Mocha corner keys against an independent planar anchor track."""
from __future__ import annotations

import argparse
from fractions import Fraction
import json
import math
from pathlib import Path

from managed_release import sha256_file


CORNERS = ("mochaAECC-2342", "mochaAECC-2343", "mochaAECC-2345", "mochaAECC-2344")


def one(items, label):
    if len(items) != 1:
        raise ValueError(f"Expected one {label}, found {len(items)}")
    return items[0]


def point(raw):
    if len(raw) != 2 or not all(isinstance(v, (float, int)) and math.isfinite(v) for v in raw):
        raise ValueError("Expected a finite two-dimensional corner")
    return raw


def project(matrix, corner):
    if len(matrix) != 3 or any(len(row) != 3 or not all(math.isfinite(v) for v in row) for row in matrix):
        raise ValueError("Invalid independent planar transform")
    x, y, w = (sum(v * coordinate for v, coordinate in zip(row, (*corner, 1))) for row in matrix)
    if abs(w) < 1e-9:
        raise ValueError("Independent projection reaches infinity")
    return point((x / w, y / w))


def qualify(receipt, independent, layer_name, tolerance, first_frame=0, last_frame=None):
    if not math.isfinite(tolerance) or tolerance <= 0:
        raise ValueError("Maximum corner error must be finite and positive")
    if not receipt["ok"] or not receipt.get("executionId") or independent["mode"] != "planar":
        raise ValueError("Expected a native execution receipt and an independent planar track")
    actions = receipt["actions"]
    opened = next((i for i, a in enumerate(actions) if a["op"] == "closeProject"), -1)
    if opened < 0 or opened + 1 >= len(actions) or actions[opened + 1]["op"] != "openProject":
        raise ValueError("Native receipt must close and reopen the Mocha project before inspection")
    inspected = actions[opened + 2:]
    comp = one([row["composition"] for row in inspected if row["op"] == "inspectComp"], "reopened composition")
    layer, effect = one([(layer, effect) for layer in comp["layers"] for effect in layer["effects"]
                         if effect["matchName"] == "mochaAECC"], "Mocha effect in the composition")
    if layer["name"] != layer_name or not effect["enabled"]:
        raise ValueError("The sole Mocha effect must be active on the named layer")
    source_hash = independent["sourceSha256"]
    if sha256_file(Path(layer["sourcePath"])) != source_hash or sha256_file(Path(independent["source"])) != source_hash:
        raise ValueError("Independent and native footage digests must match")

    size = independent["frameSize"]
    rate = Fraction(independent["rate"])
    count = independent["frameCount"]
    last_frame = count - 1 if last_frame is None else last_frame
    if (list(size) != [comp["width"], comp["height"]] or comp["pixelAspect"] != 1 or
            rate <= 0 or abs(comp["frameDuration"] - 1 / float(rate)) > 1e-7 or
            independent["startFrame"] != 0 or any(abs(layer[key]) > 1e-7 for key in ("startTime", "inPoint")) or
            abs(layer["outPoint"] - count / float(rate)) > 1e-7 or
            len(independent["samples"]) != count or not 0 <= first_frame < last_frame < count):
        raise ValueError("Expected aligned, square-pixel, zero-based tracks at identical raster and frame rate")

    props = [row for action in inspected if action["op"] == "inspectPropertyTree"
             for row in action["properties"]["items"]]
    corners = []
    for match_name in CORNERS:
        row = one([r for r in props if r["matchName"] == match_name and r["path"][:2] ==
                   ["ADBE Effect Parade", "mochaAECC"]], match_name)
        keys = row["snapshot"]["keys"]
        if len(keys) != count or any(abs(key["time"] - i / float(rate)) > 1e-7 for i, key in enumerate(keys)):
            raise ValueError(f"{match_name} lacks a native key at every expected frame")
        corners.append([point(key["value"]) for key in keys])

    rows = []
    analysis_width, analysis_height = independent["analysisSize"]
    if not all(math.isfinite(v) and v > 0 for v in (analysis_width, analysis_height)):
        raise ValueError("Independent analysis raster must be positive")
    sx, sy = analysis_width / size[0], analysis_height / size[1]
    for frame in range(first_frame, last_frame + 1):
        sample = independent["samples"][frame]
        if sample["sourceFrame"] != frame:
            raise ValueError("Independent track frames are out of order")
        row = {"frame": frame, "state": "UNOBSERVED"}
        if sample["state"] == "MEASURED":
            matrix = sample["matrixInAnalysisPixels"]
            errors = []
            for keys in corners:
                x, y = keys[0]
                px, py = project(matrix, (x * sx, y * sy))
                errors.append(math.dist(keys[frame], (px / sx, py / sy)))
            row = {"frame": frame, "state": "MATCH" if max(errors) <= tolerance else "DRIFT",
                   "worstCornerErrorPx": max(errors)}
        rows.append(row)
    ok = all(row["state"] == "MATCH" for row in rows)
    return {"ok": ok, "status": "MOCHA_TRACK_QUALIFIED" if ok else "MOCHA_TRACK_REJECTED",
            "sourceSha256": source_hash, "executionId": receipt["executionId"], "layer": layer_name,
            "rate": str(rate), "maxAllowedCornerErrorPx": tolerance, "frames": rows}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mocha-receipt", type=Path, required=True,
                        help="Native AE close/reopen/inspect receipt with the four Mocha corner snapshots")
    parser.add_argument("--independent-track", type=Path, required=True, help="Planar track_motion.py JSON")
    parser.add_argument("--layer", required=True)
    parser.add_argument("--max-corner-error", type=float, required=True)
    parser.add_argument("--first-frame", type=int, default=0)
    parser.add_argument("--last-frame", type=int)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    inputs = (args.mocha_receipt.resolve(), args.independent_track.resolve())
    if args.out.resolve() in inputs:
        parser.error("Output cannot overwrite either input receipt")
    try:
        mocha, independent = [json.loads(path.read_text(encoding="utf-8-sig")) for path in inputs]
        report = qualify(mocha, independent, args.layer, args.max_corner_error, args.first_frame, args.last_frame)
    except (AttributeError, ArithmeticError, KeyError, OSError, TypeError, ValueError) as exc:
        report = {"ok": False, "status": "EVIDENCE_INVALID", "error": str(exc)}
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("x", encoding="utf-8") as output:
        json.dump(report, output, indent=2, allow_nan=False)
        output.write("\n")
    print(json.dumps({"ok": report["ok"], "status": report["status"], "report": str(args.out)}))
    return 0 if report["ok"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
