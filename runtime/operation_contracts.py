"""Offline execution-plan validation and typed postconditions."""
from __future__ import annotations

import json
import math
import re

from crafting_apps import is_crafting_read_only


PREMIERE_READS = frozenset({
    "ping", "hostInfo", "capabilities", "projectState", "getProjectState",
    "listProjectItems", "exportTranscript", "transcriptionLanguages", "getSequenceSettings",
    "listTimeline", "listCaptionTracks", "listMarkers", "listVideoEffects", "listAudioEffects", "listVideoTransitions",
    "getComponents", "encoderStatus",
})
AFTER_EFFECTS_READS = frozenset({"projectInfo", "inspectComp", "inspectProperty", "inspectPropertyTree", "listEffects", "listFonts", "inspectRenderQueue"})
EVIDENCE_ENGINES = frozenset({"analysis", "transcribe", "qc", "review"})
CRAFTING_ENGINES = frozenset({"filmcraft", "effectcraft"})
ENGINES = frozenset({
    "filmcraft", "effectcraft", "premiere", "after_effects", "media_encoder", "desktop", "shell", "artifact",
}) | EVIDENCE_ENGINES
PROJECT_PATH_OPERATIONS = frozenset({"createProject", "openProject", "saveProjectAs"})
OPERATION_FIELDS = {
    **dict.fromkeys(PROJECT_PATH_OPERATIONS, {"path": "text"}),
    **dict.fromkeys(
        {"removeProjectItem", "refreshMedia", "exportTranscript", "transcribeProjectItem"},
        {"projectItemId": "identity"},
    ),
    **dict.fromkeys(
        {"openSequence", "setActiveSequence", "deleteSequence", "closeSequence"},
        {},
    ),
    "closeProject": {},
    "duplicateSequence": {},
    "importFiles": {"paths": "paths"},
    "renameProjectItem": {"projectItemId": "identity", "name": "text"},
    "setProjectItemLabel": {"projectItemId": "identity", "colorLabelIndex": "index"},
    "moveProjectItem": {"projectItemId": "identity", "targetBinId": "identity"},
    "attachProxy": {"projectItemId": "identity", "mediaPath": "text"},
    "changeMediaPath": {"projectItemId": "identity", "newPath": "text"},
    "createSubclip": {"projectItemId": "identity", "name": "text", "startSeconds": "time", "endSeconds": "time"},
    "importTranscriptJSON": {"projectItemId": "identity", "json": "text"},
    "createBin": {"name": "text"},
    "createSequence": {"name": "text"},
    "createSequenceFromMedia": {"name": "text", "projectItemIds": "identities"},
    "setSequenceQuality": {},
    "renameTrack": {"trackIndex": "index", "name": "text"},
    "insertProjectItem": {"projectItemId": "identity"},
    "setProjectItemInOut": {"projectItemId": "identity", "inSeconds": "time", "outSeconds": "time"},
    "editTrackItem": {},
    "editTrackItems": {"items": "clip_selectors"},
    "duplicateTrackItem": {"timeOffsetSeconds": "time"},
    "removeTrackItems": {},
    "setTrackMute": {"trackIndex": "index", "muted": "bool"},
    "setCaptionTrackMute": {"trackIndex": "index", "muted": "bool"},
    "renameCaptionTrack": {"trackIndex": "index", "name": "text"},
    "launchEncoder": {},
    "startEncoderBatch": {},
    "addMarker": {"startSeconds": "time"},
    "setSequenceRange": {},
    "setPlayhead": {"seconds": "time"},
    "addEffect": {},
    "setEffectParam": {"componentIndex": "index", "paramIndex": "index"},
    "addVideoTransition": {"matchName": "text"},
    "insertMogrt": {"timeSeconds": "time"},
    "importAEComps": {"aepPath": "text"},
    "exportFrame": {"timeSeconds": "time", "filename": "text", "filepath": "text", "width": "positive", "height": "positive"},
    "exportSequence": {"outputFile": "text"},
    "exportTimelineInterchange": {"path": "text"},
}
PREMIERE_SEQUENCE_MUTATIONS = frozenset({
    "openSequence", "setActiveSequence", "deleteSequence", "closeSequence", "duplicateSequence",
    "setSequenceQuality", "renameTrack", "insertProjectItem", "editTrackItem", "editTrackItems", "duplicateTrackItem", "removeTrackItems", "setTrackMute",
    "setCaptionTrackMute", "renameCaptionTrack", "launchEncoder", "startEncoderBatch",
    "addMarker", "setSequenceRange", "setPlayhead", "addEffect", "setEffectParam", "addVideoTransition",
    "insertMogrt", "exportFrame", "exportSequence", "exportTimelineInterchange",
})
PREMIERE_CLIP_MUTATIONS = frozenset({"editTrackItem", "duplicateTrackItem", "addEffect", "setEffectParam", "addVideoTransition"})

AFTER_EFFECTS_FIELDS = {
    "openProject": {"path": "text"}, "saveAs": {"path": "text"}, "importFile": {"path": "text"},
    "createFolder": {"name": "text"},
    "createComp": {"name": "text", "width": "positive", "height": "positive", "duration": "positive", "fps": "positive"},
}


def _fail(location, message):
    raise SystemExit(f"Invalid plan: {location}: {message}")


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _finite_number(value):
    return type(value) in {int, float} and (isinstance(value, int) or math.isfinite(value))


FIELD_TYPES = {
    "bool": lambda value: type(value) is bool,
    "identities": lambda value: isinstance(value, list) and bool(value) and all(FIELD_TYPES["identity"](item) for item in value),
    "identity": lambda value: _text(value) or type(value) is int and value >= 0,
    "index": lambda value: type(value) is int and value >= 0,
    "paths": lambda value: isinstance(value, list) and bool(value) and all(map(_text, value)),
    "positive": lambda value: _finite_number(value) and value > 0,
    "text": _text,
    "time": _finite_number,
    "clip_selectors": lambda value: isinstance(value, list) and bool(value) and all(
        isinstance(item, dict) and item.get("mediaType") in {"audio", "video"} and
        type(item.get("trackId")) is int and _text(item.get("projectItemId")) and
        isinstance(item.get("startTicks"), str) and re.fullmatch(r"-?\d+", item["startTicks"]) is not None and
        isinstance(item.get("endTicks"), str) and re.fullmatch(r"-?\d+", item["endTicks"]) is not None
        for item in value
    ),
}


def _fields(value, fields, location):
    for name, field_type in fields.items():
        if not FIELD_TYPES[field_type](value.get(name)):
            _fail(location, f"{name} must be {field_type}")


def _json_tree(value, location, depth=0):
    if depth > 40:
        _fail(location, "JSON nesting limit exceeded")
    if isinstance(value, float) and not math.isfinite(value):
        _fail(location, "numbers must be finite")
    if isinstance(value, dict):
        for key, member in value.items():
            _json_tree(member, f"{location}/{key}", depth + 1)
    elif isinstance(value, list):
        for index, member in enumerate(value):
            _json_tree(member, f"{location}/{index}", depth + 1)


def verification_actions(action, field="verify"):
    value = action.get(field, [])
    return [value] if isinstance(value, dict) else value


def initialized_editor_policy(capabilities, init_state):
    routing = capabilities.get("routing") or {}
    if not isinstance(routing, dict):
        raise ValueError("Invalid editor routing record")
    records = [policy for policy in (routing.get("policy"), init_state.get("editor_priority"))
               if policy is not None]
    if any(policy not in ("crafting-first", "adobe-only") for policy in records):
        raise ValueError("Invalid initialized editor policy")
    if records and any(policy != records[0] for policy in records):
        raise ValueError("Initialized editor policy records disagree")
    return records[0] if records else None


def is_read_only(action):
    engine = action["engine"]
    if engine in CRAFTING_ENGINES:
        return "op" in action and is_crafting_read_only(engine, action["op"])
    if engine == "media_encoder":
        return action.get("args", {}).get("operation") == "inspect"
    if engine == "after_effects":
        rows = action.get("actions", [action.get("action")])
        return bool(rows) and all(isinstance(row, dict) and row.get("op") in AFTER_EFFECTS_READS for row in rows)
    return engine == "artifact" or (engine == "premiere" and action.get("op") in PREMIERE_READS)


def _assertion_contract(assertions, location):
    if not isinstance(assertions, list) or not assertions:
        _fail(location, "expected a non-empty assertions array")
    for assertion in assertions:
        if not isinstance(assertion, dict):
            _fail(location, "assertion must be an object")
        path = assertion.get("path")
        if not isinstance(path, str) or not path.startswith("/") or re.search(r"~(?![01])", path):
            _fail(location, "assertion path must be a valid JSON Pointer to a result field")
        if path in {"/ok", "/outcome", "/result/ok", "/result/outcome"}:
            _fail(location, "transport success flags are insufficient postconditions")
        operator = assertion.get("op")
        if operator not in ("eq", "count", "approx", "gte", "lte", "contains") or "value" not in assertion:
            _fail(location, "assertion requires a supported operator and value")
        expected = assertion["value"]
        if operator == "count" and (type(expected) is not int or expected < 0):
            _fail(location, "count requires a nonnegative integer")
        if operator in ("approx", "gte", "lte") and not _finite_number(expected):
            _fail(location, f"{operator} requires a finite number")
        if operator == "approx":
            tolerance = assertion.get("tolerance")
            if not _finite_number(tolerance) or tolerance < 0:
                _fail(location, "approx requires a nonnegative tolerance")


def validate_action(action, location, *, strict=False, depth=0, inherited_checks=(), probe=False):
    if depth > 4:
        _fail(location, "fallback and verification nesting limit exceeded")
    if not isinstance(action, dict) or not _text(action.get("engine")) or action["engine"] not in ENGINES:
        _fail(location, "expected an action with a supported engine")
    engine = action["engine"]
    if "idempotencyKey" in action and not _text(action["idempotencyKey"]):
        _fail(location, "idempotencyKey must be nonempty text")
    if engine in CRAFTING_ENGINES and "op" in action:
        if not _text(action["op"]) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.:/-]*", action["op"]):
            _fail(location, "expected a discovered Crafting command identifier")
        args = action.get("args")
        if not isinstance(args, dict) or args.keys() - {"params", "project", "checkpoint"}:
            _fail(location, "structured Crafting commands accept params, project and checkpoint args")
        if "params" in args and not isinstance(args["params"], dict):
            _fail(location, "Crafting params must be an object")
        if any(key in args and not _text(args[key]) for key in ("project", "checkpoint")):
            _fail(location, "Crafting project and checkpoint require nonempty paths")
        if "argv" in action or "cwd" in action:
            _fail(location, "structured Crafting commands use the job working directory")
    elif engine == "shell" or engine in CRAFTING_ENGINES:
        argv = action.get("argv")
        if not isinstance(argv, list) or not argv or not _text(argv[0]) or not all(
            isinstance(arg, str) or engine != "shell" and _finite_number(arg) for arg in argv
        ):
            _fail(location, f"{engine} requires a non-empty argv array")
    elif engine == "premiere":
        op = action.get("op")
        if not _text(op) or op not in PREMIERE_READS and op not in OPERATION_FIELDS:
            _fail(location, f"unsupported Premiere operation {op!r}")
        args = action.get("args", {})
        if not isinstance(args, dict):
            _fail(location, "args must be an object")
        _fields(args, OPERATION_FIELDS.get(op, {}), location)
        if strict and op in OPERATION_FIELDS and op not in {"createProject", "openProject"}:
            if args.get("useActiveProject") is not True:
                _fields(args, {"projectGuid": "text"}, location)
            if op in PREMIERE_SEQUENCE_MUTATIONS and args.get("useActiveSequence") is not True:
                _fields(args, {"sequenceGuid": "text"}, location)
            if op in PREMIERE_CLIP_MUTATIONS and args.get("useItemIndex") is not True:
                selection = args.get("itemSelector")
                if not isinstance(selection, dict):
                    _fail(location, "timeline mutation requires an inspected itemSelector")
                _fields(selection, {"trackId": "identity", "projectItemId": "identity", "startTicks": "text"}, location)
        if op == "editTrackItems":
            if not 1 <= len(args["items"]) <= 1000:
                _fail(location, "editTrackItems requires 1 to 1000 inspected clip identities")
            moving = "moveBySeconds" in args
            trimming = "trimStartBySeconds" in args or "trimEndBySeconds" in args
            if moving == trimming:
                _fail(location, "editTrackItems requires one move or trim mode")
            for field in ("moveBySeconds", "trimStartBySeconds", "trimEndBySeconds"):
                if field in args and not _finite_number(args[field]):
                    _fail(location, f"{field} must be finite")
            if moving and args["moveBySeconds"] == 0:
                _fail(location, "moveBySeconds must be nonzero")
            if trimming and (args.get("trimStartBySeconds", 0) < 0 or args.get("trimEndBySeconds", 0) < 0 or
                             args.get("trimStartBySeconds", 0) + args.get("trimEndBySeconds", 0) <= 0):
                _fail(location, "trim offsets must be nonnegative and remove time")
        if op == "insertProjectItem":
            if ("timeTicks" in args) == ("timeSeconds" in args):
                _fail(location, "insertProjectItem requires exactly one of timeSeconds or timeTicks")
            if "timeTicks" in args and (not isinstance(args["timeTicks"], str) or re.fullmatch(r"\d+", args["timeTicks"]) is None):
                _fail(location, "timeTicks must be a nonnegative integer string")
            if "timeSeconds" in args and not _finite_number(args["timeSeconds"]):
                _fail(location, "timeSeconds must be finite")
        if op == "removeTrackItems":
            selections = args.get("items")
            if not isinstance(selections, list) or not selections or len(selections) > 1000:
                _fail(location, "removeTrackItems requires between 1 and 1000 inspected clip identities")
            for selection in selections:
                if not isinstance(selection, dict) or selection.get("mediaType") not in ("video", "audio"):
                    _fail(location, "clip removal identity requires an audio or video mediaType")
                _fields(selection, {"trackId": "index", "projectItemId": "text", "startTicks": "text"}, location)
                if re.fullmatch(r"-?\d+", selection["startTicks"]) is None:
                    _fail(location, "clip removal startTicks must be an integer string")
            if "ripple" in args and type(args["ripple"]) is not bool:
                _fail(location, "ripple must be boolean")
        if op == "insertMogrt" and not _text(args.get("path")):
            _fields(args, {"libraryName": "text", "elementName": "text"}, location)
        if op == "addEffect":
            identifier = "displayName" if args.get("mediaType") == "audio" else "matchName"
            _fields(args, {identifier: "text"}, location)
        if op == "setEffectParam" and "value" not in args and args.get("removeKeyframe") is not True and "interpolation" not in args:
            _fail(location, "effect parameter value is required")
        if op == "setEffectParam":
            for field in ("removeKeyframe", "addKeyframe", "timeVarying"):
                if field in args and type(args[field]) is not bool:
                    _fail(location, f"{field} must be boolean")
            if args.get("removeKeyframe") is True and any(field in args for field in ("value", "interpolation", "timeVarying")):
                _fail(location, "Keyframe removal requires a separate value, interpolation or animation-state operation")
            if "interpolation" in args and (args.get("addKeyframe") or any(field in args for field in ("value", "timeVarying"))):
                _fail(location, "Interpolation requires an existing keyframe and a separate operation")
            if args.get("removeKeyframe") is True or "interpolation" in args:
                if not _finite_number(args.get("timeSeconds")):
                    _fail(location, "Keyframe editing requires finite timeSeconds")
                if "interpolation" in args and args["interpolation"] not in {"LINEAR", "HOLD", "BEZIER"}:
                    _fail(location, "Unsupported interpolation")
        if op == "exportTimelineInterchange" and args.get("format") not in ("otio", "fcpxml", "aaf"):
            _fail(location, "unknown interchange format")
        if "mediaType" in args and args["mediaType"] not in ("video", "audio", "caption"):
            _fail(location, "unknown mediaType")
        if op == "insertProjectItem" and args.get("mode", "insert") not in ("insert", "overwrite"):
            _fail(location, "unknown insert mode")
        for field in ("startSeconds", "endSeconds", "inSeconds", "outSeconds", "seconds"):
            if field in args and not _finite_number(args[field]):
                _fail(location, f"{field} must be a finite number")
        for first, last in (("startSeconds", "endSeconds"), ("inSeconds", "outSeconds")):
            if first in args and last in args and args[first] >= args[last]:
                _fail(location, f"{last} must follow {first}")
    elif engine == "after_effects":
        if "action" in action and "actions" in action:
            _fail(location, "provide one of action or actions")
        rows = action.get("actions", [action.get("action")])
        if not isinstance(rows, list) or not rows:
            _fail(location, "After Effects requires non-empty actions")
        for row in rows:
            if not isinstance(row, dict) or not _text(row.get("op")):
                _fail(location, "After Effects actions require an operation name")
            _fields(row, AFTER_EFFECTS_FIELDS.get(row["op"], {}), location)
    elif engine == "media_encoder":
        args = action.get("args")
        if not isinstance(args, dict) or args.get("operation") not in {"inspect", "encode", "dynamic_link"}:
            _fail(location, "Media Encoder requires inspect, encode or dynamic_link args")
        if args["operation"] != "inspect":
            _fields(args, {"source": "text", "preset": "text", "output": "text"}, location)
            if args.get("exclusiveSession") is not True:
                _fail(location, "Media Encoder encoding requires a dedicated session")
    elif engine == "desktop":
        steps = action.get("steps")
        if not isinstance(steps, list) or not steps or not all(
            isinstance(step, dict) and _text(step.get("op")) for step in steps
        ):
            _fail(location, "desktop requires non-empty named steps")
    elif engine in EVIDENCE_ENGINES:
        _fields(action, {"media": "text"}, location)
    elif engine == "artifact":
        _fields(action, {"path": "text"}, location)
        if action.get("format", "binary") not in ("binary", "json"):
            _fail(location, "artifact format must be binary or json")
        if "sha256" in action and type(action["sha256"]) is not bool:
            _fail(location, "sha256 must be a boolean")
    for name in ("continueOnError", "strict", "reconcileOnResume", "durable"):
        if name in action and type(action[name]) is not bool:
            _fail(location, f"{name} must be a boolean")
    for name in ("timeout", "retryDelay"):
        if name in action and (
            not _finite_number(action[name]) or action[name] < 0 or name == "timeout" and action[name] == 0
        ):
            _fail(location, f"{name} is outside its permitted range")
    retries = action.get("retries", 0)
    if type(retries) is not int or not 0 <= retries <= 10:
        _fail(location, "retries must be an integer from 0 to 10")
    checks = verification_actions(action)
    acceptance = verification_actions(action, "acceptance")
    fallbacks = action.get("fallbacks", [])
    if not isinstance(checks, list) or "verify" in action and not checks:
        _fail(location, "verify must be a nonempty action or action array")
    if not isinstance(acceptance, list) or "acceptance" in action and not acceptance:
        _fail(location, "acceptance must be a nonempty action or action array")
    if not isinstance(fallbacks, list) or len(fallbacks) > 8:
        _fail(location, "fallbacks must be an array with at most eight actions")
    if "assertions" in action:
        _assertion_contract(action["assertions"], location)
    if strict and probe and (not is_read_only(action) or not action.get("assertions") or checks or acceptance or fallbacks):
        _fail(location, "verification requires a leaf read-only probe with typed assertions")
    effective_checks = (*inherited_checks, *acceptance, *checks)
    if strict and action.get("reconcileOnResume") and (not effective_checks or is_read_only(action) or depth):
        _fail(location, "reconcileOnResume requires a top-level mutation with typed verification")
    if strict and engine == "artifact" and not action.get("assertions"):
        _fail(location, "artifact inspection requires typed assertions")
    if strict and not is_read_only(action) and engine not in EVIDENCE_ENGINES and not effective_checks:
        _fail(location, "mutation requires typed read-only verification")
    for index, check in enumerate(checks):
        validate_action(check, f"{location}.verify[{index}]", strict=strict, depth=depth + 1, probe=True)
    for index, check in enumerate(acceptance):
        validate_action(check, f"{location}.acceptance[{index}]", strict=strict, depth=depth + 1, probe=True)
    shared_checks = (*inherited_checks, *(acceptance or checks))
    for index, fallback in enumerate(fallbacks):
        validate_action(fallback, f"{location}.fallbacks[{index}]", strict=strict, depth=depth + 1,
                        inherited_checks=shared_checks)


def validate_plan(plan, *, strict=False):
    if not isinstance(plan, dict) or not isinstance(plan.get("actions"), list) or not plan["actions"]:
        _fail("root", "expected a JSON object with a non-empty actions array")
    if type(plan.get("version", 1)) is not int or plan.get("version", 1) not in {1, 2}:
        _fail("root", "unsupported execution plan version")
    if plan.get("editorPolicy", "crafting-first") not in ("crafting-first", "adobe-only"):
        _fail("root", "unknown editorPolicy")
    if "report" in plan and not _text(plan["report"]):
        _fail("root", "report must be a nonempty path")
    _json_tree(plan, "root")
    keys = set()
    for index, action in enumerate(plan["actions"]):
        validate_action(action, f"action[{index}]", strict=strict)
        key = action.get("idempotencyKey")
        if key is not None:
            if key in keys:
                _fail(f"action[{index}]", f"duplicate idempotencyKey {key!r}")
            keys.add(key)


MISSING = object()


def _pointer(document, pointer):
    for raw in pointer.split("/")[1:]:
        key = raw.replace("~1", "/").replace("~0", "~")
        if isinstance(document, dict):
            document = document.get(key, MISSING)
        elif isinstance(document, list) and key.isascii() and key.isdecimal() and len(key) < 12:
            index = int(key)
            document = document[index] if index < len(document) and str(index) == key else MISSING
        else:
            return MISSING
    return document


def _same(left, right):
    if _finite_number(left) and _finite_number(right):
        return left == right
    if type(left) is not type(right):
        return False
    if isinstance(left, list):
        return len(left) == len(right) and all(_same(a, b) for a, b in zip(left, right))
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(_same(value, right[key]) for key, value in left.items())
    return left == right


def _matches(actual, assertion):
    if actual is MISSING:
        return False
    op, expected = assertion["op"], assertion["value"]
    if op == "eq":
        return _same(actual, expected)
    if op == "count":
        return isinstance(actual, (list, dict)) and len(actual) == expected
    if op == "contains":
        return isinstance(actual, list) and any(_same(value, expected) for value in actual)
    if not _finite_number(actual):
        return False
    if op == "gte":
        return actual >= expected
    if op == "lte":
        return actual <= expected
    if op == "approx":
        return abs(actual - expected) <= assertion["tolerance"]
    return False


def assertion_results(document, assertions):
    rows = []
    for assertion in assertions:
        actual = _pointer(document, assertion["path"])
        rows.append({
            "assertion": assertion,
            "ok": _matches(actual, assertion),
            "measured": actual is not MISSING,
            "actual": None if actual is MISSING else actual,
        })
    return rows


def canonical_json(document):
    return json.dumps(document, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))
