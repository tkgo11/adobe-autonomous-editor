import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))
import control_surfaces


class ControlSurfaceTests(unittest.TestCase):
    def test_unconfigured_surface_is_explicit(self):
        with patch.dict(control_surfaces.os.environ, {}, clear=True):
            self.assertEqual(control_surfaces.discover()["state"], "NOT_CONFIGURED")

    def test_configured_surface_uses_structured_json(self):
        with patch.dict(control_surfaces.os.environ, {"AAE_COMPUTER_USE_COMMAND": json.dumps(["computer-use"])}, clear=True), \
             patch.object(control_surfaces.shutil, "which", return_value="computer-use"), \
             patch.object(control_surfaces.subprocess, "run", return_value=type("Run", (), {"returncode": 0, "stdout": '{"ok":true}', "stderr": ""})()) as run:
            self.assertEqual(control_surfaces.request({"action": "get_screenshot"}), {"ok": True})
        self.assertEqual(json.loads(run.call_args.kwargs["input"])["action"], "get_screenshot")

    def test_mcp_configuration_is_validated_and_optional(self):
        with patch.dict(control_surfaces.os.environ, {}, clear=True):
            self.assertIsNone(control_surfaces.mcp_configuration())
        encoded = json.dumps({"command": "computer-use", "args": ["stdio"]})
        with patch.dict(control_surfaces.os.environ, {"AAE_COMPUTER_USE_MCP": encoded}, clear=True):
            self.assertEqual(control_surfaces.mcp_configuration(), {"command": "computer-use", "args": ["stdio"]})

    def test_stdio_mcp_discovery_does_not_start_server(self):
        encoded = json.dumps({"command": "computer-use", "args": ["stdio"]})
        with patch.dict(control_surfaces.os.environ, {"AAE_COMPUTER_USE_MCP": encoded}, clear=True), \
             patch.object(control_surfaces.shutil, "which", return_value="computer-use"):
            result = control_surfaces.discover()
        self.assertEqual(result["transport"], "stdio-mcp")
        self.assertEqual(result["connectivity"], "NOT_TESTED")


if __name__ == "__main__":
    unittest.main()
