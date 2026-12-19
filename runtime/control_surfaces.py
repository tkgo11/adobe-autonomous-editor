"""Optional desktop control-surface discovery without a provider dependency.

The native Adobe APIs remain the preferred surfaces. An operator may expose a
Computer Use MCP-compatible JSON command through ``AAE_COMPUTER_USE_COMMAND``.
The command receives one JSON request on stdin and returns one JSON response on
stdout. No provider name or endpoint is embedded in the runtime.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess


MAX_MCP_CONFIG_BYTES = 8192


def mcp_configuration() -> dict | None:
    """Load an optional MCP stdio server definition from environment JSON."""
    raw = os.environ.get("AAE_COMPUTER_USE_MCP", "")
    if not raw or len(raw.encode("utf-8")) > MAX_MCP_CONFIG_BYTES:
        return None
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(value, dict) or set(value) - {"command", "args", "env", "cwd"}:
        return None
    if not isinstance(value.get("command"), str) or not value["command"].strip():
        return None
    args, environment, cwd = value.get("args", []), value.get("env"), value.get("cwd")
    if not isinstance(args, list) or not all(isinstance(item, str) for item in args):
        return None
    if environment is not None and (not isinstance(environment, dict) or not all(
        isinstance(key, str) and isinstance(item, str) for key, item in environment.items()
    )):
        return None
    if cwd is not None and (not isinstance(cwd, str) or not Path(cwd).is_dir()):
        return None
    return {"command": value["command"], "args": args,
            **({"env": environment} if environment is not None else {}),
            **({"cwd": cwd} if cwd is not None else {})}


def _configured_command() -> list[str] | None:
    raw = os.environ.get("AAE_COMPUTER_USE_COMMAND", "").strip()
    if not raw:
        return None
    try:
        command = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(command, list) or not command or not all(isinstance(part, str) and part for part in command):
        return None
    return command


def discover() -> dict:
    mcp = mcp_configuration()
    if mcp is not None:
        executable = shutil.which(mcp["command"]) or (mcp["command"] if Path(mcp["command"]).is_file() else None)
        return {"state": "CONFIGURED" if executable else "UNAVAILABLE", "transport": "stdio-mcp",
                "provider": None, "command": mcp["command"], "connectivity": "NOT_TESTED"}
    command = _configured_command()
    if command is None:
        return {"state": "NOT_CONFIGURED", "provider": None, "command": None}
    executable = shutil.which(command[0]) or (command[0] if Path(command[0]).is_file() else None)
    if executable is None:
        return {"state": "UNAVAILABLE", "provider": command[0], "command": command, "error": "command_not_found"}
    return {"state": "CONFIGURED", "provider": command[0], "command": command}


def request(payload: dict, timeout: float = 30) -> dict:
    surface = discover()
    if surface.get("transport") == "stdio-mcp":
        return {"ok": False, "state": "USE_MCP_CLIENT", "error": "Use computer_use_call through the editor MCP server"}
    if surface["state"] != "CONFIGURED":
        return {"ok": False, "state": surface["state"], "error": "Computer Use surface is not configured"}
    if not isinstance(payload, dict) or not isinstance(payload.get("action"), str):
        return {"ok": False, "error": "Computer Use request requires an action"}
    try:
        result = subprocess.run(surface["command"], input=json.dumps(payload, ensure_ascii=False) + "\n",
                                text=True, capture_output=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"ok": False, "state": "FAILED", "error": type(exc).__name__}
    if result.returncode:
        return {"ok": False, "state": "FAILED", "returncode": result.returncode,
                "error": result.stderr[-2000:] or "Computer Use command failed"}
    try:
        response = json.loads(result.stdout)
    except (TypeError, ValueError):
        return {"ok": False, "state": "FAILED", "error": "Computer Use returned invalid JSON"}
    if not isinstance(response, dict):
        return {"ok": False, "state": "FAILED", "error": "Computer Use returned a non-object response"}
    return response
