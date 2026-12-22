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
WINDOWS_AE_CATALOG_EVIDENCE = {"projectInfo", "listEffects", "listFonts"}
WINDOWS_PREMIERE_SCENARIOS = {
    "insertProjectItem": "exact_edge_paired_insert_overwrite_render_reopen",
    "editTrackItems": "paired_av_move_inward_trim_save_reopen",
    "removeTrackItems": "paired_av_ripple_removal_save_reopen",
    "addEffect": "gaussian_blur_attach_animate_render_reopen",
    "getComponents": "gaussian_blur_parameter_keyframe_readback",
    "setEffectParam": "gaussian_blur_animation_hold_removal_render_reopen",
}
sys.path.insert(0, str(ROOT / "runtime"))
from crafting_apps import MANAGED_COMMANDS, READ_ONLY_COMMANDS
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
        if surface == "premiere.uxp" and operation in WINDOWS_PREMIERE_SCENARIOS:
            caps[-1]["host_observations"] = [{"platform": "Windows", "host_build": "27.0.1",
                                              "scenario": WINDOWS_PREMIERE_SCENARIOS[operation], "result": "PASS_SCOPED",
                                              "evidence": "docs/audit/windows-production-verification.md"}]
        if surface == "after-effects.extendscript" and operation in WINDOWS_AE_CATALOG_EVIDENCE:
            caps[-1]["host_observations"] = [{"platform": "Windows", "host_build": "27.0.1x10",
                                              "scenario": "read_only_catalog", "result": "PASS",
                                              "evidence": "docs/audit/windows-production-verification.md"}]
        if surface == "after-effects.extendscript" and operation in {"inspectPropertyTree", "setCompProperties", "addCamera", "addLight", "setLayerSwitches"}:
            observation = "after_effects_27_safe_mode_native_scenarios"
            caps[-1]["host_observations"] = [{"platform": "Windows", "host_build": "27.0.1x10",
                                              "scenario": observation, "result": "PASS_SCOPED",
                                              "evidence": "docs/audit/windows-production-verification.md"}]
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
        "production.reference_general": ("Production orchestration", "workflow", "General reference reconstruction of effects, transforms, graphics, and multitrack audio"),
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


def runtime_entries():
    verified = [
        ("runtime.rpc.correlate", "Adobe bridge", "protocol", "Correlated local requests and typed outcomes",
         "runtime/orchestrator.py", "tests/test_rpc_protocol.py", "Inspect session, generation, IDs and deadline delivery"),
        ("runtime.execution.resume", "Execution runtime", "recovery", "Durable verified operation resume",
         "runtime/execute_plan.py", "tests/test_execution_safety.py", "Reread verified outcome and compare input/output digests"),
        ("runtime.host.discover", "Adobe desktop", "inspection", "Installation inventory and native catalog probes",
         "runtime/discover_hosts.py", "tests/test_host_discovery.py", "Inspect machine state; licensed catalog response pending"),
        ("runtime.qc.measure", "Media QC", "analysis", "Required stream, decode, audio, aspect and subtitle checks",
         "scripts/qc.py", "tests/test_media_evidence.py", "Probe and decode actual media, evaluate independent acceptance criteria"),
        ("runtime.delivery.verify", "Production", "delivery", "Journal-bound technical delivery verification",
         "runtime/verify_delivery.py", "tests/test_delivery_gate.py", "Reverify immutable digests and fresh per-deliverable QC"),
        ("runtime.mcp.inspect", "MCP", "integration", "Local read-only MCP job and Premiere inspection",
         "runtime/mcp_server.py", "tests/test_mcp_server.py", "Negotiate and call tools over real stdio and Streamable HTTP"),
        ("filmcraft.workflow.single-camera", "FilmCraft", "workflow", "Linked single-camera cut and validated render",
         "runtime/produce_single_camera.py", "tests/test_produce_single_camera.py", "Reopen editable project and verify timeline and decode deliverable"),
        ("filmcraft.workflow.multi-cut", "FilmCraft", "workflow", "Multi-segment linked cut list with dissolves and validated render",
         "runtime/produce_multicut.py", "tests/test_produce_multicut.py", "Reopen editable project and verify every segment range, transition and decoded deliverable"),
        ("runtime.reference.measure", "Production", "analysis", "Frame-grid cut inference, source matching and audiovisual comparison",
         "runtime/reconstruct_reference.py", "tests/test_reconstruct_reference.py", "Decode real footage and check shot timing, missing sources, frame and audio errors"),
    ]
    entries = []
    for capability_id, app, group, name, implementation, test, verification in verified:
        entries.append({
            "id": capability_id, "version": 1, "application": app, "category": group, "name": name,
            "supported_application_versions": {"tested": ["FilmCraft 0.21.1"]} if app == "FilmCraft" else {},
            "operating_systems": ["Linux", "Windows", "macOS"],
            "dependencies": ["Python runtime"], "permissions": ["authorized local job and source access"],
            "native_api_references": ["docs/audit/capability-discovery.md"],
            "alternative_execution_methods": [], "implementation_references": [implementation],
            "input_schema": {"contract_reference": "schemas/delivery_contract.schema.json" if group == "delivery" else implementation},
            "output_schema": {"type": "object", "contract_reference": test},
            "preconditions": ["compatible runtime dependencies", "explicitly authorized inputs"],
            "expected_state_changes": [verification], "verification_strategy": verification,
            "recovery_strategy": "Check preserved evidence and reconcile partial execution before retry",
            "test_references": [test], "implementation_status": "IMPLEMENTED_AND_OFFLINE_VERIFIED",
            "verification_status": "PASS_OFFLINE",
            "evidence": [test, "docs/audit/final-review.md"],
            "remaining_limitations": ["Evidence is scoped to the named regression or production scenario"],
        })
    entries.append({
        "id": "after-effects.workflow.reference-cut", "version": 1, "application": "After Effects",
        "category": "workflow", "name": "Editable native reference straight cut",
        "supported_application_versions": {"tested": ["Windows AE 27.0.1x10"]},
        "operating_systems": ["Windows", "macOS"], "dependencies": ["after-effects.extendscript", "FFmpeg"],
        "permissions": ["local_authorized_adobe_host", "project_access"],
        "native_api_references": ["https://ae-scripting.docsforadobe.dev/"], "alternative_execution_methods": [],
        "implementation_references": ["runtime/reconstruct_reference.py#native_cut"],
        "input_schema": {"contract_reference": "schemas/edit_spec.schema.json"},
        "output_schema": {"type": "object"}, "preconditions": ["clean AE project", "compatible output module template"],
        "expected_state_changes": ["An editable AEP and decoded render are written under the job"],
        "verification_strategy": "Verify layer timing and source identity after reopen and compare decoded render",
        "recovery_strategy": "Reconcile the current project and preserved receipts before a new attempt",
        "test_references": [], "implementation_status": "IMPLEMENTED_BUT_HOST_PENDING", "verification_status": "NOT_RUN",
        "host_observations": [{"platform": "Windows", "host_build": "27.0.1x10", "scenario": "native_straight_cut",
                               "result": "PASS_SCOPED", "evidence": "docs/audit/windows-production-verification.md"}],
        "evidence": ["docs/testing/reference-reconstruction.md", "docs/audit/windows-production-verification.md"],
        "remaining_limitations": ["Direct same-speed hard cuts and matching source raster and rate"],
    })
    entries.append({
        "id": "after-effects.workflow.reference-correction", "version": 1, "application": "After Effects",
        "category": "workflow", "name": "Reference reconstruction with bounded render-review-repair",
        "supported_application_versions": {"tested": ["Windows AE 27.0.1x10"]},
        "operating_systems": ["Windows", "macOS"],
        "dependencies": ["After Effects", "FFmpeg", "FFprobe"], "permissions": ["authorized local job and source access"],
        "native_api_references": ["https://ae-scripting.docsforadobe.dev/"], "alternative_execution_methods": [],
        "implementation_references": ["runtime/reconstruct_reference.py#reconstruct"],
        "input_schema": {"contract_reference": "docs/testing/reference-reconstruction.md"},
        "output_schema": {"type": "object"}, "preconditions": ["clean AE project", "compatible output module template"],
        "expected_state_changes": ["Preserve analyzed source identities, native attempts, decoded comparisons and selected AEP"],
        "verification_strategy": "Check decoded video frame count and fidelity, and require per-channel non-regression on a retry",
        "recovery_strategy": "Inspect preserved receipts before retrying with the host in a clean state",
        "test_references": ["tests/test_reconstruct_reference.py", "tests/test_reference_matching.py", "tests/test_reference_grade.py"],
        "implementation_status": "IMPLEMENTED_SCOPED", "verification_status": "PASS_HOST_SCOPED",
        "host_observations": [{"platform": "Windows", "host_build": "27.0.1x10",
                               "scenario": "semantic_selection_horizontal_flip_and_sdr_levels",
                               "result": "PASS_SCOPED", "evidence": "docs/audit/windows-production-verification.md"}],
        "evidence": ["docs/testing/reference-reconstruction.md", "docs/audit/windows-production-verification.md"],
        "remaining_limitations": ["At most one retry each for corroborated horizontal mirroring, supported SDR grading, and corroborated audio timing. Creative review is separate."],
    })
    cinematic = [
        ("desktop-dispatch", "After Effects", "host", "Recovered desktop ExtendScript execution",
         "runtime/ae_rpc.py", "PASS_HOST_SCOPED", "Launch desktop, verify native JSX receipt, save and reopen a project",
         "Windows AE 27.0.1x10. Startup may still require a fresh session or the isolated Windows console route."),
        ("headless-dispatch", "After Effects", "host", "Isolated Windows console JSX dispatch",
         "runtime/ae_rpc.py", "PASS_HOST_SCOPED", "Create, render, save and reopen through AfterFX.com 27.0.1x10",
         "Windows console launcher only. Some menu and plugin functions require the desktop host."),
        ("native-project-render", "After Effects", "rendering", "Independent aerender of an existing native project",
         "runtime/aerender_project.py", "PASS_HOST_SCOPED", "Decode the exact requested artifact and verify AEP hash, raster, rate and frames",
         "Single-file composition render with an explicit installed output module."),
        ("semantic-footage", "Media intelligence", "analysis", "Temporal semantic footage search",
         "runtime/semantic_footage.py", "PASS_MODEL_SCOPED", "Local OpenCLIP model, ordered range selection and downstream render fidelity gate",
         "Supplied raster- and rate-compatible footage, sampled same-speed ranges. No arbitrary action or choreography reconstruction."),
        ("stereo-stem-mix", "After Effects", "audio", "Supplied stereo stem placement and gain inference",
         "runtime/reference_audio.py", "PASS_HOST_SCOPED", "Reopen editable stem layers and compare independently decoded stereo",
         "Contiguous same-speed supplied stereo stems and static faders. No blind separation, signal processing or automation curves."),
        ("keylight-composite", "After Effects", "effects", "Screen-color inference, editable Keylight and matte retry",
         "runtime/composite_green_screen.py", "PASS_HOST_SCOPED", "Check alpha, protected foreground and background regions and reopened controls",
         "SDR green screen and matched plates. Edge quality, illumination, light wrap, shadows and reflections require further work."),
        ("clean-plate-roto", "After Effects", "effects", "Editable frame-keyed single-subject clean-plate masks",
         "runtime/clean_plate_roto.py", "PASS_HOST_SCOPED", "Verify frame keys after reopening and inspect the decoded matte",
         "Locked-off, registered plate with one distinguishable solid silhouette. No hair, motion blur, or semantic roto."),
        ("motion-tracking", "After Effects", "animation", "Anchor-based 2D, planar and calibrated 3D tracking",
         "runtime/track_motion.py", "PASS_HOST_SCOPED", "Reopen Corner Pin or camera keyframes across measured spans and preserve occluded gaps",
         "Textured target or rigid scene. Camera uses known intrinsics and relative scale. No general object recognition or Mocha AE integration."),
        ("checkerboard-lens", "Media intelligence", "analysis", "Video checkerboard lens calibration",
         "runtime/calibrate_lens.py", "PASS_ANALYSIS_SCOPED", "Measure unseen board corners on held-out views",
         "Known board and varied views. Unknown production footage alone cannot provide this calibration."),
        ("shot-grade", "After Effects", "effects", "Aligned SDR shot matching with editable Levels",
         "runtime/reference_grade.py", "PASS_HOST_SCOPED", "Fit a held-out sample and require a decoded, non-regressing native retry",
         "Supported SDR color tags and bounded per-channel tone correction. No creative or HDR mastering."),
        ("semantic-human-matte", "After Effects", "effects", "Temporal human matte with native alpha routing",
         "runtime/semantic_matte.py", "PASS_HOST_SCOPED", "Run local recurrent RVM, reopen the matte layer and compare decoded soft edges",
         "Conformed single-shot SDR human footage. General object mattes, hair-specific ground truth and relighting remain open."),
        ("inner-edge-light-wrap", "After Effects", "effects", "Editable inner-edge background light wrap",
         "runtime/native_light_wrap.py", "PASS_HOST_SCOPED", "Reopen the choker, blur and track mattes and check rendered edge and protected pixels",
         "Wrap strength is supplied explicitly. Geometry-aware illumination remains open."),
        ("camera-self-calibration", "After Effects", "tracking", "Multi-view focal inference and editable camera solve",
         "runtime/infer_camera_intrinsics.py", "PASS_HOST_SCOPED", "Check held-out epipolar error and reopen camera keys and anchors",
         "Assumes centered, fixed-focal, square-pixel geometry and sufficient parallax. Lens distortion and moving focal length remain open."),
        ("mocha-track-qualification", "After Effects", "tracking", "Independently qualify reopened Mocha AE corner keys",
         "runtime/qualify_mocha_track.py", "PASS_HOST_SCOPED", "Cross-check native Mocha frames against independent planar geometry and reject gaps and drift",
         "Requires native Mocha output and independent geometry. Plugin seeding and export were driven through the UI."),
        ("separated-audio", "After Effects", "audio", "Local model stem separation and editable native stem layers",
         "runtime/separate_audio.py", "PASS_HOST_SCOPED", "Validate isolated-stem fixture, exact PCM asset clock and decoded native remix",
         "Fixed HDemucs music model. Dialogue reconstruction, dynamic faders and beat edits remain open."),
        ("source-time-remapping", "After Effects", "workflow", "Reference-guided forward retiming in editable Time Remap",
         "runtime/reference_retime.py", "PASS_HOST_SCOPED", "Recover an unambiguous frame map, reopen native keys and compare decoded frames",
         "Whole-frame forward sampling with repeats and up to three input frames per output step. No optical-flow synthesis or audio retiming."),
        ("reference-delivery", "After Effects", "delivery", "Checkpointed reference delivery with decoded timing and fidelity checks",
         "runtime/reference_delivery.py", "PASS_HOST_SCOPED", "Bind native project and assets to the render and check the complete decoded time grids",
         "Same-rate, same-raster, same-color encodes from a qualified master. Technical gates do not establish creative quality."),
        ("reference-pq-dynamic-link", "After Effects", "delivery", "Editable reference reconstruction with native 4K60 PQ output",
         "runtime/reconstruct_reference.py#render_linked_project", "PASS_HOST_SCOPED", "Render through AME Dynamic Link and independently verify frame grid, bit depth and PQ tags",
         "Verified using preconformed PQ footage and a local 12-bit ProRes preset. HDR color grading remains open."),
    ]
    for slug, app, group, name, implementation, result, verification, limitation in cinematic:
        entries.append({
            "id": "cinematic." + slug, "version": 1, "application": app, "category": group, "name": name,
            "supported_application_versions": {"tested": ["Windows AE 27.0.1x10"]} if "HOST" in result or "NATIVE" in result else {},
            "operating_systems": ["Windows"] if slug in {"headless-dispatch", "desktop-dispatch"} else ["Linux", "Windows", "macOS"]
            if app != "After Effects" else ["Windows", "macOS"],
            "dependencies": ["Local media and scenario-specific native host or analysis engine"],
            "permissions": ["Authorized local inputs and output paths"],
            "native_api_references": [], "alternative_execution_methods": [],
            "implementation_references": [implementation], "input_schema": {"contract_reference": implementation},
            "output_schema": {"type": "object"}, "preconditions": ["Scenario-specific inputs"],
            "expected_state_changes": [name], "verification_strategy": verification,
            "recovery_strategy": "Inspect preserved evidence before retrying with an adjusted input or native template",
            "test_references": [], "implementation_status": "IMPLEMENTED_SCOPED",
            "verification_status": result, "evidence": ["docs/audit/windows-production-verification.md"],
            "remaining_limitations": [limitation],
        })
    for operation, description in (("inspect", "Standalone queue state and explicit Dynamic Link GUID discovery"),
                                   ("encode", "Standalone preset encode with work-area and decoded artifact checks"),
                                   ("dynamic_link", "Explicit AEP composition GUID encode and decoded artifact checks"),
                                   ("cancel", "Cancellation marker and confirmed native batch stop")):
        entries.append({
            "id": "media-encoder.extendscript." + operation, "version": 1,
            "application": "Adobe Media Encoder", "category": "rendering", "name": description,
            "supported_application_versions": {"tested": ["Windows AME 27.0.1 build 6"]},
            "operating_systems": ["Windows", "macOS"], "dependencies": ["Adobe Media Encoder", "FFmpeg"],
            "permissions": ["local_authorized_adobe_host", "dedicated_queue_session"],
            "native_api_references": ["https://ame-scripting.docsforadobe.dev/reference/index.html"],
            "implementation_references": ["runtime/ame_rpc.py"],
            "alternative_execution_methods": ["desktop_accessibility"],
            "input_schema": {"contract_reference": "docs/testing/media-encoder-host.md"},
            "output_schema": {"type": "object"}, "preconditions": ["dedicated fresh AME process"],
            "expected_state_changes": [description], "verification_strategy": "Native callbacks and decoded artifact checks",
            "recovery_strategy": "Inspect receipt and partial output before a fresh-session retry to a new path",
            "test_references": ["tests/test_ame_rpc.py"],
            "implementation_status": "IMPLEMENTED_BUT_HOST_PENDING", "verification_status": "NOT_RUN",
            "host_observations": [{"platform": "Windows", "host_build": "27.0.1 build 6",
                                   "scenario": "dedicated_ame_native_execution", "result": "PASS_SCOPED",
                                   "evidence": "docs/audit/windows-production-verification.md"}],
            "evidence": ["docs/audit/windows-production-verification.md"],
            "remaining_limitations": ["Scenario-scoped evidence. Existing-session command dispatch, arbitrary source-range fidelity, persisted queues and macOS are pending"],
        })
        if operation == "encode":
            entries[-1]["host_observations"].append({"platform": "Windows", "host_build": "27.0.1 build 6",
                                                    "scenario": "3840x2160_60fps_10bit_and_12bit_rec2100_pq_presets",
                                                    "result": "PASS_SCOPED",
                                                    "evidence": "docs/audit/windows-production-verification.md"})
    return entries


def crafting_entries():
    evidence = "docs/testing/multi-engine-production.md"
    rows = [
        ("filmcraft.managed", "FilmCraft", "runtime/crafting_apps.py", "PASS_HOST_SCOPED",
         "0.21.1", "Typed CLI checkpoint and independent project reopen",
         "Each managed command has a reviewed file and side-effect contract. Other native IDs remain discoverable."),
        ("effectcraft.managed", "EffectCraft", "runtime/crafting_apps.py", "PASS_HOST_SCOPED",
         "0.27.0", "Typed CLI checkpoint and independent composition reopen",
         "Vendor schema descriptions require local type constraints before dispatch."),
        ("crafting.native-mcp-inspect", "Crafting Apps", "runtime/crafting_apps.py#native_mcp_inspection",
         "PASS_HOST_SCOPED", "FilmCraft 0.21.1, EffectCraft 0.27.0", "Native stdio tool discovery and project inspection",
         "MCP integration exposes read-only discovery and inspections. Managed mutations use the executor."),
        ("effectcraft.green-screen", "EffectCraft", "runtime/composite_green_screen.py", "PASS_HOST_SCOPED",
         "0.27.0", "Editable Screen Color Key, alpha render, complete frame grid and measured foreground audio",
         "Fixture covers tagged SDR and matched plates. Dedicated planar, roto and general relighting fixtures remain open."),
        ("effectcraft.similarity-tracking", "EffectCraft", "runtime/track_motion.py", "PASS_HOST_SCOPED",
         "0.27.0", "Editable native transform keys with unresolved occlusion spans",
         "Fixture covers 2D similarity tracking. Native planar and camera solves require separate verification."),
        ("filmcraft.reference-cuts", "FilmCraft", "runtime/reconstruct_reference.py", "PASS_HOST_SCOPED",
         "0.21.1", "Reference-guided straight cuts, reopened source ranges and decoded A/V comparison",
         "Requires constant-rate matched SDR sources. Creative substitutions and advanced edits need separate review."),
        ("interop.mov-handoff", "Production orchestration", "runtime/prepare_intermediate.py", "PASS_HOST_SCOPED",
         "FilmCraft 0.21.1, EffectCraft 0.27.0", "Lossless MOV stream copy and same-job FilmCraft source range handoff",
         "Native timeline interchange and receiving-host alpha interpretation remain unverified."),
        ("delivery.decoded-grid", "Delivery", "runtime/verify_delivery.py", "PASS_HOST_SCOPED",
         "EffectCraft 0.27.0", "Native reopen and decoded frame, depth, color and audio-sample checks",
         "Adobe project assertions require an existing managed close/reopen receipt."),
    ]
    entries = []
    for cap_id, app, path, result, version, scenario, limitation in rows:
        entry = {
            "id": cap_id, "version": 1, "application": app, "category": "workflow", "name": scenario,
            "supported_application_versions": {"tested": [version]}, "operating_systems": ["Windows"],
            "permissions": ["Authorized local project and media"],
            "implementation_references": [path], "implementation_status": "IMPLEMENTED_SCOPED",
            "verification_status": result, "verification_strategy": scenario,
            "evidence": [evidence], "remaining_limitations": [limitation],
        }
        if cap_id.endswith(".managed"):
            engine = cap_id.split(".")[0]
            entry["managed_command_ids"] = sorted(MANAGED_COMMANDS[engine])
            entry["read_only_command_ids"] = sorted(READ_ONLY_COMMANDS[engine])
        entries.append(entry)
    return entries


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
        {"projectInfo", "inspectProject", "inspectComp", "inspectLayer", "inspectProperty", "inspectPropertyTree", "listEffects", "listFonts",
         "inspectRenderQueue"},
        "https://ae-scripting.docsforadobe.dev/", "schemas/ae_action_plan.schema.json",
    )
    gaps = gap_entries()
    runtime = runtime_entries() + crafting_entries()
    payload = {
        "schema_version": 1,
        "baseline": BASELINE,
        "counts": {"baseline_premiere_handler_declarations": premiere_before, "baseline_ae_case_declarations": ae_before,
                   "premiere_handler_declarations": len(premiere), "ae_case_declarations": len(ae), "known_gap_groups": len(gaps),
                    "live_observed_native_declarations": sum(bool(row.get("host_observations")) for row in premiere + ae),
                    "live_observed_ame_contracts": sum(bool(row.get("host_observations")) for row in runtime
                                                       if row["id"].startswith("media-encoder.extendscript.")),
                   "offline_runtime_contracts": sum(row["verification_status"] == "PASS_OFFLINE" for row in runtime)},
        "scope": "Tracked native declarations and known gap groups; user feature universe is still unbounded by host evidence",
        "advertised_external_catalog": "docs/audit/crafting-advertised-capabilities.json",
        "current_crafting_catalog": "Per-job plans/capability_matrix.json from the trusted installed binaries",
        "capabilities": premiere + ae + runtime + gaps,
    }
    expected = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    if options.check:
        if not OUTPUT.is_file() or OUTPUT.read_text(encoding="utf-8") != expected:
            parser.exit(1, "Capability registry differs from repository declarations\n")
    else:
        OUTPUT.write_text(expected, encoding="utf-8")


if __name__ == "__main__":
    main()
