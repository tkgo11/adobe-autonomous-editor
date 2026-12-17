import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))
from bridge_secret import prepare_secret, save_secret
from package_bridge import package

ROOT = Path(__file__).resolve().parents[1]


class SecretTests(unittest.TestCase):
    def test_stable_global_secret_and_private_job_copy_and_bridge_package(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            source = root / "machine-secret.txt"
            job = root / "job-secret.txt"
            secret = prepare_secret(source)
            self.assertGreaterEqual(len(secret), 32)
            self.assertEqual(prepare_secret(source), secret)
            save_secret(job, secret)
            self.assertEqual(job.read_text(encoding="ascii"), secret)
            stage, archive = package(ROOT / "templates/premiere-uxp", root, secret)
            if os.name != "nt":
                for path in (source, job, stage, archive, stage / "runtime-config.js"):
                    self.assertEqual(path.stat().st_mode & 0o077, 0, path)

    @unittest.skipIf(os.name == "nt", "creating symbolic links may require Windows developer mode")
    def test_existing_link_is_rejected_without_reading_or_writing_its_target(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            existing = root / "unrelated"
            existing.write_text("preserve", encoding="ascii")
            link = root / "bridge-secret.txt"
            link.symlink_to(existing)
            with self.assertRaises(ValueError):
                prepare_secret(link)
            with self.assertRaises(ValueError):
                save_secret(link, "x" * 64)
            self.assertEqual(existing.read_text(encoding="ascii"), "preserve")


if __name__ == "__main__":
    unittest.main()
