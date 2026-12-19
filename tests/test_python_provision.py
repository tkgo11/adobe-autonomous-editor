"""Offline checks for the Unix Python bootstrap trust boundary."""

from __future__ import annotations

import hashlib
import io
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "runtime"))
import bootstrap


class RuntimePathTests(unittest.TestCase):
    def test_unrecorded_venv_is_preserved_and_never_probed(self):
        with tempfile.TemporaryDirectory() as directory:
            job = Path(directory).resolve()
            venv = job / "runtime/venv"
            venv.mkdir(parents=True)
            (venv / "preserve.txt").write_text("unverified environment", encoding="utf-8")
            python = bootstrap._venv_python(venv)

            def complete_command(command, **_kwargs):
                if command[1:3] == ["-m", "venv"]:
                    self.assertFalse(venv.exists(), "unverified environment reached the new constructor")
                    python.parent.mkdir(parents=True)
                    python.touch()

            with patch.object(bootstrap, "_run", side_effect=complete_command) as run, patch.object(
                bootstrap, "_venv_ready", return_value=True
            ) as ready:
                resolved, state = bootstrap.prepare_runtime(job, ROOT)
            self.assertEqual(resolved, python)
            ready.assert_called_once_with(python)
            self.assertEqual(len(run.call_args_list), 2)
            self.assertEqual(state["base_python"], sys.executable)
            backups = list(venv.parent.glob("venv-quarantined-*"))
            self.assertEqual(len(backups), 1)
            self.assertEqual((backups[0] / "preserve.txt").read_text(encoding="utf-8"), "unverified environment")

    @unittest.skipUnless(os.name == "posix", "portable POSIX symlink fixture")
    def test_redirected_job_runtime_is_rejected_without_running_an_interpreter(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            job = base / "job"
            job.mkdir()
            external = base / "existing-runtime"
            external.mkdir()
            marker = external / "preserve.txt"
            marker.write_text("unrelated data", encoding="utf-8")
            (job / "runtime").symlink_to(external, target_is_directory=True)
            with patch.object(bootstrap.subprocess, "run") as run:
                with self.assertRaisesRegex(ValueError, "Runtime directory"):
                    bootstrap.prepare_runtime(job, ROOT)
            run.assert_not_called()
            self.assertEqual(marker.read_text(encoding="utf-8"), "unrelated data")


@unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "Unix Bash bootstrap")
class UnixPythonProvisionTests(unittest.TestCase):
    def test_uv_provision_uses_only_the_archive_validated_in_this_run(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            job = base / "job"
            tools = base / "bin"
            tools.mkdir()
            managed = base / "managed-python"
            managed.write_text(
                "#!/bin/sh\n"
                'case "$1:$2" in\n'
                '-c:*) exit 0;;\n'
                '-m:venv) mkdir -p "$3/bin"; cp "$0" "$3/bin/python"; exit 0;;\n'
                '-m:pip) exit 0;;\n'
                "esac\nexit 1\n",
                encoding="utf-8",
            )
            managed.chmod(0o700)
            prior = job / "runtime/uv-bootstrap/releases/1.2.3/uv-x86_64-unknown-linux-gnu/uv"
            prior.parent.mkdir(parents=True)
            prior.write_text("#!/bin/sh\nexit 24\n", encoding="utf-8")
            prior.chmod(0o700)

            archive = base / "uv.tar.gz"
            member_bytes = (
                "#!/bin/sh\n"
                'if [ "$2" = find ]; then printf "%s\\n" ' + shlex.quote(str(managed)) + "; fi\n"
                "exit 0\n"
            ).encode()
            with tarfile.open(archive, "w:gz") as tar:
                info = tarfile.TarInfo("uv-x86_64-unknown-linux-gnu/uv")
                info.size = len(member_bytes)
                info.mode = 0o755
                tar.addfile(info, io.BytesIO(member_bytes))
            checksum = base / "checksum"
            checksum.write_text(hashlib.sha256(archive.read_bytes()).hexdigest() + "\n", encoding="ascii")
            curl = tools / "curl"
            curl.write_text(
                "#!/bin/sh\n"
                "while [ \"$#\" -gt 0 ]; do\n"
                "  case \"$1\" in\n"
                "    --head) printf '%s' 'https://github.com/astral-sh/uv/releases/tag/1.2.3'; exit 0;;\n"
                "    *.tar.gz.sha256) source=" + shlex.quote(str(checksum)) + ";;\n"
                "    *.tar.gz) source=" + shlex.quote(str(archive)) + ";;\n"
                "    --output) shift; output=\"$1\";;\n"
                "  esac\n"
                "  shift\n"
                "done\n"
                'cp "$source" "$output"\n',
                encoding="utf-8",
            )
            curl.chmod(0o700)
            uname = tools / "uname"
            uname.write_text("#!/bin/sh\ncase \"$1\" in -s) echo Linux;; -m) echo x86_64;; esac\n", encoding="utf-8")
            uname.chmod(0o700)
            env = {
                **os.environ,
                "PATH": str(tools) + os.pathsep + os.environ["PATH"],
                "AAE_IGNORE_SYSTEM_PYTHON": "1",
                "TMPDIR": str(base),
            }
            run = subprocess.run(["bash", str(ROOT / "scripts/provision_python.sh"), str(job)],
                                 env=env, capture_output=True, text=True, timeout=20)
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertEqual(run.stdout.strip(), str(managed))
            self.assertEqual(prior.read_text(encoding="utf-8"), "#!/bin/sh\nexit 24\n")
            self.assertEqual(list(base.glob("aae-uv-bootstrap.*")), [])
            checksum.write_text("0" * 64 + "\n", encoding="ascii")
            rejected_job = base / "checksum-rejected"
            rejected = subprocess.run(["bash", str(ROOT / "scripts/provision_python.sh"), str(rejected_job)],
                                      env=env, capture_output=True, text=True, timeout=20)
            self.assertNotEqual(rejected.returncode, 0)
            self.assertIn("Checksum verification failed", rejected.stderr)
            self.assertFalse((rejected_job / "runtime/python-base").exists())
            self.assertEqual(list(base.glob("aae-uv-bootstrap.*")), [])


if __name__ == "__main__":
    unittest.main()
