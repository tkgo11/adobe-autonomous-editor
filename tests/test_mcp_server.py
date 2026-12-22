import asyncio
import json
import os
import socket
import sys
import tempfile
import unittest
from pathlib import Path

import httpx2
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.client.streamable_http import streamable_http_client

ROOT = Path(__file__).resolve().parents[1]
SERVER = ROOT / "runtime/mcp_server.py"


class MCPTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.job = Path(directory.name)
        (self.job / "logs").mkdir()
        (self.job / "logs/execution-report.json").write_text(
            json.dumps({"ok": True, "results": [{"result": {"ok": True, "secret": "private"}}]}), encoding="utf-8"
        )

    async def check_session(self, reader, writer):
        async with ClientSession(reader, writer, read_timeout_seconds=5) as session:
            init = await session.initialize()
            self.assertEqual(init.server_info.name, "Adobe Autonomous Editor")
            listed = await session.list_tools()
            self.assertEqual({tool.name for tool in listed.tools}, {
                "inspect_premiere", "job_execution_status", "find_capabilities", "find_crafting_commands",
                "inspect_crafting", "computer_use_list_tools", "computer_use_call",
            })
            lookup = await session.call_tool("find_capabilities", {"query": "reference", "limit": 1})
            self.assertGreaterEqual(lookup.structured_content["total"], 3)
            self.assertEqual(len(lookup.structured_content["matches"]), 1)
            self.assertEqual(lookup.structured_content["nextOffset"], 1)
            desktop = await session.call_tool("computer_use_list_tools", {})
            self.assertFalse(desktop.is_error)
            self.assertIn("NOT_CONFIGURED", json.dumps(desktop.structured_content))
            unavailable = await session.call_tool("computer_use_call", {
                "tool_name": "click", "arguments": {"x": 1, "y": 1},
            })
            self.assertIn("NOT_CONFIGURED", json.dumps(unavailable.structured_content))
            result = await session.call_tool("job_execution_status", {})
            self.assertFalse(result.is_error)
            self.assertNotIn("private", json.dumps(result.structured_content))
            self.assertEqual(result.structured_content["operations"], 1)
            self.assertEqual(result.structured_content["state"], "LEGACY_UNVERIFIED")
            invalid = await session.call_tool("inspect_premiere", {"operation": "createProject"})
            self.assertTrue(invalid.is_error)
            scoped = await session.call_tool("inspect_premiere", {"operation": "projectState"})
            self.assertIn("PROJECT_SCOPE_REQUIRED", json.dumps(scoped.structured_content))
            resources = await session.list_resources()
            self.assertIn("editor://capabilities", {str(resource.uri) for resource in resources.resources})
            evidence = await session.read_resource("editor://job/execution")
            self.assertIn('"operations":1', evidence.contents[0].text.replace(" ", ""))

    async def test_crafting_tools_provide_schemas_and_enforce_editor_policy(self):
        sys.path.insert(0, str(ROOT / "runtime"))
        from mcp_server import create_server

        server = create_server(self.job, 8766)
        missing = await server.call_tool("find_crafting_commands", {"engine": "filmcraft"})
        self.assertEqual(missing.structured_content["errorCode"], "JOB_NOT_INITIALIZED")
        (self.job / "plans").mkdir()
        matrix = self.job / "plans/capability_matrix.json"
        command = {"advertised": True, "managed": False, "independently_verified": False,
                   "input_schema": {"type": "object", "properties": {"name": {"type": "string"}}}}
        capability = {"routing": {"policy": "crafting-first"}, "crafting_apps": {"filmcraft": {
            "available": True, "version": "fixture", "catalog_probe": {"commands": {"sequence.create": command}},
        }}}
        matrix.write_text(json.dumps(capability), encoding="utf-8")
        catalog = await server.call_tool("find_crafting_commands", {"engine": "filmcraft"})
        self.assertEqual(catalog.structured_content["matches"][0]["id"], "sequence.create")
        schema = await server.call_tool("find_crafting_commands", {
            "engine": "filmcraft", "command": "sequence.create",
        })
        self.assertEqual(schema.structured_content["command"], command)
        unsafe = await server.call_tool("inspect_crafting", {
            "engine": "filmcraft", "command": "sequence.create", "args": {},
        })
        self.assertEqual(unsafe.structured_content["errorCode"], "READ_ONLY_COMMAND_REQUIRED")
        capability["routing"]["policy"] = "adobe-only"
        matrix.write_text(json.dumps(capability), encoding="utf-8")
        denied = await server.call_tool("find_crafting_commands", {"engine": "filmcraft"})
        self.assertEqual(denied.structured_content["errorCode"], "EDITOR_POLICY_EXCLUDES_ENGINE")
        denied_read = await server.call_tool("inspect_crafting", {
            "engine": "filmcraft", "command": "sequence.inspect", "args": {},
        })
        self.assertEqual(denied_read.structured_content["errorCode"], "EDITOR_POLICY_EXCLUDES_ENGINE")

    async def test_verified_status_requires_a_matching_read_only_journal_record(self):
        sys.path.insert(0, str(ROOT / "runtime"))
        from execution_journal import Journal
        from mcp_server import _read_status

        report = {"status": "PLAN_VERIFIED", "ok": True,
                  "results": [{"result": {"ok": True, "outcome": "VERIFIED"}}]}
        (self.job / "logs/execution-report.json").write_text(json.dumps(report), encoding="utf-8")
        self.assertEqual(_read_status(self.job)["state"], "BLOCKED")
        with Journal.open(self.job) as journal:
            journal.record_verified_report(report)
        self.assertEqual(_read_status(self.job)["state"], "PLAN_VERIFIED")

    async def test_official_stdio_client(self):
        settings = StdioServerParameters(command=sys.executable, args=[str(SERVER), "--job-root", str(self.job)])
        async with stdio_client(settings) as (reader, writer):
            await self.check_session(reader, writer)

    async def test_computer_use_preserves_screenshot_and_embedded_resource(self):
        provider = self.job / "desktop_fixture.py"
        provider.write_text('''
from mcp.server.mcpserver import MCPServer
from mcp.types import BlobResourceContents, CallToolResult, EmbeddedResource, ImageContent

server = MCPServer("Desktop fixture")

@server.tool()
def screenshot() -> CallToolResult:
    return CallToolResult(content=[
        ImageContent(type="image", data="aW1hZ2U=", mime_type="image/png"),
        EmbeddedResource(type="resource", resource=BlobResourceContents(
            uri="file:///preview.png", mime_type="image/png", blob="cHJldmlldw==")),
    ])

server.run()
''', encoding="utf-8")
        config = json.dumps({"command": sys.executable, "args": [str(provider)]})
        settings = StdioServerParameters(command=sys.executable, args=[str(SERVER), "--job-root", str(self.job)],
                                        env={"AAE_COMPUTER_USE_MCP": config})
        async with stdio_client(settings) as (reader, writer):
            async with ClientSession(reader, writer, read_timeout_seconds=10) as session:
                await session.initialize()
                result = await session.call_tool("computer_use_call", {"tool_name": "screenshot", "arguments": {}})
        self.assertTrue(result.structured_content["ok"])
        self.assertEqual(result.structured_content["content"], [
            {"type": "image", "mimeType": "image/png", "data": "aW1hZ2U="},
            {"type": "resource", "resource": {
                "uri": "file:///preview.png", "mimeType": "image/png", "blob": "cHJldmlldw=="}},
        ])

    async def test_local_streamable_http_token_and_origin(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        token = "a" * 40
        proc = await asyncio.create_subprocess_exec(
            sys.executable, str(SERVER), "--job-root", str(self.job), "--transport", "streamable-http",
            "--port", str(port), env=os.environ | {"AAE_MCP_TOKEN": token},
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            url = f"http://127.0.0.1:{port}/mcp"
            async with httpx2.AsyncClient(trust_env=False, timeout=2) as http:
                for _ in range(100):
                    try:
                        response = await http.post(url, json={})
                        break
                    except httpx2.TransportError:
                        if proc.returncode is not None:
                            self.fail(f"MCP server exited: {proc.returncode}")
                        await asyncio.sleep(0.05)
                else:
                    self.fail("MCP server did not open loopback listener")
                self.assertEqual(response.status_code, 401)
                response = await http.post(url, headers={"Authorization": f"Bearer {token}", "Origin": "https://example.com"}, json={})
                self.assertEqual(response.status_code, 403)
            async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}, trust_env=False) as http:
                async with streamable_http_client(url, http_client=http) as transport:
                    await self.check_session(*transport)
        finally:
            if proc.returncode is None:
                proc.terminate()
                await asyncio.wait_for(proc.wait(), 5)


if __name__ == "__main__":
    unittest.main()
