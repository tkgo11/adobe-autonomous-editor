"""Timing and readability measurements for plain subtitle cues."""
from __future__ import annotations

import html
import re
from pathlib import Path

_HEADER = re.compile(r"WEBVTT(?:[ \t].*)?\Z")
_VTT_TIME = r"(?:[0-9]{2,}:)?[0-5][0-9]:[0-5][0-9]\.[0-9]{3}"
_SRT_TIME = r"[0-9]{2,}:[0-5][0-9]:[0-5][0-9],[0-9]{3}"
_VTT_RANGE = re.compile(rf"({_VTT_TIME})[ \t]+-->[ \t]+({_VTT_TIME})(?:[ \t]+.*)?\Z")
_SRT_RANGE = re.compile(rf"({_SRT_TIME})[ \t]+-->[ \t]+({_SRT_TIME})\Z")
_TAG = re.compile(r"<[^>]+>")
_MAX_BYTES = 10 * 1024 * 1024


def metrics(index, start_ms, end_ms, lines):
    return {
        "cue": index,
        "start_seconds": start_ms / 1000,
        "end_seconds": end_ms / 1000,
        "duration_seconds": (end_ms - start_ms) / 1000,
        "characters_per_second": len("".join(lines)) * 1000 / (end_ms - start_ms),
        "line_count": len(lines),
        "max_line_characters": max(map(len, lines)),
    }


def read_milliseconds(raw):
    parts = re.split(r"[:,.]", raw)
    if len(parts) == 3:
        parts.insert(0, "0")
    hours, minutes, seconds, ms = map(int, parts)
    return ((hours * 60 + minutes) * 60 + seconds) * 1000 + ms


def read_caption_file(path: Path):
    with path.open("rb") as handle:
        body = handle.read(_MAX_BYTES + 1)
    if len(body) > _MAX_BYTES:
        raise ValueError("Caption file exceeds the 10 MiB analysis limit")
    unicode_encoding = "utf-16" if body.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
    text = body.decode(unicode_encoding).replace("\r\n", "\n").replace("\r", "\n").strip()
    blocks = re.split(r"\n[ \t]*\n+", text)
    vtt = bool(_HEADER.fullmatch(blocks[0].split("\n", maxsplit=1)[0]))
    if vtt:
        if "-->" in blocks[0]:
            raise ValueError("WebVTT header must be separated from cues by a blank line")
        blocks = blocks[1:]
    cues = []
    latest_end = 0
    for block in blocks:
        parts = block.split("\n")
        if vtt and (parts[0] in {"NOTE", "STYLE", "REGION"} or parts[0].startswith(("NOTE ", "NOTE\t"))):
            continue
        index = len(cues) + 1
        if vtt:
            if "-->" not in parts[0]:
                parts = parts[1:]
        elif parts[0].isdigit():
            parts = parts[1:]
        else:
            raise ValueError(f"SRT cue {index} requires a numeric identifier")
        pattern = _VTT_RANGE if vtt else _SRT_RANGE
        timing = pattern.fullmatch(parts[0]) if parts else None
        if timing is None:
            raise ValueError(f"Caption cue {index} has invalid timing")
        start, end = map(read_milliseconds, timing.groups())
        lines = [html.unescape(_TAG.sub("", line)).strip() for line in parts[1:]]
        if end <= start or not lines or not any(lines):
            raise ValueError(f"Caption cue {index} must contain text and have positive duration")
        cue = metrics(index, start, end, lines)
        cue["overlaps_prior"] = start < latest_end
        cue["out_of_order"] = bool(cues) and cue["start_seconds"] < cues[-1]["start_seconds"]
        latest_end = max(latest_end, end)
        cues.append(cue)
    if not cues:
        raise ValueError("Caption file contains no cues")
    return {"format": "webvtt" if vtt else "srt", "cues": cues}
