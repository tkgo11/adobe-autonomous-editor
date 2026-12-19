"""Exercise broker correlation over real WebSocket connections."""
import asyncio
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from websockets.asyncio.client import connect
from websockets.asyncio.server import serve

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))
from orchestrator import Broker
from rpc_client import call


class CorrelationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.broker = Broker("test-secret", None, 0, 0)
        self.bridge_uri = await self.listen(self.broker.premiere_handler)
        self.control_uri = await self.listen(self.broker.control_handler)

    async def listen(self, handler):
        server = await serve(handler, "127.0.0.1", 0, close_timeout=1)
        self.addAsyncCleanup(server.wait_closed)
        self.addCleanup(server.close)
        return f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"

    async def bridge(self, versions=None):
        ws = await connect(self.bridge_uri, close_timeout=1, proxy=None)
        self.addAsyncCleanup(ws.close)
        hello = {"type": "hello", "secret": "test-secret"}
        if versions is not None:
            hello["protocols"] = versions
        await ws.send(json.dumps(hello))
        if versions is not None:
            ack = json.loads(await asyncio.wait_for(ws.recv(), 2))
            self.assertEqual(ack["protocol"], 2)
        for _ in range(100):
            if self.broker.premiere_ws is not None:
                return ws
            await asyncio.sleep(0.01)
        self.fail("bridge did not connect")

    def controller(self, op, timeout=3):
        return asyncio.create_task(call(self.control_uri, "test-secret", op, {}, timeout))

    async def request(self, ws):
        return json.loads(await asyncio.wait_for(ws.recv(), 2))

    async def respond(self, ws, request, result, **overrides):
        frame = {k: v for k, v in request.items() if k in {"id", "protocol", "session", "generation"}}
        await ws.send(json.dumps(frame | {"ok": True, "result": result} | overrides))

    async def test_delayed_and_duplicate_replies_cannot_satisfy_new_clients(self):
        ws = await self.bridge()
        first = self.controller("ping", timeout=1)
        stale = await self.request(ws)
        self.assertEqual((await first)["outcome"], "UNKNOWN_OUTCOME")
        second = self.controller("hostInfo")
        request = await self.request(ws)
        await self.respond(ws, stale, "stale")
        await self.respond(ws, request, "second")
        self.assertEqual((await second)["result"], "second")
        third = self.controller("capabilities")
        third_request = await self.request(ws)
        await self.respond(ws, request, "duplicate")
        await self.respond(ws, third_request, "third")
        self.assertEqual((await third)["result"], "third")

    async def test_legacy_bridge_keeps_inspection_but_refuses_mutations(self):
        ws = await self.bridge()
        denied = await call(self.control_uri, "test-secret", "createProject", {}, 1)
        self.assertEqual(denied["outcome"], "NOT_DISPATCHED")
        self.assertEqual(denied["errorCode"], "BRIDGE_UPGRADE_REQUIRED")
        probe = self.controller("ping")
        request = await self.request(ws)
        self.assertEqual(request["op"], "ping")
        await self.respond(ws, request, {"pong": True})
        self.assertEqual((await probe)["bridgeProtocol"], 1)

    async def test_versioned_bridge_ignores_wrong_generation_and_session(self):
        ws = await self.bridge([2])
        first = self.controller("first")
        request = await self.request(ws)
        await self.respond(ws, request, "wrong session", session="other")
        await self.respond(ws, request, "wrong generation", generation=-1)
        await self.respond(ws, request, "correct")
        self.assertEqual((await first)["result"], "correct")

    async def test_reconnection_and_concurrent_clients(self):
        ws = await self.bridge([2])
        old = self.controller("disconnected")
        old_request = await self.request(ws)
        new_ws = await self.bridge([2])
        self.assertEqual((await old)["outcome"], "UNKNOWN_OUTCOME")
        calls = {name: self.controller(name) for name in ("one", "two")}
        request = await self.request(new_ws)
        self.assertNotEqual(old_request["generation"], request["generation"])
        await self.respond(new_ws, old_request, "stale")
        await self.respond(new_ws, request, request["op"])
        request = await self.request(new_ws)
        await self.respond(new_ws, request, request["op"])
        for op, task in calls.items():
            self.assertEqual((await task)["result"], op)

    async def test_client_rejects_wrong_controller_reply(self):
        async def wrong_reply(ws):
            request = json.loads(await ws.recv())
            await ws.send(json.dumps(request | {"id": "wrong", "ok": True, "result": "stale"}))

        uri = await self.listen(wrong_reply)
        result = await call(uri, "test-secret", "ping", {}, 1)
        self.assertFalse(result["ok"])
        self.assertEqual(result["outcome"], "UNKNOWN_OUTCOME")

    async def test_non_loopback_destination_is_rejected_before_connecting(self):
        with patch("rpc_client.DirectConnect") as connect_attempt:
            result = await call("wss://example.com:443", "test-secret", "ping", {}, 1)
        connect_attempt.assert_not_called()
        self.assertEqual(result["outcome"], "NOT_DISPATCHED")
        self.assertEqual(result["errorCode"], "INVALID_REQUEST")

    async def test_incompatible_bridge_cannot_replace_current_connection(self):
        current = await self.bridge([2])
        incompatible = await connect(self.bridge_uri, close_timeout=1, proxy=None)
        self.addAsyncCleanup(incompatible.close)
        await incompatible.send(json.dumps({"type": "hello", "secret": "test-secret", "protocols": [999]}))
        # The close frame can arrive before the Windows client observes TCP EOF.
        async with asyncio.timeout(5):
            while incompatible.protocol.close_rcvd is None:
                await asyncio.sleep(0.01)
        self.assertEqual(incompatible.protocol.close_rcvd.code, 4003)
        task = self.controller("ping")
        request = await self.request(current)
        await self.respond(current, request, "still connected")
        self.assertEqual((await task)["result"], "still connected")


if __name__ == "__main__":
    unittest.main()
