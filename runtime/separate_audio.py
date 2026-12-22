#!/usr/bin/env python3
"""Separate a local stereo music mix into synchronized editable audio assets."""
from __future__ import annotations

import argparse
import math
from pathlib import Path
import pickle
import shutil
import subprocess
import tempfile

from managed_release import sha256_file
from media_evidence import LOCAL_INPUT, first_stream, probe_media, stream_map, write_json


RATE = 44_100
MAX_SECONDS = 120
STEMS = ("drums", "bass", "other", "vocals")


def decode_pcm(np, ffmpeg, source, stream, limit):
    data = subprocess.run(
        [ffmpeg, "-nostdin", "-v", "error", "-xerror", *LOCAL_INPUT, "-i", str(source),
         *stream_map(stream), "-vn", "-af", f"aresample={RATE},atrim=end_sample={limit}",
         "-ac", "2", "-ar", str(RATE), "-c:a", "pcm_f32le", "-f", "f32le", "pipe:1"],
        check=True, capture_output=True, timeout=120,
    ).stdout
    if not data or len(data) % 8:
        raise ValueError(f"Invalid decoded stereo PCM from {source.name}")
    samples = np.frombuffer(data, dtype="<f4").reshape(-1, 2)
    if not np.isfinite(samples).all():
        raise ValueError(f"Nonfinite decoded audio from {source.name}")
    return samples


def overlap_inference(torch, model, mix):
    """Use complementary tapers across overlapping, fixed-alignment model inputs."""
    length = mix.shape[-1]
    window, overlap = 6 * RATE, RATE
    step = window - overlap
    total = torch.zeros((len(STEMS), 2, length), dtype=mix.dtype)
    weights = torch.zeros(length, dtype=mix.dtype)
    with torch.inference_mode():
        for start in range(0, length, step):
            end = min(start + window, length)
            segment = mix[..., start:end]
            valid = end - start
            if valid < RATE:
                segment = torch.nn.functional.pad(segment, (0, RATE - valid))
            estimate = model(segment.unsqueeze(0))[0][..., :valid]
            if estimate.shape != (len(STEMS), 2, valid) or not torch.isfinite(estimate).all():
                raise ValueError("Source separation returned invalid multichannel samples")
            taper = torch.ones(valid, dtype=mix.dtype)
            if start:
                taper[:overlap] = torch.linspace(0, 1, overlap, dtype=mix.dtype)[:valid]
            if end < length:
                taper[-overlap:] = torch.linspace(1, 0, overlap, dtype=mix.dtype)
            total[..., start:end] += estimate * taper
            weights[start:end] += taper
            if end == length:
                break
    return total / weights


def read_stereo(ffprobe, source):
    media = probe_media(ffprobe, source)
    if not media["ok"]:
        raise ValueError(f"Unable to inspect stereo media: {source.name}")
    audio = first_stream(media["data"], "audio")
    if (not audio or audio.get("channels") != 2 or
            sum(s.get("codec_type") == "audio" for s in media["data"]["streams"]) != 1 or
            abs(float(audio.get("start_time") or "0")) > 1 / RATE):
        raise ValueError("Separation requires one stereo stream starting at zero")
    return audio


def separate_audio(ffmpeg, ffprobe, reference, checkpoint, directory, *,
                   first_source, timeline_duration, max_residual_rmse=0.03):
    """Return a version-1 native audio plan and a decoded, sample-grid remix audit."""
    if (not math.isfinite(timeline_duration) or not 1 <= timeline_duration <= MAX_SECONDS or
            not math.isfinite(max_residual_rmse) or not 0 < max_residual_rmse <= 1):
        raise ValueError(f"Use 1–{MAX_SECONDS} seconds and a residual RMSE tolerance in (0, 1]")
    if type(first_source) is not int or first_source < 0:
        raise ValueError("The first audio source index must be a nonnegative integer")
    if not ffmpeg or not ffprobe:
        raise ValueError("Audio separation requires FFmpeg and FFprobe")
    reference = Path(reference).resolve(strict=True)
    checkpoint = Path(checkpoint).resolve(strict=True)
    directory = Path(directory).resolve(strict=True)
    if not checkpoint.is_file():
        raise ValueError("Supply a local HDemucs state dictionary")
    try:
        import numpy as np
        import torch
        from torchaudio.models import hdemucs_high
    except (ImportError, OSError) as exc:
        raise ValueError("Audio separation requires compatible local PyTorch and TorchAudio installs") from exc

    reference_sha, model_sha = sha256_file(reference), sha256_file(checkpoint)
    expected_samples = round(timeline_duration * RATE)
    original = decode_pcm(np, ffmpeg, reference, read_stereo(ffprobe, reference), expected_samples + 3)
    if abs(len(original) - expected_samples) > 1:
        raise ValueError(f"Reference audio has {len(original)} samples; expected {expected_samples} at {RATE} Hz")
    model = hdemucs_high(sources=list(STEMS))
    try:
        model.load_state_dict(torch.load(checkpoint, map_location="cpu", weights_only=True), strict=True)
    except (EOFError, RuntimeError, pickle.UnpicklingError) as exc:
        raise ValueError("Checkpoint is not a compatible HDemucs state dictionary") from exc
    estimate = overlap_inference(torch, model.eval(), torch.from_numpy(original.T.copy())).numpy()
    names = (*STEMS, "remix-residual")
    estimated = [samples.T for samples in estimate]
    residual = original - sum(estimated)
    residual_rmse = np.sqrt(np.mean(np.square(residual, dtype=np.float64), axis=0))
    signal = np.sqrt(np.mean(np.square(original, dtype=np.float64), axis=0))
    work = Path(tempfile.mkdtemp(prefix="audio-separation-", dir=directory))
    evidence = {"status": "RESIDUAL_EXCEEDS_LIMIT", "sampleRate": RATE, "sampleCount": len(original),
                "referenceSha256": reference_sha, "modelSha256": model_sha, "model": "HDemucs MUSDB architecture",
                "maxResidualRmse": max_residual_rmse, "uncompensatedRemixRmse": residual_rmse.tolist(),
                "referenceRms": signal.tolist(), "work": str(work), "stems": []}
    result = work / "separation.json"
    write_json(result, evidence)
    if np.any(residual_rmse > max_residual_rmse) or np.any(residual_rmse > 0.5 * signal + 1e-7):
        return None, evidence, {}
    evidence["status"] = "WRITING_STEMS"
    write_json(result, evidence)
    remix = np.zeros_like(original, dtype=np.float64)
    hashes, clips = {}, []
    duration = min(timeline_duration, len(original) / RATE)
    for name, samples in zip(names, [*estimated, residual], strict=True):
        peak = float(np.max(np.abs(samples)))
        if peak >= 1:
            raise ValueError(f"Separated stem {name} exceeds PCM full scale")
        path = work / f"{name}.wav"
        subprocess.run(
            [ffmpeg, "-nostdin", "-v", "error", "-xerror", "-n", "-f", "f32le", "-ar", str(RATE),
             "-ac", "2", "-i", "pipe:0", "-c:a", "pcm_s24le", str(path)],
            input=np.asarray(samples, dtype="<f4").tobytes(), check=True, capture_output=True, timeout=120,
        )
        decoded = decode_pcm(np, ffmpeg, path, read_stereo(ffprobe, path), len(original) + 1)
        if decoded.shape != original.shape or np.max(np.abs(decoded - samples)) > 2 ** -22:
            raise ValueError(f"PCM round trip changed samples or stereo layout in {path.name}")
        remix += decoded
        digest = sha256_file(path)
        clips.append({"source": first_source + len(hashes), "sourceStartSeconds": 0,
                      "timelineStartSeconds": 0, "durationSeconds": duration, "gainDb": [0, 0]})
        hashes[path] = digest
        evidence["stems"].append({"name": name, "path": str(path), "sha256": digest, "peak": peak})
    if sha256_file(reference) != reference_sha or sha256_file(checkpoint) != model_sha:
        raise ValueError("Reference or weights changed during separation")
    error = np.max(np.abs(remix - original), axis=0)
    if np.any(error > 2 ** -19):
        raise ValueError("Decoded separated stems no longer reconstruct the aligned input mix")
    evidence.update(status="STEMS_READY", decodedRemixPeakError=error.tolist(),
                    separationQuality="MODEL_ESTIMATE_NO_ISOLATED_GROUND_TRUTH")
    write_json(result, evidence)
    plan = {"version": 1, "sources": [{"path": str(path)} for path in hashes], "clips": clips}
    write_json(work / "audio-plan.json", plan)
    return plan, evidence, hashes


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reference", type=Path)
    parser.add_argument("--checkpoint", type=Path, required=True)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--duration", type=float, required=True)
    parser.add_argument("--first-source", type=int, default=0)
    parser.add_argument("--max-residual-rmse", type=float, default=0.03)
    parser.add_argument("--ffmpeg", default=shutil.which("ffmpeg"))
    parser.add_argument("--ffprobe", default=shutil.which("ffprobe"))
    args = parser.parse_args()
    try:
        plan, evidence, _ = separate_audio(args.ffmpeg, args.ffprobe, args.reference, args.checkpoint,
                                           args.directory, first_source=args.first_source,
                                           timeline_duration=args.duration,
                                           max_residual_rmse=args.max_residual_rmse)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        parser.exit(2, f"Audio separation failed: {exc}\n")
    print(evidence["work"])
    return 0 if plan else 2


if __name__ == "__main__":
    raise SystemExit(main())
