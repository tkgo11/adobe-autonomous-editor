import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "runtime"))
import crafting_apps
import toolchain


class CraftingResponseTests(unittest.TestCase):
    def test_structured_cli_failures_override_exit_zero(self):
        for payload in ({"ok": False}, {"success": False}, {"result": {"ok": False}}, {"error": "could not save"}):
            with self.subTest(payload=payload), mock.patch.object(crafting_apps.subprocess, "run") as run:
                run.return_value = subprocess.CompletedProcess([], 0, json.dumps(payload), "")
                result = crafting_apps.run_cli("filmcraft-cli", ["exec", "--json"])
                self.assertFalse(result["ok"])
                self.assertEqual(result["outcome"], "UNKNOWN_OUTCOME")

    def test_json_contract_rejects_malformed_payload(self):
        for output in ("", "not JSON", '{"duration":NaN}', '{"ok":false,"ok":true}'):
            with self.subTest(output=output), mock.patch.object(crafting_apps.subprocess, "run") as run:
                run.return_value = subprocess.CompletedProcess([], 0, output, "")
                self.assertFalse(crafting_apps.run_cli("filmcraft-cli", ["inspect", "--json"])["ok"])

    def test_json_contract_accepts_command_objects_and_text_mode(self):
        for args, output in ((["inspect", "--json"], '{"value":0}'), (["--version"], "filmcraft-cli 1.2.3")):
            with self.subTest(args=args), mock.patch.object(crafting_apps.subprocess, "run") as run:
                run.return_value = subprocess.CompletedProcess([], 0, output, "")
                self.assertTrue(crafting_apps.run_cli("filmcraft-cli", args)["ok"])

    def test_failed_and_malformed_catalogs_never_report_availability(self):
        payloads = (
            {"ok": False, "commands": [{"id": "file.newProject"}]},
            {"result": {"success": False, "schemas": {"file.newProject": {}}}},
            {"commands": [{"unrelated": "value"}]},
            {"commands": [123]},
            {"commands": ["file.newProject", "file.newProject"]},
            {"schemas": {"file.newProject": False}},
        )
        for payload in payloads:
            with (self.subTest(payload=payload), mock.patch.object(crafting_apps.subprocess, "run") as run,
                  mock.patch.object(crafting_apps, "sha256_file", return_value="a" * 64)):
                run.side_effect = [
                    subprocess.CompletedProcess([], 0, "filmcraft-cli 0.21.1", ""),
                    subprocess.CompletedProcess([], 0, json.dumps(payload), ""),
                ]
                self.assertFalse(crafting_apps.probe("filmcraft", "filmcraft-cli")["available"])
                self.assertEqual(run.call_count, 2)


class ManagedExecutableTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.state = Path(self.temp.name).resolve() / "state"
        self.state.mkdir(mode=0o700)

    def fixture_file(self, relative):
        path = self.state / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"test binary")
        path.chmod(0o755)
        return path

    def test_manifestless_crafting_binary_is_never_probed(self):
        self.fixture_file("crafting-apps/filmcraft/releases/stale/" + crafting_apps._binary_name("filmcraft"))
        with mock.patch.object(shutil, "which", return_value=None), mock.patch.object(crafting_apps, "probe") as probe:
            self.assertIsNone(crafting_apps.discover("filmcraft", self.state))
            probe.assert_not_called()

    def test_archive_rejects_link_entries(self):
        source = self.state / "release.zip"
        link = zipfile.ZipInfo("bin/plugin")
        link.create_system = 3
        link.external_attr = 0o120777 << 16
        with zipfile.ZipFile(source, "w") as archive:
            archive.writestr(link, "plugin-target")
        with self.assertRaisesRegex(RuntimeError, "link|special"):
            crafting_apps._extract(source, self.state / "unpacked")

    def test_archive_duplicate_file_entries_do_not_replace_bytes(self):
        source = self.state / "release.zip"
        with zipfile.ZipFile(source, "w") as archive:
            archive.writestr("bin/valid", "first")
            archive.writestr("bin/./valid", "second")
        with self.assertRaisesRegex(RuntimeError, "duplicate|unsafe"):
            toolchain._extract(source, self.state / "unpacked")

    def test_tampered_crafting_binary_is_never_probed(self):
        binary = self.fixture_file("crafting-apps/filmcraft/releases/test/" + crafting_apps._binary_name("filmcraft"))
        release = binary.parent
        root = release.parent.parent
        (root / "install.json").write_text(json.dumps({
            "schema_version": 2, "app": "filmcraft", "path": str(binary), "release": str(release),
            "files_sha256": {binary.name: hashlib.sha256(binary.read_bytes()).hexdigest()},
        }))
        binary.write_bytes(b"changed binary")
        with mock.patch.object(shutil, "which", return_value=str(binary)), mock.patch.object(crafting_apps, "probe") as probe:
            self.assertIsNone(crafting_apps.discover("filmcraft", self.state))
            probe.assert_not_called()

    def test_tampered_ffmpeg_cache_is_never_probed(self):
        suffix = ".exe" if os.name == "nt" else ""
        binaries = {name: self.fixture_file(f"toolchain/ffmpeg/releases/test/{name}{suffix}") for name in ("ffmpeg", "ffprobe")}
        root = self.state / "toolchain/ffmpeg"
        (root / "manifest.json").write_text(json.dumps({
            "paths": {name: str(path) for name, path in binaries.items()},
            "sha256": {name: hashlib.sha256(path.read_bytes()).hexdigest() for name, path in binaries.items()},
        }))
        binaries["ffmpeg"].write_bytes(b"changed binary")
        with (mock.patch.object(toolchain, "probe_system_media_tools", return_value={"ok": False}),
              mock.patch.object(toolchain, "_probe", return_value={"ok": True}) as probe,
              mock.patch.object(toolchain, "_btbn_asset", side_effect=RuntimeError("offline"))):
            self.assertFalse(toolchain.ensure_media_tools(self.state)["ok"])
            probe.assert_not_called()

    def test_exact_verified_ffmpeg_directory_has_priority(self):
        verified = self.state / "verified"
        other = self.state / "other"
        with mock.patch.dict(os.environ, {"PATH": os.pathsep.join((str(other), str(verified)))}):
            toolchain._prepend(verified)
            self.assertEqual(os.environ["PATH"].split(os.pathsep), [str(verified), str(other)])

    def test_job_cannot_nominate_its_own_machine_state(self):
        suffix = ".exe" if os.name == "nt" else ""
        binaries = {name: self.fixture_file(f"toolchain/ffmpeg/releases/test/{name}{suffix}") for name in ("ffmpeg", "ffprobe")}
        release = binaries["ffmpeg"].parent
        paths = {name: str(path) for name, path in binaries.items()}
        (self.state / "toolchain/ffmpeg/manifest.json").write_text(json.dumps({
            "schema_version": 2, "paths": paths, "release": str(release),
            "files_sha256": {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in binaries.values()},
        }))
        job = self.state.parent / "job"
        (job / "plans").mkdir(parents=True)
        (job / "plans/init_state.json").write_text(json.dumps({"machine_state_dir": str(self.state)}))
        with mock.patch.dict(os.environ, {"AAE_STATE_DIR": ""}):
            before = os.environ.get("PATH")
            toolchain.restore_media_path({"tools": paths}, job)
            self.assertEqual(os.environ.get("PATH"), before)

    def test_symlinked_managed_root_cannot_direct_a_crafting_probe(self):
        if os.name == "nt":
            self.skipTest("requires creating a directory symlink")
        name = crafting_apps._binary_name("filmcraft")
        binary = self.fixture_file("untrusted/filmcraft/releases/test/" + name)
        release = binary.parent
        (self.state / "crafting-apps").symlink_to(self.state / "untrusted", target_is_directory=True)
        (release.parent.parent / "install.json").write_text(json.dumps({
            "schema_version": 2, "app": "filmcraft", "path": str(binary), "release": str(release),
            "files_sha256": {name: hashlib.sha256(binary.read_bytes()).hexdigest()},
        }))
        with mock.patch.object(shutil, "which", return_value=None), mock.patch.object(crafting_apps, "probe") as probe:
            self.assertIsNone(crafting_apps.discover("filmcraft", self.state))
            probe.assert_not_called()


class InstallerTests(unittest.TestCase):
    @unittest.skipUnless(os.name != "nt" and shutil.which("bash") and shutil.which("git"), "Bash and Git required")
    def test_fresh_git_install_reports_success_and_installs_package(self):
        self.check_git_install(update=False)

    @unittest.skipUnless(os.name != "nt" and shutil.which("bash") and shutil.which("git"), "Bash and Git required")
    def test_invalid_git_update_preserves_installed_revision(self):
        self.check_git_install(update=True)

    def check_git_install(self, update):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root).resolve()
            repo, project = root / "source", root / "project"
            repo.mkdir()
            project.mkdir()
            subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)

            def commit(message):
                subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
                subprocess.run(["git", "-C", str(repo), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                                "commit", "-qm", message], check=True)

            (repo / "SKILL.md").write_text("---\nname: adobe-autonomous-editor\n---\n")
            (repo / "agents").mkdir()
            (repo / "agents/openai.yaml").write_text("{}\n")
            commit("Installable revision")
            command = ["bash", str(ROOT / "install.sh"), "--project", str(project), "--skip-validation"]
            git_env = {**os.environ, "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": f"url.{repo.as_uri()}.insteadOf",
                       "GIT_CONFIG_VALUE_0": "https://github.com/tkgo11/adobe-autonomous-editor.git"}
            installed = project / ".agents/skills/adobe-autonomous-editor"
            if not update:
                initial = subprocess.run(command, capture_output=True, text=True, env=git_env)
                self.assertEqual(initial.returncode, 0, initial.stderr)
                self.assertTrue((installed / "agents/openai.yaml").is_file())
                return
            installed.parent.mkdir(parents=True)
            subprocess.run(["git", "clone", "-q", repo.as_uri(), str(installed)], check=True)
            baseline = subprocess.check_output(["git", "-C", str(installed), "rev-parse", "HEAD"], text=True)
            (repo / "agents/openai.yaml").unlink()
            commit("Invalid revision")
            update = subprocess.run(command, capture_output=True, text=True, env=git_env)
            self.assertNotEqual(update.returncode, 0)
            self.assertEqual(subprocess.check_output(["git", "-C", str(installed), "rev-parse", "HEAD"], text=True), baseline)
            self.assertTrue((installed / "agents/openai.yaml").is_file())


if __name__ == "__main__":
    unittest.main()
