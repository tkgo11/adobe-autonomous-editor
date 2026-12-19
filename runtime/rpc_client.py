#!/usr/bin/env python3
"""CLI client for Autonomous Editor's local broker."""
from __future__ import annotations
import argparse, asyncio, errno, json, uuid
from pathlib import Path
from websockets.asyncio.client import connect as WebSocketConnect
from websockets.exceptions import WebSocketException

from broker_util import local_control_uri


class DirectConnect(WebSocketConnect):
    def process_redirect(self, exc):
        # A redirected socket is outside the configured broker handshake.
        return exc

async def call(uri: str, secret: str, op: str, args: dict, timeout: float, open_timeout=None, close_timeout=None):
    kwargs = {"max_size": 8 * 1024 * 1024, "proxy": None}
    if open_timeout is not None:
        kwargs["open_timeout"] = open_timeout
    if close_timeout is not None:
        kwargs["close_timeout"] = close_timeout
    envelope = {"id": uuid.uuid4().hex, "session": uuid.uuid4().hex, "protocol": 2}
    try:
        uri = local_control_uri(uri)
        request = json.dumps(envelope | {"secret": secret, "op": op, "args": args, "timeout": timeout}, allow_nan=False)
    except (TypeError, ValueError):
        return envelope | {
            "ok": False, "error": "Invalid loopback RPC destination or arguments",
            "outcome": "NOT_DISPATCHED", "errorCode": "INVALID_REQUEST",
        }
    sent = False
    try:
        async with DirectConnect(uri, **kwargs) as ws:
            sent = True
            await ws.send(request)
            response = json.loads(await asyncio.wait_for(ws.recv(), timeout=timeout + 5))
            if (
                not isinstance(response, dict)
                or any(response.get(key) != expected for key, expected in envelope.items())
                or type(response.get("ok")) is not bool
                or response.get("outcome") not in ("NOT_DISPATCHED", "UNKNOWN_OUTCOME", "RESPONSE_RECEIVED")
            ):
                return envelope | {"ok": False, "error": "Uncorrelated or invalid broker response", "outcome": "UNKNOWN_OUTCOME"}
            return response
    except (OSError, WebSocketException, asyncio.TimeoutError, ValueError) as exc:
        refused = isinstance(exc, ConnectionRefusedError) or getattr(exc, "errno", None) in {errno.ECONNREFUSED, 10061}
        return envelope | {
            "errorCode": "CONNECTION_REFUSED" if refused and not sent else "TRANSPORT_ERROR",
            "ok": False,
            "error": f"Broker RPC failed ({type(exc).__name__})",
            "outcome": "UNKNOWN_OUTCOME" if sent else "NOT_DISPATCHED",
        }

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("op")
    ap.add_argument("--args", default="{}", help="JSON object")
    ap.add_argument("--args-file")
    ap.add_argument("--secret")
    ap.add_argument("--secret-file")
    ap.add_argument("--uri", default="ws://127.0.0.1:8766")
    ap.add_argument("--timeout", type=float, default=60)
    ns = ap.parse_args()
    secret = ns.secret or (Path(ns.secret_file).read_text(encoding="utf-8").strip() if ns.secret_file else None)
    if not secret:
        raise SystemExit("--secret or --secret-file required")
    args = json.loads(Path(ns.args_file).read_text(encoding="utf-8")) if ns.args_file else json.loads(ns.args)
    result = asyncio.run(call(ns.uri, secret, ns.op, args, ns.timeout))
    print(json.dumps(result, indent=2, ensure_ascii=False))
    raise SystemExit(0 if result.get("ok") else 2)

if __name__ == "__main__":
    main()
