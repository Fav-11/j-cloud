"""Verification suite for SECURITY_REVIEW_MASTER_ROADMAP.md S4-1 and S4-5.

S4-1: Both relay revocation signals are pull-based; nothing tells the relay to
stop, so an established session survives until its next poll. The fix adds
client-side immediate stop via stop_relay_client() called from
_handle_revocation() when the laptop detects revocation.

S4-5: revocation_events has no retention path. The fix adds a lazy retention
sweep inside device_revocation_check transaction using
REVOCATION_EVENT_RETENTION_DAYS (default 7).

These tests verify the code changes without requiring a database or network.
"""

import ast
import os
import unittest
from pathlib import Path


class S4VerificationTest(unittest.TestCase):
    """Verify S4-1 and S4-5 fixes are present in source."""

    @classmethod
    def setUpClass(cls):
        cls.online_backend_src = Path("online_backend.py").read_text(encoding="utf-8")
        cls.server_src = Path("server.py").read_text(encoding="utf-8")
        cls.relay_client_src = Path("relay_client.py").read_text(encoding="utf-8")

    def _get_source(self, filename: str) -> str:
        if filename == "online_backend.py":
            return self.online_backend_src
        if filename == "server.py":
            return self.server_src
        if filename == "relay_client.py":
            return self.relay_client_src
        raise ValueError(filename)

    def _extract_function(self, filename: str, func_name: str) -> str:
        """Extract a function's body from source using AST."""
        source = self._get_source(filename)
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == func_name:
                return ast.get_source_segment(source, node) or ""
        self.fail(f"Function {func_name} not found in {filename}")

    # =========================== S4-1 ===========================

    def test_s4_1_relay_client_has_request_stop(self):
        """RelayClient.request_stop() exists and cancels active tasks + sets stop event."""
        self.assertIn("def request_stop(self)", self.relay_client_src)
        self.assertIn("call_soon_threadsafe(self._apply_stop)", self.relay_client_src)
        apply_stop_body = self._extract_function("relay_client.py", "_apply_stop")
        self.assertIn("self._stop_event.set()", apply_stop_body)
        self.assertIn("for task in [t for t in self._active_tasks if not t.done()]:", apply_stop_body)
        self.assertIn("task.cancel()", apply_stop_body)

    def test_s4_1_server_handle_revocation_calls_stop_relay_client(self):
        """_handle_revocation in server.py imports and calls stop_relay_client()."""
        self.assertIn("from relay_client import stop_relay_client", self.server_src)
        handle_rev_body = self._extract_function("server.py", "_handle_revocation")
        self.assertIn("stop_relay_client()", handle_rev_body)

    def test_s4_1_relay_client_run_checks_stop_event_before_poll(self):
        """RelayClient.run() checks _stop_event before each _poll_once()."""
        run_body = self._extract_function("relay_client.py", "run")
        self.assertIn("while not self._stop_event.is_set():", run_body)
        self.assertIn("await self._poll_once()", run_body)

    def test_s4_1_stop_relay_client_is_public_api(self):
        """stop_relay_client() is a module-level function that calls request_stop()."""
        self.assertIn("def stop_relay_client() -> None:", self.relay_client_src)
        stop_body = self._extract_function("relay_client.py", "stop_relay_client")
        self.assertIn("client.request_stop()", stop_body)

    # =========================== S4-5 ===========================

    def test_s4_5_retention_constant_defined(self):
        """REVOCATION_EVENT_RETENTION_DAYS constant exists with default 7."""
        # The constant spans multiple lines; search the source for both parts
        self.assertIn("REVOCATION_EVENT_RETENTION_DAYS = _int_env(", self.online_backend_src)
        self.assertIn('"REVOCATION_EVENT_RETENTION_DAYS", 7', self.online_backend_src)

    def test_s4_5_device_revocation_check_has_retention_sweep(self):
        """device_revocation_check has the lazy DELETE sweep inside the transaction."""
        check_body = self._extract_function("online_backend.py", "device_revocation_check")
        self.assertIn("DELETE FROM jcloud_notify_private.revocation_events", check_body)
        self.assertIn("REVOCATION_EVENT_RETENTION_DAYS", check_body)
        self.assertIn("try:", check_body)
        self.assertIn("except Exception:", check_body)
        self.assertIn("INTERVAL '1 day'", check_body)
        self.assertIn("(%s * INTERVAL", check_body)

    def test_s4_5_retention_sweep_is_non_fatal(self):
        """Retention sweep failure is logged but never blocks the read/response."""
        check_body = self._extract_function("online_backend.py", "device_revocation_check")
        self.assertIn("logger.exception(", check_body)
        self.assertIn("non-fatal", check_body)
        events_idx = check_body.index("events = []")
        try_idx = check_body.index("try:")
        self.assertLess(try_idx, events_idx)

    def test_s4_5_sweep_runs_in_same_transaction_as_reads(self):
        """The sweep runs inside the same with get_db() cursor as the SELECTs."""
        check_body = self._extract_function("online_backend.py", "device_revocation_check")
        self.assertIn("with get_db() as conn:", check_body)
        self.assertIn("with conn.cursor() as cursor:", check_body)
        first_select = check_body.index("SELECT kind, reason, revoked_at, source_ref")
        sweep_delete = check_body.index("DELETE FROM jcloud_notify_private.revocation_events")
        self.assertLess(first_select, sweep_delete)


if __name__ == "__main__":
    unittest.main(verbosity=2)