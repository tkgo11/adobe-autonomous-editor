#!/usr/bin/env python3
"""Loopback RPC broker between an external AI agent and the Premiere UXP bridge.

Premiere UXP can be a WebSocket client, not a server. This broker therefore exposes:
  * :8765 - Premiere bridge endpoint
  * :8766 - controller/agent endpoint

Both sides authenticate with the same machine-local secret, copied into each job runtime state. No arbitrary code execution is
accepted by the UXP bridge; only explicit registered operations are forwarded.
"""
from __future__ import annotations

import argparse
import asyncio
import hmac
import json
import logging
import math
import os
import signal
import tempfile
import time
import uuid
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any

from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

from operation_contracts import PREMIERE_READS

LOG = logging.getLogger(__name__)
PROTOCOL_VERSION = 2
MAX_TIMEOUT = 24 * 60 * 60


@dataclass
class BrokerState:
    started_at: float
    premiere_connected: bool = False
    premiere_info: dict[str, Any] | None = None
    premiere_last_seen: float | None = None
    forwarded_requests: int = 0
    failed_requests: int = 0
    discarded_responses: int = 0
    pending_requests: int = 0


class Broker:
    def __init__(self, secret: str, state_path: Path | None, premiere_port: int, control_port: int):
        self.secret = secret
        self.state_path = state_path
        self.premiere_port = premiere_port
        self.control_port = control_port
        self.state = BrokerState(started_at=time.time())
        self.premiere_ws = None
        self.premiere_lock = asyncio.Lock()
        self.connection_lock = asyncio.Lock()
        self.generation = 0
        self.bridge_protocol = None
        self.pending = {}
        self.instance_id = uuid.uuid4().hex

    def _status_payload(self):
        return asdict(self.state) | {
            "premiere_port": self.premiere_port,
            "control_port": self.control_port,
            "pid": os.getpid(),
            "instance_id": self.instance_id,
            "protocol": PROTOCOL_VERSION,
            "generation": self.generation,
        }

    def _write_state(self):
        if not self.state_path:
            return
        tmp = None
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.state_path.parent, delete=False
            ) as handle:
                tmp = Path(handle.name)
                json.dump(self._status_payload(), handle, indent=2)
            os.replace(tmp, self.state_path)
        except OSError as exc:
            LOG.warning("Cannot persist broker status: %s", exc)
        finally:
            if tmp is not None:
                tmp.unlink(missing_ok=True)


    def _authorized(self, provided) -> bool:
        try:
            return hmac.compare_digest(str(provided or ""), self.secret)
        except TypeError:
            # compare_digest rejects non-ASCII str; an exotic secret is simply wrong.
            return False

    async def premiere_handler(self, ws):
        try:
            raw = await asyncio.wait_for(ws.recv(), timeout=10)
            hello = json.loads(raw)
            if not isinstance(hello, dict) or hello.get("type") != "hello" or not self._authorized(hello.get("secret")):
                await ws.close(code=4001, reason="authentication failed")
                return
            protocols = hello.get("protocols")
            protocol = 1 if "protocols" not in hello else PROTOCOL_VERSION
            if "protocols" in hello and (not isinstance(protocols, list) or PROTOCOL_VERSION not in protocols):
                await ws.close(code=4003, reason="no compatible RPC protocol")
                return
            async with self.connection_lock:
                if self.premiere_ws is not None:
                    await self.premiere_ws.close(code=4002, reason="replaced by new Premiere bridge")
                self.generation += 1
                generation = self.generation
                if protocol == PROTOCOL_VERSION:
                    await ws.send(json.dumps({"type": "helloAck", "protocol": protocol, "generation": generation}))
                self.premiere_ws = ws
                self.bridge_protocol = protocol
                self.state.premiere_connected = True
                self.state.premiere_info = {
                    "premiereVersion": hello.get("premiereVersion"),
                    "uxpVersion": hello.get("uxpVersion"),
                    "bridgeVersion": hello.get("bridgeVersion"),
                    "capabilities": hello.get("capabilities", []),
                    "protocol": protocol,
                }
                self.state.premiere_last_seen = time.time()
                self._write_state()
            async for raw in ws:
                try:
                    response = json.loads(raw)
                except (ValueError, UnicodeError):
                    response = {}
                request_id = response.get("id") if isinstance(response, dict) else None
                entry = self.pending.get(request_id) if isinstance(request_id, str) else None
                if (
                    entry is not None
                    and entry[0] is ws
                    and not entry[2].done()
                    and type(response.get("ok")) is bool
                    and (protocol == 1 or all(response.get(key) == entry[1][key] for key in ("session", "generation", "protocol")))
                ):
                    entry[2].set_result(response)
                    self.state.premiere_last_seen = time.time()
                else:
                    self.state.discarded_responses += 1
                self._write_state()
        except (ConnectionClosed, asyncio.TimeoutError, ValueError, UnicodeError) as exc:
            LOG.debug("Premiere connection ended: %s", type(exc).__name__)
        finally:
            for connection, _, future in tuple(self.pending.values()):
                if connection is ws and not future.done():
                    future.set_result(None)
            if self.premiere_ws is ws:
                self.premiere_ws = None
                self.bridge_protocol = None
                self.state.premiere_connected = False
                self._write_state()

    @staticmethod
    def _error(message, outcome="NOT_DISPATCHED"):
        return {"ok": False, "error": message, "outcome": outcome}

    async def _forward_to_premiere(self, request: dict[str, Any], session: str) -> dict[str, Any]:
        timeout = request.get("timeout", 60)
        if type(timeout) not in (int, float) or not 0 < timeout <= MAX_TIMEOUT or not math.isfinite(timeout):
            return self._error("Invalid RPC timeout")
        deadline = asyncio.get_running_loop().time() + timeout
        try:
            await asyncio.wait_for(self.premiere_lock.acquire(), timeout)
        except asyncio.TimeoutError:
            return self._error("Premiere was busy before dispatch")
        try:
            ws = self.premiere_ws
            remaining = deadline - asyncio.get_running_loop().time()
            if ws is None:
                return self._error("Premiere bridge is not connected")
            if remaining <= 0:
                return self._error("Premiere was busy before dispatch")
            if self.bridge_protocol != PROTOCOL_VERSION and request["op"] not in PREMIERE_READS:
                return self._error("Premiere mutations require a version 2 bridge") | {"errorCode": "BRIDGE_UPGRADE_REQUIRED"}
            protocol = self.bridge_protocol
            request_id = uuid.uuid4().hex
            payload = {"id": request_id, "op": request["op"], "args": request.get("args", {})}
            if self.bridge_protocol == PROTOCOL_VERSION:
                payload.update(protocol=PROTOCOL_VERSION, session=session, generation=self.generation,
                               dispatchDeadlineMs=int((time.time() + remaining) * 1000))
            future = asyncio.get_running_loop().create_future()
            self.pending[request_id] = (ws, payload, future)
            self.state.pending_requests = len(self.pending)
            self._write_state()
            try:
                await asyncio.wait_for(ws.send(json.dumps(payload)), timeout=remaining)
                remaining = deadline - asyncio.get_running_loop().time()
                response = await asyncio.wait_for(future, timeout=remaining)
                if response is None:
                    raise ConnectionError("Premiere disconnected")
                self.state.forwarded_requests += 1
                return {key: response[key] for key in ("ok", "result", "error", "stack") if key in response} | {
                    "outcome": "RESPONSE_RECEIVED", "bridgeProtocol": protocol,
                }
            except (ConnectionClosed, ConnectionError, asyncio.TimeoutError) as exc:
                self.state.failed_requests += 1
                return self._error(f"Premiere RPC outcome is uncertain ({type(exc).__name__})", "UNKNOWN_OUTCOME")
            finally:
                self.pending.pop(request_id, None)
                self.state.pending_requests = len(self.pending)
                self._write_state()
        finally:
            self.premiere_lock.release()

    async def control_handler(self, ws):
        connection_session = uuid.uuid4().hex
        try:
            async for raw in ws:
                try:
                    req = json.loads(raw)
                except (ValueError, UnicodeError):
                    await ws.send(json.dumps(self._error("invalid JSON")))
                    continue
                if not isinstance(req, dict):
                    await ws.send(json.dumps(self._error("Request must be a JSON object")))
                    continue
                op = req.get("op")
                request_id = req.get("id")
                protocol = req.get("protocol", 1)
                session = req.get("session")
                envelope = {"id": request_id}
                if protocol == PROTOCOL_VERSION:
                    envelope.update(protocol=PROTOCOL_VERSION, session=session)
                if not self._authorized(req.get("secret")):
                    result = self._error("authentication failed") | {"errorCode": "AUTHENTICATION_FAILED"}
                elif protocol not in (1, PROTOCOL_VERSION) or (protocol == PROTOCOL_VERSION and not isinstance(session, str)):
                    result = self._error("No compatible controller RPC protocol")
                elif not isinstance(request_id, str) or not request_id or not isinstance(op, str) or not op or not isinstance(req.get("args", {}), dict):
                    result = self._error("Invalid RPC request envelope")
                elif op == "broker.status":
                    result = {"ok": True, "result": self._status_payload(), "outcome": "RESPONSE_RECEIVED"}
                else:
                    result = await self._forward_to_premiere(req, connection_session)
                await ws.send(json.dumps(envelope | result))
        except ConnectionClosed:
            return


async def amain(args):
    secret = args.secret
    if args.secret_file:
        secret = Path(args.secret_file).read_text(encoding="utf-8").strip()
    if not secret:
        raise SystemExit("A non-empty --secret or --secret-file is required")
    broker = Broker(secret, Path(args.state) if args.state else None, args.premiere_port, args.control_port)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (getattr(signal, "SIGINT", None), getattr(signal, "SIGTERM", None)):
        if sig is not None:
            try:
                loop.add_signal_handler(sig, stop.set)
            except NotImplementedError:
                pass
    async with serve(broker.premiere_handler, args.host, args.premiere_port, max_size=8 * 1024 * 1024), \
               serve(broker.control_handler, args.host, args.control_port, max_size=8 * 1024 * 1024):
        broker._write_state()
        await stop.wait()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--premiere-port", type=int, default=8765)
    ap.add_argument("--control-port", type=int, default=8766)
    ap.add_argument("--secret", default=None)
    ap.add_argument("--secret-file", default=None)
    ap.add_argument("--state", default=None)
    args = ap.parse_args()
    if args.host not in {"127.0.0.1", "::1"}:
        ap.error("The RPC broker must bind to a loopback address")
    asyncio.run(amain(args))


if __name__ == "__main__":
    main()
