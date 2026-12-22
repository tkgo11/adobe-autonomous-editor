"""Estimate a shared focal length when a shot has observable pinhole geometry."""
from __future__ import annotations


def epipolar_errors(np, matrix, source, target):
    left = np.column_stack((source, np.ones(len(source))))
    right = np.column_stack((target, np.ones(len(target))))
    lines_right = left @ matrix.T
    lines_left = right @ matrix
    numerator = np.abs(np.sum(right * lines_right, axis=1))
    denominator = np.sqrt(np.sum(lines_right[:, :2] ** 2 + lines_left[:, :2] ** 2, axis=1))
    return numerator / np.maximum(denominator, 1e-12)


def fit_pair(cv, np, source, target, indices):
    if len(source) < 48:
        return None
    # Keep correspondences with independently sampled anchor descriptors out of the fit.
    train = indices % 4 != 0
    if train.sum() < 36 or (~train).sum() < 12:
        return None
    left, right = source[train], target[train]
    matrix, robust = cv.findFundamentalMat(left, right, cv.USAC_MAGSAC, 1.25, .999, 4000)
    if matrix is None or robust is None or matrix.shape != (3, 3):
        return None
    selected = robust.ravel().astype(bool)
    if selected.sum() < 30 or selected.mean() < .65:
        return None
    _, plane = cv.findHomography(left[selected], right[selected], cv.RANSAC, 2.0)
    if plane is None or plane.mean() >= .82:
        # A rotating camera or a single plane is explained by a homography.
        return None
    held_left, held_right = source[~train], target[~train]
    errors = epipolar_errors(np, matrix, held_left, held_right)
    if np.mean(errors <= 1.25) < .75:
        return None
    return matrix, held_left, held_right


def focal_profile(np, matrices, focal_grid):
    cameras = np.broadcast_to(np.eye(3), (len(focal_grid), 3, 3)).copy()
    cameras[:, 0, 0] = cameras[:, 1, 1] = focal_grid
    essentials = cameras[:, None] @ matrices[None] @ cameras[:, None]
    singular = np.linalg.svd(essentials, compute_uv=False)
    return (singular[:, :, 0] - singular[:, :, 1]) / np.maximum(
        singular[:, :, 0] + singular[:, :, 1], 1e-12)


def constrained_fundamental(np, matrix, focal):
    camera = np.diag([focal, focal, 1])
    u, singular, vt = np.linalg.svd(camera @ matrix @ camera)
    shared = (singular[0] + singular[1]) / 2
    inverse = np.diag([1 / focal, 1 / focal, 1])
    return inverse @ u @ np.diag([shared, shared, 0]) @ vt @ inverse


def infer_intrinsics(cv, np, anchor_pairs, width, height, analysis_width, analysis_height):
    """Fit interleaved frame pairs, then validate against separate views and features."""
    ratio = np.array([analysis_width / width, analysis_height / height])
    center = np.array([width / 2, height / 2])
    proof = {"status": "UNRESOLVED", "assumptions": [
        "fixed focal length", "centered principal point", "square pixels", "negligible lens distortion",
        "static nonplanar features observed from translated views",
    ]}
    sample_frames = np.unique(np.linspace(1, len(anchor_pairs) - 1, min(24, len(anchor_pairs) - 1), dtype=int))
    pairs = []
    for frame in sample_frames:
        source, target, indices = anchor_pairs[frame]
        pair = fit_pair(cv, np, source / ratio - center, target / ratio - center, indices)
        if pair is not None:
            pairs.append((int(frame), *pair))
    proof["eligibleFrames"] = [frame for frame, *_ in pairs]
    if len(pairs) < 6:
        return None, {**proof, "reason": "INSUFFICIENT_NONPLANAR_VIEWS"}

    # Interleaved view validation remains independent of the fitting objective.
    fit, check = pairs[::2], pairs[1::2]
    short, long = max(width, height) * .35, max(width, height) * 4
    coarse = np.geomspace(short, long, 320)

    def best_focal(group):
        matrices = np.stack([pair[1] for pair in group])

        def profile(grid):
            return np.sqrt(np.mean(focal_profile(np, matrices, grid) ** 2, axis=1))

        loss = profile(coarse)
        best = int(np.argmin(loss))
        if best < 2 or best >= len(coarse) - 2:
            return {"observable": False, "reason": "SEARCH_BOUNDARY"}
        fine = np.geomspace(coarse[best - 1], coarse[best + 1], 60)
        refined = profile(fine)
        candidate = int(np.argmin(refined))
        focal, residual = float(fine[candidate]), float(refined[candidate])
        distant = (coarse / focal < .85) | (coarse / focal > 1.15)
        # Reject flat profiles or a competing, distant minimum.
        margin = float(loss[distant].min()) - residual
        observable = residual <= .015 and margin >= max(.0004, residual * .25)
        return {"observable": observable, "focalPx": focal, "essentialResidual": residual, "profileMargin": margin}

    fit_result, check_result = best_focal(fit), best_focal(check)
    proof.update(trainingProfile=fit_result, heldOutProfile=check_result, trainingFrames=[row[0] for row in fit])
    if not fit_result["observable"] or not check_result["observable"]:
        return None, {**proof, "reason": "AMBIGUOUS_FOCAL_PROFILE"}
    focal = fit_result["focalPx"]
    if abs(focal - check_result["focalPx"]) > .08 * focal:
        return None, {**proof, "reason": "HELD_OUT_VIEWS_DISAGREE"}

    rows = []
    for frame, matrix, left, right in check:
        constrained = constrained_fundamental(np, matrix, focal)
        errors = epipolar_errors(np, constrained, left, right)
        rows.append({"frame": frame, "matches": len(errors), "p75EpipolarErrorPx": float(np.percentile(errors, 75))})
    proof["heldOutFrames"] = rows
    if any(row["p75EpipolarErrorPx"] > 1.75 for row in rows):
        return None, {**proof, "reason": "HELD_OUT_EPIPOLAR_LIMIT"}
    return (focal, focal, *center.tolist()), {**proof, "status": "SUPPORTED_CENTERED_PINHOLE"}
