"""Author and verify an editable inner-edge light wrap in After Effects."""
from __future__ import annotations

from math import isclose
from pathlib import Path


EDGE = "Light wrap inner-edge mask"
WRAPPED = "Composite with light wrap"
INNER = "Choked matte"
OUTER = "Original soft matte"
BASE = "Composite without light wrap"
FILL = "Blurred environment at subject edge"
CHOKER = "ADBE Simple Choker"
GAUSSIAN = "ADBE Gaussian Blur 2"


def plan_wrap(matte, background, baseline, dimensions, opacity, audio):
    duration = dimensions["duration"]
    radius = min(30.0, max(3.0, dimensions["height"] / 85))

    def add(comp, item, name, *, audio=False):
        target = {"comp": comp, "name": name}
        return [
            {"op": "addFootageLayer", **target, "item": item},
            {"op": "setLayerTiming", **target, "startTime": 0, "inPoint": 0, "outPoint": duration},
            {"op": "setLayerSwitches", **target, "audioEnabled": audio},
        ]

    def mask(comp, layer, alpha, matte_type):
        return [
            {"op": "setTrackMatte", "comp": comp, "name": layer, "matteName": alpha, "matteType": matte_type},
            {"op": "setLayerSwitches", "comp": comp, "name": alpha, "videoEnabled": False},
        ]

    controls = [
        (EDGE, INNER, ["ADBE Effect Parade", CHOKER, f"{CHOKER}-0002"], radius),
        (WRAPPED, FILL, ["ADBE Effect Parade", GAUSSIAN, f"{GAUSSIAN}-0001"], radius * 4),
        (WRAPPED, FILL, ["ADBE Effect Parade", GAUSSIAN, f"{GAUSSIAN}-0003"], 1),
        (WRAPPED, FILL, ["ADBE Transform Group", "ADBE Opacity"], opacity),
    ]
    actions = [
        {"op": "createComp", "name": EDGE, **dimensions},
        *add(EDGE, matte, OUTER), *add(EDGE, matte, INNER),
        {"op": "addEffect", "comp": EDGE, "name": INNER, "matchName": CHOKER},
        *mask(EDGE, OUTER, INNER, "ALPHA_INVERTED"),
        {"op": "createComp", "name": WRAPPED, **dimensions},
        *add(WRAPPED, baseline, BASE, audio=audio),
        *add(WRAPPED, background, FILL), *add(WRAPPED, EDGE, EDGE),
        {"op": "addEffect", "comp": WRAPPED, "name": FILL, "matchName": GAUSSIAN},
        *mask(WRAPPED, FILL, EDGE, "ALPHA"),
        *[{"op": "setProperty", "comp": comp, "name": name, "path": path, "value": value}
          for comp, name, path, value in controls],
    ]
    inspections = [
        {"op": "inspectComp", "comp": EDGE}, {"op": "inspectComp", "comp": WRAPPED},
        *[{"op": "inspectProperty", "comp": comp, "name": name, "path": path}
          for comp, name, path, _ in controls],
    ]
    return actions, inspections, [value for _, _, _, value in controls], radius


def verify_wrap_readback(results, values, matte_id, baseline_id, background_path, audio):
    edge, wrapped = (row["composition"] for row in results[:2])
    inner, outer = edge["layers"]
    mask, fill, base = wrapped["layers"]
    if ([row["name"] for row in (inner, outer, mask, fill, base)] != [INNER, OUTER, EDGE, FILL, BASE]
            or any(row["videoEnabled"] for row in (inner, mask))
            or not all(row["videoEnabled"] for row in (outer, fill, base))
            or base["audioEnabled"] != audio or any(row["audioEnabled"] for row in (inner, outer, mask, fill))
            or inner["sourceId"] != matte_id or outer["sourceId"] != matte_id
            or mask["sourceId"] != edge["id"] or base["sourceId"] != baseline_id
            or Path(fill["sourcePath"]).resolve() != background_path
            or outer["trackMatte"] != {"present": True, "layerId": inner["id"], "type": "ALPHA_INVERTED"}
            or fill["trackMatte"] != {"present": True, "layerId": mask["id"], "type": "ALPHA"}
            or any(not isclose(row["property"]["value"], value, abs_tol=1e-5)
                   for row, value in zip(results[2:], values, strict=True))):
        raise ValueError("Native light-wrap graph or effect controls failed reopen verification")


def measure_wrap(baseline, wrapped, mattes, width, height, radius):
    """Require measurable changes near a subject edge and preserve distant pixels."""
    evidence = []
    for before, after, matte in zip(baseline, wrapped, mattes, strict=True):
        near, foreground, background = [], [], []
        alpha = matte[3::4]
        for y in range(radius, height - radius):
            for x in range(radius, width - radius):
                i = y * width + x
                neighbors = [alpha[(y + dy) * width + x + dx]
                             for dy in (-radius, 0, radius) for dx in (-radius, 0, radius)]
                error = max(abs(before[4 * i + c] - after[4 * i + c]) for c in range(3))
                if min(neighbors) >= 250:
                    foreground.append(error)
                elif max(neighbors) <= 5:
                    background.append(error)
                else:
                    near.append(error)
        if min(len(near), len(foreground), len(background)) < 25:
            raise ValueError("Light wrap needs enough sampled edge and protected foreground/background pixels")
        evidence.append({"edgeChangedFraction": sum(v >= 3 for v in near) / len(near),
                         "foregroundMeanMaxCodeChange": sum(foreground) / len(foreground),
                         "backgroundMeanMaxCodeChange": sum(background) / len(background),
                         "maxProtectedChangedFraction": max(sum(v > 5 for v in samples) / len(samples)
                                                           for samples in (foreground, background))})
    return evidence


def wrap_passes(evidence):
    return (bool(evidence) and sum(row["edgeChangedFraction"] >= 0.03 for row in evidence) >= len(evidence) / 4
            and all(max(row["foregroundMeanMaxCodeChange"], row["backgroundMeanMaxCodeChange"]) <= 2
                    and row["maxProtectedChangedFraction"] <= 0.01 for row in evidence))
