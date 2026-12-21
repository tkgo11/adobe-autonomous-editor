"""Native discovery contracts without exposing the licensed desktop."""
from pathlib import Path
import stat
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))
import discover_hosts


class HostDiscoveryTests(unittest.IsolatedAsyncioTestCase):
    def test_artifact_catalog_ignores_reparse_points_at_root_and_inside(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            normal = root / "effect.aex"
            normal.touch()
            redirected = root / "redirected"
            redirected.mkdir()
            (redirected / "hidden.aex").touch()
            original_lstat = Path.lstat

            def lstat(path):
                if path == redirected:
                    return SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
                return original_lstat(path)

            with patch.object(Path, "lstat", lstat):
                report = discover_hosts.artifact_catalog([root, redirected])
            self.assertEqual(report["state"], "DISCOVERED")
            self.assertEqual(report["roots"], [str(root)])
            self.assertEqual([item["path"] for item in report["items"]], [str(normal)])

    def test_executable_discovery_does_not_certify_editing(self):
        with patch.object(discover_hosts, "find_adobe_tools", side_effect=lambda name: ["/fixture", "/older"] if name == "premiere" else []), \
                patch.object(discover_hosts, "product_version", return_value="26.5"):
            products = discover_hosts.inventory_installed()
        self.assertEqual(products["premiere"]["version"], "26.5")
        self.assertEqual(products["premiere"]["editingVerification"], "NOT_RUN")
        self.assertEqual([row["path"] for row in products["premiere"]["installations"]], ["/fixture", "/older"])
        self.assertEqual(products["afterfx"]["discovery"], "NOT_AVAILABLE")

    async def test_failed_premiere_handshake_stops_feature_discovery(self):
        probe = AsyncMock(return_value={"ok": False, "error": "bridge disconnected"})
        with patch.object(discover_hosts, "call", probe):
            report = await discover_hosts.premiere_catalogs("ws://127.0.0.1:8766", "fixture")
        self.assertEqual(report["state"], "BLOCKED")
        self.assertEqual(set(report["catalogs"]), {"hostInfo"})
        self.assertEqual(probe.await_count, 1)

    async def test_premiere_catalog_probes_languages_only_when_api_present(self):
        async def response(uri, secret, operation, args, *options, **kwargs):
            if operation == "capabilities":
                return {"ok": True, "result": {"operationAvailability": {"transcriptionLanguages": "api_present"}}}
            if operation == "transcriptionLanguages":
                self.assertEqual(args, {"includePackAvailability": True})
                return {"ok": False, "error": "No language catalog returned"}
            return {"ok": True, "result": {}}
        with patch.object(discover_hosts, "call", AsyncMock(side_effect=response)):
            report = await discover_hosts.premiere_catalogs("ws://127.0.0.1:8766", "fixture")
        self.assertEqual(report["state"], "PARTIAL")
        self.assertFalse(report["catalogs"]["transcriptionLanguages"]["ok"])
        with patch.object(discover_hosts, "call", AsyncMock(return_value={"ok": True, "result": {}})) as legacy:
            report = await discover_hosts.premiere_catalogs("ws://127.0.0.1:8766", "fixture")
        self.assertEqual(report["state"], "DISCOVERED")
        self.assertNotIn("transcriptionLanguages", {entry.args[2] for entry in legacy.await_args_list})

    def test_missing_ae_installation_does_not_dispatch_jsx(self):
        with patch.object(discover_hosts, "dispatch") as dispatch:
            report = discover_hosts.ae_catalogs(None, 0, 100)
        self.assertEqual(report["state"], "BLOCKED")
        dispatch.assert_not_called()


if __name__ == "__main__":
    unittest.main()
