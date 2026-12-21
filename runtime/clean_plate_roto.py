"""Extract editable roto contours from a locked-off foreground and clean plate."""
from __future__ import annotations

from statistics import median


MAX_ROTO_FRAMES = 240
MAX_VERTICES = 512


def neighbors(i, width, height):
    y, x = divmod(i, width)
    return (i - 1 if x else -1, i + 1 if x + 1 < width else -1,
            i - width if y else -1, i + width if y + 1 < height else -1)


def components(pixels, width, height):
    pending = set(pixels)
    result = []
    while pending:
        visited = [pending.pop()]
        for i in visited:
            for j in neighbors(i, width, height):
                if j in pending:
                    pending.remove(j)
                    visited.append(j)
        result.append(visited)
    return sorted(result, key=len, reverse=True)


def contour(pixels, width):
    """Walk the oriented boundary of the occupied pixel cells."""
    edges = {}

    def add(start, end):
        if start in edges:
            raise ValueError("Roto contour has a diagonal junction")
        edges[start] = end

    for i in sorted(pixels):
        y, x = divmod(i, width)
        upper_left, upper_right = (x, y), (x + 1, y)
        lower_left, lower_right = (x, y + 1), (x + 1, y + 1)
        if i - width not in pixels:
            add(upper_left, upper_right)
        if i + 1 not in pixels:
            add(upper_right, lower_right)
        if i + width not in pixels:
            add(lower_right, lower_left)
        if i - 1 not in pixels:
            add(lower_left, upper_left)

    start = min(edges)
    points = [start]
    point = edges.pop(start)
    while point != start:
        points.append(point)
        point = edges.pop(point)
    if edges:
        raise ValueError("Roto subject contains holes or disconnected contours")
    corners = []
    for j, point in enumerate(points):
        prev, nxt = points[j - 1], points[(j + 1) % len(points)]
        if not (prev[0] == point[0] == nxt[0] or prev[1] == point[1] == nxt[1]):
            corners.append(point)
    if not 4 <= len(corners) <= MAX_VERTICES:
        raise ValueError("Roto contour exceeds the editable polygon complexity limit")
    return corners


def derive_masks(foreground, plate, width, height, native_width, native_height):
    count = width * height
    border = {i for i in range(count) if i % width < 2 or i % width >= width - 2
              or i // width < 2 or i // width >= height - 2}
    masks, evidence, prior = [], [], None
    for index, (frame, clean) in enumerate(zip(foreground, plate, strict=True)):
        if any(alpha != 255 for alpha in frame[3::4]) or any(alpha != 255 for alpha in clean[3::4]):
            raise ValueError("Clean-plate roto requires opaque inputs")
        delta = [max(abs(frame[4 * i + c] - clean[4 * i + c]) for c in range(3)) for i in range(count)]
        border_errors = sorted(delta[i] for i in border)
        if border_errors[int(len(border_errors) * 0.95)] > 18:
            raise ValueError(f"Clean plate registration or lighting check failed at frame {index}")
        threshold = max(22, 4 * median(border_errors) + 8)
        changed = {i for i in range(count) if delta[i] >= threshold}
        groups = components(changed, width, height)
        if not groups or not 0.015 * count <= len(groups[0]) <= 0.70 * count:
            raise ValueError(f"No well-separated single subject at frame {index}")
        subject = set(groups[0])
        if subject.intersection(border) or len(changed) - len(subject) > 0.04 * len(subject):
            raise ValueError(f"Subject touches the frame boundary or has competing regions at frame {index}")
        if prior is not None and len(prior.intersection(subject)) / min(len(prior), len(subject)) < 0.4:
            raise ValueError(f"Subject track lost at frame {index}. Split the clip at the occlusion or cut.")
        points = contour(subject, width)
        masks.append({"vertices": [[x * native_width / width, y * native_height / height] for x, y in points],
                      "inTangents": [[0, 0]] * len(points), "outTangents": [[0, 0]] * len(points), "closed": True})
        clear = [i for i in range(count) if delta[i] <= 10 and i not in subject and
                 all(j not in subject for j in neighbors(i, width, height))]
        core = [i for i in subject if all(j in subject for j in neighbors(i, width, height))]
        if len(clear) < 0.1 * count or len(core) < 0.01 * count:
            raise ValueError(f"Insufficient render-check regions at frame {index}")
        evidence.append((clear, core))
        prior = subject
    return masks, evidence
