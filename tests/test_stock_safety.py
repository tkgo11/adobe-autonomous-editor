"""Offline checks for stock-provider transport and file preservation."""
from __future__ import annotations

import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.request import Request

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))
import stock_assets


class ProviderResponse(io.BytesIO):
    def __init__(self, body: bytes, url: str):
        super().__init__(body)
        self.url = url
        self.headers = {"Content-Type": "image/jpeg", "Content-Length": str(len(body))}


class StockSafetyTests(unittest.TestCase):
    def test_api_redirect_requires_same_https_origin(self):
        request = Request("https://api.pexels.com/v1/search", headers={"Authorization": "fixture"})
        redirect = stock_assets.ApiRedirects(stock_assets.https_origin(request.full_url))
        accepted = redirect.redirect_request(request, None, 302, "", {}, "https://api.pexels.com:443/v1/result")
        self.assertEqual(accepted.full_url, "https://api.pexels.com:443/v1/result")
        for url in ("https://example.invalid/result", "http://api.pexels.com/result",
                    "https://api.pexels.com:8443/result", "https://user@api.pexels.com/result"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                redirect.redirect_request(request, None, 302, "", {}, url)

    def test_api_reads_only_bounded_bytes(self):
        with patch.object(stock_assets, "MAX_JSON_BYTES", 16, create=True), \
                patch.object(stock_assets, "urlopen", create=True, side_effect=AssertionError("unexpected network access")), \
                patch.object(stock_assets, "build_opener") as opener:
            response = ProviderResponse(b"x" * 100, "https://api.pexels.com/v1/search")
            with patch.object(response, "read", wraps=response.read) as read:
                opener.return_value.open.return_value = response
                with self.assertRaisesRegex(ValueError, "JSON response exceeds"):
                    stock_assets.get_json(response.url)
                read.assert_called_once_with(17)

    def item(self, asset_id="123"):
        return {"provider": "pexels", "id": asset_id, "media_type": "image",
                "media_url": "https://images.pexels.com/photo.jpg"}

    def test_nonportable_identifier_is_rejected_before_download(self):
        with tempfile.TemporaryDirectory() as root, patch.object(stock_assets, "build_opener") as opener:
            for asset_id in ("two/parts", "two\\parts", "", "NUL", "has a space"):
                with self.subTest(asset_id=asset_id), self.assertRaisesRegex(ValueError, "asset ID"):
                    stock_assets.save_media(self.item(asset_id), Path(root))
            opener.assert_not_called()
            self.assertEqual(list(Path(root).iterdir()), [])

    def test_existing_destination_and_partial_are_preserved(self):
        with tempfile.TemporaryDirectory() as root, patch.object(stock_assets, "build_opener") as opener:
            job = Path(root).resolve()
            target = job / "source/downloads/pexels/123.jpg"
            target.parent.mkdir(parents=True)
            target.write_bytes(b"user file")
            recent = target.with_suffix(".jpg.part")
            recent.write_bytes(b"unrelated part")
            item = self.item()
            opener.return_value.open.return_value = ProviderResponse(b"provider media", item["media_url"])
            with self.assertRaisesRegex(ValueError, "existing asset contains different data"):
                stock_assets.save_media(item, job)
            self.assertEqual(target.read_bytes(), b"user file")
            self.assertEqual(recent.read_bytes(), b"unrelated part")
            self.assertEqual(set(target.parent.iterdir()), {target, recent})

    def test_success_publishes_media_and_identical_content_is_reused(self):
        with tempfile.TemporaryDirectory() as root, patch.object(stock_assets, "build_opener") as opener:
            job = Path(root).resolve()
            item = self.item()
            opener.return_value.open.side_effect = lambda *args, **kwargs: ProviderResponse(b"provider media", item["media_url"])
            target = stock_assets.save_media(item, job)
            self.assertEqual(target.read_bytes(), b"provider media")
            self.assertEqual(stock_assets.save_media(item, job), target)
            self.assertEqual(list(target.parent.iterdir()), [target])

    def test_redirected_destination_is_rejected_before_download(self):
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as other, patch.object(stock_assets, "build_opener") as opener:
            job = Path(root).resolve()
            try:
                (job / "source").symlink_to(other, target_is_directory=True)
            except OSError as exc:
                self.skipTest(f"Filesystem does not support directory symbolic links: {exc}")
            with self.assertRaisesRegex(ValueError, "redirected directory"):
                stock_assets.save_media(self.item(), job)
            self.assertFalse(list(Path(other).iterdir()))
            opener.assert_not_called()


if __name__ == "__main__":
    unittest.main()
