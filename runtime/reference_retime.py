"""Infer editable forward time-remapping paths from ordered RGB frame evidence."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
import heapq


MIN_SHOT_FRAMES = 8
MAX_SHOT_FRAMES = 600
MAX_FRAME_STEP = 3
MAX_REACHABLE_FRAMES = 2048
MIN_DIFFERENT_FRAME_MARGIN = 0.5


@dataclass(frozen=True, slots=True)
class _Path:
    source_frame: int
    total_error: float
    worst_error: float
    previous: _Path | None


def _closest(paths):
    # Two paths per state retain the actual runner-up even if paths later merge.
    return heapq.nsmallest(2, paths, key=lambda path: path.total_error)


def _trace(path):
    frames = []
    while path is not None:
        frames.append(path.source_frame)
        path = path.previous
    return frames[::-1]


def match_retime(shot, indexed, candidate_frames, distance, limit, remaining):
    """Match one shot on its native-rate grid within the caller's shared score budget.

    A path may repeat a source frame or advance by at most three per output
    frame. All output frames must have a matching signature. A competing path
    within the evidence margin makes the edit unresolved.
    """
    if not MIN_SHOT_FRAMES <= len(shot) <= MAX_SHOT_FRAMES:
        return {"state": "UNSUPPORTED_RETIME_DURATION"}
    initial_budget = remaining[0]
    sources = {}
    active = {}
    for ordinal, source, frames in candidate_frames(shot[0], indexed, limit):
        if remaining[0] <= 0:
            return {"state": "SEARCH_LIMIT"}
        remaining[0] -= 1
        score = distance(shot[0], frames[ordinal])
        if score <= limit:
            sources[source] = frames
            active[source, ordinal] = [_Path(ordinal, score, score, None)]
            if len(active) > MAX_REACHABLE_FRAMES:
                return {"state": "SEARCH_LIMIT"}

    for frame in shot[1:]:
        reachable = defaultdict(list)
        for (source, ordinal), paths in active.items():
            stop = min(ordinal + MAX_FRAME_STEP + 1, len(sources[source]))
            for target in range(ordinal, stop):
                reachable[source, target].extend(paths)
        active = {}
        for (source, target), predecessors in reachable.items():
            if remaining[0] <= 0:
                return {"state": "SEARCH_LIMIT"}
            remaining[0] -= 1
            score = distance(frame, sources[source][target])
            if score <= limit:
                active[source, target] = [
                    _Path(target, previous.total_error + score, max(previous.worst_error, score), previous)
                    for previous in _closest(predecessors)
                ]
                if len(active) > MAX_REACHABLE_FRAMES:
                    return {"state": "SEARCH_LIMIT"}
        if not active:
            return {"state": "NO_MATCH"}

    finalists = heapq.nsmallest(2, ((source, path) for (source, _), paths in active.items() for path in paths),
                               key=lambda row: row[1].total_error)
    source, winner = finalists[0]
    mean = winner.total_error / len(shot)
    mapping = _trace(winner)
    evidence = {"comparisons": initial_budget - remaining[0], "runnerUp": None}
    if len(finalists) > 1:
        other_source, other = finalists[1]
        different = (len(shot) if source != other_source else
                     sum(a != b for a, b in zip(mapping, _trace(other))))
        margin = (other.total_error - winner.total_error) / different
        evidence["runnerUp"] = {"changedOutputFrames": different, "meanRgbMarginOnChangedFrames": margin}
        if margin <= MIN_DIFFERENT_FRAME_MARGIN:
            return {"state": "AMBIGUOUS", **evidence}
    jumps = [after - before for before, after in zip(mapping, mapping[1:])]
    rate = sum(jumps) / len(jumps)
    if all(step == 1 for step in jumps) or rate < 0.25:
        return {"state": "INSUFFICIENT_RETIME_EVIDENCE", **evidence}
    return {
        "state": "RETIMED", "source": source, "startFrame": mapping[0], "endFrame": mapping[-1] + 1,
        "sourceFrames": mapping, "meanRgbError": mean, "maxRgbError": winner.worst_error, "meanRate": rate,
        "stepHistogram": {str(step): jumps.count(step) for step in sorted(set(jumps))}, **evidence,
    }
