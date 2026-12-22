#!/usr/bin/env python3
"""Build and verify an editable green-screen, semantic, or clean-plate composite."""
from __future__ import annotations

import argparse
from fractions import Fraction
import json
import math
from pathlib import Path
import shutil
from statistics import median
import subprocess
import tempfile

from ae_rpc import compile_jsx, dispatch
from clean_plate_roto import MAX_ROTO_FRAMES, derive_masks
from crafting_apps import discover, probe, run_cli
from managed_release import fallback_state_directory, sha256_file
from media_evidence import first_stream, write_json
from native_light_wrap import WRAPPED, measure_wrap, plan_wrap, verify_wrap_readback, wrap_passes
from platform_support import find_adobe_tool
from produce_single_camera import checked_directory
from reconstruct_reference import decode, decoded_frame_count, local_media
from semantic_matte import infer_matte, require_constant_grid
from toolchain import restore_job_media_path


PROXY_WIDTH, PROXY_HEIGHT = 96, 54
KEYLIGHT = "Keylight 906"
MATTE = "Keyed foreground"
COMPOSITE = "Background replacement"
FOREGROUND = "Foreground plate"
BACKGROUND = "Background plate"
EFFECT_PATH = ["ADBE Effect Parade", KEYLIGHT]
ROTO_NAME = "Clean plate contour"
ROTO_PATH = ["ADBE Mask Parade", ROTO_NAME, "ADBE Mask Shape"]
SEMANTIC_ALPHA = "Inferred human alpha"


def video_shape(stream):
    rate = Fraction(stream.get("avg_frame_rate") or "0")
    if not 1 <= rate <= 99 or Fraction(stream.get("r_frame_rate") or "0") != rate:
        raise ValueError("Plates must have a matching nominal rate in the range 1–99 fps")
    if (Fraction(stream.get("start_time") or "0") or stream.get("sample_aspect_ratio") not in {None, "N/A", "1:1"}
            or any(row.get("rotation") for row in stream.get("side_data_list", []))):
        raise ValueError("Plates must start at zero, with unrotated square pixels")
    if stream.get("color_transfer") in {"smpte2084", "arib-std-b67"}:
        raise ValueError("This screen-color estimator requires SDR plates")
    return stream["width"], stream["height"], rate


def proxy_frames(ffmpeg, path, stream, count, stride, raster=(PROXY_WIDTH, PROXY_HEIGHT)):
    width, height = raster
    samples = (count - 1) // stride + 1
    raw = decode(ffmpeg, path, stream, [
        "-an", "-vf", f"select=not(mod(n\\,{stride})),scale={width}:{height}:flags=area,format=rgba",
        "-vsync", "0", "-frames:v", str(samples), "-threads", "1", "-f", "rawvideo",
    ])
    size = width * height * 4
    if len(raw) != samples * size:
        raise ValueError(f"Could not recover each expected proxy sample from {path.name}")
    return [memoryview(raw)[i:i + size] for i in range(0, len(raw), size)]


def green(pixel):
    r, g, b = pixel[:3]
    return g >= 56 and g - max(r, b) >= max(24, 0.18 * g)


def key_evidence(frames):
    """Estimate a screen swatch and locate conservative flat evidence regions."""
    w, h = PROXY_WIDTH, PROXY_HEIGHT
    edge = [y * w + x for y in range(h) for x in range(w) if x < 3 or y < 3 or x >= w - 3 or y >= h - 3]
    frame_colors = []
    regions = []
    for frame in frames:
        if any(alpha != 255 for alpha in frame[3::4]):
            raise ValueError("Foreground already has transparency")
        pixels = [tuple(frame[offset:offset + 4]) for offset in range(0, len(frame), 4)]
        screen_edges = [pixels[i] for i in edge if green(pixels[i])]
        if len(screen_edges) < 0.35 * len(edge):
            raise ValueError("No consistent border-connected green screen was found across the clip")
        swatch = tuple(median(pixel[c] for pixel in screen_edges) for c in range(3))
        frame_colors.append(swatch)
        screen_pixels = {i for i, p in enumerate(pixels) if green(p) and
                         max(abs(p[c] - swatch[c]) for c in range(3)) <= 48}
        # Region growing from the image perimeter avoids treating disconnected green wardrobe as screen.
        connected = screen_pixels.intersection(edge)
        queue = list(connected)
        for i in queue:
            x, y = i % w, i // w
            neighbors = (i - 1 if x else -1, i + 1 if x + 1 < w else -1,
                         i - w if y else -1, i + w if y + 1 < h else -1)
            for j in neighbors:
                if j in screen_pixels and j not in connected:
                    connected.add(j)
                    queue.append(j)
        screen, subject = [], []
        for y in range(1, h - 1):
            for x in range(1, w - 1):
                i = y * w + x
                neighborhood = (i, i - 1, i + 1, i - w, i + w)
                if all(j in connected for j in neighborhood):
                    screen.append(i)
                elif all(max(pixels[j][0], pixels[j][2]) - pixels[j][1] >= 18 for j in neighborhood):
                    subject.append(i)
        if len(screen) < w * h / 10 or len(subject) < w * h / 100:
            raise ValueError("Too little clear screen or distinguishable foreground to verify an unattended key")
        regions.append((screen, subject))
    color = [median(row[c] for row in frame_colors) for c in range(3)]
    if max(abs(row[c] - color[c]) for row in frame_colors for c in range(3)) > 42:
        raise ValueError("Screen color varies too much over time for a single editable key")
    return [component / 255 for component in color] + [1], regions


def matte_error(frames, regions):
    return [{"backgroundOpaqueFraction": sum(frame[4 * i + 3] > 12 for i in screen) / len(screen),
             "foregroundHoleFraction": sum(frame[4 * i + 3] < 243 for i in subject) / len(subject)}
            for frame, (screen, subject) in zip(frames, regions, strict=True)]


def matte_passes(errors):
    return all(row["backgroundOpaqueFraction"] <= 0.02 and row["foregroundHoleFraction"] <= 0.02 for row in errors)


def parameter_path(items, names, native_name=None):
    rows = [row for row in items if (row["name"].casefold() in names or
                                    (native_name is not None and row.get("matchName") == native_name))
            and "snapshot" in row]
    if len(rows) != 1:
        raise ValueError(f"Cannot identify a unique writable Keylight control for {', '.join(sorted(names))}")
    return rows[0]


def composite_error(composite, background, keyed, regions):
    def mismatch(frame, plate, pixels):
        return sum(max(abs(frame[4 * i + c] - plate[4 * i + c]) for c in range(3)) > 20
                   for i in pixels) / len(pixels)

    return [{"background": mismatch(frame, plate, screen), "foreground": mismatch(frame, matte, subject)}
            for frame, plate, matte, (screen, subject) in zip(composite, background, keyed, regions, strict=True)]


def semantic_regions(alpha_frames):
    regions = []
    for frame in alpha_frames:
        alpha = frame[3::4]
        clear = [i for i, value in enumerate(alpha) if value <= 2]
        opaque = [i for i, value in enumerate(alpha) if value >= 253]
        if len(clear) < len(alpha) * 0.02 or len(opaque) < len(alpha) * 0.005:
            raise ValueError("Semantic alpha lacks enough observable foreground or background to qualify the shot")
        regions.append((clear, opaque))
    return regions


def alpha_transfer_error(actual, expected):
    metrics = []
    for render, model in zip(actual, expected, strict=True):
        pairs = list(zip(render[3::4], model[3::4], strict=True))
        errors = [abs(a - b) for a, b in pairs]
        edges = [error for (_, alpha), error in zip(pairs, errors, strict=True) if 5 < alpha < 250]
        metrics.append({"meanCodeError": sum(errors) / len(errors),
                        "softAlphaMeanCodeError": sum(edges) / len(edges) if edges else None})
    return metrics


def readback_actions(controls):
    return [{"op": "projectInfo"}, {"op": "inspectComp", "comp": MATTE}, {"op": "inspectComp", "comp": COMPOSITE},
            *[{"op": "inspectProperty", "comp": MATTE, "name": FOREGROUND, "path": path} for path in controls]]


def effectcraft_keyer(state):
    state_dir = Path(state["machine_state_dir"]) if state.get("machine_state_dir") else fallback_state_directory()
    executable = discover("effectcraft", state_dir)
    if not executable:
        return None, "No trusted EffectCraft CLI was found"
    capability = probe("effectcraft", executable)
    required = {"engine.batch", "effect.list", "file.import", "comp.new", "comp.open", "layer.addItem",
                "layer.setSwitch", "effect.apply", "effect.pickColor", "prop.set", "comp.info", "footage.check"}
    if not required.issubset(capability.get("catalog_probe", {}).get("command_names", [])):
        return None, "The installed EffectCraft command catalog lacks the native keying workflow"
    request = ["exec", "effect.list", "--params", '{"filter":"keylight"}', "--empty", "--json"]
    response = run_cli(executable, request, timeout=30)
    effects = response.get("json")
    if not response["ok"] or not isinstance(effects, list):
        return None, "The installed EffectCraft effect catalog could not be inspected"
    for effect in effects:
        controls = {row["id"]: row for row in effect["params"]}
        if (effect["id"] == "ec.keying.keylight"
                and controls.get("screenColour", {}).get("type") == "color"
                and controls.get("screenMatte/clipBlack", {}).get("type") == "scalar"):
            return (executable, capability["version"], effect), None
    return None, "The installed EffectCraft version lacks the required editable screen-key controls"


def run_effectcraft_key(args, job, ffmpeg, ffprobe, native, fg, bg, fg_hash, bg_hash, fg_info,
                        shape, inference, regions, background_frames, stride, raster):
    executable, version, effect = native
    width, height, rate, count = shape
    work = Path(tempfile.mkdtemp(prefix="green-screen-ec-", dir=checked_directory(job / "projects", create=True)))
    receipt = work / "composite-evidence.json"
    project, output = work / "composite.ecproj", work / "composite.mov"
    report = {"ok": False, "status": "EXECUTING", "engine": "effectcraft", "version": version,
              "editorPolicy": "crafting-first", "creativeReview": "NOT_RUN", "workspace": str(work),
              "audioPolicy": "foreground only", "attempts": [], "inference": {**inference, "method": effect["id"]}}
    write_json(receipt, report)

    def invoke(stage, argv):
        report["lastStage"] = stage
        write_json(receipt, report)
        write_json(work / f"{stage}.request.json", argv)
        response = run_cli(executable, [*argv, "--json"], timeout=args.timeout, cwd=str(work))
        write_json(work / f"{stage}.receipt.json", response)
        if response.get("ok") is not True:
            report["status"] = response.get("outcome", "UNKNOWN_OUTCOME")
            raise RuntimeError(f"{stage}: {response.get('error')}")
        return response["json"]

    def command(stage, name, params, *cli_args):
        payload = invoke(stage, ["exec", name, "--params", json.dumps(params, ensure_ascii=True), *cli_args])
        return payload.get("result", payload)

    def step(command_id, **params):
        return {"command": command_id, "params": params}

    def render(stage, comp, path, channels, audio, from_project=project):
        invoke(stage, ["render", "--project", str(from_project), "--comp", comp, "--out", str(path),
                       "--format", "prores", "--prores", "4444", "--channels", channels, "--audio", audio])
        _, data = local_media(ffprobe, path)
        stream = first_stream(data, "video")
        if (not stream or stream.get("codec_name") != "prores" or stream.get("profile") != "4444"
                or video_shape(stream) != (width, height, rate)
                or decoded_frame_count(ffprobe, path, stream) != count):
            raise ValueError(f"{stage}: decoded ProRes profile, timing or size differs from the contract")
        require_constant_grid(ffprobe, path, stream, rate, count)
        return proxy_frames(ffmpeg, path, stream, count, stride, raster), data

    try:
        media = []
        for role, source, digest in ((FOREGROUND, fg, fg_hash), (BACKGROUND, bg, bg_hash)):
            dest = work / (role + source.suffix.lower())
            shutil.copyfile(source, dest)
            if sha256_file(dest) != digest:
                raise ValueError(f"{role} changed during packaging")
            media.append(dest)
        duration = float(count / rate)
        dimensions = dict(width=width, height=height, duration=duration, frameRate=float(rate))
        color = "effects/#1/screenColour"
        clip = "effects/#1/screenMatte/clipBlack"
        # The independent proxy locates the screen. Sample its color in the
        # native layer pipeline so decoder/range conversions cannot shift the key.
        sample_width, sample_height = raster
        screen = set(regions[0][0])
        sample = next((index for index in regions[0][0]
                       if 2 <= index % sample_width < sample_width - 2
                       and 2 <= index // sample_width < sample_height - 2
                       and all(index + dy * sample_width + dx in screen
                               for dy in range(-2, 3) for dx in range(-2, 3))), None)
        if sample is None:
            raise ValueError("No stable native screen-color sample region was found")
        x = (sample % sample_width + 0.5) * width / sample_width
        y = (sample // sample_width + 0.5) * height / sample_height
        build = command("build", "engine.batch", {"atomic": True, "steps": [
            step("file.import", paths=[p.name for p in media]),
            step("comp.new", name=MATTE, **dimensions),
            step("layer.addItem", item="$1.items.0", index=1, out=duration),
            step("effect.apply", layers=["$3.layer"], effect=effect["id"]),
            step("effect.pickColor", layer="$3.layer", effect=1, param="screenColour", x=x, y=y, average=True),
            step("comp.info", comp=MATTE),
            step("comp.new", name=COMPOSITE, **dimensions),
            step("layer.addItem", item="$1.items.1", index=1, out=duration),
            step("layer.setSwitch", layers=["$8.layer"], switch="audio", value=False),
            step("layer.addItem", item="$2.comp", index=1, out=duration),
            step("comp.info", comp=COMPOSITE),
        ]}, "--empty", "--save-as", str(project))["results"]
        if build[0]["errors"] or len(build[0]["items"]) != len(media) or build[3]["effect"] != effect["id"]:
            raise ValueError("EffectCraft did not import both plates or apply the discovered keyer")
        controls = {color: build[4]["color"]}
        if not green([round(value * 255) for value in controls[color]]):
            raise ValueError("The native picker did not sample a green screen color")
        report["inference"]["nativeScreenSample"] = {"x": x, "y": y, "color": controls[color]}

        matte = work / "matte.mov"
        keyed, _ = render("matte", MATTE, matte, "rgba", "off")
        errors = matte_error(keyed, regions)
        report["attempts"].append({"render": str(matte), "sha256": sha256_file(matte), "alphaMetrics": errors})
        if not matte_passes(errors) and all(row["foregroundHoleFraction"] <= 0.02 for row in errors):
            spec = next(row for row in effect["params"] if row["id"] == "screenMatte/clipBlack")
            if spec["min"] <= 8 <= spec["max"]:
                candidate = work / "refined.ecproj"
                command("refine", "engine.batch", {"atomic": True, "steps": [
                    step("comp.open", comp=MATTE),
                    step("prop.set", layer=media[0].name, path=clip, value=8),
                ]}, "--project", str(project), "--save-as", str(candidate))
                corrected = work / "refined-matte.mov"
                keyed, _ = render("refined-matte", MATTE, corrected, "rgba", "off", candidate)
                repaired = matte_error(keyed, regions)
                report["attempts"].append({"render": str(corrected), "sha256": sha256_file(corrected),
                                           "alphaMetrics": repaired})
                if any(a["foregroundHoleFraction"] > b["foregroundHoleFraction"]
                       for a, b in zip(repaired, errors, strict=True)):
                    raise ValueError("Clip Black repair regressed protected foreground")
                errors, project = repaired, candidate
                controls[clip] = 8
        if not matte_passes(errors):
            raise ValueError("EffectCraft matte failed foreground and background alpha checks")

        # Reopen through one-shot commands and check the serialized source identities.
        check = command("footage", "footage.check", {"wait": True}, "--project", str(project))
        if check["missing"] or check.get("errors") or check.get("unverified"):
            raise ValueError("Reopened EffectCraft project contains unavailable footage")
        document = json.loads(project.read_text(encoding="utf-8"))["items"]
        fg_id, bg_id = build[0]["items"]
        matte_id, comp_id = build[1]["comp"], build[6]["comp"]
        for item, path, digest in zip((fg_id, bg_id), media, (fg_hash, bg_hash), strict=True):
            stored = Path(document[str(item)]["kind"]["path"])
            if ((work / stored).resolve() != path or sha256_file(path) != digest):
                raise ValueError("Reopened EffectCraft source identity changed")
        matte_layers = document[str(matte_id)]["kind"]["layers"]
        comp_layers = document[str(comp_id)]["kind"]["layers"]
        if ([layer["source"]["item"] for layer in matte_layers] != [fg_id]
                or [layer["source"]["item"] for layer in comp_layers] != [matte_id, bg_id]):
            raise ValueError("Reopened EffectCraft layer stack changed")
        for name, expected in ((MATTE, build[5]), (COMPOSITE, build[10])):
            observed = command("reopen-" + str(expected["id"]), "comp.info", {"comp": name},
                               "--project", str(project))
            if observed != expected or any(abs(row["out"] - duration) > 1e-5 for row in observed["layers"]):
                raise ValueError("Reopened EffectCraft composition or layer timing changed")
        for i, (path, expected) in enumerate(controls.items()):
            observed = invoke(f"reopen-control-{i}", ["get", MATTE, "#1", path, "--project", str(project)])
            value = observed["value"]
            if isinstance(expected, list):
                matches = len(value) == len(expected) and all(abs(a - b) <= 1e-6 for a, b in zip(value, expected))
            else:
                matches = value == expected
            if not matches or observed["animated"]:
                raise ValueError(f"Reopened EffectCraft key control changed: {path}")

        composed, output_info = render("composite", COMPOSITE, output, "rgb", "auto")
        source_audio, audio = first_stream(fg_info, "audio"), first_stream(output_info, "audio")
        if bool(source_audio) != bool(audio):
            raise ValueError("Composite audio streams differ from the foreground audio policy")
        if audio and not decode(ffmpeg, output, audio, ["-vn", "-t", "1", "-ac", "2", "-ar", "8000", "-f", "s16le"]):
            raise ValueError("EffectCraft composite audio could not be decoded")
        errors = composite_error(composed, background_frames, keyed, regions)
        report["compositeMismatchFraction"] = errors
        if (any(alpha != 255 for frame in composed for alpha in frame[3::4])
                or any(max(row.values()) > 0.02 for row in errors)):
            raise ValueError("EffectCraft composite did not preserve protected plate regions")
        report.update(ok=True, status="MATTE_AND_COMPOSITE_VERIFIED", project=str(project), render=str(output),
                      projectSha256=sha256_file(project), renderSha256=sha256_file(output), frames=count,
                      sourceSha256={FOREGROUND: fg_hash, BACKGROUND: bg_hash})
    except (KeyError, TypeError, ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
        if report["status"] == "EXECUTING":
            report["status"] = "REJECTED"
        report["error"] = str(exc)
    write_json(receipt, report)
    return {**report, "receipt": str(receipt)}


def run(args, job, ffmpeg, ffprobe, executable):
    state_path = checked_directory(job / "plans") / "init_state.json"
    if state_path.is_symlink() or not state_path.is_file():
        raise ValueError("An initialized local job is required")
    state = json.loads(state_path.read_text(encoding="utf-8"))
    policy = state.get("editor_priority")
    if policy not in {"adobe-only", "crafting-first"}:
        raise ValueError("The job must declare a supported editor policy")
    wrap_opacity = getattr(args, "light_wrap", None)
    if wrap_opacity is not None and (not math.isfinite(wrap_opacity) or not 5 <= wrap_opacity <= 35):
        raise ValueError("Light wrap opacity must be between 5 and 35 percent")

    fg, fg_info = local_media(ffprobe, args.foreground)
    bg, bg_info = local_media(ffprobe, args.background)
    fg_hash, bg_hash = sha256_file(fg), sha256_file(bg)
    fg_video, bg_video = first_stream(fg_info, "video"), first_stream(bg_info, "video")
    if not fg_video or not bg_video or fg_hash == bg_hash:
        raise ValueError("Separate foreground and background video plates are required")
    width, height, rate = video_shape(fg_video)
    if video_shape(bg_video) != (width, height, rate):
        raise ValueError("Background raster and frame rate must match the foreground")
    count = decoded_frame_count(ffprobe, fg, fg_video)
    bg_count = decoded_frame_count(ffprobe, bg, bg_video)
    if bg_count < count:
        raise ValueError("Background does not cover the whole foreground")

    semantic_model = getattr(args, "semantic_model", None)
    semantic = semantic_model is not None
    roto = args.clean_plate is not None
    if roto and semantic:
        raise ValueError("Choose either clean-plate roto or semantic matting")
    if roto and count > MAX_ROTO_FRAMES:
        raise ValueError(f"Clean-plate roto is limited to {MAX_ROTO_FRAMES} frames per clip")
    stride = 1 if roto else max(1, (count - 1) // 23)
    raster = (min(192, width), min(108, height)) if roto else (PROXY_WIDTH, PROXY_HEIGHT)
    masks = []
    inference = {"sampledFrames": list(range(0, count, stride)), "proxyRaster": list(raster)}
    if roto:
        clean, clean_info = local_media(ffprobe, args.clean_plate)
        clean_hash = sha256_file(clean)
        clean_video = first_stream(clean_info, "video")
        if (not clean_video or video_shape(clean_video) != (width, height, rate) or
                decoded_frame_count(ffprobe, clean, clean_video) < count or clean_hash == fg_hash):
            raise ValueError("Clean plate must be separate conformed footage covering the foreground")
        clean_frames = proxy_frames(ffmpeg, clean, clean_video, count, stride, raster)
        foreground_frames = proxy_frames(ffmpeg, fg, fg_video, count, stride, raster)
        masks, regions = derive_masks(foreground_frames, clean_frames, *raster, width, height)
        inference.update(method="clean-plate roto", cleanPlateSha256=clean_hash, maskKeyframes=len(masks))
        if sha256_file(clean) != clean_hash:
            raise ValueError("Clean plate changed during analysis")
    elif not semantic:
        foreground_frames = proxy_frames(ffmpeg, fg, fg_video, count, stride, raster)
        swatch, regions = key_evidence(foreground_frames)
        inference.update(method="Keylight", screenColor=swatch)
    background_frames = proxy_frames(ffmpeg, bg, bg_video, count, stride, raster)
    if any(alpha != 255 for frame in background_frames for alpha in frame[3::4]):
        raise ValueError("Background must be opaque")

    # Adobe templates specify a separate delivery contract. The native route
    # selects a ProRes 4444 checkpoint and composite when no template was requested.
    native_reason = "EffectCraft applies to standard SDR chroma-key MOV jobs"
    if (policy == "crafting-first" and not (semantic or roto or wrap_opacity is not None)
            and args.extension == ".mov" and not args.output_template and not args.matte_output_template
            and all(stream.get("color_transfer") in (None, "bt709", "iec61966-2-1", "unknown")
                    and stream.get("color_primaries") in (None, "bt709", "unknown")
                    for stream in (fg_video, bg_video))):
        native, native_reason = effectcraft_keyer(state)
        if native:
            for plate, stream, total in ((fg, fg_video, count), (bg, bg_video, bg_count)):
                require_constant_grid(ffprobe, plate, stream, rate, total)
            return run_effectcraft_key(
                args, job, ffmpeg, ffprobe, native, fg, bg, fg_hash, bg_hash, fg_info,
                (width, height, rate, count), inference, regions, background_frames, stride, raster,
            )
    if not executable or not args.output_template:
        raise ValueError(f"{native_reason}. Adobe fallback requires an installed host and --output-template")

    work = Path(tempfile.mkdtemp(prefix="green-screen-", dir=checked_directory(job / "projects", create=True)))
    project, receipt_path = work / "composite.aep", work / "composite-evidence.json"
    report = {"ok": False, "status": "EXECUTING", "workspace": str(work), "editorPolicy": policy,
              "inference": inference,
              "creativeReview": "NOT_RUN", "audioPolicy": "foreground only", "attempts": []}
    write_json(receipt_path, report)

    def execute(stage, actions):
        plan = {"jobRoot": str(work), "undoGroup": "Green-screen composite", "actions": actions}
        result, jsx = work / f"{stage}.json", work / f"{stage}.jsx"
        jsx.write_text(compile_jsx(plan, result), encoding="utf-8")
        response = dispatch(executable, jsx, result, args.timeout)
        write_json(work / f"{stage}.receipt.json", response)
        if response.get("ok") is not True:
            report["status"] = response.get("outcome", "UNKNOWN_OUTCOME")
            raise RuntimeError(f"{stage}: {response.get('error')}")
        return response["actions"]

    def pack(path, name, digest):
        target = work / f"{name}{path.suffix.lower()}"
        shutil.copyfile(path, target)
        if sha256_file(target) != digest:
            raise ValueError(f"Plate changed during analysis or packaging: {path.name}")
        return target

    def render_actions(comp, path, template):
        controls = {"serial": True} if getattr(args, "serial_render", False) else {}
        return [{"op": "queueRender", "comp": comp, "outputPath": str(path), "outputModuleTemplate": template},
                {"op": "renderQueueRender", **controls}]

    def inspect_video(path):
        _, data = local_media(ffprobe, path)
        stream = first_stream(data, "video")
        if (not stream or video_shape(stream) != (width, height, rate)
                or decoded_frame_count(ffprobe, path, stream) != count):
            raise ValueError(f"Rendered plate failed raster, timebase or frame-count checks: {path.name}")
        return proxy_frames(ffmpeg, path, stream, count, stride, raster), data

    try:
        fg_copy = pack(fg, "foreground", fg_hash)
        bg_copy = pack(bg, "background", bg_hash)
        duration = float(count / rate)
        dimensions = {"width": width, "height": height, "fps": float(rate), "duration": duration}
        bounds = {"startTime": 0, "inPoint": 0, "outPoint": duration}
        foreground_audio = first_stream(fg_info, "audio") is not None
        open_project = {"op": "openProject", "path": str(project)}
        checkpoint = [{"op": "save"}, {"op": "closeProject"}]
        mask_layer = {"comp": MATTE, "name": FOREGROUND}
        if semantic:
            alpha_plate = work / "inferred-alpha.mov"
            inference.update(method="recurrent human matting", **infer_matte(
                ffmpeg, ffprobe, fg_copy, semantic_model, alpha_plate,
                provider=getattr(args, "semantic_provider", "CPUExecutionProvider"), timeout=args.timeout,
            ))
            _, alpha_info = local_media(ffprobe, alpha_plate)
            alpha_frames = proxy_frames(ffmpeg, alpha_plate, first_stream(alpha_info, "video"), count, stride, raster)
            regions = semantic_regions(alpha_frames)
            isolate = [
                {"op": "importFile", "path": str(alpha_plate), "name": SEMANTIC_ALPHA},
                {"op": "addFootageLayer", "comp": MATTE, "item": SEMANTIC_ALPHA, "name": SEMANTIC_ALPHA},
                {"op": "setLayerTiming", "comp": MATTE, "name": SEMANTIC_ALPHA, **bounds},
                {"op": "setTrackMatte", **mask_layer, "matteName": SEMANTIC_ALPHA, "matteType": "ALPHA"},
                {"op": "setLayerSwitches", "comp": MATTE, "name": SEMANTIC_ALPHA, "videoEnabled": False},
            ]
            write_json(receipt_path, report)
        elif roto:
            isolate = [{"op": "addMask", **mask_layer, "maskName": ROTO_NAME, "mode": "ADD", "shape": masks[0]}]
            for frame, shape in enumerate(masks):
                key = {**mask_layer, "path": ROTO_PATH, "time": float(frame / rate)}
                isolate.extend([{"op": "addKeyframe", **key, "value": shape},
                                {"op": "setKeyframeInterpolation", **key, "inType": "HOLD"}])
        else:
            isolate = [{"op": "addEffect", **mask_layer, "matchName": KEYLIGHT}]
        created = execute("build", [
            {"op": "newProject"}, {"op": "saveAs", "path": str(project)},
            {"op": "setProjectColor", "bitsPerChannel": 16, "workingSpace": "", "linearBlending": False},
            {"op": "importFile", "path": str(fg_copy), "name": FOREGROUND},
            {"op": "importFile", "path": str(bg_copy), "name": BACKGROUND},
            {"op": "createComp", "name": MATTE, **dimensions},
            {"op": "addFootageLayer", "comp": MATTE, "item": FOREGROUND, "name": FOREGROUND},
            {"op": "setLayerTiming", "comp": MATTE, "name": FOREGROUND, **bounds},
            {"op": "setLayerSwitches", "comp": MATTE, "name": FOREGROUND, "audioEnabled": False},
            *isolate,
            {"op": "createComp", "name": COMPOSITE, **dimensions},
            {"op": "addFootageLayer", "comp": COMPOSITE, "item": BACKGROUND, "name": BACKGROUND},
            {"op": "setLayerTiming", "comp": COMPOSITE, "name": BACKGROUND, **bounds},
            {"op": "setLayerSwitches", "comp": COMPOSITE, "name": BACKGROUND, "audioEnabled": False},
            {"op": "addFootageLayer", "comp": COMPOSITE, "item": MATTE, "name": MATTE},
            {"op": "setLayerTiming", "comp": COMPOSITE, "name": MATTE, **bounds},
            {"op": "setLayerSwitches", "comp": COMPOSITE, "name": MATTE, "audioEnabled": False},
            *([{"op": "addFootageLayer", "comp": COMPOSITE, "item": FOREGROUND, "name": "Original dialogue"},
               {"op": "setLayerTiming", "comp": COMPOSITE, "name": "Original dialogue", **bounds},
               {"op": "setLayerSwitches", "comp": COMPOSITE, "name": "Original dialogue",
                "videoEnabled": False, "audioEnabled": True}] if foreground_audio else []),
            *([] if roto or semantic else [{"op": "inspectPropertyTree", **mask_layer, "path": EFFECT_PATH, "limit": 150}]),
            *checkpoint,
        ])

        def set_key(row, value):
            return {"op": "setProperty", "comp": MATTE, "name": FOREGROUND, "path": row["path"], "value": value}

        def matte_trial(label, settings):
            path = work / f"{label}{args.extension}"
            execute(label, [open_project, *settings, *render_actions(MATTE, path, args.matte_output_template), *checkpoint])
            frames, _ = inspect_video(path)
            if all(alpha == 255 for frame in frames for alpha in frame[3::4]):
                raise ValueError("Matte render is entirely opaque. Verify the RGB-plus-alpha output template and foreground isolation")
            errors = matte_error(frames, regions)
            report["attempts"].append({"render": str(path), "alphaMetrics": errors})
            write_json(receipt_path, report)
            return frames, errors

        if semantic:
            controls = []
            keyed, errors = matte_trial("semantic-matte", [])
            transfer = alpha_transfer_error(keyed, alpha_frames)
            report["semanticAlphaTransferMeanCodeError"] = transfer
            if (not matte_passes(errors) or any(row["meanCodeError"] > 2
                    or (row["softAlphaMeanCodeError"] or 0) > 5 for row in transfer)):
                raise ValueError("Native render did not preserve the independently inferred soft matte")
        elif roto:
            controls = [ROTO_PATH]
            keyed, errors = matte_trial("roto-matte", [])
            if not matte_passes(errors):
                raise ValueError("Rendered native roto mask did not reproduce the inferred contour")
        else:
            items = created[-3]["properties"]["items"]
            color = parameter_path(items, {"screen colour", "screen color"}, f"{KEYLIGHT}-0004")
            controls = [color["path"]]
            keyed, errors = matte_trial("initial-matte", [set_key(color, swatch)])
        if not (roto or semantic) and not matte_passes(errors):
            # Screen leakage is the only defect this single bounded change can correct.
            if any(row["foregroundHoleFraction"] > 0.02 for row in errors):
                raise ValueError("Initial Keylight matte damages foreground")
            clip = parameter_path(items, {"clip black"}, f"{KEYLIGHT}-0012")
            value = clip["snapshot"]["value"]
            amended = max(8, value + 5)
            corrected_frames, retried = matte_trial("refined-matte", [set_key(clip, amended)])
            if not matte_passes(retried) or any(after["foregroundHoleFraction"] > before["foregroundHoleFraction"]
                                                for before, after in zip(errors, retried, strict=True)):
                execute("restore-matte", [open_project, set_key(clip, value), *checkpoint])
                raise ValueError("Clip Black correction failed or regressed protected foreground")
            controls.append(clip["path"])
            keyed = corrected_frames

        output = work / f"composite{args.extension}"
        checks = readback_actions(controls)
        observed = execute("composite", [open_project, *render_actions(COMPOSITE, output, args.output_template),
                                         *checks, *checkpoint])
        reopened = execute("reopen", [open_project, *checks, {"op": "closeProject"}])
        # Project revisions and dirty state can legitimately change after a save.
        if observed[3]["color"] != reopened[1]["color"] or observed[4:-2] != reopened[2:-1]:
            raise ValueError("Native composition or key controls changed after reopening")
        key_comp, sequence = reopened[2]["composition"], reopened[3]["composition"]
        key_layers = key_comp["layers"]
        layers = sequence["layers"]
        expected_layers = (["Original dialogue"] if foreground_audio else []) + [MATTE, BACKGROUND]
        for composition in (key_comp, sequence):
            if ((composition["width"], composition["height"]) != (width, height)
                    or composition["pixelAspect"] != 1 or abs(composition["frameDuration"] - float(1 / rate)) > 1e-5
                    or abs(composition["duration"] - duration) > 1e-5
                    or any(abs(layer[field] - expected) > 1e-5 for layer in composition["layers"]
                           for field, expected in (("startTime", 0), ("inPoint", 0), ("outPoint", duration)))):
                raise ValueError("Native plate timing or composition raster differs from the decoded source")
        if len(key_layers) != (2 if semantic else 1):
            raise ValueError("Unexpected native foreground and matte layer count")
        fg_layer = key_layers[-1]
        effects = [(entry["matchName"], entry["enabled"]) for entry in fg_layer["effects"]]
        if (effects != ([] if roto or semantic else [(KEYLIGHT, True)])
                or [x["name"] for x in layers] != expected_layers or layers[-2]["sourceId"] != key_comp["id"]
                or Path(layers[-1]["sourcePath"]).resolve() != bg_copy
                or Path(fg_layer["sourcePath"]).resolve() != fg_copy
                or any(not layer["videoEnabled"] or layer["audioEnabled"] for layer in layers[-2:] + [fg_layer])
                or (foreground_audio and (layers[0]["videoEnabled"] or not layers[0]["audioEnabled"]
                                          or Path(layers[0]["sourcePath"]).resolve() != fg_copy))):
            raise ValueError("Native background and foreground layer stack failed verification")
        if semantic:
            matte_layer = key_layers[0]
            if (matte_layer["name"] != SEMANTIC_ALPHA or matte_layer["videoEnabled"]
                    or Path(matte_layer["sourcePath"]).resolve() != alpha_plate
                    or fg_layer["trackMatte"] != {"present": True, "layerId": matte_layer["id"], "type": "ALPHA"}
                    or sha256_file(alpha_plate) != inference["alphaSha256"]):
                raise ValueError("Reopened foreground is missing its original inferred alpha track matte")
        if roto and len(reopened[4]["property"]["keys"]) != count:
            raise ValueError("Reopened native roto mask is missing frame keys")
        composed, output_info = inspect_video(output)
        if foreground_audio:
            audio = first_stream(output_info, "audio")
            if not audio or not decode(ffmpeg, output, audio, ["-vn", "-ac", "2", "-ar", "8000", "-f", "s16le"]):
                raise ValueError("Foreground audio was not preserved in the composite output")
        errors = composite_error(composed, background_frames, keyed, regions)
        report["compositeMismatchFraction"] = errors
        if (any(alpha != 255 for frame in composed for alpha in frame[3::4])
                or any(max(row.values()) > 0.02 for row in errors)):
            raise ValueError("Final composite does not preserve the screened background and keyed foreground regions")
        if wrap_opacity is not None:
            report["withoutLightWrap"] = str(output)
            prepared, inspections, values, radius = plan_wrap(MATTE, BACKGROUND, COMPOSITE, dimensions,
                                                              wrap_opacity, foreground_audio)
            wrapped = work / f"light-wrap{args.extension}"
            execute("light-wrap-render", [open_project, *prepared,
                                          *render_actions(WRAPPED, wrapped, args.output_template), *checkpoint])
            inspected = execute("light-wrap-reopen", [open_project, *inspections, {"op": "closeProject"}])
            verify_wrap_readback(inspected[1:-1], values, key_comp["id"], sequence["id"], bg_copy, foreground_audio)
            wrapped_frames, wrapped_info = inspect_video(wrapped)
            if any(alpha != 255 for frame in wrapped_frames for alpha in frame[3::4]):
                raise ValueError("Opaque composite developed transparency during light wrap")
            wrap_raster = (min(384, width), min(216, height))
            pixel_radius = max(2, math.ceil(2 * radius * wrap_raster[1] / height))
            candidates = []
            for path in (output, wrapped, Path(report["attempts"][-1]["render"])):
                _, sampled = local_media(ffprobe, path)
                candidates.append(proxy_frames(ffmpeg, path, first_stream(sampled, "video"),
                                               count, stride, wrap_raster))
            evidence = measure_wrap(*candidates, *wrap_raster, pixel_radius)
            report["lightWrap"] = {"composition": WRAPPED, "opacityPercent": wrap_opacity,
                                   "chokePixels": radius, "comparison": evidence}
            if not wrap_passes(evidence):
                raise ValueError("Light wrap was ineffective or changed protected regions")
            if foreground_audio:
                wrapped_audio = first_stream(wrapped_info, "audio")
                audio_decode = ["-vn", "-ac", "2", "-ar", "8000", "-f", "s16le"]
                if not wrapped_audio or decode(ffmpeg, wrapped, wrapped_audio, audio_decode) != decode(
                        ffmpeg, output, first_stream(output_info, "audio"), audio_decode):
                    raise ValueError("Light-wrap export changed the baseline audio")
            output = wrapped
        report.update(ok=True, status="MATTE_AND_COMPOSITE_VERIFIED", project=str(project), render=str(output),
                      projectSha256=sha256_file(project), renderSha256=sha256_file(output), frames=count)
    except (KeyError, TypeError, ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
        if report["status"] == "EXECUTING":
            report["status"] = "REJECTED"
        report["error"] = str(exc)
    write_json(receipt_path, report)
    return {**report, "receipt": str(receipt_path)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("foreground", type=Path)
    parser.add_argument("background", type=Path)
    method = parser.add_mutually_exclusive_group()
    method.add_argument("--clean-plate", type=Path, help="Select locked-off clean-plate roto instead of Keylight")
    method.add_argument("--semantic-model", type=Path, help="Use a trusted local RVM FP32 ONNX human matting model")
    parser.add_argument("--semantic-provider", choices=("CPUExecutionProvider", "CUDAExecutionProvider"),
                        default="CPUExecutionProvider")
    parser.add_argument("--light-wrap", type=float, metavar="OPACITY_PERCENT",
                        help="Render an editable inner-edge light wrap at 5–35 percent opacity")
    parser.add_argument("--job-root", type=Path, required=True)
    parser.add_argument("--matte-output-template", help="Native AE single-file RGB-plus-alpha template. Defaults to the output template.")
    parser.add_argument("--output-template", help="Native AE single-file composite template")
    parser.add_argument("--extension", choices=(".mov", ".avi"), required=True)
    parser.add_argument("--serial-render", action="store_true",
                        help="Disable Multi-Frame Rendering for this job's render scripts")
    parser.add_argument("--timeout", type=float, default=600)
    args = parser.parse_args()
    args.matte_output_template = args.matte_output_template or args.output_template
    try:
        if not math.isfinite(args.timeout) or not 0 < args.timeout <= 3600:
            raise ValueError("Render timeout must be within (0,3600] seconds")
        job = args.job_root.resolve(strict=True)
        restore_job_media_path(job / "analysis/environment.json")
        ffmpeg, ffprobe, executable = shutil.which("ffmpeg"), shutil.which("ffprobe"), find_adobe_tool("afterfx")
        if not ffmpeg or not ffprobe:
            raise ValueError("FFmpeg and FFprobe are required")
        report = run(args, job, ffmpeg, ffprobe, executable)
    except (KeyError, ValueError, OSError, subprocess.SubprocessError) as exc:
        report = {"ok": False, "status": "REJECTED", "error": str(exc)}
    print(json.dumps(report, ensure_ascii=False))
    return 0 if report["ok"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
