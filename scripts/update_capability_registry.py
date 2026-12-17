#!/usr/bin/env python3
"""Record concrete repository operations and known integration gaps."""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASELINE = "491d39d30d0a7fb6eacbb1df631a4dbe0af98a2a"
OUTPUT = ROOT / "docs/audit/capability-registry.json"
PREMIERE = "templates/premiere-uxp/index.js"
AFTER_EFFECTS = "runtime/ae_rpc.py"
sys.path.insert(0, str(ROOT / "runtime"))
from operation_contracts import AFTER_EFFECTS_FIELDS, OPERATION_FIELDS, PREMIERE_READS


def premiere_ops(source):
    handlers = source.split("const handlers = {", 1)[1].split("async function dispatch", 1)[0]
    return sorted(set(re.findall(r"^  async (\w+)\(", handlers, re.M)))


def ae_ops(source):
    return sorted(set(re.findall(r'^\s+case "(\w+)":', source, re.M)))


def category(operation):
    lowered = operation.lower()
    patterns = {
        "rendering": r"export(?!transcript)|render|outputmodule",
        "captioning": r"transcri",
        "animation": r"keyframe|ease|spatial|expression|timeremap",
        "effects": r"component|effect|transition|mask|property",
        "layers": r"layer|camera|light|matte|parent|marker",
        "editing": r"track|timeline|playhead|range",
        "sequence": r"sequence|comp",
        "media": r"item|media|footage|import|proxy|source|subclip",
        "project": r"project|folder|bin|^save",
    }
    return next((name for name, pattern in patterns.items() if re.search(pattern, lowered)), "host")


def host_entries(application, surface, path, parse, field_contracts, read_operations, docs, schema):
    source = (ROOT / path).read_text(encoding="utf-8")
    baseline = subprocess.check_output(
        ["git", "show", f"{BASELINE}:{path}"], cwd=ROOT, text=True, encoding="utf-8",
    )
    before = set(parse(baseline))
    caps = []
    for operation in parse(source):
        read_only = operation in read_operations
        caps.append({
            "id": f"{surface}.{operation}",
            "version": 1,
            "application": application,
            "category": category(operation),
            "name": operation,
            "introduced_since_baseline": operation not in before,
            "supported_application_versions": {"minimum_host": "25.6.0", "per_operation_certified": []}
            if surface == "premiere.uxp" else {"per_operation_certified": []},
            "operating_systems": ["Windows", "macOS"],
            "dependencies": [surface],
            "permissions": ["local_authorized_adobe_host", "project_access"] if not read_only else ["local_authorized_adobe_host"],
            "native_api_references": [docs],
            "alternative_execution_methods": ["desktop_accessibility", "adobe_scripting_where_available"],
            "implementation_references": [f"{path}#{operation}"],
            "input_schema": {"envelope_reference": schema, "known_required_fields": field_contracts.get(operation, {})},
            "output_schema": {"type": "object", "operation_specific_schema_available": False},
            "preconditions": ["compatible_host", "authorized_target"] if not read_only else ["compatible_host"],
            "expected_state_changes": [] if read_only else [f"Verify operation-specific effects of {operation} in native state"],
            "verification_strategy": "Inspect typed native output" if read_only else "Independent state readback or artifact assertions",
            "recovery_strategy": "Retry read after connection restored" if read_only else "Reconcile native state before any retry",
            "test_references": [],
            "implementation_status": "IMPLEMENTED_BUT_HOST_PENDING",
            "verification_status": "NOT_RUN",
            "evidence": [f"Source declaration in {path}"],
            "remaining_limitations": ["Host scenario and full operation-specific input/output contracts are pending"],
        })
    return len(before), caps


def gap_entries():
    surfaces = {
        "premiere.production_collaboration": ("Premiere Pro", "project", "Productions and Team Projects"),
        "premiere.advanced_timeline": ("Premiere Pro", "editing", "Split, ripple, slip, slide, roll and multicam invariants"),
        "premiere.caption_tracks": ("Premiere Pro", "captioning", "Caption track authoring, text-based editing and styling"),
        "premiere.native_ai": ("Premiere Pro", "ai", "Scene Edit Detection, Remix, enhancement and generative operations"),
        "premiere.sdk": ("Premiere Pro", "sdk", "CEP, ExtendScript, QE, C++ and UXP hybrid execution"),
        "after-effects.uxp": ("After Effects", "sdk", "Version-gated After Effects UXP"),
        "after-effects.aegp": ("After Effects", "sdk", "AEGP and C++ execution"),
        "after-effects.advanced_vfx": ("After Effects", "effects", "Tracking, Roto Brush, advanced 3D and content-aware fill"),
        "media-encoder.queue": ("Adobe Media Encoder", "rendering", "Job-owned queue, status, cancellation and validated export"),
        "adobe.dynamic_link": ("Adobe Dynamic Link", "integration", "End-to-end editable linked projects and render verification"),
        "desktop.semantic_visual": ("Adobe desktop", "interaction", "Application menu graph, visual detection and semantic verification"),
        "media-intelligence.multimodal": ("Media intelligence", "analysis", "ML scene, semantic, audio and speaker analysis"),
        "production.autonomous": ("Production orchestration", "workflow", "Brief-to-delivery, creative review and adaptive repair"),
        "mcp.mutation": ("MCP", "integration", "Unified mutation tools, cancellation and secure authorized remote service"),
    }
    return [
        {
            "id": capability_id, "version": 1, "application": app, "category": group, "name": name,
            "supported_application_versions": {}, "operating_systems": [], "dependencies": [],
            "permissions": [], "native_api_references": ["docs/audit/capability-discovery.md"],
            "alternative_execution_methods": ["See capability discovery and scope-specific source references"],
            "implementation_references": [], "input_schema": None, "output_schema": None, "preconditions": [],
            "expected_state_changes": [], "verification_strategy": "Requires a concrete executable contract",
            "recovery_strategy": None, "test_references": [], "implementation_status": "NOT_IMPLEMENTED",
            "verification_status": "NOT_RUN", "evidence": [], "remaining_limitations": [name],
        }
        for capability_id, (app, group, name) in surfaces.items()
    ]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    options = parser.parse_args()
    premiere_before, premiere = host_entries(
        "Premiere Pro", "premiere.uxp", PREMIERE, premiere_ops, OPERATION_FIELDS, PREMIERE_READS,
        "https://developer.adobe.com/premiere-pro/uxp/ppro-reference/", "schemas/execution_plan.schema.json",
    )
    ae_before, ae = host_entries(
        "After Effects", "after-effects.extendscript", AFTER_EFFECTS, ae_ops, AFTER_EFFECTS_FIELDS,
        {"projectInfo", "inspectProject", "inspectComp", "inspectLayer", "inspectProperty", "listEffects", "listFonts",
         "inspectRenderQueue"},
        "https://ae-scripting.docsforadobe.dev/", "schemas/ae_action_plan.schema.json",
    )
    gaps = gap_entries()
    payload = {
        "schema_version": 1,
        "baseline": BASELINE,
        "counts": {"baseline_premiere_handler_declarations": premiere_before, "baseline_ae_case_declarations": ae_before,
                   "premiere_handler_declarations": len(premiere), "ae_case_declarations": len(ae), "known_gap_groups": len(gaps)},
        "scope": "Tracked native declarations and known gap groups; user feature universe is still unbounded by host evidence",
        "advertised_external_catalog": "docs/audit/crafting-advertised-capabilities.json",
        "capabilities": premiere + ae + gaps,
    }
    expected = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    if options.check:
        if not OUTPUT.is_file() or OUTPUT.read_text(encoding="utf-8") != expected:
            parser.exit(1, "Capability registry differs from repository declarations\n")
    else:
        OUTPUT.write_text(expected, encoding="utf-8")


if __name__ == "__main__":
    main()
