"""Infer editable placements and stereo faders for supplied source stems."""

from array import array
import math
from pathlib import Path
import subprocess
import sys
import tempfile

from media_evidence import first_stream

MAX_STEMS = 8
MAX_SECONDS = 120


def _float_file(path, values):
    data = array("f", values)
    if sys.byteorder != "little":
        data.byteswap()
    with path.open("wb") as output:
        data.tofile(output)


def _correlate(ffmpeg, reference, anchor, rate, directory, normalization):
    """Convolve a reference channel with a reversed anchor using FFmpeg's FIR."""
    impulse = directory / "anchor.f32"
    _float_file(impulse, reversed(anchor))
    inputs = ["-f", "f32le", "-ar", str(rate), "-ac", "1"]
    response = subprocess.run(
        [ffmpeg, "-nostdin", "-v", "error", *inputs, "-i", str(reference), *inputs, "-i", str(impulse),
         "-filter_complex", f"[0:a][1:a]afir={normalization}:dry=1:wet=1:minp=128:maxp=1024[out]",
         "-map", "[out]", "-c:a", "pcm_f32le", "-f", "f32le", "pipe:1"],
        check=True, capture_output=True, timeout=60,
    )
    values = array("f", response.stdout)
    if sys.byteorder != "little":
        values.byteswap()
    return values


def _placement(ffmpeg, reference_path, samples, rate, directory, normalization):
    length = min(rate // 2, len(samples) // 4)
    last = len(samples) - length
    # Spread independently recognizable anchors across the stem.
    offsets = [last * index // 7 for index in range(8)]
    votes = {}
    for offset in offsets:
        anchor = [sample / 32768 for sample in samples[offset:offset + length]]
        power = sum(sample * sample for sample in anchor)
        if power < length * 0.000005:
            continue
        scores = _correlate(ffmpeg, reference_path, anchor, rate, directory, normalization)
        if len(scores) < length:
            continue
        # Collapse neighboring peaks and keep plausible alternatives for ambiguity rejection.
        peaks = []
        separation = max(3, rate // 100)
        for start in range(length - 1, len(scores), separation):
            stop = min(start + separation, len(scores))
            peak = max(range(start, stop), key=scores.__getitem__)
            if scores[peak] > 0.03 * power:
                peaks.append((scores[peak] / power, peak))
        retained = []
        for score, peak in sorted(peaks, reverse=True):
            if any(abs(peak - prior) < separation for prior in retained):
                continue
            retained.append(peak)
            position = peak - length + 1 - offset
            votes.setdefault(position, []).append((offset, score))
            if len(retained) == 8:
                break
    if not votes:
        return None, {"reason": "NO_CORRELATION_PEAKS"}
    candidates = []
    for position in votes:
        nearby = {anchor: score for shift in range(position - 1, position + 2)
                  for anchor, score in votes.get(shift, [])}
        if len(nearby) >= 2:
            strengths = sorted(nearby.values())
            candidates.append((len(nearby), strengths[len(strengths) // 2], len(votes[position]), position))
    if not candidates:
        return None, {"reason": "ANCHORS_DISAGREE"}
    count, evidence, _, position = max(candidates)
    if any(abs(other - position) > 2 and support >= count - 1 and strength >= 0.8 * evidence
           for support, strength, _, other in candidates):
        return None, {"reason": "AMBIGUOUS_PLACEMENT", "supportingAnchors": count}
    return position, {"supportingAnchors": count, "projectedGain": evidence}


def _fit_channel(reference, sources, offsets):
    """Fit bounded positive faders on alternating sample blocks, verify held-out blocks."""
    block = 257
    stride = max(1, len(reference) // 32_768)

    def features(index):
        return [source[index - offset] if 0 <= index - offset < len(source) else 0
                for source, offset in zip(sources, offsets)]

    train = range(0, len(reference), stride)
    products = [[0] * len(sources) for _ in sources]
    targets = [0] * len(sources)
    for index in train:
        if (index // block) % 2:
            continue
        values = features(index)
        for row, sample in enumerate(values):
            targets[row] += reference[index] * sample
            for column in range(row + 1):
                products[row][column] += sample * values[column]
    gains = [0.0] * len(sources)
    for _ in range(120):
        movement = 0.0
        for row, own in enumerate(gains):
            if not products[row][row]:
                continue
            pixels = sum(products[max(row, col)][min(row, col)] * gain
                         for col, gain in enumerate(gains) if row != col)
            updated = min(10 ** (12 / 20), max(0, (targets[row] - pixels) / products[row][row]))
            movement = max(movement, abs(updated - own))
            gains[row] = updated
        if movement < 1e-9:
            break
    else:
        return gains, {"passed": False, "reason": "MIX_FIT_DID_NOT_CONVERGE"}
    error = source_power = count = 0
    omitted_errors = [0.0] * len(sources)
    for index in train:
        if not (index // block) % 2:
            continue
        contributions = [gain * sample for gain, sample in zip(gains, features(index))]
        residual = reference[index] - sum(contributions)
        error += residual ** 2
        source_power += reference[index] ** 2
        count += 1
        for row, contribution in enumerate(contributions):
            omitted_errors[row] += (residual + contribution) ** 2
    if not count:
        return gains, {"passed": False, "reason": "INSUFFICIENT_HOLDOUT"}
    # Explain each stem separately; strongly correlated/irrelevant tracks cannot be accepted.
    benefit = [(omitted - error) / max(source_power, 1) for omitted in omitted_errors]
    return gains, {"passed": error < source_power and all(value >= 0.0005 for value in benefit),
                   "heldOutRmse": math.sqrt(error / count) / 32768,
                   "heldOutReferenceRms": math.sqrt(source_power / count) / 32768,
                   "heldOutRelativeStemBenefits": benefit}


def infer_stem_mix(ffmpeg, reference, reference_stream, stems, first_source, timeline_duration,
                   rate, load_media, decode_channels, sha256_file):
    """Return a plan only when all supplied stems have supported, unambiguous matches."""
    evidence = {"method": "MULTI_ANCHOR_PCM_CORRELATION_AND_HELD_OUT_STEREO_FIT", "sampleRate": rate,
                "status": "INSUFFICIENT_STEM_EVIDENCE", "stems": []}
    if not 1 <= len(stems) <= MAX_STEMS:
        raise ValueError(f"Supply one to {MAX_STEMS} independent stereo stems")
    if not rate <= round(rate * timeline_duration) <= rate * MAX_SECONDS:
        raise ValueError(f"Stem inference supports timelines of 1 to {MAX_SECONDS} seconds")
    if not reference_stream or reference_stream.get("channels") != 2:
        raise ValueError("Stem inference requires a stereo reference")
    reference_digest = sha256_file(reference)
    filters = subprocess.run([ffmpeg, "-hide_banner", "-h", "filter=afir"], check=True,
                             capture_output=True, text=True, timeout=10).stdout
    if "irnorm" in filters:
        normalization = "irnorm=-1"
    elif "gtype" in filters:
        normalization = "gtype=none"
    else:
        raise ValueError("Stem inference requires FFmpeg's afir filter with impulse normalization control")
    target = decode_channels(ffmpeg, reference, reference_stream)
    timeline_samples = round(timeline_duration * rate)
    if abs(len(target[0]) - timeline_samples) > 1:
        raise ValueError("Reference audio and composition duration differ at the analysis sample rate")
    fingerprints, sources, positions = {}, [], []
    with tempfile.TemporaryDirectory(prefix="reference-stems-") as temporary:
        directory = Path(temporary)
        references = [directory / f"reference-{channel}.f32" for channel in range(2)]
        for path, samples in zip(references, target):
            _float_file(path, (sample / 32768 for sample in samples))
        for raw_path in stems:
            path, media = load_media(raw_path)
            digest = sha256_file(path)
            if path.samefile(reference) or digest == reference_digest or digest in fingerprints.values():
                raise ValueError(f"Stem duplicates the reference or another supplied stem: {path}")
            stream = first_stream(media, "audio")
            if (not stream or stream.get("channels") != 2 or
                    float(stream.get("start_time") or "0") != 0 or
                    sum(row.get("codec_type") == "audio" for row in media.get("streams", [])) != 1):
                raise ValueError(f"Use zero-start media with one stereo audio stream: {path}")
            tracks = decode_channels(ffmpeg, path, stream)
            if not rate <= len(tracks[0]) <= rate * MAX_SECONDS:
                raise ValueError(f"Stem must contain 1 to {MAX_SECONDS} seconds of audio: {path}")
            if sha256_file(path) != digest:
                raise ValueError(f"Stem changed during decoding: {path}")
            fingerprints[path] = digest
            channels = [_placement(ffmpeg, references[channel], tracks[channel], rate, directory, normalization)
                        for channel in range(2)]
            position = channels[0][0]
            evidence["stems"].append({"path": str(path), "sha256": digest,
                                      "placement": [report for _, report in channels]})
            if position is None or channels[1][0] is None or abs(channels[1][0] - position) > 1:
                continue
            evidence["stems"][-1]["timelineOffsetSamples"] = position
            positions.append(position)
            sources.append(tracks)
    if sha256_file(reference) != reference_digest:
        raise ValueError("Reference changed during stem analysis")
    if len(sources) != len(stems):
        return None, evidence, fingerprints
    fitted = [_fit_channel(target[channel], [source[channel] for source in sources], positions)
              for channel in range(2)]
    evidence["channelFits"] = [report for _, report in fitted]
    if not all(report["passed"] for _, report in fitted):
        return None, evidence, fingerprints
    clips = []
    for index, (tracks, position) in enumerate(zip(sources, positions)):
        begin, end = max(0, position), min(timeline_samples, position + len(tracks[0]))
        clips.append({"source": first_source + index, "sourceStartSeconds": (begin - position) / rate,
                      "timelineStartSeconds": begin / rate, "durationSeconds": (end - begin) / rate,
                      "gainDb": [max(-192, 20 * math.log10(max(1e-10, gains[index]))) for gains, _ in fitted]})
    evidence["status"] = "SUPPORTED_STEM_MIX"
    plan = {"version": 1, "sources": [{"path": str(path)} for path in fingerprints], "clips": clips}
    return plan, evidence, fingerprints
