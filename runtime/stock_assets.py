#!/usr/bin/env python3
"""Find supplementary stock media from provider APIs after an editor identifies a gap."""
from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import urlencode, urlparse
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from asset_download import write_rights_report
from job_files import write_text_atomically

LICENSES = {
    "pexels": "https://www.pexels.com/license/",
    "pixabay": "https://pixabay.com/service/license-summary/",
}
HEADERS = {"User-Agent": "AdobeAutonomousEditor/1.0 (https://github.com/tkgo11/adobe-autonomous-editor)"}
MAX_BYTES = 500 * 1024 * 1024
MAX_JSON_BYTES = 4 * 1024 * 1024
BLOCK_BYTES = 1024 * 1024


def https_origin(url: str) -> tuple[str, int]:
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username is not None or parsed.password is not None:
        raise ValueError("Provider returned an invalid HTTPS URL")
    return parsed.hostname, parsed.port if parsed.port is not None else 443


class ApiRedirects(HTTPRedirectHandler):
    def __init__(self, origin: tuple[str, int]):
        self.origin = origin

    def redirect_request(self, request, fp, code, msg, headers, newurl):
        if https_origin(newurl) != self.origin:
            raise ValueError("Provider API redirected outside its HTTPS origin")
        return super().redirect_request(request, fp, code, msg, headers, newurl)


def _request_json(url: str, headers: dict, data: bytes | None = None) -> dict:
    origin = https_origin(url)
    opener = build_opener(ApiRedirects(origin))
    try:
        with opener.open(Request(url, data=data, headers={**HEADERS, **headers}), timeout=25) as response:
            if https_origin(response.url) != origin:
                raise ValueError("Provider API redirected outside its HTTPS origin")
            body = response.read(MAX_JSON_BYTES + 1)
    except HTTPError as exc:
        raise RuntimeError(f"Provider API returned HTTP {exc.code}") from None
    if len(body) > MAX_JSON_BYTES:
        raise ValueError("Provider JSON response exceeds its size limit")
    result = json.loads(body)
    if not isinstance(result, dict):
        raise ValueError("Provider returned JSON without an object")
    return result


def get_json(url: str, headers: dict | None = None) -> dict:
    return _request_json(url, headers or {})


def post_json(url: str, headers: dict) -> dict:
    return _request_json(url, {**headers, "Content-Type": "application/json"}, data=b"{}")


def clean_html(value: str | None) -> str | None:
    return html.unescape(re.sub(r"<[^>]+>", "", value or "")).strip() or None


def candidate(provider: str, media_type: str, ident: str, page: str, media_url: str | None,
              title: str | None, creator: str | None, license_name: str | None,
              license_url: str | None, **extra) -> dict:
    return {"provider": provider, "media_type": media_type, "id": str(ident),
            "source_url": page, "media_url": media_url, "title": title,
            "creator": creator, "license": license_name, "license_url": license_url, **extra}


def search_pexels(query: str, media_type: str) -> list[dict]:
    key = os.getenv("PEXELS_API_KEY")
    if not key:
        return []
    endpoint = "https://api.pexels.com/videos/search" if media_type == "video" else "https://api.pexels.com/v1/search"
    data = get_json(f"{endpoint}?{urlencode({'query': query, 'per_page': 5})}",
                    {"Authorization": key})
    found = []
    for item in data.get("videos" if media_type == "video" else "photos", []):
        if media_type == "video":
            files = [f for f in item.get("video_files", []) if f.get("file_type") == "video/mp4" and f.get("link")]
            files.sort(key=lambda f: (f.get("width") or 0) * (f.get("height") or 0), reverse=True)
            media_url = files[0]["link"] if files else None
            creator = (item.get("user") or {}).get("name")
            title = None
        else:
            media_url = (item.get("src") or {}).get("original")
            creator = item.get("photographer")
            title = item.get("alt")
        found.append(candidate("pexels", media_type, item["id"], item["url"], media_url,
                               title, creator, "Pexels License", LICENSES["pexels"]))
    return found


def search_pixabay(query: str, media_type: str) -> list[dict]:
    key = os.getenv("PIXABAY_API_KEY")
    if not key:
        return []
    endpoint = "api/videos/" if media_type == "video" else "api/"
    data = get_json(f"https://pixabay.com/{endpoint}?{urlencode({'key': key, 'q': query[:100], 'per_page': 5, 'safesearch': 'true'})}")
    found = []
    for item in data.get("hits", []):
        if media_type == "video":
            streams = item.get("videos") or {}
            media_url = next((streams[size].get("url") for size in ("large", "medium", "small")
                              if streams.get(size, {}).get("url")), None)
        else:
            media_url = item.get("imageURL") or item.get("fullHDURL") or item.get("largeImageURL")
        found.append(candidate("pixabay", media_type, item["id"], item["pageURL"], media_url,
                               item.get("tags"), item.get("user"), "Pixabay Content License", LICENSES["pixabay"]))
    return found


def pixabay_candidates(query: str, media_type: str, cache_path: Path) -> list[dict]:
    """Cache Pixabay API responses for 24 hours as required by its API terms."""
    api_key = os.getenv("PIXABAY_API_KEY") or ""
    cache_key = hashlib.sha256(json.dumps(
        [media_type, query[:100], hashlib.sha256(api_key.encode()).hexdigest()]
    ).encode()).hexdigest()
    try:
        cache = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cache = {}
    if not isinstance(cache, dict):
        cache = {}
    entry = cache.get(cache_key, {})
    if not isinstance(entry, dict):
        entry = {}
    if entry.get("cached_at", 0) + 24 * 60 * 60 > time.time() and isinstance(entry.get("items"), list):
        return entry["items"]
    items = search_pixabay(query, media_type)
    cache[cache_key] = {"cached_at": time.time(), "items": items}
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    write_text_atomically(cache_path, json.dumps(cache, indent=2, ensure_ascii=False))
    return items


def search_commons(query: str, media_type: str) -> list[dict]:
    params = {"action": "query", "format": "json", "generator": "search", "gsrsearch": query,
              "gsrnamespace": 6, "gsrlimit": 12, "prop": "imageinfo", "iiprop": "url|mime|extmetadata"}
    data = get_json(f"https://commons.wikimedia.org/w/api.php?{urlencode(params)}")
    found = []
    for page in (data.get("query") or {}).get("pages", {}).values():
        info = next(iter(page.get("imageinfo") or []), {})
        mime = info.get("mime", "")
        if not mime.startswith(media_type + "/"):
            continue
        meta = info.get("extmetadata") or {}
        field = lambda name: clean_html((meta.get(name) or {}).get("value"))
        license_name = field("LicenseShortName")
        license_url = field("LicenseUrl")
        if not license_name or not license_url:
            continue
        creator = field("Artist") or info.get("user")
        required_text = field("AttributionRequired")
        found.append(candidate("commons", media_type, page["pageid"], info.get("descriptionurl"),
                               info.get("url"), clean_html(page.get("title")),
                               creator, license_name, license_url,
                               attribution=field("Attribution") or field("Credit") or creator,
                               attribution_required=(required_text.lower() in {"true", "1"}) if required_text else None))
    return found


def search_shutterstock(query: str, media_type: str) -> list[dict]:
    token = os.getenv("SHUTTERSTOCK_API_TOKEN")
    if not token:
        return []
    endpoint = "videos" if media_type == "video" else "images"
    data = get_json(f"https://api.shutterstock.com/v2/{endpoint}/search?{urlencode({'query': query, 'per_page': 5})}",
                    {"Authorization": f"Bearer {token}"})
    found = []
    for item in data.get("data", []):
        ident = str(item["id"])
        media_url = None
        license_name = None
        license_error = None
        try:
            history = get_json(f"https://api.shutterstock.com/v2/{endpoint}/licenses?{urlencode({media_type + '_id': ident})}",
                               {"Authorization": f"Bearer {token}"})
            for licensed in history.get("data", []):
                if (str((licensed.get(media_type) or {}).get("id")) == ident
                        and licensed.get("is_downloadable")
                        and "comp" not in str(licensed.get("license", "")).lower()):
                    license_id = _asset_id(str(licensed["id"]))
                    link = post_json(f"https://api.shutterstock.com/v2/{endpoint}/licenses/{license_id}/downloads",
                                     {"Authorization": f"Bearer {token}"})
                    media_url = link.get("url")
                    if not media_url:
                        raise RuntimeError("Shutterstock redownload returned no media URL")
                    license_name = licensed.get("license")
                    break
        except Exception as exc:
            license_error = safe_error(exc)
        found.append(candidate("shutterstock", media_type, ident,
                               f"https://www.shutterstock.com/{'video/clip' if media_type == 'video' else 'image-photo'}/{ident}",
                               media_url, item.get("description"), str((item.get("contributor") or {}).get("id") or "") or None,
                               license_name, "https://www.shutterstock.com/license",
                               license_status="license_check_failed" if license_error else ("review_required" if media_url else "license_required"),
                               license_error=license_error))
    return found


PROVIDERS = (search_pexels, search_pixabay, search_commons, search_shutterstock)
ALLOWED_HOSTS = {
    "pexels": {"images.pexels.com", "player.vimeo.com"},
    "pixabay": {"pixabay.com", "cdn.pixabay.com"},
    "commons": {"upload.wikimedia.org"},
    "shutterstock": {"download.shutterstock.com"},
}


def allowed_host(provider: str, host: str | None) -> bool:
    if not host:
        return False
    if host in ALLOWED_HOSTS.get(provider, ()):
        return True
    if provider == "pexels":
        return host.endswith(".vimeocdn.com") or host == "vod-progressive.akamaized.net"
    if provider == "shutterstock":
        return host.startswith("download") and host.endswith(".shutterstock.com")
    return False


def _valid_media_url(provider: str, url: str) -> bool:
    host, port = https_origin(url)
    return port == 443 and allowed_host(provider, host)


class ProviderRedirects(HTTPRedirectHandler):
    def __init__(self, provider: str):
        self.provider = provider

    def redirect_request(self, request, fp, code, msg, headers, newurl):
        if not _valid_media_url(self.provider, newurl):
            raise ValueError("Download redirected outside the provider's media hosts")
        return super().redirect_request(request, fp, code, msg, headers, newurl)


def _job_directory(job: Path, *parts: str) -> Path:
    directory = job.resolve(strict=True)
    for part in parts:
        directory /= part
        directory.mkdir(exist_ok=True, mode=0o700)
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("Job asset path cannot traverse a redirected directory")
    return directory


def _asset_id(value: object) -> str:
    if (not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}", value)
            or re.fullmatch(r"CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9]", value, re.IGNORECASE)):
        raise ValueError("Provider returned an invalid asset ID")
    return value


def _reuse_identical_media(path: Path, size: int, digest: bytes) -> None:
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or info.st_size != size):
        raise ValueError("The existing asset contains different data or is not a regular file")
    with os.fdopen(os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)), "rb") as existing:
        opened = os.fstat(existing.fileno())
        if not os.path.samestat(info, opened):
            raise ValueError("The existing asset changed during validation")
        actual = hashlib.sha256()
        remaining = size
        while remaining:
            chunk = existing.read(min(remaining, BLOCK_BYTES))
            if not chunk:
                break
            actual.update(chunk)
            remaining -= len(chunk)
        if remaining or existing.read(1) or not os.path.samestat(opened, path.lstat()) or actual.digest() != digest:
            raise ValueError("The existing asset contains different data or changed during validation")


def save_media(item: dict, job: Path) -> Path:
    provider = item.get("provider")
    url = item.get("media_url")
    if not isinstance(provider, str) or provider not in ALLOWED_HOSTS or not isinstance(url, str) or not _valid_media_url(provider, url):
        raise ValueError("Provider returned an unexpected download host")
    media_type = item.get("media_type")
    suffix = Path(urlparse(url).path).suffix.lower()
    suffixes = {
        "image": {".jpg", ".jpeg", ".png", ".webp", ".tif", ".tiff"},
        "video": {".mp4", ".webm", ".ogv", ".mov"},
    }
    if not isinstance(media_type, str) or suffix not in suffixes.get(media_type, ()):
        raise ValueError("Provider returned an unsupported media format")
    name = f"{_asset_id(item.get('id'))}{suffix}"
    destination = _job_directory(job, "source", "downloads", provider) / name
    partial = None
    try:
        opener = build_opener(ProviderRedirects(provider))
        with opener.open(Request(url, headers=HEADERS), timeout=60) as response:
            if not _valid_media_url(provider, response.url):
                raise ValueError("Download redirected outside the provider's media hosts")
            if response.headers.get("Content-Type", "").lower().startswith(("text/", "application/json")):
                raise ValueError("Provider returned a document instead of media")
            length = int(response.headers.get("Content-Length", "0"))
            if length < 0:
                raise ValueError("Provider returned an invalid content length")
            if length > MAX_BYTES:
                raise ValueError("Asset exceeds the 500 MB download limit")
            total = 0
            digest = hashlib.sha256()
            with tempfile.NamedTemporaryFile(dir=destination.parent, prefix=".stock-", delete=False) as output:
                partial = Path(output.name)
                while chunk := response.read(BLOCK_BYTES):
                    total += len(chunk)
                    if total > MAX_BYTES:
                        raise ValueError("Asset exceeds the 500 MB download limit")
                    digest.update(chunk)
                    output.write(chunk)
                if not total or (length and total != length):
                    raise ValueError("Provider returned an empty or incomplete media response")
                output.flush()
                os.fsync(output.fileno())
        try:
            # A completed download becomes visible without overwriting any existing file.
            os.link(partial, destination)
        except FileExistsError:
            _reuse_identical_media(destination, total, digest.digest())
    finally:
        if partial is not None:
            partial.unlink(missing_ok=True)
    return destination


def safe_error(exc: Exception) -> str:
    # API and download errors can include credential-bearing URLs; never persist them.
    if isinstance(exc, HTTPError):
        return f"HTTP {exc.code}"
    if isinstance(exc, RuntimeError) and re.fullmatch(r"Provider API returned HTTP \d{3}", str(exc)):
        return str(exc)
    if isinstance(exc, ValueError) and str(exc).startswith(("Provider returned", "Download redirected", "Asset exceeds")):
        return str(exc)
    return type(exc).__name__


def rights(item: dict) -> dict:
    license_name = item.get("license")
    return {"source_url": item["source_url"], "webpage_url": item["source_url"],
            "title": item.get("title"), "creator": item.get("creator"),
            "license": license_name, "license_url": item.get("license_url"),
            "attribution": item.get("attribution"),
            "attribution_required": item.get("attribution_required"),
            "license_status": item.get("license_status", "review_required"),
            "asset_origin": "stock",
            "notice": "Verify license restrictions, attribution, model/property releases, and intended use before publishing."
                      if license_name else "A license is required before this asset can be downloaded or used.",
            "terms_notice": "Check the provider's current terms and retain attribution when required."}


def acquire(job: Path, needs: list[dict]) -> dict:
    """Try bounded searches for agent identified gaps; keep full candidate provenance."""
    if len(needs) > 5:
        raise ValueError("At most five asset needs can be requested per run")
    output = {"needs": [], "downloaded": [], "errors": []}
    analysis = _job_directory(job, "analysis")
    rights_path = analysis / "asset_rights.json"
    old = json.loads(rights_path.read_text(encoding="utf-8")).get("assets", []) if rights_path.exists() else []
    search_cache = analysis / "provider_search_cache.json"
    for need in needs:
        media_type = need.get("media_type")
        query = str(need.get("query") or "").strip()
        reason = str(need.get("reason") or "").strip()
        if media_type not in {"image", "video"} or not query or not reason or len(query) > 100:
            raise ValueError("Each need requires media_type (image/video), query (up to 100 characters), and reason")
        entry = {"query": query, "media_type": media_type, "reason": reason, "candidates": [], "selected": None}
        output["needs"].append(entry)
        for provider in PROVIDERS:
            if entry["selected"]:
                break
            try:
                candidates = (pixabay_candidates(query, media_type, search_cache)
                             if provider is search_pixabay else provider(query, media_type))
                entry["candidates"].extend({k: v for k, v in item.items() if k != "media_url"} for item in candidates)
                for item in candidates:
                    if item.get("license_status") == "license_check_failed":
                        output["errors"].append(f"{item['provider']} {item['id']} license check: {item['license_error']}")
                    if not item.get("media_url"):
                        continue
                    try:
                        path = save_media(item, job)
                        entry["selected"] = {"provider": item["provider"], "id": item["id"], "path": str(path)}
                        record = {"paths": [str(path)], "rights": rights(item)}
                        old = [r for r in old if r.get("paths") != record["paths"]
                               and not (r.get("rights", {}).get("asset_origin") == "stock"
                                        and r.get("rights", {}).get("source_url") == item["source_url"])]
                        old.append(record)
                        if str(path) not in output["downloaded"]:
                            output["downloaded"].append(str(path))
                        break
                    except Exception as exc:
                        output["errors"].append(f"{item['provider']} {item['id']}: {safe_error(exc)}")
            except Exception as exc:
                output["errors"].append(f"{provider.__name__}: {safe_error(exc)}")
        if not entry["selected"]:
            for item in entry["candidates"]:
                if item.get("license_status") == "license_required":
                    source = item["source_url"]
                    if any(r.get("paths") and r.get("rights", {}).get("asset_origin") == "stock"
                           and r.get("rights", {}).get("source_url") == source for r in old):
                        continue
                    old = [r for r in old if not (not r.get("paths")
                           and r.get("rights", {}).get("asset_origin") == "stock"
                           and r.get("rights", {}).get("source_url") == source)]
                    old.append({"paths": [], "rights": rights(item)})
    write_text_atomically(analysis / "asset_candidates.json", json.dumps(output, indent=2, ensure_ascii=False))
    if old:
        write_rights_report(job, old)
    if output["downloaded"]:
        inventory_path = analysis / "source_inventory.json"
        with tempfile.TemporaryDirectory(prefix="stock-inventory-", dir=analysis) as directory:
            scanned = Path(directory) / "inventory.json"
            subprocess.run([sys.executable, str(Path(__file__).with_name("source_inventory.py")),
                            *output["downloaded"], "--out", str(scanned)],
                           check=True, capture_output=True, text=True, timeout=150)
            rows = json.loads(scanned.read_text(encoding="utf-8"))["sources"]
        inventory = json.loads(inventory_path.read_text(encoding="utf-8")) if inventory_path.exists() else {"sources": []}
        paths = {row["path"] for row in rows}
        inventory["sources"] = [row for row in inventory["sources"] if row["path"] not in paths] + rows
        write_text_atomically(inventory_path, json.dumps(inventory, indent=2, ensure_ascii=False))
    return output


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--job-root", type=Path, required=True)
    parser.add_argument("--needs", type=Path, required=True, help="JSON array of agent identified asset gaps")
    args = parser.parse_args()
    result = acquire(args.job_root.resolve(), json.loads(args.needs.read_text(encoding="utf-8")))
    print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
