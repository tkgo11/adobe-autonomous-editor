#!/usr/bin/env python3
"""Opt-in After Effects test using a disposable project and generated media."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "runtime"))
from ae_rpc import compile_jsx, dispatch


def require(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def run(command: list[str], timeout: float) -> str:
    return subprocess.run(command, check=True, capture_output=True, text=True, encoding="utf-8", timeout=timeout).stdout


def readback() -> list[dict]:
    comp = "Host Integration"
    return [
        {"op": "projectInfo"},
        {"op": "inspectComp", "comp": comp},
        {"op": "inspectProperty", "comp": comp, "name": "Title", "path": ["ADBE Text Properties", "ADBE Text Document"]},
        {"op": "inspectProperty", "comp": comp, "name": "Title", "path": ["ADBE Transform Group", "ADBE Opacity"]},
        {"op": "inspectProperty", "comp": comp, "name": "Title", "path": ["ADBE Mask Parade", "Host Mask", "ADBE Mask Shape"]},
        {"op": "inspectProperty", "comp": comp, "name": "Graphics", "path": [
            "ADBE Root Vectors Group", "Host Rect", "ADBE Vector Rect Size",
        ]},
        {"op": "inspectPropertyTree", "comp": comp, "name": "Title", "path": ["ADBE Effect Parade"],
         "offset": 0, "limit": 10},
        {"op": "inspectPropertyTree", "comp": comp, "name": "Title",
         "path": ["ADBE Effect Parade", "ADBE Gaussian Blur 2"], "offset": 0, "limit": 10},
        {"op": "inspectPropertyTree", "comp": comp, "name": "Synthetic",
         "path": ["ADBE Material Options Group"], "offset": 0, "limit": 30},
        {"op": "probeEffectControls", "offset": 0, "limit": 10},
    ]


def verify_readback(rows: list[dict]) -> None:
    host, comp, text, opacity, mask, rect, effects, parameters, material, effect_probe = rows
    require(bool(host["hostVersion"]), "Host version missing from live response")
    snapshot = comp["composition"]
    require(snapshot["width"] == 128 and snapshot["height"] == 72, "Composition resolution differs")
    require(abs(snapshot["frameDuration"] - 1 / 24) < 0.00001, "Composition frame rate differs")
    require(abs(snapshot["duration"] - 1) < 0.00001, "Composition duration differs")
    layers = snapshot["layers"]
    require([row["name"] for row in layers] == ["Graphics", "Title", "Synthetic"], "Layer order differs")
    require(bool(snapshot["id"] and all(row["id"] for row in layers)), "Stable composition or layer identity unavailable")
    require(layers[2]["audioEnabled"] is False, "Audio switch readback differs for silent source footage")
    require(any(effect["matchName"] == "ADBE Gaussian Blur 2" for effect in layers[1]["effects"]), "Gaussian Blur was not read back")
    require(text["property"]["value"]["text"] == "테스트 Title", "Unicode text readback differs")
    require(opacity["property"]["keys"] == [
        {"index": 1, "time": 0, "value": 25}, {"index": 2, "time": 0.5, "value": 75},
    ], "Opacity keyframes differ")
    require(opacity["property"]["expression"] == {"source": "value", "enabled": True, "error": ""}, "Expression differs")
    require(mask["property"]["value"]["vertices"] == [[0, 0], [128, 0], [128, 72], [0, 72]], "Mask vertices differ")
    require(rect["property"]["value"] == [84, 32], "Shape size differs")
    effect_rows = effects["properties"]["items"]
    require(any(row["matchName"] == "ADBE Gaussian Blur 2" for row in effect_rows),
            "Property tree did not expose the installed Gaussian Blur")
    blur = next(row for row in effect_rows if row["matchName"] == "ADBE Gaussian Blur 2")
    require(blur["numProperties"] > 0, "Gaussian Blur parameter group was not inspectable")
    amount = next(row for row in parameters["properties"]["items"]
                  if row["matchName"] == "ADBE Gaussian Blur 2-0001")
    require(amount["snapshot"]["keys"] == [
        {"index": 1, "time": 0, "value": 2}, {"index": 2, "time": 0.5, "value": 8},
    ], "Discovered effect parameter keyframes differ")
    require(any(row["matchName"] == "ADBE Casts Shadows" for row in material["properties"]["items"]),
            "Material property tree was not exposed")
    probe = effect_probe["effectProbe"]
    require(probe["available"] and 0 < len(probe["items"]) <= 10, "Bounded effect probe returned no controls")
    require(all(row["state"] in {"ATTACHED", "FAILED"} for row in probe["items"]),
            "Effect probe reported an invalid effect outcome")


def host_test(args, work: Path) -> dict:
    still = work / "fixture.png"
    project = work / "disposable.aep"
    render = work / ("render" + args.output_extension)
    run([args.ffmpeg, "-nostdin", "-v", "error", "-f", "lavfi", "-i", "color=c=blue:s=128x72", "-frames:v", "1",
         "-threads", "1", "-update", "1", str(still)], 30)
    require(still.is_file() and still.stat().st_size > 0, "Synthetic source generation did not produce a file")

    def dispatch_actions(name: str, actions: list[dict]) -> list[dict]:
        result, jsx = work / f"{name}.json", work / f"{name}.jsx"
        plan = {"undoGroup": "Disposable AE host test", "jobRoot": str(work), "actions": actions}
        with jsx.open("x", encoding="utf-8") as handle:
            handle.write(compile_jsx(plan, result))
        response = dispatch(str(args.afterfx), jsx, result, args.timeout)
        (work / f"{name}.receipt.json").write_text(json.dumps(response, ensure_ascii=False, indent=2), encoding="utf-8")
        require(response.get("ok") is True, f"{name} failed: {response.get('error')}. Inspect the receipt before any retry.")
        return response["actions"]

    comp = "Host Integration"
    opacity = ["ADBE Transform Group", "ADBE Opacity"]
    shape = {"vertices": [[0, 0], [128, 0], [128, 72], [0, 72]], "inTangents": [[0, 0]] * 4,
             "outTangents": [[0, 0]] * 4, "closed": True}
    create = [
        {"op": "newProject"},
        {"op": "saveAs", "path": str(project)},
        {"op": "importFile", "path": str(still), "name": "Source"},
        {"op": "createComp", "name": comp, "width": 128, "height": 72, "fps": 24, "duration": 1},
        {"op": "setCompProperties", "comp": comp, "renderer": "ADBE Advanced 3d",
         "shutterAngle": 180, "shutterPhase": -90},
        {"op": "probeEffectControls", "offset": 0, "limit": 10},
        {"op": "addFootageLayer", "comp": comp, "item": "Source", "name": "Synthetic"},
        {"op": "setLayerSwitches", "comp": comp, "name": "Synthetic", "audioEnabled": False},
        {"op": "addTextLayer", "comp": comp, "name": "Title", "text": "테스트 Title"},
        {"op": "addEffect", "comp": comp, "name": "Title", "matchName": "ADBE Gaussian Blur 2"},
        {"op": "addKeyframe", "comp": comp, "name": "Title",
         "path": ["ADBE Effect Parade", "ADBE Gaussian Blur 2", "ADBE Gaussian Blur 2-0001"],
         "time": 0, "value": 2},
        {"op": "addKeyframe", "comp": comp, "name": "Title",
         "path": ["ADBE Effect Parade", "ADBE Gaussian Blur 2", "ADBE Gaussian Blur 2-0001"],
         "time": 0.5, "value": 8},
        {"op": "addMask", "comp": comp, "name": "Title", "maskName": "Host Mask", "shape": shape},
        {"op": "addKeyframe", "comp": comp, "name": "Title", "path": opacity, "time": 0, "value": 25},
        {"op": "addKeyframe", "comp": comp, "name": "Title", "path": opacity, "time": 0.5, "value": 75},
        {"op": "setKeyframeInterpolation", "comp": comp, "name": "Title", "path": opacity, "time": 0, "inType": "LINEAR"},
        {"op": "setExpression", "comp": comp, "name": "Title", "path": opacity, "expression": "value"},
        {"op": "addShapeLayer", "comp": comp, "name": "Graphics"},
        {"op": "addProperty", "comp": comp, "name": "Graphics", "parentPath": ["ADBE Root Vectors Group"],
         "matchName": "ADBE Vector Shape - Rect", "propertyName": "Host Rect"},
        {"op": "setProperty", "comp": comp, "name": "Graphics", "path": ["ADBE Root Vectors Group", "Host Rect", "ADBE Vector Rect Size"],
         "value": [84, 32]},
    ]
    checks = readback()
    end = [
        {"op": "queueRender", "comp": comp, "outputPath": str(render), "outputModuleTemplate": args.output_template},
        {"op": "renderQueueRender"}, {"op": "save"}, {"op": "closeProject"},
    ]
    first = dispatch_actions("create-render", create + checks + end)
    observed = first[len(create):len(create) + len(checks)]
    verify_readback(observed)
    render_rows = first[-3]["artifacts"]
    require(len(render_rows) == 1 and Path(render_rows[0]["path"]).resolve() == render.resolve(), "Unexpected render artifact")
    require(render.is_file() and render.stat().st_size == render_rows[0]["size"], "Render file or size differs")
    require(project.is_file() and project.stat().st_size > 0, "Native project file is missing or empty")

    reopened = dispatch_actions("reopen", [{"op": "openProject", "path": str(project)}] + checks + [{"op": "closeProject"}])
    verify_readback(reopened[1:-1])
    require(observed[1:] == reopened[2:-1], "Composition or property readback changed after reopening")

    ffprobe = json.loads(run([args.ffprobe, "-v", "error", "-select_streams", "v:0", "-show_streams", "-show_format", "-of", "json",
                               str(render)], 30))
    streams = ffprobe.get("streams", [])
    require(bool(streams) and streams[0].get("width") == 128 and streams[0].get("height") == 72, "Rendered video dimensions differ")
    require(streams[0].get("avg_frame_rate") == "24/1", "Rendered frame rate differs")
    require(abs(float(ffprobe["format"]["duration"]) - 1) <= 1/24, "Rendered duration differs")
    run([args.ffmpeg, "-nostdin", "-v", "error", "-xerror", "-i", str(render), "-map", "0:v:0", "-f", "null", "-"], 60)
    with render.open("rb") as handle:
        sha256 = hashlib.file_digest(handle, "sha256").hexdigest()
    return {"ok": True, "hostVersion": observed[0]["hostVersion"], "hostBuild": observed[0]["hostBuild"],
            "project": str(project), "render": str(render), "renderSha256": sha256, "ffprobe": ffprobe}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", action="store_true", help="Opt in to running against an empty, disposable Adobe session")
    parser.add_argument("--afterfx", type=Path, required=True, help="Full path to the After Effects executable")
    parser.add_argument("--output-template", required=True, help="Existing AE template producing single-file video")
    parser.add_argument("--output-extension", required=True, help="Extension matching the configured template, e.g. .mov")
    parser.add_argument("--ffmpeg", default=shutil.which("ffmpeg"))
    parser.add_argument("--ffprobe", default=shutil.which("ffprobe"))
    parser.add_argument("--timeout", default=240, type=float)
    parser.add_argument("--work-parent", type=Path)
    args = parser.parse_args()
    if not args.run:
        parser.error("--run is required")
    if platform.system() not in {"Darwin", "Windows"}:
        parser.error("A licensed Windows or macOS After Effects host is required")
    args.afterfx = args.afterfx.resolve()
    if not args.afterfx.is_file() or not args.ffmpeg or not args.ffprobe:
        parser.error("After Effects, ffmpeg and ffprobe executables are required")
    if not re.fullmatch(r"\.[A-Za-z0-9]{1,8}", args.output_extension):
        parser.error("output extension must be a dot followed by letters or digits")
    work = Path(tempfile.mkdtemp(prefix="aae-host-", dir=args.work_parent)).resolve()
    try:
        receipt = host_test(args, work)
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as exc:
        receipt = {"ok": False, "error": str(exc)}
    receipt["evidenceDirectory"] = str(work)
    (work / "host-evidence.json").write_text(json.dumps(receipt, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(receipt, ensure_ascii=False))
    return 0 if receipt["ok"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
