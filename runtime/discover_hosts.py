#!/usr/bin/env python3
"""Inventory installed Adobe hosts and opt-in read-only native catalogs."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import platform
import stat
import subprocess
import tempfile
from pathlib import Path

from ae_rpc import compile_jsx, dispatch
from platform_support import app_bundle, find_adobe_tools, product_version
from rpc_client import call


HOSTS = ("premiere", "afterfx", "aerender", "media_encoder")
PREMIERE_CATALOGS = ("hostInfo", "capabilities", "listVideoEffects", "listAudioEffects", "listVideoTransitions")
ARTIFACT_TYPES = {".aex": "native_plugin", ".prm": "native_plugin", ".plugin": "native_plugin",
                  ".bundle": "native_bundle", ".ccx": "uxp_package", ".zxp": "cep_package",
                  ".jsx": "script", ".jsxbin": "script", ".ffx": "animation_preset", ".epr": "encode_preset"}


def _is_redirected(info):
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def artifact_catalog(roots):
    """List disk artifacts without loading third-party code or following links."""
    artifacts, errors, scanned = {}, [], set()
    for root in roots:
        if root in scanned:
            continue
        try:
            info = root.lstat()
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError as error:
            errors.append(str(error))
            continue
        if not stat.S_ISDIR(info.st_mode) or _is_redirected(info):
            continue
        scanned.add(root)
        for parent, folders, files in os.walk(root, onerror=lambda error: errors.append(str(error))):
            folders.sort()
            for name in (*folders, *sorted(files)):
                path = Path(parent) / name
                try:
                    info = path.lstat()
                except OSError as error:
                    errors.append(str(error))
                    if name in folders:
                        folders.remove(name)
                    continue
                if _is_redirected(info):
                    if name in folders:
                        folders.remove(name)
                    continue
                kind = ARTIFACT_TYPES.get(path.suffix.lower())
                if path.name.lower() == "manifest.xml" and path.parent.name.lower() == "csxs":
                    kind = "cep_manifest"
                if kind:
                    artifacts[str(path)] = kind
    return {"state": "PARTIAL" if errors else "DISCOVERED" if scanned else "NOT_AVAILABLE",
            "roots": sorted(map(str, scanned)), "errors": errors,
            "items": [{"path": path, "kind": kind, "hostAvailability": "NOT_TESTED"}
                      for path, kind in sorted(artifacts.items())]}


def installed_artifacts(products):
    system = platform.system()
    shared = []
    if system == "Windows":
        common = Path(os.environ.get("CommonProgramFiles", r"C:\Program Files\Common Files")) / "Adobe"
        appdata = os.environ.get("APPDATA")
        shared = [common / "Plug-Ins/CC", common / "CEP/extensions"]
        if appdata:
            adobe = Path(appdata) / "Adobe"
            shared += [adobe / "CEP/extensions", adobe / "UXP/Plugins/External"]
    elif system == "Darwin":
        for adobe in (Path("/Library/Application Support/Adobe"), Path.home() / "Library/Application Support/Adobe"):
            shared += [adobe / "Common/Plug-ins/7.0/MediaCore", adobe / "CEP/extensions", adobe / "UXP/Plugins/External"]
    report = {"shared": artifact_catalog(shared)}
    for host in ("premiere", "afterfx", "media_encoder"):
        report[host] = {}
        for entry in products[host]["installations"]:
            path = Path(entry["path"])
            bundle = app_bundle(path)
            base = bundle.parent if bundle else path.parent
            roots = [base / name for name in ("Plug-ins", "PlugIns", "Scripts", "Presets", "LocalizedPresets",
                                              "MediaIO/systempresets", "(Media Core PlugIns)")]
            if bundle:
                roots.extend(bundle / "Contents" / name for name in ("PlugIns", "Resources/Plug-ins", "Resources/Scripts",
                                                                    "Resources/MediaIO/systempresets"))
            report[host][str(path)] = artifact_catalog(roots)
    return report


def describe_installation(path):
    version = version_error = None
    if path:
        try:
            version = product_version(path)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            version_error = type(exc).__name__
    return {"path": path, "version": version, "versionError": version_error, "editingVerification": "NOT_RUN"}


def inventory_installed():
    products = {}
    for host in HOSTS:
        installations = [describe_installation(path) for path in find_adobe_tools(host)]
        products[host] = {
            "discovery": "FOUND" if installations else "NOT_AVAILABLE",
            **(installations[0] if installations else describe_installation(None)),
            "installations": installations,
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


def ae_catalogs(executable, offset, limit, project_path=None, all_pages=False):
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

        if all_pages and report["ok"]:
            for operation, key in (("listEffects", "effects"), ("listFonts", "fonts")):
                initial = next(row[key] for row in catalogs if row["op"] == operation)
                if not initial.get("available"):
                    continue
                for next_offset in range(limit, initial["total"], limit):
                    result_path = root / f"{operation}-{next_offset}.json"
                    script_path = result_path.with_suffix(".jsx")
                    next_plan = {**plan, "actions": [{"op": operation, "offset": next_offset, "limit": limit}]}
                    script_path.write_text(compile_jsx(next_plan, result_path), encoding="utf-8")
                    response = dispatch(executable, script_path, result_path, timeout=45)
                    if not response["ok"] or response["actions"][0][key].get("total") != initial["total"]:
                        discovery["state"] = "PARTIAL"
                        discovery.setdefault("pageErrors", {})[operation] = response.get("error") or "Catalog changed during paging"
                        break
                    catalogs.extend(response["actions"])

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
    parser.add_argument("--all-ae-pages", action="store_true", help="Read all available AE effect and font pages")
    parser.add_argument("--include-artifacts", action="store_true", help="Inventory installed plugin, extension, script and preset files")
    options = parser.parse_args()
    if not 0 <= options.offset <= 100000 or not 1 <= options.limit <= 500:
        parser.error("Catalog offset or limit is outside its allowed range")
    if options.ae_project_path and (not options.probe_after_effects or not options.ae_project_path.is_file()):
        parser.error("Render queue discovery requires an existing project and --probe-after-effects")
    if options.all_ae_pages and (not options.probe_after_effects or options.offset != 0):
        parser.error("Full AE catalog discovery requires --probe-after-effects and offset 0")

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
        probes["after_effects"] = ae_catalogs(installed["afterfx"]["path"], options.offset, options.limit,
                                            options.ae_project_path, options.all_ae_pages)

    payload = {"platform": platform.system(), "installed": installed, "nativeDiscovery": probes}
    if options.include_artifacts:
        payload["installedArtifacts"] = installed_artifacts(installed)
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 2 if any(probe["state"] in ("PARTIAL", "BLOCKED") for probe in probes.values()) else 0


if __name__ == "__main__":
    raise SystemExit(main())
