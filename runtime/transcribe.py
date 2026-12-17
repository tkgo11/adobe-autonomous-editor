#!/usr/bin/env python3
"""Local speech-to-text for autonomous editing.

Preferred backend is faster-whisper. Output includes timestamped JSON, SRT and VTT.
No cloud upload is performed by this runtime.
"""
from __future__ import annotations

import argparse
import html
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from caption_quality import metrics as caption_metrics
from media_evidence import ensure_distinct_output, finite_float, nonempty_file, write_json
from transcription_runtime import ensure_transcription_runtime


def stamp(seconds: float, srt=True):
    ms = max(0, round(float(seconds) * 1000))
    h, rem = divmod(ms, 3600000); m, rem = divmod(rem, 60000); sec, milli = divmod(rem, 1000)
    sep = "," if srt else "."
    return f"{h:02d}:{m:02d}:{sec:02d}{sep}{milli:03d}"


def prepare_subtitles(segments):
    if not isinstance(segments, list):
        raise ValueError("Transcription backend must return an array of segments")
    srt, vtt = [], ["WEBVTT", ""]
    metrics = []
    previous_end = 0
    for index, segment in enumerate(segments, 1):
        if not isinstance(segment, dict):
            raise ValueError(f"Cue {index} must be a JSON object")
        start, end = finite_float(segment.get("start")), finite_float(segment.get("end"))
        if start is None or end is None or start < 0 or end <= start:
            raise ValueError(f"Cue {index} requires finite, nonnegative and increasing timestamps")
        start_ms, end_ms = round(start * 1000), round(end * 1000)
        if start_ms < previous_end or end_ms <= start_ms:
            raise ValueError(f"Cue {index} overlaps a prior cue or has no duration at millisecond precision")
        previous_end = end_ms
        raw_text = segment.get("text")
        if not isinstance(raw_text, str) or "\0" in raw_text:
            raise ValueError(f"Cue {index} requires plain text")
        lines = raw_text.strip().splitlines()
        if not lines or any(not line.strip() for line in lines):
            raise ValueError(f"Cue {index} requires nonempty text without blank lines")
        text = "\n".join(lines)
        srt.extend([str(index), f"{stamp(start)} --> {stamp(end)}", text, ""])
        vtt.extend([f"{stamp(start, False)} --> {stamp(end, False)}", html.escape(text, quote=False), ""])
        metrics.append(caption_metrics(index, start_ms, end_ms, lines))
    return "\n".join(srt) + ("\n" if srt else ""), "\n".join(vtt) + "\n", metrics


def write_subs(segments, srt_path: Path, vtt_path: Path):
    srt, vtt, metrics = prepare_subtitles(segments)
    for path, content in [(srt_path, srt), (vtt_path, vtt)]:
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n", dir=path.parent, delete=False) as handle:
                temporary = Path(handle.name)
                handle.write(content)
            os.replace(temporary, path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
    return metrics


def faster_whisper(media, model, device, compute_type, language):
    from faster_whisper import WhisperModel
    wm = WhisperModel(model, device=device, compute_type=compute_type)
    iterator, info = wm.transcribe(str(media), language=language or None, vad_filter=True, word_timestamps=True, beam_size=5)
    segments = []
    for seg in iterator:
        words = []
        for w in (seg.words or []):
            words.append({"start": w.start, "end": w.end, "word": w.word, "probability": getattr(w, "probability", None)})
        segments.append({"start": seg.start, "end": seg.end, "text": seg.text.strip(), "words": words})
    return {"backend": "faster-whisper", "language": info.language, "language_probability": info.language_probability, "segments": segments}


def whisper_cli(media, model, language):
    exe = shutil.which("whisper")
    if not exe:
        raise RuntimeError("whisper CLI not found")
    with tempfile.TemporaryDirectory() as td:
        cmd = [exe, str(media), "--model", model, "--output_dir", td, "--output_format", "json", "--word_timestamps", "True"]
        if language:
            cmd += ["--language", language]
        p = subprocess.run(cmd, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if p.returncode:
            raise RuntimeError(p.stderr[-8000:])
        files = list(Path(td).glob("*.json"))
        if not files:
            raise RuntimeError("whisper CLI produced no JSON")
        raw = json.loads(files[0].read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or "segments" not in raw:
        raise ValueError("Whisper CLI output did not contain segments")
    return {"backend": "whisper-cli", "language": raw.get("language"), "segments": raw["segments"]}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("media")
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--model", default="large-v3")
    ap.add_argument("--language", default=None)
    ap.add_argument("--device", default="auto")
    ap.add_argument("--compute-type", default="default")
    ap.add_argument("--backend", choices=["auto", "faster-whisper", "whisper-cli"], default="auto")
    ns = ap.parse_args()
    media = Path(ns.media).resolve()
    if not nonempty_file(media):
        ap.error(f"Input must be a nonempty regular file: {media}")
    out = Path(ns.out_dir).resolve()
    json_path, srt_path, vtt_path = (out / name for name in ("transcript.json", "transcript.srt", "transcript.vtt"))
    for path in (json_path, srt_path, vtt_path):
        ensure_distinct_output(media, path)
    if ns.backend in {"auto", "faster-whisper"}:
        dependency = ensure_transcription_runtime(Path(__file__).resolve().parents[1])
        if not dependency.get("ok"):
            detail = dependency.get("error") or dependency.get("stderr") or "unknown installation error"
            if ns.backend == "faster-whisper":
                raise SystemExit(f"Could not provision local transcription runtime: {detail}")
            # Auto mode treats a missing/uninstallable optional backend like a
            # failed first backend and still tries the independent CLI path.
            print(f"faster-whisper provisioning failed; trying whisper-cli: {detail}")

    errors = []
    data = None
    if ns.backend in {"auto", "faster-whisper"}:
        try:
            if not dependency.get("ok"):
                raise RuntimeError(dependency.get("error") or dependency.get("stderr") or "provisioning failed")
            result = faster_whisper(media, ns.model, ns.device, ns.compute_type, ns.language)
            prepare_subtitles(result["segments"])
            data = result
        except Exception as exc:
            errors.append(f"faster-whisper: {exc}")
            if ns.backend == "faster-whisper":
                raise
    if data is None and ns.backend in {"auto", "whisper-cli"}:
        try:
            result = whisper_cli(media, ns.model, ns.language)
            prepare_subtitles(result["segments"])
            data = result
        except Exception as exc:
            errors.append(f"whisper-cli: {exc}")
            if ns.backend == "whisper-cli":
                raise
    if data is None:
        raise SystemExit("No local STT backend available. " + " | ".join(errors))

    out.mkdir(parents=True, exist_ok=True)
    metrics = write_subs(data["segments"], srt_path, vtt_path)
    data.update({
        "ok": True, "media": str(media), "model": ns.model, "errors_before_success": errors,
        "subtitle_quality": {"state": "PASS" if metrics else "NOT_APPLICABLE", "cue_metrics": metrics},
    })
    write_json(json_path, data)
    print(json.dumps({"ok": True, "json": str(json_path), "srt": str(srt_path), "vtt": str(vtt_path), "backend": data["backend"], "language": data.get("language")}, ensure_ascii=False))


if __name__ == "__main__":
    main()
