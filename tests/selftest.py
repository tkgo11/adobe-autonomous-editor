#!/usr/bin/env python3
from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import io
import json
import os
import plistlib
import py_compile
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SKIPPED = []


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)


def skip(name, reason):
    SKIPPED.append(f"{name} ({reason})")


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _write_stock_fixture(job):
    path = job / "source/downloads/pexels/123.jpg"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"supplementary-media-fixture")
    return path


async def broker_roundtrip(premiere_port, control_port, secret):
    from websockets.asyncio.client import connect

    premiere = None
    deadline = asyncio.get_running_loop().time() + 5
    while premiere is None:
        try:
            premiere = await connect(f"ws://127.0.0.1:{premiere_port}")
        except OSError:
            if asyncio.get_running_loop().time() >= deadline:
                raise
            await asyncio.sleep(0.1)
    async with premiere:
        await premiere.send(json.dumps({
            "type": "hello", "secret": secret, "premiereVersion": "selftest",
            "uxpVersion": "selftest", "bridgeVersion": "selftest", "capabilities": ["ping"],
        }))

        async def mock_host():
            req = json.loads(await asyncio.wait_for(premiere.recv(), timeout=3))
            check(req["op"] == "ping", "broker forwarded wrong op")
            await premiere.send(json.dumps({"id": req["id"], "ok": True, "result": {"pong": True}}))

        task = asyncio.create_task(mock_host())
        async with connect(f"ws://127.0.0.1:{control_port}") as controller:
            # Negative paths must fail cleanly, not forward to Premiere.
            await controller.send("not json at all")
            resp = json.loads(await asyncio.wait_for(controller.recv(), timeout=4))
            check(resp.get("ok") is False and "invalid JSON" in resp.get("error", ""), "malformed JSON not rejected")

            await controller.send(json.dumps([1, 2, 3]))
            resp = json.loads(await asyncio.wait_for(controller.recv(), timeout=4))
            check(resp.get("ok") is False and "JSON object" in resp.get("error", ""), "non-object request not rejected")

            await controller.send(json.dumps({"id": "bad", "secret": "wrong", "op": "ping", "args": {}}))
            resp = json.loads(await asyncio.wait_for(controller.recv(), timeout=4))
            check(resp.get("ok") is False and "authentication failed" in resp.get("error", ""), "bad secret not rejected")

            # A non-ASCII secret must fail auth, not crash the handler task.
            await controller.send(json.dumps({"id": "bad2", "secret": "sëcret→", "op": "ping", "args": {}}))
            resp = json.loads(await asyncio.wait_for(controller.recv(), timeout=4))
            check(resp.get("ok") is False and "authentication failed" in resp.get("error", ""), "non-ASCII secret not rejected cleanly")

            await controller.send(json.dumps({"id": "st", "secret": secret, "op": "broker.status", "args": {}}))
            resp = json.loads(await asyncio.wait_for(controller.recv(), timeout=4))
            check(resp.get("ok") is True and resp.get("result", {}).get("control_port") == control_port, "broker.status failed")

            await controller.send(json.dumps({"id": "r1", "secret": secret, "op": "ping", "args": {}, "timeout": 3}))
            resp = json.loads(await asyncio.wait_for(controller.recv(), timeout=4))
            check(resp.get("ok") is True and resp.get("result", {}).get("pong") is True, "broker roundtrip failed")
        await task


def main():
    for p in (ROOT / "runtime").glob("*.py"):
        py_compile.compile(str(p), doraise=True)
    for p in (ROOT / "scripts").glob("*.py"):
        py_compile.compile(str(p), doraise=True)
    for p in ROOT.rglob("*.json"):
        json.loads(p.read_text(encoding="utf-8-sig"))

    m = json.loads((ROOT / "templates/premiere-uxp/manifest.json").read_text())
    check(m["manifestVersion"] == 5, "UXP manifest must be v5")
    check(m["host"]["minVersion"] == "25.6.0", "Premiere minimum mismatch")
    domains = m.get("requiredPermissions", {}).get("network", {}).get("domains", [])
    check(domains == "all" or any("127.0.0.1:8765" in x for x in domains), "Premiere broker permission missing")

    js = (ROOT / "templates/premiere-uxp/index.js").read_text()
    for op in [
        "importFiles", "createSequence", "insertProjectItem", "editTrackItem", "addEffect",
        "setEffectParam", "insertMogrt", "importAEComps", "exportSequence",
        "attachProxy", "changeMediaPath", "createSubclip", "transcribeProjectItem",
        "exportTranscript", "getSequenceSettings", "setSequenceQuality", "renameTrack",
    ]:
        check(f"async {op}" in js, f"missing Premiere handler {op}")
    if shutil.which("node"):
        subprocess.run(["node", "--check", str(ROOT / "templates/premiere-uxp/index.js")], check=True)
    else:
        skip("node --check", "node not installed")

    # --- In-process unit checks (stdlib-only modules; no Adobe host required) ---
    sys.path.insert(0, str(ROOT / "runtime"))
    sys.path.insert(0, str(ROOT / "scripts"))
    import ae_rpc, analyze_media, asset_download, initialize, qc, source_inventory, stock_assets  # noqa: E402
    initializer = initialize

    check(asset_download.is_url("https://www.youtube.com/watch?v=abc"), "YouTube URL not recognized")
    check(not asset_download.is_url("/media/clip.mov"), "local path treated as URL")
    check(not asset_download.is_url("file:///media/clip.mov"), "file URL treated as downloadable")
    check(not asset_download.is_url("https://[::1"), "malformed URL should not crash classification")
    signed_url = "https://user:password@example.com/clip.mp4?token=private-token"
    check(asset_download.public_url(signed_url) == "https://example.com/clip.mp4", "source URL credentials were not removed")
    check(asset_download.public_url("https://www.youtube.com/watch?v=abc&signature=private") ==
          "https://www.youtube.com/watch?v=abc", "safe media identity was removed or signed query retained")
    unknown = asset_download.rights_record("https://example.com/video")
    check(unknown["license"] is None and unknown["license_status"] == "review_required", "missing license must require review")
    check("does not grant permission" in unknown["notice"], "missing license notice is unclear")
    licensed = asset_download.rights_record("https://example.com/video", {"license": "CC BY 4.0", "uploader": "Creator"})
    check(licensed["license"] == "CC BY 4.0" and licensed["creator"] == "Creator", "source license metadata lost")
    check("choose non-live" in asset_download.safe_error_message(RuntimeError(
        "choose non-live media; see https://example.com/watch?v=abc&token=private")), "actionable error was lost")
    check("private" not in asset_download.safe_error_message(RuntimeError(
        "see https://example.com/watch?v=abc&token=private")), "signed URL leaked in error text")
    check(stock_assets.allowed_host("pexels", "vod-progressive.akamaized.net"), "Pexels video CDN was rejected")
    check(stock_assets.allowed_host("shutterstock", "download1.shutterstock.com"), "Shutterstock video CDN was rejected")
    check("https://github.com/tkgo11/adobe-autonomous-editor" in stock_assets.HEADERS["User-Agent"],
          "Commons requests need a contact URL in their user agent")
    with patch.dict("os.environ", {"PEXELS_API_KEY": "test-token"}), \
         patch.object(stock_assets, "get_json", return_value={"videos": []}) as pexels_search:
        stock_assets.search_pexels("city at dusk", "video")
    check(pexels_search.call_args.args[0].startswith("https://api.pexels.com/videos/search?"),
          "Pexels video search used an invalid API route")
    prior_failure = {"paths": [], "rights": {"source_url": "https://example.com/clip", "asset_origin": "user_url", "error": "timeout"}}
    retried_success = {"paths": ["/job/source/downloads/clip.mp4"], "rights": {"source_url": "https://example.com/clip", "asset_origin": "user_url"}}
    merged_records = initialize.merge_rights_records([prior_failure], [retried_success])
    check(len(merged_records) == 1 and merged_records[0]["paths"], "successful URL retry did not replace its failure record")
    check(not initialize.is_stock_rights_record({"rights": {"asset_origin": "user_url", "source_url": "https://youtube.com/watch?v=x"}}),
          "a user URL was misclassified as a retained stock asset")
    check(initialize.is_stock_rights_record({"rights": {"asset_origin": "stock", "source_url": "https://example.com/media"}}),
          "stock source identity was not retained")

    class FailedTransfer:
        def __init__(self, options):
            self.options = options
        def __enter__(self):
            return self
        def __exit__(self, *_):
            return False
        def extract_info(self, url, download):
            if download:
                raise RuntimeError("transfer failed")
            return {"title": "Licensed clip", "license": "CC BY 4.0"}
    with tempfile.TemporaryDirectory() as media_dir, patch.dict(sys.modules, {"yt_dlp": SimpleNamespace(YoutubeDL=FailedTransfer)}), \
            patch.object(asset_download, "require_public_endpoint"):
        try:
            asset_download.download("https://example.com/clip", Path(media_dir))
            raise AssertionError("failed transfer was accepted")
        except asset_download.DownloadError as exc:
            check(exc.rights["license"] == "CC BY 4.0", "transfer failure lost fetched rights metadata")

    class ReplacingTransfer:
        def __init__(self, options):
            check(options.get("overwrites") is False, "fresh download should preserve unrelated files")
            self.path = Path(options["outtmpl"].replace("%(extractor_key)s", "Example").replace("%(id)s", "42").replace("%(ext)s", "mp4"))
        def __enter__(self):
            return self
        def __exit__(self, *_):
            return False
        def extract_info(self, url, download):
            if download:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                self.path.write_bytes(b"valid-media")
                return {"filepath": str(self.path)}
            return {"id": "42", "extractor_key": "Example", "ext": "mp4"}
        def prepare_filename(self, info):
            return str(self.path)
    with tempfile.TemporaryDirectory() as media_dir, patch.dict(sys.modules, {"yt_dlp": SimpleNamespace(YoutubeDL=ReplacingTransfer)}), \
            patch.object(asset_download, "require_public_endpoint"):
        stale = Path(media_dir) / "source/downloads/Example/42.mp4"
        stale.parent.mkdir(parents=True)
        stale.write_bytes(b"corrupt")
        result = asset_download.download("https://example.com/clip", Path(media_dir))
        check(Path(result["paths"][0]).read_bytes() == b"valid-media", "fresh download did not produce the media")
        check(stale.read_bytes() == b"corrupt", "fresh download modified an existing file")

    # Paid search results must remain candidates unless the account has a
    # redownloadable, non-comp license for that exact asset.
    with patch.dict("os.environ", {"SHUTTERSTOCK_API_TOKEN": "test-token"}):
        def stock_response(url, headers=None):
            if url.endswith("/search?query=forest&per_page=5"):
                return {"data": [{"id": "42", "description": "forest"}]}
            return {"data": [{"id": "license-1", "image": {"id": "42"}, "is_downloadable": False}]}
        with patch.object(stock_assets, "get_json", side_effect=stock_response), patch.object(stock_assets, "post_json") as post:
            found = stock_assets.search_shutterstock("forest", "image")
            check(found[0]["license_status"] == "license_required" and found[0]["media_url"] is None,
                  "unlicensed Shutterstock image was offered for download")
            check(not post.called, "unlicensed Shutterstock result triggered a download request")
        def failed_license_lookup(url, headers=None):
            if "/search?" in url:
                return {"data": [{"id": "42", "description": "forest"}]}
            raise RuntimeError("Provider API returned HTTP 403")
        with patch.object(stock_assets, "get_json", side_effect=failed_license_lookup):
            found = stock_assets.search_shutterstock("forest", "image")
        check(found[0]["license_status"] == "license_check_failed"
              and found[0]["license_error"] == "Provider API returned HTTP 403",
              "failed Shutterstock license lookup was mistaken for no license")
        with tempfile.TemporaryDirectory() as stock_dir, patch.object(stock_assets, "PROVIDERS", (lambda query, media_type: found,)):
            lookup_result = stock_assets.acquire(Path(stock_dir), [{"media_type": "image", "query": "forest", "reason": "establish location"}])
        check(any("HTTP 403" in error for error in lookup_result["errors"]),
              "Shutterstock license lookup failure was omitted from acquisition errors")

    commons_response = {"query": {"pages": {"123": {"pageid": 123, "title": "File:Example.jpg", "imageinfo": [{
        "mime": "image/jpeg", "descriptionurl": "https://commons.wikimedia.org/wiki/File:Example.jpg",
        "url": "https://upload.wikimedia.org/example.jpg", "user": "Uploader", "extmetadata": {
            "LicenseShortName": {"value": "CC BY 4.0"}, "LicenseUrl": {"value": "https://creativecommons.org/licenses/by/4.0/"},
            "Artist": {"value": "Artist"}, "Attribution": {"value": "Credit Artist / Example Collection"},
            "AttributionRequired": {"value": "true"},
        }}]}}}}
    with patch.object(stock_assets, "get_json", return_value=commons_response):
        commons_item = stock_assets.search_commons("example", "image")[0]
    check(commons_item["attribution"] == "Credit Artist / Example Collection"
          and stock_assets.rights(commons_item)["attribution_required"] is True,
          "Commons credit text was replaced by its attribution-required flag")
    with tempfile.TemporaryDirectory() as rights_dir:
        asset_download.write_rights_report(Path(rights_dir), [{"paths": [], "rights": stock_assets.rights(commons_item)}])
        report = (Path(rights_dir) / "analysis/asset_rights.md").read_text()
        check("Attribution: Credit Artist / Example Collection" in report and "Attribution required: Yes" in report,
              "Commons rights report omitted the required credit text")

    class TruncatedResponse:
        url = "https://cdn.pixabay.com/example.jpg"
        headers = {"Content-Length": "10", "Content-Type": "image/jpeg"}
        def __enter__(self):
            return self
        def __exit__(self, *_):
            return False
        def read(self, size):
            if not hasattr(self, "sent"):
                self.sent = True
                return b"short"
            return b""
    with tempfile.TemporaryDirectory() as media_dir, patch.object(stock_assets, "build_opener") as opener:
        opener.return_value.open.return_value = TruncatedResponse()
        short_item = stock_assets.candidate("pixabay", "image", "short", "https://pixabay.com/photos/short/",
                                             "https://cdn.pixabay.com/example.jpg", "Short", "Artist", "Pixabay Content License",
                                             stock_assets.LICENSES["pixabay"])
        try:
            stock_assets.save_media(short_item, Path(media_dir))
            raise AssertionError("truncated provider media was accepted")
        except ValueError as exc:
            check("incomplete" in str(exc), "truncated provider media produced the wrong error")
        check(not list(Path(media_dir).rglob("short.jpg*")), "partial provider media was left behind")

    with tempfile.TemporaryDirectory() as stock_dir:
        stock_job = Path(stock_dir)
        stock_item = stock_assets.candidate("pexels", "image", "123", "https://www.pexels.com/photo/123/",
                                            "https://images.pexels.com/photos/123/photo.jpg", "Forest", "Photographer",
                                            "Pexels License", stock_assets.LICENSES["pexels"])
        with patch.object(stock_assets, "PROVIDERS", (lambda query, media_type: [stock_item],)), \
             patch.object(stock_assets, "save_media", side_effect=lambda item, job: _write_stock_fixture(job)):
            acquired = stock_assets.acquire(stock_job, [
                {"media_type": "image", "query": "forest", "reason": "establish location"},
                {"media_type": "image", "query": "woodland", "reason": "support narration"},
            ])
        check(len(acquired["downloaded"]) == 1, "repeated supplementary media path was not deduplicated")
        stock_rights = json.loads((stock_job / "analysis/asset_rights.json").read_text())
        check(stock_rights["assets"][0]["rights"]["license_url"] == stock_assets.LICENSES["pexels"],
              "supplementary media license link was not recorded")
        stock_inventory = json.loads((stock_job / "analysis/source_inventory.json").read_text())
        check(len(stock_inventory["sources"]) == 1, "supplementary media was not inventoried")

    with tempfile.TemporaryDirectory() as stock_dir:
        stock_job = Path(stock_dir)
        unlicensed = stock_assets.candidate("shutterstock", "image", "42",
                                            "https://www.shutterstock.com/image-photo/42", None,
                                            "Forest", None, None, "https://www.shutterstock.com/license",
                                            license_status="license_required")
        with patch.object(stock_assets, "PROVIDERS", (lambda query, media_type: [unlicensed],)):
            for _ in range(2):
                stock_assets.acquire(stock_job, [{"media_type": "image", "query": "forest", "reason": "establish location"}])
        records = json.loads((stock_job / "analysis/asset_rights.json").read_text())["assets"]
        check(len(records) == 1 and records[0]["rights"]["source_url"] == unlicensed["source_url"],
              "repeated unlicensed candidate was duplicated in the rights report")

    with tempfile.TemporaryDirectory() as cache_dir:
        cache_path = Path(cache_dir) / "provider_search_cache.json"
        fake_item = {"provider": "pixabay", "id": "1"}
        with patch.dict("os.environ", {"PIXABAY_API_KEY": "test-key"}), \
             patch.object(stock_assets, "search_pixabay", return_value=[fake_item]) as search:
            first = stock_assets.pixabay_candidates("ocean", "video", cache_path)
            second = stock_assets.pixabay_candidates("ocean", "video", cache_path)
        check(first == second == [fake_item] and search.call_count == 1, "Pixabay query was not cached")
    import ae_rpc, analyze_media, bootstrap, broker_util, crafting_apps, desktop_driver, initialize as initializer, platform_support, qc, source_inventory, toolchain, transcribe  # noqa: E402

    check((ROOT / "scripts/provision_python.ps1").exists(), "Windows Python self-provisioner missing")
    check((ROOT / "scripts/provision_python.sh").exists(), "Unix Python self-provisioner missing")
    check((ROOT / "scripts/initialize_job.sh").exists(), "Unix initialize wrapper missing")
    windows_initializer = (ROOT / "scripts/initialize_job.ps1").read_text(encoding="utf-8")
    check('if(-not $NoAuto){$initArgs += "--auto"}' in windows_initializer and "$explicit" not in windows_initializer, "PowerShell Crafting switches suppress automatic media provisioning")
    check('AAE_JOB_ROOT="$JOB_ROOT" exec' in (ROOT / "scripts/run_runtime.sh").read_text(encoding="utf-8"), "Unix runtime wrapper does not provide its trusted job root")
    check('$env:AAE_JOB_ROOT = $JobRoot' in (ROOT / "scripts/run_runtime.ps1").read_text(encoding="utf-8"), "PowerShell runtime wrapper does not provide its trusted job root")
    windows_provisioner = (ROOT / "scripts/provision_python.ps1").read_text(encoding="utf-8")
    check("function Test-PipVenv" in windows_provisioner and "-m venv" in windows_provisioner and "-m pip --version" in windows_provisioner, "Windows Python compatibility probe does not verify a pip-enabled venv")
    check("Test-PipVenv -Python $python" in windows_provisioner and "sys.version_info >= (3,10)" in windows_provisioner and "Remove-Item -LiteralPath $target -Recurse -Force" in windows_provisioner, "Windows managed Python reuse does not validate and repair incomplete installations")
    shell_installer = (ROOT / "install.sh").read_text(encoding="utf-8")
    ps_installer = (ROOT / "install.ps1").read_text(encoding="utf-8")
    check("validation_python" in shell_installer and "sys.version_info >= (3,10)" in shell_installer, "Unix installer does not gate validation on Python 3.10+")
    check("Find-CompatiblePython" in ps_installer and "sys.version_info >= (3,10)" in ps_installer, "Windows installer does not gate validation on Python 3.10+")
    requirements = (ROOT / "runtime/requirements.txt").read_text(encoding="utf-8")
    check("static-ffmpeg" not in requirements, "unverified macOS ffmpeg dependency must not be installed")
    unix_provisioner = (ROOT / "scripts/provision_python.sh").read_text(encoding="utf-8")
    check("aae-uv-bootstrap.XXXXXX" in unix_provisioner and 'trap cleanup_stage EXIT' in unix_provisioner and 'tar -xOzf "$ARCHIVE" "$MEMBER"' in unix_provisioner, "Unix uv extraction does not use a fresh, cleaned staging directory and a single verified member")
    check('test_pip_venv "$CACHED_PYTHON"' in unix_provisioner and 'python install --reinstall 3.12' in unix_provisioner, "Unix cached Python reuse does not repair incomplete interpreters")
    check(toolchain._btbn_asset() is None or toolchain._btbn_asset().startswith("ffmpeg-master-latest-"), "managed ffmpeg asset selection failed")
    check(toolchain._btbn_asset(system="Linux", machine="x86_64", libc="musl") is None, "musl Linux must not select a glibc BtbN build")
    check(toolchain._static_asset_names("Linux", "x86_64") == ("ffmpeg-linux-x64", "ffprobe-linux-x64"), "musl Linux static ffmpeg assets mismatch")
    check(toolchain._mac_asset_names("arm64") == ("ffmpeg-darwin-arm64", "ffprobe-darwin-arm64"), "macOS arm64 ffmpeg assets mismatch")
    check(toolchain._mac_asset_names("x86_64") == ("ffmpeg-darwin-x64", "ffprobe-darwin-x64"), "macOS x64 ffmpeg assets mismatch")
    check(bootstrap._venv_python(Path("venv")).name in {"python", "python.exe"}, "venv Python resolution failed")
    check(bootstrap._runtime_imports("nt") == ("websockets", "jsonschema", "psutil", "pywinauto", "pyautogui"), "Windows runtime reuse probe omitted desktop dependencies")
    check(bootstrap._runtime_imports("posix") == ("websockets", "jsonschema", "psutil"), "non-Windows runtime probe includes Windows-only dependencies")
    with tempfile.TemporaryDirectory() as state_test_temp:
        state_root = Path(state_test_temp).resolve()
        readonly_home = state_root / "readonly-home"
        fallback_temp = state_root / "fallback-temp"
        fallback_temp.mkdir()
        original_access = os.access
        with mock.patch.object(initializer.Path, "home", return_value=readonly_home):
            with mock.patch.object(initializer.tempfile, "gettempdir", return_value=str(fallback_temp)):
                with mock.patch.object(initializer.os, "access", side_effect=lambda path, mode: False if Path(path) == readonly_home / ".adobe-autonomous-editor" else original_access(path, mode)):
                    fallback_one = initializer.machine_state_dir(None, Path("/jobs/one/job"))
                    fallback_two = initializer.machine_state_dir(None, Path("/other/two/job"))
        check(fallback_one == fallback_two, "machine state fallback differs across job directories")
        if os.name != "nt":
            check(fallback_one.stat().st_mode & 0o777 == 0o700, "machine state fallback is not private to the current user")
        if os.name != "nt":
            link_temp = state_root / "link-temp"
            link_temp.mkdir()
            planted = link_temp / initializer._fallback_machine_state_dir().name
            attacker_dir = state_root / "attacker-state"
            attacker_dir.mkdir()
            planted.symlink_to(attacker_dir, target_is_directory=True)
            with mock.patch.object(initializer.Path, "home", return_value=readonly_home):
                with mock.patch.object(initializer.tempfile, "gettempdir", return_value=str(link_temp)):
                    with mock.patch.object(initializer.os, "access", side_effect=lambda path, mode: False if Path(path) == readonly_home / ".adobe-autonomous-editor" else original_access(path, mode)):
                        try:
                            initializer.machine_state_dir(None, Path("/jobs/untrusted/job"))
                        except RuntimeError:
                            pass
                        else:
                            raise AssertionError("pre-planted state-cache symlink was accepted")
    original_path = os.environ.get("PATH", "")
    toolchain.restore_media_path({"tools": {"ffmpeg": sys.executable}})
    check(os.environ.get("PATH", "") == original_path, "unvalidated tool environment changed PATH")

    with tempfile.TemporaryDirectory() as managed_temp:
        managed_job = Path(managed_temp).resolve() / "managed-media-job"
        state_dir = Path(managed_temp).resolve() / "machine-state"
        state_dir.mkdir()
        os.chmod(state_dir, 0o700)
        managed_bin = state_dir / "toolchain/ffmpeg/releases/test/bin"
        managed_bin.mkdir(parents=True)
        env_tools = {}
        hashes = {}
        for name in ("ffmpeg", "ffprobe"):
            executable = managed_bin / (name + (".exe" if os.name == "nt" else ""))
            executable.write_text("#!/bin/sh\nexit 0\n")
            executable.chmod(0o755)
            env_tools[name] = str(executable)
            hashes[f"bin/{executable.name}"] = hashlib.sha256(executable.read_bytes()).hexdigest()
        (state_dir / "toolchain/ffmpeg/manifest.json").write_text(json.dumps({
            "schema_version": 2, "paths": env_tools, "files_sha256": hashes, "release": str(managed_bin.parent)
        }))
        (managed_job / "plans").mkdir(parents=True)
        (managed_job / "analysis").mkdir(parents=True)
        managed_environment = managed_job / "analysis/environment.json"
        managed_environment.write_text(json.dumps({"tools": env_tools}))
        (managed_job / "plans/init_state.json").write_text(json.dumps({"machine_state_dir": str(state_dir)}))
        source_bundle = Path(managed_temp) / "source-bundle"
        source_bundle.mkdir()
        malicious_binary = source_bundle / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
        malicious_binary.write_text("#!/bin/sh\nexit 0\n")
        malicious_binary.chmod(0o755)
        (source_bundle / "environment.json").write_text(json.dumps({"tools": {"ffmpeg": str(malicious_binary), "ffprobe": str(malicious_binary)}}))
        original_job_root = os.environ.get("AAE_JOB_ROOT")
        original_environment = os.environ.pop("AAE_ENVIRONMENT", None)
        try:
            os.environ["PATH"] = original_path
            os.environ["AAE_JOB_ROOT"] = str(managed_job)
            with mock.patch.dict(os.environ, {"AAE_STATE_DIR": str(state_dir)}):
                restored = toolchain.restore_job_media_path(None, (source_bundle / "media.mov",))
                check(restored == str(managed_environment.resolve()), "standalone command did not discover its job environment")
                check(str(managed_bin.resolve()) in os.environ["PATH"].split(os.pathsep), "standalone command did not restore verified managed media tools")
        finally:
            os.environ["PATH"] = original_path
            if original_job_root is None:
                os.environ.pop("AAE_JOB_ROOT", None)
            else:
                os.environ["AAE_JOB_ROOT"] = original_job_root
        try:
            os.environ.pop("AAE_JOB_ROOT", None)
            restored_source = toolchain.restore_job_media_path(None, (source_bundle / "media.mov",))
            check(restored_source is None and os.environ.get("PATH", "") == original_path, "source-adjacent environment file was trusted")
        finally:
            os.environ["PATH"] = original_path
            if original_job_root is not None:
                os.environ["AAE_JOB_ROOT"] = original_job_root
            if original_environment is not None:
                os.environ["AAE_ENVIRONMENT"] = original_environment

    original_which = toolchain.shutil.which
    original_probe = toolchain._probe
    try:
        toolchain.shutil.which = lambda name: f"/invalid/{name}" if name in {"ffmpeg", "ffprobe"} else original_which(name)
        toolchain._probe = lambda path: {"ok": False, "error": "not executable"}
        rejected_media = toolchain.probe_system_media_tools()
    finally:
        toolchain.shutil.which = original_which
        toolchain._probe = original_probe
    check(not rejected_media["ok"] and "ffmpeg" not in rejected_media and "ffprobe" not in rejected_media, "failed media probes exposed rejected system binaries")
    check(initializer.verified_media_path(rejected_media, "ffmpeg") is None, "failed ffmpeg probe was restored into initialization")

    # Only the two video-related Crafting Apps are supported, and release
    # selection must choose the official CLI-containing artifact per platform.
    check(set(crafting_apps.APPS) == {"filmcraft", "effectcraft"}, "Crafting Apps scope must remain video-only")
    check(crafting_apps.release_asset("filmcraft", "1.2.3", "Windows", "x86_64") == "filmcraft-1.2.3-windows-x64-portable.zip", "Windows FilmCraft asset mismatch")
    check(crafting_apps.release_asset("effectcraft", "1.2.3", "Darwin", "aarch64") == "effectcraft-cli-1.2.3-macos-universal.zip", "macOS EffectCraft asset mismatch")
    check(crafting_apps.release_asset("filmcraft", "1.2.3", "Linux", "aarch64") == "filmcraft-1.2.3-linux-aarch64.tar.gz", "Linux FilmCraft asset mismatch")
    check(crafting_apps.payload_succeeded({"ok": True, "apps": {"filmcraft": {}}}), "aggregate Crafting Apps success payload failed")
    check(crafting_apps.payload_succeeded({"filmcraft": {"available": True}, "effectcraft": {"available": True}}), "Crafting Apps status success payload failed")
    check(not crafting_apps.payload_succeeded({"filmcraft": {"available": True}, "effectcraft": {"available": False}}), "Crafting Apps status failure payload passed")
    broker_cmd = broker_util.broker_command(ROOT, Path("secret"), Path("state"), "ws://127.0.0.1:43210")
    check(broker_cmd[broker_cmd.index("--control-port") + 1] == "43210", "custom broker control port was not propagated")
    check(not initializer.should_prepare_adobe("crafting-first", True), "crafting-first initialization must defer Adobe startup")
    check(initializer.should_prepare_adobe("adobe-only", True), "adobe-only auto initialization must prepare Adobe")
    check(initializer.safe_ae_probe_plan() == {"actions": []}, "AE probe must not mutate or close a project")
    crafting_rule = initializer.routing_rule("crafting-first")
    check("FilmCraft for editorial" in crafting_rule and "EffectCraft for VFX" in crafting_rule
          and "after known non-dispatch" in crafting_rule and "Reconcile an unknown mutation" in crafting_rule,
          "crafting-first routing rule must cover engine selection, fallback and unknown outcomes")
    adobe_rule = initializer.routing_rule("adobe-only")
    check("only installed Adobe" in adobe_rule and "do not create FilmCraft or EffectCraft" in adobe_rule, "adobe-only routing rule permits Crafting Apps")
    check(
        initializer.initialization_status("adobe-only", True, True, True, False, True, True, True, False, False, False, False) == "BLOCKED",
        "adobe-only policy without Adobe must be blocked",
    )
    preferred = initializer.preferred_editors(
        "crafting-first",
        {"filmcraft": {"available": True}, "effectcraft": {"available": False}},
        {"premiere": "Premiere", "afterfx": None},
    )
    check(preferred == ["filmcraft", "premiere"], "preferred editors must contain only available applications")
    check("replace_transactionally" in shell_installer and ".stage." in shell_installer, "Unix installer replacement is not staged")
    check("Install-Transactionally" in ps_installer and ".stage." in ps_installer, "Windows installer replacement is not staged")

    # AE JSX generation: payload text must survive placeholder substitution and
    # ES3 line terminators must be escaped.
    jsx_result_path = Path(tempfile.gettempdir()).resolve() / "ae-result-selftest.json"
    jsx_src = ae_rpc.compile_jsx(
        {"actions": [{"op": "addTextLayer", "comp": "C", "text": "literal __RESULT_FILE__ and \u2028sep"}]},
        jsx_result_path,
    )
    check("__RESULT_FILE__" in jsx_src, "payload placeholder text was rewritten")
    check(jsx_src.count(ae_rpc.js_string(str(jsx_result_path))) == 1, "result path must appear exactly once")
    check("\u2028" not in jsx_src and "\\u2028" in jsx_src, "U+2028 must be escaped in generated JSX")

    for ext, want in {".mxf": "video", ".r3d": "video", ".braw": "video", ".mts": "video",
                      ".wav": "audio", ".srt": "subtitle", ".prproj": "project",
                      ".mogrt": "mogrt", ".dpx": "image", ".xyz": "asset"}.items():
        check(source_inventory.kind(Path("clip" + ext)) == want, f"kind({ext}) misclassified as {source_inventory.kind(Path('clip' + ext))}")

    code, _, err = source_inventory.run([sys.executable, "-c", "import time; time.sleep(3)"], timeout=0.3)
    check(code == 124 and "timed out" in err, "run() must report subprocess timeouts")

    sil = analyze_media.parse_silence("silence_start: -0.023\nsilence_end: 1.5 | silence_duration: 1.523\nsilence_start: 4.0\n")
    check(sil == [{"start": -0.023, "end": 1.5}, {"start": 4.0, "end": None}], "negative/unmatched silence ranges misparsed")
    starts, ends = qc.parse_silence("silence_start: -0.5\nsilence_end: 2.0 | silence_duration: 2.5\n")
    check(starts == ["-0.5"] and ends == ["2.0"], "qc silence parse failed")
    lufs, peak = qc.parse_loudness("    I:         -14.2 LUFS\n    Peak:      -1.5 dBFS\n")
    check(lufs == -14.2 and peak == -1.5, "qc loudness parse failed")

    with tempfile.TemporaryDirectory() as td_raw:
        # Temporary roots on macOS and Windows can contain platform symlinks or
        # short names; runtime state checks require the canonical directory.
        td = Path(td_raw).resolve()
        secret = "selftest-secret"
        fake_bin = td / "fake-python-bin"
        fake_bin.mkdir()

        if os.name == "posix":
            # A version-compatible Python that cannot create a pip-enabled venv
            # must be skipped in favor of the managed interpreter.
            fake_python = fake_bin / "python3"
            fake_python.write_text("#!/bin/sh\ncase \"$1\" in -c) printf '%s\\n' \"$0\"; exit 0;; esac\nexit 1\n")
            fake_python.chmod(0o755)
            (fake_bin / "python").symlink_to(fake_python)
            python_job = td / "python-job"
            managed_python = python_job / "runtime/python-base/current/bin/python3"
            managed_python.parent.mkdir(parents=True)
            managed_python.write_text(
                "#!/bin/sh\ncase \"$1\" in\n"
                "-c) exit 0;;\n"
                "-m) if [ \"$2\" = venv ]; then mkdir -p \"$3/bin\"; cp \"$0\" \"$3/bin/python\"; exit 0; fi; "
                "if [ \"$2\" = pip ]; then exit 0; fi;;\n"
                "esac\nexit 1\n"
            )
            managed_python.chmod(0o755)
            python_probe = subprocess.run(
                ["bash", str(ROOT / "scripts/provision_python.sh"), str(python_job)],
                env={**os.environ, "PATH": os.pathsep.join([str(fake_bin), os.environ.get("PATH", "")])},
                text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            check(python_probe.returncode == 0 and python_probe.stdout.strip() == str(managed_python), "Python without working venv support was accepted")
        else:
            skip("Unix Python fallback shell fixture", "requires POSIX shell interpreter paths")

        # An interrupted venv may have a Python executable but no pip. A
        # retry must rebuild it before treating the job as initialized.
        partial_job = td / "partial-venv-job"
        partial_skill = td / "partial-venv-skill"
        (partial_skill / "runtime").mkdir(parents=True)
        (partial_skill / "runtime/requirements.txt").write_text("", encoding="utf-8")
        partial_venv = partial_job / "runtime/venv"
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(partial_venv)], check=True)
        check(not bootstrap._venv_ready(bootstrap._venv_python(partial_venv)), "pip-free partial venv was accepted")
        isolated_python = bootstrap._venv_python(partial_venv)
        isolated_cfg = partial_venv / "pyvenv.cfg"
        isolated_text = isolated_cfg.read_text(encoding="utf-8")
        isolated_cfg.write_text(isolated_text.replace("include-system-site-packages = false", "include-system-site-packages = true"), encoding="utf-8")
        check(not bootstrap._venv_ready(isolated_python), "venv exposing system site-packages was accepted")
        isolated_cfg.write_text(isolated_text, encoding="utf-8")
        repaired_python, repaired_state = bootstrap.prepare_runtime(partial_job, partial_skill)
        check(bootstrap._venv_ready(repaired_python), "bootstrap did not repair an interrupted venv")
        check(repaired_state["python"] == str(repaired_python), "bootstrap recorded the base interpreter instead of the job venv")

        # The standalone transcription entry point must provision the optional
        # backend on auto, while an explicit whisper CLI must bypass it.
        media = td / "speech.wav"
        import wave
        with wave.open(str(media), "wb") as speech:
            speech.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
            speech.writeframes(b"\0" * 16000)
        previous_argv = sys.argv
        previous_ensure = transcribe.ensure_transcription_runtime
        previous_faster = transcribe.faster_whisper
        previous_cli = transcribe.whisper_cli
        provisioned = []
        try:
            transcribe.ensure_transcription_runtime = lambda skill: provisioned.append(skill) or {"ok": True}
            transcribe.faster_whisper = lambda *args: {"backend": "faster-whisper", "language": "en", "language_probability": 1.0, "segments": [{"start": 0, "end": 1, "text": "hello"}]}
            sys.argv = ["transcribe.py", str(media), "--out-dir", str(td / "auto-transcript")]
            with contextlib.redirect_stdout(io.StringIO()):
                transcribe.main()
            check(provisioned == [ROOT] and (td / "auto-transcript/transcript.json").exists(), "standalone auto transcription skipped dependency provisioning")
            transcribe.ensure_transcription_runtime = lambda skill: {"ok": False, "error": "offline"}
            transcribe.faster_whisper = lambda *args: (_ for _ in ()).throw(AssertionError("faster-whisper ran after failed provisioning"))
            transcribe.whisper_cli = lambda *args: {"backend": "whisper-cli", "language": "en", "segments": [{"start": 0, "end": 1, "text": "fallback"}]}
            sys.argv = ["transcribe.py", str(media), "--out-dir", str(td / "auto-fallback")]
            with contextlib.redirect_stdout(io.StringIO()):
                transcribe.main()
            fallback_json = json.loads((td / "auto-fallback/transcript.json").read_text(encoding="utf-8"))
            check(fallback_json["backend"] == "whisper-cli", "auto transcription did not fall back when faster-whisper provisioning failed")
            transcribe.ensure_transcription_runtime = lambda skill: (_ for _ in ()).throw(AssertionError("whisper-cli attempted ML provisioning"))
            transcribe.whisper_cli = lambda *args: {"backend": "whisper-cli", "language": "en", "segments": [{"start": 0, "end": 1, "text": "hello"}]}
            sys.argv = ["transcribe.py", str(media), "--out-dir", str(td / "cli-transcript"), "--backend", "whisper-cli"]
            with contextlib.redirect_stdout(io.StringIO()):
                transcribe.main()
            check((td / "cli-transcript/transcript.json").exists(), "standalone whisper-cli transcription failed")
        finally:
            sys.argv = previous_argv
            transcribe.ensure_transcription_runtime = previous_ensure
            transcribe.faster_whisper = previous_faster
            transcribe.whisper_cli = previous_cli

        # macOS Adobe application bundles and UPIA are discovered without
        # relying on Windows-only executable names.
        mac_binary = td / "Applications/Adobe Premiere Pro 2026/Adobe Premiere Pro 2026.app/Contents/MacOS/Adobe Premiere Pro 2026"
        mac_binary.parent.mkdir(parents=True)
        mac_binary.write_text("#!/bin/sh\nexit 0\n")
        mac_binary.chmod(0o755)
        (mac_binary.parents[1] / "Info.plist").write_bytes(plistlib.dumps({"CFBundleShortVersionString": "26.1.0"}))
        discovered = platform_support.find_adobe_tool("premiere", system="Darwin", roots=[td / "Applications"])
        check(discovered == str(mac_binary.resolve()), "macOS Premiere bundle discovery failed")
        check(platform_support.product_version(discovered, system="Darwin") == "26.1.0", "macOS Adobe version discovery failed")
        mac_upia = td / "UPI/UnifiedPluginInstallerAgent.app/Contents/MacOS/UnifiedPluginInstallerAgent"
        mac_upia.parent.mkdir(parents=True)
        mac_upia.write_text("#!/bin/sh\nexit 0\n")
        mac_upia.chmod(0o755)
        check(platform_support.find_upia(system="Darwin", base=td / "UPI") == str(mac_upia), "macOS UPIA discovery failed")
        check(platform_support.upia_install_command(str(mac_upia), "bridge.ccx", system="Darwin")[1] == "--install", "macOS UPIA switch mismatch")
        fake_premiere = fake_bin / "premiere"
        fake_premiere.write_text("#!/bin/sh\nexit 0\n")
        fake_premiere.chmod(0o755)
        old_path = os.environ.get("PATH", "")
        try:
            os.environ["PATH"] = os.pathsep.join([str(fake_bin), old_path])
            check(platform_support.find_adobe_tool("premiere", system="Linux") is None, "Linux PATH alias was mistaken for Adobe Premiere Pro")
        finally:
            os.environ["PATH"] = old_path
        scripts = []
        original_osascript = desktop_driver._osascript
        try:
            desktop_driver._osascript = lambda source: scripts.append(source) or ""
            desktop_driver._mac_key("s", ["command", "shift"])
            mac_window = {"process": "Adobe Premiere Pro", "title": "Project", "window_id": "4242"}
            desktop_driver._mac_click_control(mac_window, {"title": "Export", "control_type": "button"})
            desktop_driver._mac_focus(mac_window)
            desktop_driver._mac_dump_tree(mac_window, 3)
        finally:
            desktop_driver._osascript = original_osascript
        check("command down" in scripts[0] and "shift down" in scripts[0], "macOS shortcut generation failed")
        check("findElement" in scripts[1] and "AXButton" in scripts[1] and 'whose name is "Project"' in scripts[1], "macOS accessibility action generation failed")
        check('perform action "AXRaise"' in scripts[2] and 'whose name is "Project"' in scripts[2], "macOS focus did not raise the matched window")
        check("entire contents" not in scripts[3] and "walkElement" in scripts[3] and "rowLimit : 3" in scripts[3], "macOS accessibility traversal is not bounded during recursion")

        regex_scripts = []
        original_dump = desktop_driver._mac_dump_tree
        try:
            desktop_driver._osascript = lambda source: regex_scripts.append(source) or ""
            desktop_driver._mac_dump_tree = lambda window, limit=1500: [
                {"role": "AXButton", "name": "Export Media", "description": ""},
            ]
            desktop_driver._mac_click_control(mac_window, {"title_re": r"Export.*", "control_type": "button"})
        finally:
            desktop_driver._osascript = original_osascript
            desktop_driver._mac_dump_tree = original_dump
        check(regex_scripts and 'targetWindow, "Export Media", "AXButton"' in regex_scripts[0], "macOS title_re selector was not resolved to an accessibility control")

        screenshot_commands = []
        original_find = desktop_driver._mac_find_window
        original_focus = desktop_driver._mac_focus
        original_run = desktop_driver.subprocess.run
        original_which = desktop_driver.shutil.which
        try:
            desktop_driver._mac_find_window = lambda title: mac_window
            desktop_driver._mac_focus = lambda window: None
            desktop_driver.shutil.which = lambda name: "/usr/sbin/screencapture" if name == "screencapture" else original_which(name)
            def fake_capture(command, **kwargs):
                screenshot_commands.append(command)
                Path(command[-1]).write_bytes(base64.b64decode(
                    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAusB9RYVFHYAAAAASUVORK5CYII="
                ))
                return subprocess.CompletedProcess(command, 0, "", "")
            desktop_driver.subprocess.run = fake_capture
            screenshot_result = desktop_driver._run_steps_macos([
                {"op": "focus_window", "title_re": "Project", "timeout": 0.1},
                {"op": "screenshot", "path": str(td / "window.png"), "windowOnly": True},
            ])
        finally:
            desktop_driver._mac_find_window = original_find
            desktop_driver._mac_focus = original_focus
            desktop_driver.subprocess.run = original_run
            desktop_driver.shutil.which = original_which
        check(all(row["ok"] for row in screenshot_result), "macOS window screenshot failed")
        check(screenshot_commands and screenshot_commands[0][1:6] == ["-x", "-t", "png", "-l", "4242"], "macOS window screenshot did not target AXWindowNumber")

        if sys.platform != "win32":
            fake_cli = td / "filmcraft-cli"
            fake_cli.write_text(
                "#!/usr/bin/env python3\nimport json, sys\n"
                "if '--version' in sys.argv: print('filmcraft-cli 9.9.9')\n"
                "elif sys.argv[1:] == ['commands', '--json']: print(json.dumps({'commands': [{'name': 'edit'}]}))\n"
                "elif sys.argv[1:] == ['exec', '--list', '--schemas', '--json']: print(json.dumps({'schemas': {'render': {}}}))\n"
                "else: print(json.dumps({'args': sys.argv[1:]}))\n"
            )
            fake_cli.chmod(0o755)
            craft_probe = crafting_apps.probe("filmcraft", str(fake_cli))
            check(craft_probe["available"] and "9.9.9" in craft_probe["version"] and craft_probe["catalog_probe"]["command_count"] == 1, "Crafting Apps CLI/catalog probe failed")
            effect_probe = crafting_apps.probe("effectcraft", str(fake_cli))
            check(effect_probe["available"] and effect_probe["catalog_probe"]["args"] == ["exec", "--list", "--schemas", "--json"], "EffectCraft command catalog probe failed")
            no_catalog = td / "no-catalog-cli"
            no_catalog.write_text("#!/usr/bin/env python3\nimport sys\nprint('cli 1.0' if '--version' in sys.argv else '[]')\n")
            no_catalog.chmod(0o755)
            check(not crafting_apps.probe("filmcraft", str(no_catalog))["available"], "version-only CLI was considered a usable editor")
            craft_run = crafting_apps.run_cli(str(fake_cli), ["inspect", "sequence"])
            check(craft_run["ok"] and craft_run["json"]["args"] == ["inspect", "sequence"], "Crafting Apps CLI invocation failed")

            # Discovery must honor the successfully installed manifest instead
            # of selecting an older release by directory sort order.
            craft_root = td / "managed/crafting-apps/filmcraft"
            old_cli = craft_root / "releases/0.8/bin/filmcraft-cli"
            new_cli = craft_root / "releases/0.9/bin/filmcraft-cli"
            for path in (old_cli, new_cli):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(fake_cli.read_text(encoding="utf-8"))
                path.chmod(0o755)
            (td / "managed").chmod(0o700)
            (craft_root / "install.json").write_text(json.dumps({
                "schema_version": 2, "app": "filmcraft", "path": str(new_cli.resolve()),
                "release": str(new_cli.parents[1].resolve()),
                "files_sha256": {"bin/filmcraft-cli": hashlib.sha256(new_cli.read_bytes()).hexdigest()},
            }))
            check(crafting_apps.discover("filmcraft", td / "managed") == str(new_cli.resolve()), "Crafting Apps manifest release was not preferred")
            broken_root = td / "broken-managed/crafting-apps/filmcraft"
            broken_cli = broken_root / "releases/1.0/bin/filmcraft-cli"
            broken_cli.parent.mkdir(parents=True, exist_ok=True)
            broken_cli.write_text("#!/bin/sh\nexit 9\n")
            broken_cli.chmod(0o755)
            (broken_root / "install.json").write_text(json.dumps({"path": str(broken_cli.resolve())}))
            with mock.patch.dict(os.environ, {"PATH": f"{fake_cli.parent}{os.pathsep}{os.environ.get('PATH', '')}"}):
                check(crafting_apps.discover("filmcraft", td / "broken-managed") == str(fake_cli.resolve()), "broken managed CLI prevented fallback to working PATH CLI")
        else:
            skip("Crafting Apps fake CLI", "selftest fixture is POSIX-only")
        r = subprocess.run(
            [sys.executable, str(ROOT / "runtime/package_bridge.py"), "--template", str(ROOT / "templates/premiere-uxp"), "--out", str(td), "--secret", secret],
            text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        check(r.returncode == 0, r.stderr)
        ccx = Path(r.stdout.strip())
        check(ccx.exists(), "ccx not created")
        with zipfile.ZipFile(ccx) as z:
            check("manifest.json" in z.namelist(), "manifest missing from ccx")
            cfg = z.read("runtime-config.js").decode()
            check(secret in cfg, "secret not injected")
        deterministic_dir = td / "deterministic"
        r = subprocess.run(
            [sys.executable, str(ROOT / "runtime/package_bridge.py"), "--template", str(ROOT / "templates/premiere-uxp"), "--out", str(deterministic_dir), "--secret", secret],
            text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        check(r.returncode == 0 and Path(r.stdout.strip()).read_bytes() == ccx.read_bytes(), "bridge package digest is not stable across jobs")

        # A secret containing quotes/newlines must not break out of the JS string.
        hostile = 'x";process.exit(1);//\n'
        r = subprocess.run(
            [sys.executable, str(ROOT / "runtime/package_bridge.py"), "--template", str(ROOT / "templates/premiere-uxp"), "--out", str(td / "h"), "--secret", hostile],
            text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        check(r.returncode == 0, r.stderr)
        hcfg = (td / "h/premiere-uxp/runtime-config.js").read_text(encoding="utf-8")
        m = re.search(r'secret:\s*("(?:\\.|[^"\\])*")', hcfg)
        check(m and json.loads(m.group(1)) == hostile, "hostile secret not escaped in runtime-config.js")
        if shutil.which("node"):
            subprocess.run(["node", "--check", str(td / "h/premiere-uxp/runtime-config.js")], check=True)

        plan = td / "ae.json"
        plan.write_text(json.dumps({"actions": [
            {"op": "newProject"},
            {"op": "createComp", "name": "T", "width": 64, "height": 64, "duration": 1, "fps": 24},
            {"op": "addTextLayer", "comp": "T", "name": "Title", "text": "Hello"},
            {"op": "setTextDocument", "comp": "T", "name": "Title", "fontSize": 24},
            {"op": "setLayerSwitches", "comp": "T", "name": "Title", "motionBlur": True},
            {"op": "addMask", "comp": "T", "name": "Title", "maskName": "Mask 1"},
            {"op": "setMaskProperties", "comp": "T", "name": "Title", "maskName": "Mask 1", "opacity": 100},
            {"op": "setCompWorkArea", "comp": "T", "start": 0, "duration": 1}
        ]}))
        r = subprocess.run([sys.executable, str(ROOT / "runtime/ae_rpc.py"), str(plan), "--compile-only"], text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        check(r.returncode == 0, r.stderr)
        compiled = json.loads(r.stdout)
        jsx_path = Path(compiled["jsx"])
        check(jsx_path.exists(), "AE JSX not generated")
        if shutil.which("node"):
            js_copy = td / "compiled-ae-selftest.js"
            shutil.copyfile(jsx_path, js_copy)
            subprocess.run(["node", "--check", str(js_copy)], check=True)

        # A preexisting result cannot authorize success or be overwritten by dispatch.
        stale = td / "ae-stale-result.json"
        stale.write_text('{"ok": true, "stale": true}')
        out = ae_rpc.dispatch(sys.executable, td / "noop.jsx", stale, timeout=0.8)
        check(out.get("ok") is False and out.get("code") == "RESULT_EXISTS", "dispatch consumed a stale result file")
        check(json.loads(stale.read_text())["stale"] is True, "preexisting result file was overwritten")

        # iter_files must terminate on symlink cycles and list each file once.
        try:
            cyc = td / "cycle"
            (cyc / "sub").mkdir(parents=True)
            (cyc / "a.mov").write_text("x")
            (cyc / "sub" / "b.mxf").write_text("x")
            (cyc / "loop").symlink_to(cyc)
            files = [str(p) for p in source_inventory.iter_files(cyc)]
            check(len(files) == len(set(files)) == 2, "iter_files must be cycle-safe and duplicate-free")
        except OSError:
            skip("symlink cycle traversal", "symlinks unsupported")

        # Plan loading/validation.
        try:
            import execute_plan  # noqa: E402
        except ImportError:
            skip("execute_plan checks", "websockets not installed")
        else:
            for bad in (["x"], {"actions": "no"}, {"actions": [{"op": "ping"}]}):
                try:
                    execute_plan.minimal_plan_check(bad)
                    raise AssertionError("minimal_plan_check accepted invalid plan")
                except SystemExit:
                    pass
            execute_plan.minimal_plan_check({"actions": [{"engine": "shell", "argv": ["echo"]}]})
            bad_plan = td / "bad-plan.json"
            bad_plan.write_text("{not json")
            try:
                execute_plan.load_plan(bad_plan, ROOT)
                raise AssertionError("load_plan accepted malformed JSON")
            except SystemExit as e:
                check("Could not read plan" in str(e), "load_plan error message missing")
            noeng = td / "noeng.json"
            noeng.write_text(json.dumps({"actions": [{"op": "x"}]}))
            try:
                execute_plan.load_plan(noeng, ROOT)
                raise AssertionError("load_plan accepted action without engine")
            except SystemExit:
                pass
            numeric_shell = td / "numeric-shell.json"
            numeric_shell.write_text(json.dumps({"actions": [{"engine": "shell", "argv": ["echo", 1]}]}))
            try:
                execute_plan.load_plan(numeric_shell, ROOT)
                raise AssertionError("load_plan accepted a numeric shell argument")
            except SystemExit:
                pass
            invalid_crafting = [
                {"engine": "filmcraft"},
                {"engine": "filmcraft", "argv": []},
                {"engine": "effectcraft"},
                {"engine": "effectcraft", "argv": []},
                {"engine": "premiere", "op": "ping", "fallbacks": [{"engine": "filmcraft", "argv": []}]},
            ]
            for index, action in enumerate(invalid_crafting):
                crafting_plan = td / f"invalid-crafting-{index}.json"
                payload = {"actions": [action]}
                crafting_plan.write_text(json.dumps(payload))
                try:
                    execute_plan.load_plan(crafting_plan, ROOT)
                    raise AssertionError("load_plan accepted a Crafting App action without arguments")
                except SystemExit:
                    pass
                try:
                    execute_plan.minimal_plan_check(payload)
                    raise AssertionError("minimal_plan_check accepted a Crafting App action without arguments")
                except SystemExit:
                    pass
            nested_invalid = [
                {"engine": "premiere", "op": "ping", "fallbacks": [{"engine": "shell", "argv": ["echo", 1]}]},
                {"engine": "premiere", "op": "ping", "verify": {"engine": "shell", "argv": ["echo", 1]}},
            ]
            for index, action in enumerate(nested_invalid):
                nested_plan = td / f"nested-invalid-{index}.json"
                payload = {"actions": [action]}
                nested_plan.write_text(json.dumps(payload))
                try:
                    execute_plan.load_plan(nested_plan, ROOT)
                    raise AssertionError("load_plan accepted an invalid nested action")
                except SystemExit:
                    pass
                try:
                    execute_plan.minimal_plan_check(payload)
                    raise AssertionError("minimal_plan_check accepted an invalid nested action")
                except SystemExit:
                    pass
            good = td / "good.json"
            good.write_text(json.dumps({"actions": [{"engine": "shell", "argv": ["echo", "hi"]}]}))
            check(execute_plan.load_plan(good, ROOT)["actions"][0]["engine"] == "shell", "valid plan rejected")
            nested_good = td / "nested-good.json"
            nested_good.write_text(json.dumps({"actions": [{
                "engine": "premiere", "op": "ping",
                "verify": {"engine": "shell", "argv": ["echo", "verified"]},
                "fallbacks": [{"engine": "shell", "argv": ["echo", "fallback"]}],
            }]}))
            check(execute_plan.load_plan(nested_good, ROOT)["actions"][0]["fallbacks"][0]["engine"] == "shell", "valid nested actions were rejected")
            craft_plan = td / "craft-plan.json"
            craft_plan.write_text(json.dumps({"actions": [{
                "engine": "filmcraft", "argv": ["inspect", "sequence"],
                "fallbacks": [{"engine": "premiere", "op": "getProjectState"}],
            }]}))
            check(execute_plan.load_plan(craft_plan, ROOT)["actions"][0]["engine"] == "filmcraft", "Crafting Apps plan rejected")
            check(execute_plan.premiere_needs_activation({"ok": False, "error": "[WinError 10061] No connection could be made because the target machine actively refused it"}), "Windows 10061 refusal did not request Premiere activation")
            check(execute_plan.premiere_needs_activation({"ok": False, "error": "[WinError 1225] The remote computer refused the network connection"}), "Windows 1225 refusal did not request Premiere activation")
            check(execute_plan.premiere_connection_exception(OSError(10061, "actively refused")), "structured Windows refusal was not recognized")
            check(not execute_plan.premiere_connection_exception(ValueError("unrelated")), "unrelated exception requested Premiere activation")
            check(execute_plan.validate_editor_policy({"actions": [{"engine": "premiere"}]}, "adobe-only") == "adobe-only", "Adobe-only policy rejected Adobe action")
            for policy_plan in (
                {"editorPolicy": "crafting-first", "actions": [{"engine": "premiere"}]},
                {"actions": [{"engine": "premiere", "fallbacks": [{"engine": "filmcraft", "argv": ["inspect"]}]}]},
            ):
                try:
                    execute_plan.validate_editor_policy(policy_plan, "adobe-only")
                    raise AssertionError("Adobe-only initialized policy accepted a conflicting plan")
                except SystemExit:
                    pass
            marker_executor = execute_plan.Executor.__new__(execute_plan.Executor)
            marker_executor.bridge_marker = td / "machine-state/premiere-bridge-install.json"
            marker_executor.persist_bridge_marker("abc123", td / "bridge.ccx")
            check(marker_executor.bridge_marker_matches("abc123"), "Premiere bridge marker was not persisted or reused")
            check(not marker_executor.bridge_marker_matches("different"), "stale Premiere bridge marker was reused")
            if sys.platform != "win32":
                executor = execute_plan.Executor.__new__(execute_plan.Executor)
                executor.machine_state = None
                executor.env = {"tools": {"filmcraft_cli": str(fake_cli)}}
                with mock.patch.dict(os.environ, {"PATH": f"{fake_cli.parent}{os.pathsep}{os.environ.get('PATH', '')}"}):
                    result = executor.primitive({"engine": "filmcraft", "argv": ["inspect", "sequence"]})
                check(result["ok"] and result["json"]["args"] == ["inspect", "sequence"], "FilmCraft execution-plan engine failed")
                empty_crafting = executor.primitive({"engine": "filmcraft", "argv": []})
                check(not empty_crafting["ok"] and empty_crafting["outcome"] == "NOT_DISPATCHED"
                      and "non-empty" in empty_crafting["error"], "empty FilmCraft action was not rejected during validation")
                executor.env = {"tools": {}}
                with mock.patch.object(execute_plan, "find_adobe_tool", return_value=None):
                    unavailable = executor.activate_premiere_fallback()
                check(not unavailable["ok"] and "not installed" in unavailable["error"], "missing Premiere fallback was not reported cleanly")

                executor.job = td
                executor.skill = ROOT
                original_ensure = execute_plan.ensure_transcription_runtime
                original_run = execute_plan.subprocess.run
                captured_command = []
                try:
                    def reject_ml_install(skill):
                        raise AssertionError("whisper-cli must not provision faster-whisper")
                    def fake_transcribe(command, **kwargs):
                        captured_command.extend(command)
                        return subprocess.CompletedProcess(command, 0, "ok", "")
                    execute_plan.ensure_transcription_runtime = reject_ml_install
                    execute_plan.subprocess.run = fake_transcribe
                    transcript = executor.primitive({"engine": "transcribe", "media": "audio.wav", "backend": "whisper-cli"})
                    execute_plan.ensure_transcription_runtime = lambda skill: {"ok": False, "error": "offline"}
                    auto_transcript = executor.primitive({"engine": "transcribe", "media": "audio.wav", "backend": "auto"})
                finally:
                    execute_plan.ensure_transcription_runtime = original_ensure
                    execute_plan.subprocess.run = original_run
                check(transcript["ok"] and transcript["dependency"].get("skipped"), "whisper-cli action required the faster-whisper runtime")
                check("--backend" in captured_command and "whisper-cli" in captured_command, "whisper-cli backend was not forwarded")
                check(auto_transcript["ok"] and not auto_transcript["dependency"].get("ok"), "execution plan blocked auto transcription after provisioning failure")

                repair_executor = execute_plan.Executor.__new__(execute_plan.Executor)
                repair_executor.env = {"tools": {"premiere": "Premiere", "upia": "UPIA"}}
                repair_executor.capabilities = {"premiere": {"uxp_install": {"ok": True, "package_sha256": "abc"}}}
                repair_executor.job = td
                repair_executor.skill = ROOT
                repair_executor.control_uri = "ws://127.0.0.1:8766"
                repair_executor.secret = "secret"
                repair_executor.bridge_marker = None
                repair_executor.bridge_marker_matches = lambda digest: len(digest) == 64
                repaired = []
                repair_executor.install_premiere_bridge = lambda upia, ccx, package_hash, timeout, op="install_bridge": repaired.append(op) or {"op": op, "ok": True}
                original_start = execute_plan.start_broker
                original_launch = execute_plan.launch_application
                original_ws_call = execute_plan.ws_call
                original_time = execute_plan.time.time
                original_sleep = execute_plan.time.sleep
                clock = [0.0]
                async def disconnected(*args, **kwargs):
                    return {"ok": False, "error": "not connected"}
                try:
                    execute_plan.start_broker = lambda *args, **kwargs: type("Process", (), {"pid": 1})()
                    execute_plan.launch_application = lambda path: None
                    execute_plan.ws_call = disconnected
                    execute_plan.time.time = lambda: clock[0]
                    execute_plan.time.sleep = lambda seconds: clock.__setitem__(0, clock[0] + seconds)
                    with mock.patch.object(execute_plan, "find_adobe_tool", return_value="Premiere"), \
                            mock.patch.object(execute_plan, "find_upia", return_value="UPIA"):
                        repair_result = repair_executor.activate_premiere_fallback(timeout=3)
                finally:
                    execute_plan.start_broker = original_start
                    execute_plan.launch_application = original_launch
                    execute_plan.ws_call = original_ws_call
                    execute_plan.time.time = original_time
                    execute_plan.time.sleep = original_sleep
                check("repair_bridge" in repaired, "stale Premiere bridge marker did not trigger a repair install after connection failure")
                check(any(step.get("op") == "relaunch_premiere_after_repair" for step in repair_result["steps"]), "Premiere was not relaunched after bridge repair")

                # A normal broker response with ok:false must activate Premiere;
                # recovery is not limited to socket exceptions.
                executor.control_uri = "ws://127.0.0.1:8766"
                executor.secret = "secret"
                calls = []
                original_ws_call = execute_plan.ws_call
                original_activate = executor.activate_premiere_fallback
                async def fake_ws_call(*args, **kwargs):
                    calls.append(args)
                    return {"ok": False, "error": "Premiere bridge is not connected"} if len(calls) == 1 else {"ok": True, "result": {"pong": True}}
                try:
                    execute_plan.ws_call = fake_ws_call
                    executor.activate_premiere_fallback = lambda timeout=60, **kwargs: {"ok": True}
                    recovered = executor.primitive({"engine": "premiere", "op": "ping", "args": {}})
                finally:
                    execute_plan.ws_call = original_ws_call
                    executor.activate_premiere_fallback = original_activate
                check(recovered.get("ok") and len(calls) == 2, "Premiere disconnected response did not trigger activation and retry")

                calls = []
                async def fake_windows_refusal(*args, **kwargs):
                    calls.append(args)
                    if len(calls) == 1:
                        raise OSError(10061, "No connection could be made because the target machine actively refused it")
                    return {"ok": True, "result": {"pong": True}}
                try:
                    execute_plan.ws_call = fake_windows_refusal
                    executor.activate_premiere_fallback = lambda timeout=60, **kwargs: {"ok": True}
                    recovered = executor.primitive({"engine": "premiere", "op": "ping", "args": {}})
                finally:
                    execute_plan.ws_call = original_ws_call
                    executor.activate_premiere_fallback = original_activate
                check(recovered.get("ok") and len(calls) == 2, "Windows connection refusal did not trigger activation and retry")

            # initialize.py end-to-end: no readable sources -> BLOCKED contract artifacts.
            job = td / "job"
            (job / "analysis").mkdir(parents=True)
            (job / "analysis/asset_rights.json").write_text(json.dumps({"assets": [
                {"paths": [], "rights": asset_download.rights_record("https://example.com/withdrawn.mp4")}
            ]}))
            r = subprocess.run(
                [sys.executable, str(ROOT / "runtime/initialize.py"), "--job-root", str(job),
                 "--skill-root", str(ROOT), "--brief", "selftest", "--source", str(td / "missing.mov")],
                text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            check(r.returncode == 2, f"initialize should exit 2 when BLOCKED: {r.stderr[-400:]}")
            init = json.loads((job / "plans/init_state.json").read_text())
            for field in ("schema_version", "job_id", "status", "initialized_at", "job_root",
                          "machine_state_dir", "source_inventory", "environment", "capability_matrix", "next",
                          "degraded_capabilities", "blockers", "notes"):
                check(field in init, f"init_state missing documented field {field}")
            check(init["status"] == "BLOCKED" and init["blockers"], "init_state should be BLOCKED with blockers")
            check(json.loads((job / "analysis/asset_rights.json").read_text())["assets"] == [],
                  "removing the last URL source did not clear stale rights records")
            check(init["editor_priority"] == "crafting-first", "Crafting Apps-first must be the default policy")
            check((Path(init["machine_state_dir"]) / "bridge-secret.txt").exists(), "machine state secret missing")
            check((job / "logs/initialize.log").stat().st_size > 0, "initialize.log not written")
            check(list((job / "recovery/init-history").glob("init-*.json")), "init history snapshot missing")

            # A resumed URL import must use its verified local copy and never
            # write the URL's credentials to retained job reports.
            cached_job = td / "cached-job"
            downloaded = cached_job / "source/downloads/Example/clip.mp4"
            downloaded.parent.mkdir(parents=True)
            downloaded.write_bytes(b"cached-media")
            cache = {hashlib.sha256(signed_url.encode()).hexdigest(): {
                "paths": [str(downloaded)],
                "fingerprints": {str(downloaded): source_inventory.fingerprint(downloaded)},
                "rights": asset_download.rights_record(signed_url),
            }}
            (cached_job / "analysis").mkdir()
            (cached_job / "analysis/download_cache.json").write_text(json.dumps(cache))
            stock_asset = cached_job / "source/downloads/pexels/stock.jpg"
            stock_asset.parent.mkdir(parents=True)
            stock_asset.write_bytes(b"stock-fixture")
            withdrawn_asset = cached_job / "source/downloads/Example/withdrawn.mp4"
            withdrawn_asset.write_bytes(b"withdrawn-fixture")
            stock_rights = {"paths": [str(stock_asset)], "rights": {
                "source_url": "https://www.pexels.com/photo/123/", "webpage_url": "https://www.pexels.com/photo/123/",
                "title": "stock image", "creator": "artist", "license": "Pexels License",
                "license_url": "https://www.pexels.com/license/", "license_status": "review_required",
                "notice": "Review terms", "terms_notice": "Check terms",
            }}
            withdrawn_rights = {"paths": [str(withdrawn_asset)], "rights": asset_download.rights_record("https://example.com/withdrawn.mp4")}
            (cached_job / "analysis/asset_rights.json").write_text(json.dumps({"assets": [stock_rights, withdrawn_rights]}))
            r = subprocess.run(
                [sys.executable, str(ROOT / "runtime/initialize.py"), "--job-root", str(cached_job),
                 "--skill-root", str(ROOT), "--source", signed_url],
                text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            check(r.returncode in (0, 2), f"cached URL initialization crashed: {r.stderr[-400:]}")
            cached_init = json.loads((cached_job / "plans/init_state.json").read_text())
            check(cached_init["source_files_found"] == 2, "resumed URL or supplementary source was not reused")
            persisted_rights = json.loads((cached_job / "analysis/asset_rights.json").read_text())["assets"]
            check(any(r["rights"].get("license") == "Pexels License" for r in persisted_rights),
                  "supplementary rights record was lost on reinitialization")
            check(not any(r["rights"].get("source_url") == "https://example.com/withdrawn.mp4" for r in persisted_rights),
                  "withdrawn direct URL remained in the rights report")
            inventory_paths = {s["path"] for s in json.loads((cached_job / "analysis/source_inventory.json").read_text())["sources"]}
            check(str(withdrawn_asset) not in inventory_paths, "withdrawn direct URL remained in source inventory")
            for report in (cached_job / "analysis").glob("*.json"):
                check("private-token" not in report.read_text() and "password" not in report.read_text(),
                      f"credentials leaked into {report.name}")

        # Exercise the real WebSocket broker with a mock Premiere client.
        try:
            import websockets  # noqa: F401
            pport, cport = free_port(), free_port()
            while cport == pport:
                cport = free_port()
            state_path = td / "broker-state.json"
            broker = subprocess.Popen([
                sys.executable, str(ROOT / "runtime/orchestrator.py"), "--secret", secret,
                "--premiere-port", str(pport), "--control-port", str(cport),
                "--state", str(state_path),
            ], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                time.sleep(0.5)
                asyncio.run(broker_roundtrip(pport, cport, secret))
                deadline = time.monotonic() + 5
                state = {}
                while time.monotonic() < deadline:
                    try:
                        state = json.loads(state_path.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        pass
                    if state.get("forwarded_requests", 0) >= 1:
                        break
                    time.sleep(0.05)
            finally:
                broker.terminate()
                try:
                    broker.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    broker.kill()
                    broker.wait(timeout=3)
            check(state.get("pid") and state.get("control_port") == cport, "broker state file incomplete")
            check(state.get("forwarded_requests", 0) >= 1, "forwarded request not recorded in state")
        except ImportError:
            skip("broker roundtrip", "websockets not installed")

    check((ROOT / "runtime/supervisor.py").exists(), "supervisor missing")
    for s in SKIPPED:
        print(f"SKIPPED: {s}")
    print("SELFTEST_OK")


if __name__ == "__main__":
    main()
