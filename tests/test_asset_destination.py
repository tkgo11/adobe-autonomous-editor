"""Offline checks for download destinations and explicitly public endpoints."""
from pathlib import Path
import socket
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))
from asset_download import require_public_endpoint, download_directory
from job_files import open_job_log, write_text_atomically


class AssetBoundaryTests(unittest.TestCase):
    def test_every_resolved_address_must_be_public(self):
        public = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))
        private = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.12", 443))
        with patch("asset_download.socket.getaddrinfo", return_value=[public]):
            require_public_endpoint("https://media.example/clip")
        with patch("asset_download.socket.getaddrinfo", return_value=[public, private]):
            with self.assertRaisesRegex(ValueError, "public"):
                require_public_endpoint("https://media.example/clip")

    def test_operator_resolved_job_stages_downloads_in_distinct_directories(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            first, second = download_directory(root), download_directory(root)
            self.assertNotEqual(first, second)
            self.assertEqual(first.parent, root / "source/downloads")
            self.assertEqual(second.parent, first.parent)

    @unittest.skipIf(sys.platform == "win32", "creating symlinks may require developer mode on Windows")
    def test_directory_symlink_and_redirected_report_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            job = root / "job"
            job.mkdir()
            sentinel = root / "existing"
            sentinel.write_text("preserve", encoding="utf-8")
            (job / "source").symlink_to(root, target_is_directory=True)
            (job / "report.json").symlink_to(sentinel)
            with self.assertRaises(ValueError):
                download_directory(job)
            with self.assertRaises(ValueError):
                write_text_atomically(job / "report.json", "replacement")
            with self.assertRaises(ValueError):
                open_job_log(job / "report.json")
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "preserve")


if __name__ == "__main__":
    unittest.main()
