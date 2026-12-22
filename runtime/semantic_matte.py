"""Infer a temporal human foreground matte using a local RVM FP32 ONNX export."""
from __future__ import annotations

from fractions import Fraction
import json
import math
import os
from pathlib import Path
import subprocess
import tempfile
from threading import Timer

from managed_release import sha256_file
from media_evidence import LOCAL_INPUT, decoded_frame_count, ensure_distinct_output, first_stream, stream_map
from reconstruct_reference import local_media


STATES = range(1, 5)
INPUTS = {"src", "downsample_ratio", *(f"r{i}i" for i in STATES)}
OUTPUTS = ["pha", *(f"r{i}o" for i in STATES)]
MAX_FRAMES = 3600


def require_constant_grid(ffprobe, source, stream, rate, count):
    result = subprocess.run(
        [ffprobe, "-v", "error", *LOCAL_INPUT, "-select_streams", str(stream["index"]),
         "-show_entries", "frame=best_effort_timestamp", "-of", "json", str(source)],
        capture_output=True, check=True, timeout=120,
    )
    if result.stderr.strip():
        raise ValueError(f"Failed to inspect frame timestamps: {source.name}")
    frames = json.loads(result.stdout)["frames"]
    time_base = Fraction(stream["time_base"])
    # A muxer may use one tick per frame. Require exact alignment whenever
    # coarse timestamps would otherwise allow an error of half a frame.
    tolerance = time_base if 0 < time_base < 1 / (2 * rate) else 0
    if (time_base <= 0 or len(frames) != count or
            any(abs(int(row["best_effort_timestamp"]) * time_base - index / rate) > tolerance
                for index, row in enumerate(frames))):
        raise ValueError("Media requires a zero-based constant frame grid")


def run_model(np, session, decoder, encoder, width, height, count, ratio):
    state = [np.zeros((1, 1, 1, 1), dtype=np.float32) for _ in STATES]
    rgba = np.zeros((height, width, 4), dtype="<u2")
    previous = None
    samples = []
    for frame in range(count):
        buffer = decoder.read(width * height * 6)
        if len(buffer) != width * height * 6:
            raise ValueError(f"Incomplete source decode at frame {frame}")
        rgb = np.frombuffer(buffer, dtype="<u2").reshape((height, width, 3))
        src = np.ascontiguousarray(rgb.transpose((2, 0, 1))[None], dtype=np.float32) / 65535
        try:
            alpha, *state = session.run(OUTPUTS, {
                "src": src, "downsample_ratio": np.array([ratio], dtype=np.float32),
                **{f"r{i}i": value for i, value in zip(STATES, state, strict=True)},
            })
        except Exception as exc:
            raise ValueError(f"RVM inference failed at frame {frame}: {exc}") from exc
        if (alpha.shape != (1, 1, height, width) or not np.isfinite(alpha).all()
                or alpha.min() < -0.0001 or alpha.max() > 1.0001):
            raise ValueError(f"RVM returned an invalid alpha image at frame {frame}")
        alpha = np.clip(alpha[0, 0], 0, 1)
        samples.append({
            "frame": frame, "clearFraction": float((alpha <= 0.02).mean()),
            "opaqueFraction": float((alpha >= 0.98).mean()),
            "softFraction": float(((alpha > 0.02) & (alpha < 0.98)).mean()),
            "adjacentAlphaChange": None if previous is None else float(np.abs(alpha - previous).mean()),
        })
        previous = alpha
        rgba[..., 3] = np.rint(alpha * 65535).astype("<u2")
        encoder.write(memoryview(rgba).cast("B"))
    if decoder.read(1):
        raise ValueError("Source decoded more frames than the declared frame grid")
    return samples


def stream_matte(np, session, ffmpeg, source, output, stream, rate, count, ratio, timeout):
    width, height = stream["width"], stream["height"]
    decode = [ffmpeg, "-nostdin", "-v", "error", "-xerror", *LOCAL_INPUT, "-noautorotate",
              "-i", str(source), *stream_map(stream), "-an", "-fps_mode", "passthrough",
              "-threads", "1", "-pix_fmt", "rgb48le", "-f", "rawvideo", "pipe:1"]
    encode = [ffmpeg, "-nostdin", "-v", "error", "-xerror", "-n", "-f", "rawvideo",
              "-pix_fmt", "rgba64le", "-video_size", f"{width}x{height}", "-framerate", str(rate),
              "-i", "pipe:0", "-c:v", "prores_ks", "-profile:v", "4444", "-alpha_bits", "16",
              "-pix_fmt", "yuva444p10le", "-threads", "2", str(output)]
    with tempfile.TemporaryFile() as decode_log, tempfile.TemporaryFile() as encode_log:
        with subprocess.Popen(decode, stdout=subprocess.PIPE, stderr=decode_log) as decoder, \
                subprocess.Popen(encode, stdin=subprocess.PIPE, stderr=encode_log) as encoder:
            def stop_media():
                for process in (decoder, encoder):
                    if process.poll() is None:
                        process.kill()

            watchdog = Timer(timeout, stop_media)
            watchdog.start()
            try:
                samples = run_model(np, session, decoder.stdout, encoder.stdin, width, height, count, ratio)
                encoder.stdin.close()
                if decoder.wait() or encoder.wait():
                    raise ValueError("Matte media decode or encode failed")
            except (ValueError, BrokenPipeError) as exc:
                stop_media()
                for log in (decode_log, encode_log):
                    log.seek(0)
                details = (decode_log.read() + encode_log.read()).decode(errors="replace").strip()
                if details:
                    raise ValueError(f"{exc}: {details[-1000:]}") from exc
                raise
            finally:
                watchdog.cancel()
                stop_media()
    return samples


def infer_matte(ffmpeg, ffprobe, source, model, output, *, provider="CPUExecutionProvider", timeout=600):
    """Generate a verified 16-bit-alpha ProRes matte for a conformed human shot."""
    try:
        import numpy as np
        import onnxruntime as ort
    except ImportError as exc:
        raise ValueError("Semantic matting requires NumPy and ONNX Runtime") from exc
    if (provider not in {"CPUExecutionProvider", "CUDAExecutionProvider"} or
            provider not in ort.get_available_providers()):
        raise ValueError(f"Requested RVM execution provider is unavailable: {provider}")
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("Matte timeout must be positive and finite")
    source = Path(source).resolve(strict=True)
    model = Path(model).resolve(strict=True)
    output = Path(output).resolve()
    ensure_distinct_output(source, output)
    ensure_distinct_output(model, output)
    if output.exists() or not output.parent.is_dir() or output.suffix.lower() != ".mov":
        raise ValueError("Matte output must be a new MOV in an existing directory")
    if model.suffix.lower() != ".onnx" or not model.is_file():
        raise ValueError("Supply a trusted local FP32 RVM ONNX export")
    source_hash, model_hash = sha256_file(source), sha256_file(model)
    _, details = local_media(ffprobe, source)
    stream = first_stream(details, "video")
    if not stream:
        raise ValueError("Semantic matte source has no video stream")
    width, height = stream["width"], stream["height"]
    rate = Fraction(stream.get("avg_frame_rate") or "0")
    if (not 32 <= min(width, height) or width * height > 4096 * 2160 or not 1 <= rate <= 99
            or stream.get("sample_aspect_ratio") not in {None, "N/A", "1:1"}
            or any(row.get("rotation") for row in stream.get("side_data_list", []))
            or stream.get("color_transfer") in {"smpte2084", "arib-std-b67"}):
        raise ValueError("Semantic matting requires unrotated, square-pixel SDR up to 4096×2160")
    count = decoded_frame_count(ffprobe, source, stream)
    if count > MAX_FRAMES:
        raise ValueError(f"Provide one shot of at most {MAX_FRAMES} frames for semantic matting")
    require_constant_grid(ffprobe, source, stream, rate, count)
    options = ort.SessionOptions()
    options.intra_op_num_threads = min(4, os.cpu_count() or 1)
    try:
        session = ort.InferenceSession(str(model), sess_options=options, providers=[provider])
    except Exception as exc:
        raise ValueError(f"Could not open the local RVM FP32 ONNX model: {exc}") from exc
    if session.get_providers()[0] != provider:
        raise ValueError(f"RVM could not start the requested execution provider: {provider}")
    session.disable_fallback()
    if ({item.name: item.type for item in session.get_inputs()} != {name: "tensor(float)" for name in INPUTS}
            or not set(OUTPUTS) <= {item.name for item in session.get_outputs()}):
        raise ValueError("ONNX model does not expose the RVM FP32 recurrent interface")
    ratio = min(1.0, 512 / max(width, height))
    with tempfile.TemporaryDirectory(prefix=".semantic-matte-", dir=output.parent) as work:
        candidate = Path(work) / "alpha.mov"
        samples = stream_matte(np, session, ffmpeg, source, candidate, stream, rate, count, ratio, timeout)
        _, result = local_media(ffprobe, candidate)
        matte = first_stream(result, "video")
        if (not matte or (matte["width"], matte["height"]) != (width, height)
                or Fraction(matte["avg_frame_rate"]) != rate or matte.get("codec_name") != "prores"
                or matte.get("pix_fmt") not in {"yuva444p10le", "yuva444p12le"}
                or decoded_frame_count(ffprobe, candidate, matte) != count):
            raise ValueError("Encoded matte lost alpha, raster, rate or frames")
        if source_hash != sha256_file(source) or model_hash != sha256_file(model):
            raise ValueError("Source footage or model changed during inference")
        os.link(candidate, output)
    return {"model": model.name, "modelSha256": model_hash, "sourceSha256": source_hash,
            "alphaSha256": sha256_file(output), "provider": provider, "registeredProviders": session.get_providers(),
            "downsampleRatio": ratio,
            "frames": count, "rate": str(rate), "raster": [width, height], "alphaSamples": samples}
