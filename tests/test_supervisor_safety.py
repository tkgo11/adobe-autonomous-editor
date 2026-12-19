import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))
from broker_util import broker_command
from supervisor import broker_start_allowed, premiere_launch_allowed


class SupervisorSafetyTests(unittest.TestCase):
    def test_connected_bridge_is_not_relaunched_when_a_ping_fails(self):
        status = {"ok": True, "result": {"premiere_connected": True, "pending_requests": 1}}
        self.assertFalse(premiere_launch_allowed(status, {"ok": False}))

    def test_disconnected_bridge_may_be_launched_only_with_positive_status(self):
        self.assertTrue(premiere_launch_allowed({"ok": True, "result": {"premiere_connected": False}}, {}))
        self.assertFalse(premiere_launch_allowed({"ok": True, "result": {}}, {}))
        self.assertFalse(premiere_launch_allowed({"ok": False}, {}))

    def test_only_connection_refusal_allows_broker_start(self):
        self.assertTrue(broker_start_allowed({"ok": False, "outcome": "NOT_DISPATCHED", "errorCode": "CONNECTION_REFUSED"}))
        for code in ("AUTHENTICATION_FAILED", "TRANSPORT_ERROR", None):
            self.assertFalse(broker_start_allowed({"ok": False, "outcome": "NOT_DISPATCHED", "errorCode": code}))

    def test_reserved_port_and_non_origin_uris_are_rejected(self):
        for uri in ("ws://127.0.0.1:8765", "ws://127.0.0.1:0", "ws://localhost:8080/other", "ws://user@localhost:8080"):
            with self.subTest(uri=uri), self.assertRaises(ValueError):
                broker_command(Path.cwd(), Path("secret"), Path("state"), uri)


if __name__ == "__main__":
    unittest.main()
