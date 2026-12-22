"""Verify a reference master and deliver through explicitly authorized native presets."""
from __future__ import annotations

from fractions import Fraction
import json
import math
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

from ame_rpc import run as run_ame
from managed_release import sha256_file
from media_evidence import LOCAL_INPUT, first_stream, probe_media, write_json
from produce_single_camera import checked_directory
from verify_delivery import contained, read_object, verify_media


EXTENSIONS = {".avi", ".mov", ".mp4", ".mxf"}
COLOR_TAGS = ("color_primaries", "color_transfer", "color_space", "color_range")
SSIM_SCORE = re.compile(r"\bAll:([0-9.]+)\b")
AUDIO_RMS = re.compile(r"RMS level dB:\s*(-inf|[-+0-9.]+)")


def load_brief(path):
    path = path.resolve(strict=True)
    brief = read_object(path)
    required = {"version", "qc", "minimumFrameSsim", "encodePresets"}
    if (not required <= brief.keys() or brief.keys() - required - {"maximumAudioRmse"}
            or type(brief["version"]) is not int or brief["version"] != 1):
        raise ValueError("Delivery brief requires version 1, qc, minimumFrameSsim and encodePresets")
    qc = brief["qc"]
    if not isinstance(qc, dict) or not {"width", "height", "fps", "audioRequired"} <= qc.keys():
        raise ValueError("Delivery QC must specify width, height, fps and audioRequired")
    if (any(type(qc[key]) is not int or qc[key] < 1 for key in ("width", "height"))
            or type(qc["audioRequired"]) is not bool
            or not 1 <= Fraction(str(qc["fps"])) <= 99):
        raise ValueError("Invalid delivery raster, rate or audio requirement")
    if qc.get("colorTransfer") == "smpte2084":
        pq = {"colorPrimaries": "bt2020", "colorSpace": "bt2020nc"}
        if any(qc.get(key, value) != value for key, value in pq.items()):
            raise ValueError("Rec.2100 PQ delivery requires BT.2020 primaries and nonconstant matrix")
        qc = {**pq, **qc}
    score = brief["minimumFrameSsim"]
    if type(score) not in (int, float) or not math.isfinite(score) or not 0 < score <= 1:
        raise ValueError("minimumFrameSsim must be in (0,1]")
    presets = brief["encodePresets"]
    if not isinstance(presets, list) or len(presets) > 4:
        raise ValueError("encodePresets must list zero to four authorized encodes")
    if "maximumAudioRmse" in brief or (presets and qc["audioRequired"]):
        audio_limit = brief.get("maximumAudioRmse")
        if type(audio_limit) not in (int, float) or not math.isfinite(audio_limit) or not 0 <= audio_limit <= 2:
            raise ValueError("An encode with audio requires maximumAudioRmse in [0,2]")
    resolved = []
    for entry in presets:
        if (not isinstance(entry, dict) or set(entry) != {"path", "extension"}
                or not isinstance(entry["path"], str) or entry["extension"] not in EXTENSIONS):
            raise ValueError("Each preset requires a local EPR path and a supported extension")
        preset = (path.parent / entry["path"]).resolve(strict=True)
        if not preset.is_file() or preset.suffix.casefold() != ".epr":
            raise ValueError(f"Expected an Adobe Media Encoder preset: {preset}")
        resolved.append({"path": str(preset), "sha256": sha256_file(preset), "extension": entry["extension"]})
    return {**brief, "qc": qc, "encodePresets": resolved}


def selected_master(job, reconstruction):
    if reconstruction.get("status") not in {"FIDELITY_LIMITS_MET", "DELIVERY_UNMET", "DELIVERED"}:
        raise ValueError("Delivery requires a finished reconstruction with accepted fidelity")
    index = reconstruction.get("selectedAttempt")
    attempts = reconstruction.get("attempts")
    if type(index) is not int or not isinstance(attempts, list) or not 1 <= index <= len(attempts):
        raise ValueError("Missing selected reconstruction attempt")
    selected = attempts[index - 1]
    native = selected.get("native", {})
    if (selected.get("videoPassed") is not True or selected.get("audioPassed") is not True
            or native.get("status") != "NATIVE_CUT_VERIFIED"):
        raise ValueError("Selected reconstruction did not pass its native and fidelity checks")
    comparison = contained(job, selected["comparison"])
    if sha256_file(comparison) != selected.get("comparisonSha256"):
        raise ValueError("Reconstruction comparison is missing its verified digest or has changed")
    project, master = (contained(job, native[key]) for key in ("project", "render"))
    expected_extension = {"after_effects": ".aep", "filmcraft": ".fcproj"}.get(native.get("engine", "after_effects"))
    if project.suffix.lower() != expected_extension:
        raise ValueError("Native project extension differs from the verified engine")
    if any(sha256_file(file) != native.get(key) for file, key in (
            (project, "projectSha256"), (master, "renderSha256"))):
        raise ValueError("Native project or master changed after reconstruction")
    verify_packaged_sources(job, native)
    return native, project, master


def verify_packaged_sources(job, native):
    source_evidence = contained(job, native["sourceEvidence"])
    if sha256_file(source_evidence) != native.get("sourceEvidenceSha256"):
        raise ValueError("Packaged source inventory changed after reconstruction")
    rows = read_object(source_evidence)["sources"]
    if not rows or any(sha256_file(contained(job, row["packaged"])) != row["sha256"] for row in rows):
        raise ValueError("A packaged project source changed after reconstruction")


def read_video(ffprobe, path):
    media = probe_media(ffprobe, path)
    if not media["ok"]:
        raise ValueError(f"Could not probe {path.name}: {media['error']}")
    video = first_stream(media["data"], "video")
    if video is None:
        raise ValueError(f"No video stream in {path.name}")
    return video, first_stream(media["data"], "audio")


def pixel_depth(ffprobe, video, timeout):
    candidate = str(video.get("bits_per_raw_sample", ""))
    if candidate.isdecimal() and int(candidate) > 0:
        return int(candidate)
    formats = subprocess.run([ffprobe, "-v", "error", "-show_pixel_formats", "-of", "json"],
                             capture_output=True, text=True, check=True, timeout=timeout)
    for pixel_format in json.loads(formats.stdout)["pixel_formats"]:
        if pixel_format["name"] == video.get("pix_fmt") and pixel_format.get("components"):
            return min(row["bit_depth"] for row in pixel_format["components"])
    raise ValueError("The encoded pixel format bit depth is unavailable")


def frame_grid(ffprobe, path, video, rate, count, timeout):
    scan = subprocess.run(
        [ffprobe, "-v", "error", *LOCAL_INPUT, "-select_streams", str(video["index"]),
         "-show_frames", "-show_entries", "frame=best_effort_timestamp", "-of", "json", str(path)],
        capture_output=True, text=True, check=True, timeout=timeout,
    )
    if scan.stderr.strip():
        raise ValueError(f"Frame timing decode failed: {scan.stderr[-1600:]}")
    rows = json.loads(scan.stdout)["frames"]
    tick = Fraction(video["time_base"])
    stamps = [Fraction(row["best_effort_timestamp"]) * tick for row in rows]
    if not stamps:
        raise ValueError("No decoded frame timestamps")
    max_deviation = max(abs(timestamp - i / rate) for i, timestamp in enumerate(stamps))
    allowed = min(tick / 2, 1 / (4 * rate))
    return {"frames": len(stamps), "expectedFrames": count, "maxDeviationSeconds": float(max_deviation),
            "toleranceSeconds": float(allowed), "ok": len(stamps) == count and max_deviation <= allowed
            and all(after > before for before, after in zip(stamps, stamps[1:]))}


def full_raster_ssim(ffmpeg, master, candidate, streams, count, work, timeout):
    # Identical frame grids have already been checked. Retain native raster and HDR precision.
    completed = subprocess.run(
        [ffmpeg, "-nostdin", "-v", "error", "-xerror", *LOCAL_INPUT, "-i", str(master),
         *LOCAL_INPUT, "-i", str(candidate), "-filter_complex_threads", "1", "-filter_complex",
         f"[0:{streams[0]['index']}]format=yuv444p16le[a];[1:{streams[1]['index']}]"
         "format=yuv444p16le[b];[a][b]ssim=stats_file=frame-ssim.log:shortest=1",
         "-an", "-f", "null", "-"], cwd=work, capture_output=True, text=True, timeout=timeout,
    )
    if completed.returncode:
        raise ValueError(f"Full-raster comparison failed: {completed.stderr[-1600:]}")
    scores = []
    with (work / "frame-ssim.log").open(encoding="utf-8") as log:
        for number, line in enumerate(log, 1):
            score = SSIM_SCORE.search(line)
            if not score or not line.startswith(f"n:{number} "):
                raise ValueError("SSIM frame sequence is incomplete")
            scores.append(float(score[1]))
    if len(scores) != count:
        raise ValueError("SSIM did not measure every expected frame")
    worst = min(range(count), key=scores.__getitem__)
    return {"frames": count, "minFrameSsim": scores[worst], "worstFrame": worst,
            "meanFrameSsim": math.fsum(scores) / count}


def audio_clock(ffprobe, path, stream, timeout):
    scan = subprocess.run(
        [ffprobe, "-v", "error", *LOCAL_INPUT, "-select_streams", str(stream["index"]), "-show_frames",
         "-show_entries", "frame=best_effort_timestamp,nb_samples", "-of", "json", str(path)],
        capture_output=True, text=True, check=True, timeout=timeout,
    )
    if scan.stderr.strip():
        raise ValueError(f"Audio timing decode failed: {scan.stderr[-1600:]}")
    frames = json.loads(scan.stdout)["frames"]
    tick = Fraction(stream["time_base"])
    rate = int(stream["sample_rate"])
    count = 0
    for item in frames:
        stamp = Fraction(item["best_effort_timestamp"]) * tick
        if abs(stamp - Fraction(count, rate)) > min(tick, Fraction(1, rate)) / 2:
            raise ValueError(f"Audio packets are offset or discontinuous in {path.name}")
        count += int(item["nb_samples"])
    if not count:
        raise ValueError(f"No decoded audio samples in {path.name}")
    return {"sampleRate": rate, "channels": stream["channels"], "layout": stream.get("channel_layout"),
            "samplesPerChannel": count}


def full_rate_audio_rmse(ffmpeg, master, candidate, master_audio, output_audio, channels, timeout):
    computed = subprocess.run(
        [ffmpeg, "-nostdin", "-hide_banner", "-nostats", "-xerror",
         *LOCAL_INPUT, "-i", str(master), *LOCAL_INPUT, "-i", str(candidate), "-filter_complex",
         f"[1:{output_audio['index']}]volume=-1:precision=double[inverted];[0:{master_audio['index']}][inverted]"
         "amix=inputs=2:duration=longest:normalize=0,astats=measure_overall=none:measure_perchannel=RMS_level",
         "-vn", "-f", "null", "-"], capture_output=True, text=True, timeout=timeout,
    )
    values = AUDIO_RMS.findall(computed.stderr)
    if computed.returncode or len(values) != channels:
        raise ValueError(f"Full-rate audio difference could not be measured: {computed.stderr[-1600:]}")
    return [0.0 if value == "-inf" else 10 ** (float(value) / 20) for value in values]


def deliver(job, brief, reconstruction, ffmpeg, ffprobe, timeout):
    job = job.resolve(strict=True)
    native, project, master = selected_master(job, reconstruction)
    video, audio = read_video(ffprobe, master)
    rate = Fraction(str(brief["qc"]["fps"]))
    count = native["decodedVideoFrames"]
    shape = (brief["qc"]["width"], brief["qc"]["height"])
    if ((video["width"], video["height"]) != shape or Fraction(video["avg_frame_rate"]) != rate
            or Fraction(video["r_frame_rate"]) != rate):
        raise ValueError("Master needs the requested raster and frame rate before delivery")
    tag_targets = {"colorPrimaries": "color_primaries", "colorTransfer": "color_transfer", "colorSpace": "color_space"}
    if any(video.get(tag) != brief["qc"][key] for key, tag in tag_targets.items() if key in brief["qc"]):
        raise ValueError("Native master does not have the requested color encoding")
    pq = brief["qc"].get("colorTransfer") == "smpte2084"
    if pq and (native.get("projectColor", {}).get("bitsPerChannel", 0) < 16 or pixel_depth(ffprobe, video, timeout) < 10):
        raise ValueError("PQ delivery requires a high-bit-depth native project and at least a 10-bit master")
    master_grid = frame_grid(ffprobe, master, video, rate, count, timeout)
    if not master_grid["ok"]:
        raise ValueError(f"Native master did not pass the delivery frame grid: {master_grid}")
    if bool(audio) != brief["qc"]["audioRequired"]:
        raise ValueError("Native master does not match the required audio presence")
    master_clock = audio_clock(ffprobe, master, audio, timeout) if audio else None

    root = checked_directory(job / "deliverables", create=True)
    work = Path(tempfile.mkdtemp(prefix="reference-delivery-", dir=root))
    receipt = {"ok": False, "status": "DELIVERY_UNMET", "workspace": str(work),
               "nativeProject": str(project), "projectSha256": native["projectSha256"],
               "master": str(master), "masterSha256": native["renderSha256"], "masterGrid": master_grid,
               "masterAudioClock": master_clock, "attempts": [], "creativeReview": "NOT_RUN"}
    evidence = work / "delivery.json"
    qc_spec = work / "qc-spec.json"
    write_json(work / "brief.json", brief)
    write_json(qc_spec, {**brief["qc"], "fpsTolerance": 0})
    write_json(evidence, receipt)
    for number, preset in enumerate(brief["encodePresets"] or [None], 1):
        attempt = work / f"attempt-{number}"
        attempt.mkdir()
        row = {"preset": preset, "status": "RUNNING"}
        receipt["attempts"].append(row)
        write_json(evidence, receipt)
        try:
            output = master
            expected_hash = native["renderSha256"]
            if preset:
                pinned = attempt / "preset.epr"
                shutil.copyfile(preset["path"], pinned)
                if sha256_file(pinned) != preset["sha256"]:
                    raise ValueError("Encoder preset changed after brief validation")
                output = attempt / ("encoded" + preset["extension"])
                try:
                    encoded = run_ame({"operation": "encode", "exclusiveSession": True, "source": str(master),
                                       "preset": str(pinned), "output": str(output)}, attempt, timeout)
                except (OSError, ValueError, subprocess.SubprocessError) as exc:
                    row.update(status="ENCODER_OUTCOME_UNCONFIRMED", error=str(exc))
                    break
                row["encoder"] = encoded
                if not encoded["ok"]:
                    state = encoded.get("state")
                    if state == "CANCELLED":
                        row["status"] = "CANCELLED"
                        break
                    if state not in {"ENCODE_FINISHED", "FAILED"} or encoded.get("sessionClosed") is not True:
                        row["status"] = "ENCODER_OUTCOME_UNCONFIRMED"
                        break
                    raise ValueError(encoded.get("error", "Native encode failed"))
                expected_hash = encoded["outputSha256"]
            if sha256_file(output) != expected_hash:
                raise ValueError("Encoded candidate changed before verification")
            row["qc"] = verify_media(job, {"media": output, "qcSpec": qc_spec}, attempt / "qc.json", timeout)
            if row["qc"]["state"] != "PASS":
                raise ValueError(f"Candidate failed delivery QC: {row['qc']['failedChecks']}")
            output_video, output_audio = read_video(ffprobe, output)
            tags = tuple(video.get(tag) for tag in COLOR_TAGS)
            if tags != tuple(output_video.get(tag) for tag in COLOR_TAGS):
                raise ValueError("Encoding changed the native master color tags")
            if pq and pixel_depth(ffprobe, output_video, timeout) < 10:
                raise ValueError("Encoded artifact is below the minimum bit depth for PQ")
            if bool(audio) != bool(output_audio):
                raise ValueError("Encoding changed the native master audio presence")
            row["frameGrid"] = frame_grid(ffprobe, output, output_video, rate, count, timeout) if preset else master_grid
            if not row["frameGrid"]["ok"]:
                raise ValueError("Candidate lost or retimed decoded frames")
            if preset:
                row["visualFidelity"] = full_raster_ssim(
                    ffmpeg, master, output, (video, output_video), count, attempt, timeout)
                if row["visualFidelity"]["minFrameSsim"] < brief["minimumFrameSsim"]:
                    raise ValueError("Candidate failed the minimum full-raster SSIM for at least one frame")
                if audio:
                    row["audioClock"] = audio_clock(ffprobe, output, output_audio, timeout)
                    if row["audioClock"] != master_clock:
                        raise ValueError("Encoded audio sample rate, layout or sample count changed")
                    row["channelAudioRmse"] = full_rate_audio_rmse(
                        ffmpeg, master, output, audio, output_audio, master_clock["channels"], timeout)
                    if max(row["channelAudioRmse"]) > brief["maximumAudioRmse"]:
                        raise ValueError("Encoded audio exceeded the full-rate channel RMSE limit")
            if (sha256_file(output) != expected_hash or sha256_file(master) != native["renderSha256"]
                    or sha256_file(project) != native["projectSha256"]):
                raise ValueError("A delivery artifact changed during verification")
            verify_packaged_sources(job, native)
            row["status"] = "VERIFIED"
            receipt.update(ok=True, status="DELIVERED", output=str(output), outputSha256=expected_hash)
            break
        except (OSError, ValueError, KeyError, ArithmeticError, subprocess.SubprocessError) as exc:
            row.update(status="REJECTED", error=str(exc))
        finally:
            write_json(evidence, receipt)
    return receipt
