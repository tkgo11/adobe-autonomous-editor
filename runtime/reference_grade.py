"""Infer restrained per-shot SDR Levels corrections from aligned RGB samples."""
from __future__ import annotations

from collections import Counter


LEVELS = "ADBE Pro Levels2"
# After Effects Levels (Individual Controls), including the group slots.
CHANNEL_SLOTS = (11, 18, 25)
IDENTITY = (0.0, 1.0, 0.0, 1.0)


def affine(pairs):
    count = sum(pairs.values())
    sx = sum(x * weight for (x, _), weight in pairs.items())
    sy = sum(y * weight for (_, y), weight in pairs.items())
    variance = sum(x * x * weight for (x, _), weight in pairs.items()) - sx * sx / count
    if variance < 225 * count:
        return None
    covariance = sum(x * y * weight for (x, y), weight in pairs.items()) - sx * sy / count
    slope = covariance / variance
    return slope, (sy - slope * sx) / count / 255


def fit_channel(training, check):
    # Saturated code values do not constrain the unclipped transfer function.
    interior = Counter({pair: n for pair, n in training.items() if all(3 < p < 252 for p in pair)})
    if sum(interior.values()) < 128:
        return IDENTITY
    fit = affine(interior)
    if fit is None:
        return IDENTITY
    slope, offset = fit
    # The proposed lift can accommodate a raised black floor. The independent
    # render comparison still enforces the caller's original fidelity limits.
    if not 0.65 <= slope <= 1.55 or abs(offset) > 0.25:
        return IDENTITY
    interval = max(0, -offset / slope), min(1, (1 - offset) / slope)
    controls = (*interval, max(0, slope * interval[0] + offset), min(1, slope * interval[1] + offset))
    for pairs in (training, check):
        total = sum(pairs.values())
        before = sum(abs(x - y) * n for (x, y), n in pairs.items()) / total
        after = sum(abs(min(255, max(0, slope * x + offset * 255)) - y) * n
                    for (x, y), n in pairs.items()) / total
        if before - after < 0.75 or after > min(before * 0.75, 6):
            return IDENTITY
    return controls


def fit_shots(reference, render, durations):
    """Use interleaved held-out frames and refuse corrections without repeatable gain."""
    if len(reference) != len(render) or sum(durations) != len(reference):
        return {}
    result = {}
    offset = 0
    for shot, duration in enumerate(durations, 1):
        if duration >= 8:
            sets = [[Counter() for _ in range(3)] for _ in range(2)]
            stride = max(1, duration // 48)
            for ordinal, frame in enumerate(range(offset, offset + duration, stride)):
                for channel, histogram in enumerate(sets[ordinal % 2]):
                    histogram.update(zip(render[frame][channel::3], reference[frame][channel::3]))
            controls = [fit_channel(train, check) for train, check in zip(*sets)]
            if any(row != IDENTITY for row in controls):
                result[shot] = controls
        offset += duration
    return result


def native_levels(comp, layer, controls):
    target = {"comp": comp, "name": layer}
    settings = []
    for slot, (in_black, in_white, out_black, out_white) in zip(CHANNEL_SLOTS, controls):
        for index, value in zip((slot, slot + 1, slot + 3, slot + 4),
                                (in_black, in_white, out_black, out_white)):
            settings.append({"op": "setProperty", **target,
                             "path": ["ADBE Effect Parade", LEVELS, f"{LEVELS}-{index:04}"],
                             "value": value})
    return [{"op": "addEffect", **target, "matchName": LEVELS}, *settings], [
        {"op": "inspectProperty", **target, "path": setting["path"]} for setting in settings
    ]
