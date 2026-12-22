"""Local OpenCLIP evidence for alternate footage with the same shot duration."""
from __future__ import annotations

from fractions import Fraction
import math
from pathlib import Path

from managed_release import sha256_file


MAX_SAMPLE_FRAMES = 4096
IMAGE_EDGE = 224
MIN_SHOT_SAMPLES = 3
MAX_SHOT_SAMPLES = 16


def editable_source(source, reference, rate):
    stream = next(row for row in source["streams"] if row["index"] == source["videoStream"])
    target = next(row for row in reference["streams"] if row["index"] == reference["videoStream"])
    def geometry(row):
        rotation = next((side.get("rotation", 0) for side in row.get("side_data_list", []) if "rotation" in side), 0)
        return row["width"], row["height"], row.get("sample_aspect_ratio") or "1:1", rotation
    return (all(Fraction(stream.get(key) or "0") == rate for key in ("avg_frame_rate", "r_frame_rate"))
            and Fraction(stream.get("start_time") or "0") == 0
            and geometry(stream) == geometry(target))


def frame_embeddings(decode, ffmpeg, media, expected, rate, stride, model, preprocess, torch, image, device):
    stream = {"index": media["videoStream"]}
    count = (expected + stride - 1) // stride
    raw = decode(ffmpeg, media["path"], stream, [
        "-an", "-vf", (f"fps={rate}:start_time=0,select=not(mod(n\\,{stride})),"
                        f"scale={IMAGE_EDGE}:{IMAGE_EDGE}:force_original_aspect_ratio=decrease:flags=lanczos,"
                        f"pad={IMAGE_EDGE}:{IMAGE_EDGE}:(ow-iw)/2:(oh-ih)/2,format=rgb24"),
        "-fps_mode", "passthrough", "-frames:v", str(count + 1), "-threads", "1", "-f", "rawvideo",
    ])
    image_size = IMAGE_EDGE * IMAGE_EDGE * 3
    if len(raw) != count * image_size:
        raise ValueError(f"Semantic decode disagreed with the frame grid for {media['path']}")
    batches = []
    with torch.inference_mode():
        for start in range(0, count, 16):
            tensors = [
                preprocess(image.frombytes("RGB", (IMAGE_EDGE, IMAGE_EDGE), raw[i * image_size:(i + 1) * image_size]))
                for i in range(start, min(start + 16, count))
            ]
            features = model.encode_image(torch.stack(tensors).to(device))
            if not torch.isfinite(features).all() or (features.norm(dim=-1) <= 1e-8).any():
                raise ValueError(f"Invalid visual embeddings for {media['path']}")
            batches.append(torch.nn.functional.normalize(features.float(), dim=-1).cpu())
    return torch.cat(batches).numpy()


def rank_shot(reference, sources, start, end, rate, stride, min_similarity, min_margin, np):
    sample_start, sample_end = (start + stride - 1) // stride, (end + stride - 1) // stride
    available = sample_end - sample_start
    if available < MIN_SHOT_SAMPLES:
        return {"state": "INSUFFICIENT_SAMPLES", "samples": available}
    sample_count = min(MAX_SHOT_SAMPLES, available)
    offsets = np.arange(sample_count) * (available - 1) // (sample_count - 1)
    query = reference[sample_start + offsets]
    phase = sample_start * stride - start
    duration = end - start
    candidates = []
    for source, frame_count, embeddings in sources:
        rows = np.arange(0, len(embeddings) - int(offsets[-1]))
        starts = rows * stride - phase
        valid = (starts >= 0) & (starts + duration <= frame_count)
        starts, rows = starts[valid], rows[valid]
        if not len(rows):
            continue
        scores = np.einsum("ijk,jk->ij", embeddings[rows[:, None] + offsets], query).clip(-1.0, 1.0)
        worst = scores.min(axis=1)
        mean = scores.mean(axis=1)
        candidates.extend((float(mean[i]), float(worst[i]), source, int(starts[i]))
                          for i in np.flatnonzero(worst >= min_similarity))
    if not candidates:
        return {"state": "NO_SEMANTIC_MATCH", "samples": sample_count}
    candidates.sort(key=lambda row: (-row[0], -row[1], row[2], row[3]))
    best, worst, source, frame = candidates[0]
    # Adjacent sampled offsets describe the same action. Compare with a distinct
    # time range or asset before claiming evidence of a unique substitute.
    neighborhood = max(stride, min(math.ceil(rate / 2), duration // 4))
    competing = next((score for score, _, other_source, other_frame in candidates[1:]
                      if other_source != source or abs(other_frame - frame) > neighborhood), None)
    result = {"state": "SUBSTITUTE", "source": source, "startFrame": frame, "endFrame": frame + duration,
              "samples": sample_count, "meanCosineSimilarity": best, "minCosineSimilarity": worst,
              "marginToDistinctQualifiedMatch": None if competing is None else best - competing}
    if competing is not None and best - competing < min_margin:
        result["state"] = "AMBIGUOUS"
    return result


def semantic_matches(decode, ffmpeg, reference, reference_frames, sources, shots, rate, options):
    checkpoint = Path(options["checkpoint"]).resolve(strict=True)
    if not checkpoint.is_file() or checkpoint.suffix.lower() != ".safetensors":
        raise ValueError("Provide a local OpenCLIP .safetensors checkpoint")
    wanted = [shot for shot in shots if shot["sourceMatch"]["state"] == "NO_MATCH"]
    eligible = [(index, source, count) for index, (source, count) in enumerate(sources)
                if editable_source(source, reference, rate)]
    stride = max(1, math.ceil(rate / 6),
                 math.ceil((reference_frames + sum(count for _, _, count in eligible)) /
                           (MAX_SAMPLE_FRAMES - len(eligible) - 1)))
    checkpoint_hash = sha256_file(checkpoint)
    evidence = {
        "model": options["model"], "checkpointSha256": checkpoint_hash, "strideFrames": stride,
        "minimumSampleCosineSimilarity": options["minimum"], "minimumDistinctMatchMargin": options["margin"],
        "sourcesSearched": [], "sourcesExcluded": sorted(set(range(len(sources))) - {row[0] for row in eligible}),
    }
    if not wanted:
        evidence["status"] = "NO_UNRESOLVED_SHOTS"
        return evidence
    if not eligible:
        for shot in wanted:
            shot["semanticMatch"] = {"state": "NO_ELIGIBLE_SOURCES"}
        evidence["status"] = "NO_ELIGIBLE_SOURCES"
        return evidence
    try:
        import numpy as np
        import open_clip
        from PIL import Image
        import torch
    except ImportError as exc:
        raise ValueError("Semantic matching requires OpenCLIP with PyTorch, torchvision, NumPy and Pillow") from exc
    if options["model"] not in open_clip.list_models():
        raise ValueError("Semantic model must be a built-in OpenCLIP architecture with matching local weights")
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    try:
        model, _, preprocess = open_clip.create_model_and_transforms(options["model"], pretrained=str(checkpoint),
                                                                    device=device)
    except (RuntimeError, OSError, KeyError, AssertionError) as exc:
        raise ValueError(f"Cannot load OpenCLIP model/checkpoint: {exc}") from exc
    if sha256_file(checkpoint) != checkpoint_hash:
        raise ValueError("Semantic checkpoint changed while loading")
    model.eval()

    def encode(media, count):
        embeddings = frame_embeddings(decode, ffmpeg, media, count, rate, stride, model, preprocess, torch, Image, device)
        if sha256_file(Path(media["path"])) != media["sha256"]:
            raise ValueError(f"Semantic input changed during analysis: {media['path']}")
        return embeddings

    query = encode(reference, reference_frames)
    pool = [(index, count, encode(source, count)) for index, source, count in eligible]
    for shot in wanted:
        shot["semanticMatch"] = rank_shot(query, pool, shot["startFrame"], shot["endFrame"], rate, stride,
                                          options["minimum"], options["margin"], np)
    evidence.update(status="MEASURED", device=str(device), sourcesSearched=[row[0] for row in eligible])
    return evidence
