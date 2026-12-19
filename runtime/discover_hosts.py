#!/usr/bin/env python3
"""Inventory installed Adobe hosts and opt-in read-only native catalogs."""
from __future__ import annotations

import argparse
import asyncio
import json
import platform
import subprocess
import tempfile
from pathlib import Path

from ae_rpc import compile_jsx, dispatch
from platform_support import find_adobe_tool, product_version
from rpc_client import call


HOSTS = ("premiere", "afterfx", "aerender", "media_encoder")
PREMIERE_CATALOGS = ("hostInfo", "capabilities", "listVideoEffects", "listAudioEffects", "listVideoTransitions")


def inventory_installed():
    products = {}
    for host in HOSTS:
        path = find_adobe_tool(host)
        version = None
        version_error = None
        if path:
            try:
                version = product_version(path)
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                version_error = type(exc).__name__
        products[host] = {
            "discovery": "FOUND" if path else "NOT_AVAILABLE", "path": path,
            "version": version, "versionError": version_error, "editingVerification": "NOT_RUN",
        }
    return products


async def premiere_catalogs(control_uri, secret):
    catalogs = {}
    async def probe(operation, args):
        response = await call(control_uri, secret, operation, args, 8, open_timeout=2, close_timeout=1)
        catalogs[operation] = {key: response[key] for key in ("ok", "result", "error", "outcome") if key in response}

    for operation in PREMIERE_CATALOGS:
        await probe(operation, {})
        if operation == "hostInfo" and not catalogs[operation]["ok"]:
            return {"state": "BLOCKED", "catalogs": catalogs}
    capabilities = catalogs["capabilities"].get("result")
    availability = capabilities.get("operationAvailability") if isinstance(capabilities, dict) else None
    if catalogs["capabilities"]["ok"] and isinstance(availability, dict) and availability.get("transcriptionLanguages") == "api_present":
        await probe("transcriptionLanguages", {"includePackAvailability": True})
    return {
        "state": "DISCOVERED" if all(catalog["ok"] for catalog in catalogs.values()) else "PARTIAL",
        "catalogs": catalogs,
    }


def ae_catalogs(executable, offset, limit, project_path=None):
    if not executable:
        return {"state": "BLOCKED", "error": "No After Effects host was discovered"}
    page = {"offset": offset, "limit": limit}
    plan = {"actions": [{"op": "projectInfo"}, {"op": "listEffects", **page}, {"op": "listFonts", **page}]}
    if project_path:
        plan["expectedProjectPath"] = str(project_path.resolve(strict=True))
    with tempfile.TemporaryDirectory(prefix="aae-host-catalog-") as directory:
        root = Path(directory).resolve()
        jsx, result = root / "discovery.jsx", root / "result.json"
        jsx.write_text(compile_jsx(plan, result), encoding="utf-8")
        report = dispatch(executable, jsx, result, timeout=45)
        catalogs = report.get("actions", [])
        discovery = {"state": "DISCOVERED" if report["ok"] else "BLOCKED", "catalogs": catalogs}
        if not report["ok"]:
            discovery["error"] = report.get("error")
        elif any(
            row.get("effects", row.get("fonts", {})).get("available") is False for row in catalogs
        ):
            discovery["state"] = "PARTIAL"

        if project_path and report["ok"]:
            queue_plan = {"expectedProjectPath": plan["expectedProjectPath"], "actions": [{"op": "inspectRenderQueue", **page}]}
            queue_jsx, queue_result = root / "render-queue.jsx", root / "render-queue.json"
            queue_jsx.write_text(compile_jsx(queue_plan, queue_result), encoding="utf-8")
            queue = dispatch(executable, queue_jsx, queue_result, timeout=45)
            if queue["ok"]:
                catalogs.extend(queue["actions"])
            else:
                discovery["state"] = "PARTIAL"
                discovery["queueError"] = queue.get("error")
        return discovery


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--premiere-secret-file", type=Path, help="Enable read-only Premiere bridge probes")
    parser.add_argument("--control-uri", default="ws://127.0.0.1:8766")
    parser.add_argument("--probe-after-effects", action="store_true", help="Run read-only catalog probes in the installed host")
    parser.add_argument("--ae-project-path", type=Path, help="Permit render queue inspection only for the exact active saved project")
    parser.add_argument("--offset", type=int, default=0)
    parser.add_argument("--limit", type=int, default=100)
    options = parser.parse_args()
    if not 0 <= options.offset <= 100000 or not 1 <= options.limit <= 500:
        parser.error("Catalog offset or limit is outside its allowed range")
    if options.ae_project_path and (not options.probe_after_effects or not options.ae_project_path.is_file()):
        parser.error("Render queue discovery requires an existing project and --probe-after-effects")

    installed = inventory_installed()
    probes = {"premiere": {"state": "NOT_REQUESTED"}, "after_effects": {"state": "NOT_REQUESTED"}}
    if options.premiere_secret_file:
        try:
            with options.premiere_secret_file.open("rb") as handle:
                secret = handle.read(513).decode("ascii").strip()
            if not secret or len(secret) > 512:
                raise ValueError("Invalid local secret")
        except (OSError, ValueError):
            probes["premiere"] = {"state": "BLOCKED", "error": "Could not read a local bridge secret"}
        else:
            probes["premiere"] = asyncio.run(premiere_catalogs(options.control_uri, secret))
    if options.probe_after_effects:
        probes["after_effects"] = ae_catalogs(installed["afterfx"]["path"], options.offset, options.limit, options.ae_project_path)

    print(json.dumps({"platform": platform.system(), "installed": installed, "nativeDiscovery": probes}, ensure_ascii=False, indent=2))
    return 2 if any(probe["state"] in ("PARTIAL", "BLOCKED") for probe in probes.values()) else 0


if __name__ == "__main__":
    raise SystemExit(main())
