#!/usr/bin/env python3
"""Job-bound MCP inspection over stdio or authenticated loopback HTTP."""
from __future__ import annotations

import argparse
from contextlib import closing
import hmac
import json
import os
from pathlib import Path
import sqlite3
import stat
from typing import Any, Literal
from typing_extensions import TypedDict

from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from starlette.responses import PlainTextResponse

from execution_journal import Journal
from operation_contracts import validate_action
from rpc_client import call
from control_surfaces import mcp_configuration


Inspection = Literal[
    "ping", "hostInfo", "capabilities", "projectState", "listProjectItems",
    "listTimeline", "listCaptionTracks", "getSequenceSettings", "listVideoEffects", "listAudioEffects",
    "listVideoTransitions", "transcriptionLanguages", "encoderStatus",
]
PROJECT_INSPECTIONS = frozenset({"projectState", "listProjectItems", "listTimeline", "listCaptionTracks",
                                 "getSequenceSettings"})
READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
REGISTRY = Path(__file__).resolve().parents[1] / "docs/audit/capability-registry.json"
MAX_REPORT_BYTES = 8 * 1024 * 1024


class JobStatus(TypedDict):
    state: str
    operations: int


def _job_file(job: Path, relative_path: str) -> Path:
    path = job / relative_path
    for segment in (path, *path.parents):
        if segment == job:
            break
        try:
            info = segment.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("Job evidence cannot be read through redirected paths")
    return path


def _read_status(job: Path) -> JobStatus:
    try:
        path = _job_file(job, "logs/execution-report.json")
        with path.open("rb") as handle:
            raw = handle.read(MAX_REPORT_BYTES + 1)
        if len(raw) > MAX_REPORT_BYTES:
            raise ValueError("Execution report exceeds size limit")
        report = json.loads(raw)
        if not isinstance(report, dict) or type(report.get("ok")) is not bool or not isinstance(report.get("results"), list):
            raise ValueError("Invalid execution report")
    except FileNotFoundError:
        return {"state": "NOT_RECORDED", "operations": 0}
    except (OSError, ValueError):
        return {"state": "BLOCKED", "operations": 0}
    status = report.get("status")
    if status not in ("EXECUTING", "VERIFYING", "FAILED", "UNKNOWN_OUTCOME", "CANCELLED", "PLAN_VERIFIED"):
        status = "LEGACY_UNVERIFIED"
    elif status == "PLAN_VERIFIED" and (
        not report["ok"] or not report["results"] or
        any(not isinstance(row, dict) or not isinstance(row.get("result"), dict) or
            row["result"].get("ok") is not True or row["result"].get("outcome") != "VERIFIED"
            for row in report["results"])
    ):
        status = "BLOCKED"
    if status == "PLAN_VERIFIED":
        try:
            database = _job_file(job, "runtime/execution-journal.sqlite3")
            with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as connection:
                if not Journal(connection).has_verified_report(report):
                    status = "BLOCKED"
        except (OSError, ValueError, sqlite3.Error):
            status = "BLOCKED"
    if status in ("EXECUTING", "VERIFYING"):
        status = f"LAST_RECORDED_{status}"
    return {"state": status, "operations": len(report["results"])}


def create_server(job: Path, control_port: int, project_guid: str | None = None) -> MCPServer:
    server = MCPServer("Adobe Autonomous Editor", version="0.1.0")

    @server.tool(annotations=READ_ONLY, structured_output=True)
    async def inspect_premiere(
        operation: Inspection,
        sequence_guid: str | None = None,
    ) -> dict[str, Any]:
        """Inspect the job's local Premiere bridge without launching or editing the host."""
        args = {}
        if operation in PROJECT_INSPECTIONS:
            if not project_guid:
                return {"ok": False, "errorCode": "PROJECT_SCOPE_REQUIRED"}
            args["projectGuid"] = project_guid
        if sequence_guid is not None:
            args["sequenceGuid"] = sequence_guid
        try:
            validate_action({"engine": "premiere", "op": operation, "args": args}, "inspect_premiere", strict=True)
            path = _job_file(job, "runtime/bridge-secret.txt")
            with path.open("rb") as handle:
                secret = handle.read(512).decode("utf-8").strip()
            if not secret or len(secret) >= 512:
                raise ValueError("Invalid bridge secret")
        except SystemExit:
            return {"ok": False, "errorCode": "INVALID_OPERATION"}
        except (OSError, ValueError):
            return {"ok": False, "errorCode": "BRIDGE_SECRET_UNAVAILABLE"}
        reply = await call(f"ws://127.0.0.1:{control_port}", secret, operation, args, 10, open_timeout=2, close_timeout=1)
        if not reply["ok"]:
            return {key: reply[key] for key in ("ok", "error", "errorCode", "outcome") if key in reply}
        return {"ok": True, "result": reply["result"], "outcome": reply["outcome"]}

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True,
                                            openWorldHint=True), structured_output=True)
    async def computer_use_list_tools() -> dict[str, Any]:
        """List tools from an optional operator-configured Computer Use MCP server."""
        configuration = mcp_configuration()
        if not configuration:
            return {"ok": False, "state": "NOT_CONFIGURED", "tools": []}
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        try:
            async with stdio_client(StdioServerParameters(**configuration)) as (reader, writer):
                async with ClientSession(reader, writer) as session:
                    await session.initialize()
                    result = await session.list_tools()
            return {"ok": True, "tools": [tool.model_dump(mode="json") for tool in result.tools]}
        except Exception as exc:
            return {"ok": False, "state": "UNAVAILABLE", "error": type(exc).__name__, "tools": []}

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False,
                                            openWorldHint=True), structured_output=True)
    async def computer_use_call(tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """Call a named tool on the optional operator-configured Computer Use MCP server."""
        configuration = mcp_configuration()
        if not configuration:
            return {"ok": False, "state": "NOT_CONFIGURED"}
        if not isinstance(tool_name, str) or not tool_name or len(tool_name) > 128 or not isinstance(arguments, dict):
            return {"ok": False, "errorCode": "INVALID_REQUEST"}
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        try:
            async with stdio_client(StdioServerParameters(**configuration)) as (reader, writer):
                async with ClientSession(reader, writer) as session:
                    await session.initialize()
                    listed = await session.list_tools()
                    if tool_name not in {tool.name for tool in listed.tools}:
                        return {"ok": False, "errorCode": "UNKNOWN_TOOL"}
                    result = await session.call_tool(tool_name, arguments)
            return {"ok": not result.is_error, "isError": result.is_error,
                    "structuredContent": result.structured_content,
                    "content": [{"type": item.type, **({"text": item.text} if getattr(item, "text", None) is not None else {})}
                                for item in result.content]}
        except Exception as exc:
            return {"ok": False, "state": "UNAVAILABLE", "error": type(exc).__name__}

    @server.tool(annotations=READ_ONLY)
    def job_execution_status() -> JobStatus:
        """Read the configured job's persisted plan status and operation count."""
        return _read_status(job)

    @server.tool(annotations=READ_ONLY, structured_output=True)
    def find_capabilities(query: str = "", offset: int = 0, limit: int = 20) -> dict[str, Any]:
        """Find capability IDs by application, surface or name. Use the full registry for detailed contracts."""
        if len(query) > 200 or offset < 0 or not 1 <= limit <= 50:
            return {"ok": False, "errorCode": "INVALID_QUERY"}
        registry = json.loads(REGISTRY.read_text(encoding="utf-8"))
        terms = query.casefold().split()
        rows = []
        for row in registry["capabilities"]:
            searchable = " ".join(row[key] for key in ("id", "name", "application", "category")).casefold()
            if all(term in searchable for term in terms):
                rows.append(row)
        fields = ("id", "name", "application", "implementation_status", "verification_status", "host_observations")
        matches = [{key: row[key] for key in fields if key in row} for row in rows[offset:offset + limit]]
        return {"ok": True, "total": len(rows), "matches": matches,
                "nextOffset": offset + limit if offset + limit < len(rows) else None}

    @server.resource("editor://job/execution", mime_type="application/json")
    def job_execution_resource() -> str:
        """Persisted plan status for this server's configured job."""
        return json.dumps(_read_status(job))

    @server.resource("editor://capabilities", mime_type="application/json")
    def capability_resource() -> str:
        """Repository capability registry with implementation and verification status."""
        return REGISTRY.read_text(encoding="utf-8")

    return server


def run_http(server: MCPServer, port: int, token: str) -> None:
    import uvicorn

    app = server.streamable_http_app(
        transport_security=TransportSecuritySettings(
            allowed_hosts=[f"127.0.0.1:{port}", f"localhost:{port}"], allowed_origins=[]
        ),
        max_request_body_size=128 * 1024,
        max_sessions=32,
        session_idle_timeout=300,
    )
    expected = b"Bearer " + token.encode("ascii")

    async def authenticated(scope, receive, send):
        if scope["type"] == "http":
            headers = scope["headers"]
            if any(key == b"origin" for key, _ in headers):
                await PlainTextResponse("Browser origins are disabled", status_code=403)(scope, receive, send)
                return
            authorization = [value for key, value in headers if key == b"authorization"]
            if len(authorization) != 1 or not hmac.compare_digest(authorization[0], expected):
                await PlainTextResponse("Unauthorized", status_code=401)(scope, receive, send)
                return
        await app(scope, receive, send)

    uvicorn.run(authenticated, host="127.0.0.1", port=port, proxy_headers=False, limit_concurrency=64, access_log=False)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--job-root", type=Path, required=True)
    parser.add_argument("--control-port", type=int, default=8766)
    parser.add_argument("--project-guid", help="Allow project inspection of this operator-selected Premiere project only")
    parser.add_argument("--transport", choices=("stdio", "streamable-http"), default="stdio")
    parser.add_argument("--port", type=int, default=8877)
    options = parser.parse_args()
    if not options.job_root.is_dir() or not all(1024 <= port <= 65535 for port in (options.port, options.control_port)):
        parser.error("A job directory and valid unprivileged ports are required")
    server = create_server(options.job_root.resolve(), options.control_port, options.project_guid)
    if options.transport == "stdio":
        server.run()
    else:
        token = os.environ.get("AAE_MCP_TOKEN", "")
        if len(token) < 32 or not token.isascii() or not token.isprintable() or any(char.isspace() for char in token):
            parser.error("Set AAE_MCP_TOKEN to a random ASCII token of at least 32 characters")
        run_http(server, options.port, token)


if __name__ == "__main__":
    main()
