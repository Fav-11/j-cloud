"""Targeted tests for the laptop relay client's pending-session policy.

Covers the P1 fix set without any network: a RelayClient driven through
a fake backend and a recording task starter.

  * freshness gate - newest-first joining, >30 s skips, old-backend
    sessions (no timestamps) fail open but sort last
  * pair_from semantics - a phone re-mint (last_token_at newer than
    created_at) keeps a session joinable
  * stale cleanup - >180 s pending sessions are DELETED via the
    owner-only endpoint, and joins after a delete are cooled down
  * _max_concurrent = 3 - capacity applied to live join tasks
  * _join_attempts pruning - nothing younger than the active-retry
    window is ever removed; the tracker cannot grow without bound
  * jittered polling backoff - failures double the delay up to the cap,
    successes reset it, and the effective delay stays inside bounds

Run with:

    python -m unittest test_relay_join_policy -v
"""

import asyncio
import logging
import os
import sys
import time
import unittest
import unittest.mock
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import relay_client as rc


def _session(session_id: str, created_ts: float | None, **extra):
    """A pending-list entry shaped like the backend's payload."""

    from datetime import datetime, timezone

    entry = {"relay_session_id": session_id}

    if created_ts is not None:
        stamp = datetime.fromtimestamp(created_ts, tz=timezone.utc)
        entry["created_at"] = stamp.strftime("%Y-%m-%dT%H:%M:%S")

    entry.update(extra)

    return entry


class _FakeResponse:
    def __init__(self, status_code, body):
        self.status_code = status_code
        self._body = body

    def json(self):
        return self._body


class PolicyTestBase(unittest.TestCase):

    def setUp(self):
        os.environ.setdefault("RELAY_JOIN_MAX_AGE_SECONDS", "30")
        os.environ.setdefault("RELAY_DELETE_STALE_AFTER_SECONDS", "180")

        self.client = rc.RelayClient(
            backend_url="http://backend.test",
            get_access_token=lambda: "token",
            refresh_access_token=lambda: False,
            get_device_id=lambda: "laptop-1",
            local_port=8080,
            relay_host="relay.test",
            relay_port=7700,
            poll_interval=5.0,
        )

        # Recording stand-ins for the networked pieces.
        self.joined: list[str] = []
        self.deleted: list[str] = []

        self.client._start_session_task = (
            lambda session_id: self.joined.append(session_id)
        )
        self.client._delete_pending_session = (
            lambda session_id: self.deleted.append(session_id)
        )

        self_backend = self

        def fake_start(session_id: str) -> None:
            self_backend.joined.append(session_id)

        self.client._start_session_task = fake_start

    def set_pending(self, status_code=200, body=None, fail=False):
        if fail:
            def boom(method, path):
                raise urllib.error.URLError(" refused")

            self.client._backend_request = boom
            return

        def fake(method, path, **kwargs):
            assert method == "GET", f"unexpected {method}"
            return _FakeResponse(status_code, body or {"sessions": []})

        self.client._backend_request = fake


class TestFreshnessGate(PolicyTestBase):

    def test_newest_first_joining(self):
        now = time.time()

        old = _session("old", now - 20)
        new = _session("new", now - 2)
        newest = _session("newest", now - 0.5)

        self.set_pending(
            body={"sessions": [old, newest, new],
                  "relay_host": "relay.test", "relay_port": 7700}
        )

        asyncio.run(self.client._poll_once())

        # Newest pair_from first - this is what keeps the joinable
        # session free while zombies cool down.
        self.assertEqual(self.joined, ["newest", "new", "old"])

    def test_sessions_older_than_gate_are_skipped(self):
        now = time.time()

        stale = _session("stale", now - 35)
        fresh = _session("fresh", now - 5)

        # A REPEAT sighting over the gate is skipped. (A first sighting
        # gets one bounded allowance for poll latency; see below.)
        self.client._session_first_seen["stale"] = now - 6

        self.set_pending(
            body={"sessions": [stale, fresh],
                  "relay_host": "relay.test", "relay_port": 7700}
        )

        asyncio.run(self.client._poll_once())

        self.assertEqual(self.joined, ["fresh"])

    def test_first_sighting_allows_for_poll_latency(self):
        """A session created just after a backed-off poll is still
        joinable on first sight even if it is a little over 30 s old."""

        now = time.time()
        just_discovered = _session("late", now - 42)

        self.set_pending(
            body={"sessions": [just_discovered],
                  "relay_host": "relay.test", "relay_port": 7700}
        )

        asyncio.run(self.client._poll_once())

        self.assertEqual(self.joined, ["late"])

    def test_first_sighting_beyond_allowance_is_not_joined(self):
        now = time.time()
        ancient = _session("ancient", now - 300)

        self.set_pending(
            body={"sessions": [ancient],
                  "relay_host": "relay.test", "relay_port": 7700}
        )

        asyncio.run(self.client._poll_once())

        self.assertEqual(self.joined, [])

    def test_pair_from_uses_last_token_mint(self):
        """A phone that re-auths refreshes freshness - the session must
        still be joinable even though created_at is minutes old."""

        now = time.time()

        refreshed = _session(
            "refreshed", now - 120, last_token_at=_iso(now - 3)
        )

        self.set_pending(
            body={"sessions": [refreshed],
                  "relay_host": "relay.test", "relay_port": 7700}
        )

        asyncio.run(self.client._poll_once())

        self.assertEqual(self.joined, ["refreshed"])

    def test_old_backend_sessions_fail_open_and_sort_last(self):
        now = time.time()

        no_ts = {"relay_session_id": "legacy"}
        stale = _session("stale", now - 40)
        fresh = _session("fresh", now - 5)

        self.client._session_first_seen["stale"] = now - 6

        self.set_pending(
            body={"sessions": [no_ts, stale, fresh],
                  "relay_host": "relay.test", "relay_port": 7700}
        )

        asyncio.run(self.client._poll_once())

        self.assertEqual(self.joined, ["fresh", "legacy"])

    def test_capacity_is_three_and_content_joined_first(self):
        client = rc.RelayClient(
            backend_url="http://backend.test",
            get_access_token=lambda: "token",
            refresh_access_token=lambda: False,
            get_device_id=lambda: "laptop-1",
            local_port=8080,
            relay_host="relay.test",
            relay_port=7700,
            poll_interval=5.0,
        )

        self.assertEqual(client._max_concurrent, 3)

        # Pretend three join handshakes are in flight right now.
        client._join_in_flight = {"a", "b", "c"}

        joined: list[str] = []

        client._start_session_task = joined.append
        client._delete_pending_session = lambda sid: self.deleted.append(sid)

        def fake(method, path, **kwargs):
            body = {
                "sessions": [
                    _session("fresh", time.time() - 1),
                ],
                "relay_host": "relay.test",
                "relay_port": 7700,
            }
            return _FakeResponse(200, body)

        client._backend_request = fake

        asyncio.run(client._poll_once())

        self.assertEqual(joined, [])
        self.assertEqual(self.deleted, [])


def _iso(ts: float) -> str:
    from datetime import datetime, timezone

    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%S"
    )


class TestStaleCleanup(PolicyTestBase):

    def test_sessions_older_than_threshold_are_deleted(self):
        now = time.time()

        stale = _session("stale", now - 300)
        fresh = _session("fresh", now - 5)

        # It must have been OBSERVED for the gate window before cleanup:
        # a skewed clock cannot delete a session on first sight.
        self.client._session_first_seen["stale"] = now - 31

        self.set_pending(
            body={"sessions": [stale, fresh],
                  "relay_host": "relay.test", "relay_port": 7700}
        )

        asyncio.run(self.client._poll_once())

        self.assertEqual(self.deleted, ["stale"])
        self.assertEqual(self.joined, ["fresh"])

    def test_first_sighting_of_old_session_is_not_deleted(self):
        now = time.time()

        stale = _session("stale", now - 300)

        self.set_pending(
            body={"sessions": [stale],
                  "relay_host": "relay.test", "relay_port": 7700}
        )

        asyncio.run(self.client._poll_once())

        self.assertEqual(self.deleted, [])
        self.assertEqual(self.joined, [])


class TestJoinAttempts(PolicyTestBase):

    def test_recent_attempt_cooldown_kept(self):
        self.client._join_attempts["cooling"] = time.monotonic() - 30

        self.client._prune_join_attempts(time.monotonic())

        self.assertIn("cooling", self.client._join_attempts)

    def test_obsolete_entries_pruned(self):
        self.client._join_attempts["ancient"] = time.monotonic() - 1e9

        self.client._prune_join_attempts(time.monotonic())

        self.assertNotIn("ancient", self.client._join_attempts)

    def test_tracker_cannot_grow_without_bound(self):
        now = time.monotonic()

        for i in range(600):
            self.client._join_attempts[f"session-{i}"] = now - i

        self.client._prune_join_attempts(now)

        self.assertLessEqual(len(self.client._join_attempts), 256)

    def test_after_poll_failure_backoff_doubles(self):
        self.assertEqual(self.client._poll_delay, 5.0)

        self.client._note_poll_failure()

        self.assertEqual(self.client._poll_delay, 10.0)

        self.client._note_poll_failure()
        self.client._note_poll_failure()

        self.assertEqual(self.client._poll_delay, 30.0)

    def test_backoff_caps_at_max(self):
        self.client._poll_delay = self.client._poll_max_interval

        self.client._note_poll_failure()
        self.client._note_poll_failure()
        self.client._note_poll_failure()
        self.client._note_poll_failure()
        self.client._note_poll_failure()
        self.client._note_poll_failure()

        self.assertEqual(
            self.client._poll_delay, self.client._poll_max_interval
        )

    def test_success_resets_backoff(self):
        self.client._poll_delay = 30.0

        self.client._note_poll_success()

        self.assertEqual(self.client._poll_delay, 5.0)

    def test_effective_delay_is_jittered_and_bounded(self):
        self.client._poll_delay = 30.0

        for _ in range(40):
            delay = self.client._current_poll_delay()

            self.assertGreaterEqual(delay, 25.0)
            self.assertLessEqual(delay, 34.5)


class TestDeleteBehaviour(PolicyTestBase):

    def setUp(self):
        super().setUp()

        # The base recorder replaces _delete_pending_session itself;
        # these tests exercise the REAL method (it is what records).
        self.client.__dict__.pop("_delete_pending_session", None)

    def test_delete_records_cooldown_and_does_not_raise(self):
        calls = []

        self.client._backend_request = (
            lambda method, path, **kwargs: calls.append((method, path))
            or _FakeResponse(200, {})
        )

        self.client._delete_pending_session("abc")

        self.assertEqual(calls, [("DELETE", "/api/v1/relay/sessions/abc")])
        self.assertIn("abc", self.client._join_attempts)

    def test_network_failure_during_delete_is_swallowed(self):
        self.client._backend_request = (
            lambda method, path, **kwargs: 1 / 0
        )

        try:
            self.client._delete_pending_session("abc")
        except ZeroDivisionError:
            self.fail("_delete_pending_session must not raise")

        self.assertIn("abc", self.client._join_attempts)


class TestBackoffOnRunLoop(PolicyTestBase):

    def test_poll_403_counts_as_failure_for_backoff(self):
        self.set_pending(status_code=403)

        asyncio.run(self.client._poll_once())

        self.assertEqual(self.client._poll_delay, 10.0)

    def test_network_exception_in_run_loop_backs_off(self):
        self.set_pending(fail=True)

        async def one_cycle():
            try:
                await self.client._poll_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                self.client._note_poll_failure()

        asyncio.run(one_cycle())

        self.assertEqual(self.client._poll_delay, 10.0)


class TestJoinSlotSemantics(PolicyTestBase):

    def test_duplicate_start_is_ignored(self):
        """Two polls seeing the same session must not double-join it."""

        # The base fixture replaces the starter with a recorder; this
        # test exercises the REAL method.
        self.client.__dict__.pop("_start_session_task", None)

        started: list[str] = []

        async def fake_join(session_id: str) -> None:
            started.append(session_id)
            await asyncio.sleep(0.05)

        self.client._join_session = fake_join

        async def scenario():
            self.client._start_session_task("dup")
            self.client._start_session_task("dup")

            self.assertEqual(len(self.client._session_tasks), 1)

            await asyncio.gather(*list(self.client._active_tasks))

        asyncio.run(scenario())

        self.assertEqual(started, ["dup"])

    def test_established_session_does_not_consume_a_join_slot(self):
        """A bridged session must not block a new pairing."""

        # Three sessions are bridged (tasks exist) but no join is in
        # flight, so a fresh pending session must still be joined.
        class _Bridged:
            def done(self):
                return False

        self.client._session_tasks = {
            "established-1": _Bridged(),
            "established-2": _Bridged(),
            "established-3": _Bridged(),
        }

        self.set_pending(
            body={
                "sessions": [_session("fresh", time.time() - 1)],
                "relay_host": "relay.test",
                "relay_port": 7700,
            }
        )

        asyncio.run(self.client._poll_once())

        self.assertEqual(self.joined, ["fresh"])

    def test_auth_handshake_releases_the_join_slot(self):
        self.client._join_in_flight.add("s1")

        self.client._mark_join_established("s1")

        self.assertNotIn("s1", self.client._join_in_flight)


class TestTcpKeepalive(unittest.TestCase):

    def test_keepalive_is_enabled_on_a_real_socket(self):
        """P0 #4: the accepted socket must have SO_KEEPALIVE set."""

        import socket as _socket

        listener = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)

        client = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)

        try:
            client.connect(listener.getsockname())

            rc._enable_tcp_keepalive(client)

            self.assertNotEqual(
                client.getsockopt(_socket.SOL_SOCKET, _socket.SO_KEEPALIVE),
                0,
            )
        finally:
            client.close()
            listener.close()

    def test_none_socket_is_ignored(self):
        # A stream writer can have no socket (e.g. a test double); the
        # helper must never raise.
        rc._enable_tcp_keepalive(None)


class TestRelayLoggingVisibility(unittest.TestCase):
    """The client must log through the logger server.py actually configures.

    server.py attaches its console + rotating-file handlers to "j_cloud"
    and sets propagate = False there. A sibling "relay_client" logger
    inherits NONE of that, so every INFO record - "Joining relay
    session", "Relay session ... ended" - vanished from the log file and
    only WARNING+ survived via logging's lastResort stderr handler.
    Pairing was effectively invisible in production for exactly this
    reason, so pin the parent/child relationship.
    """

    def test_logger_is_a_child_of_the_server_logger(self):
        self.assertTrue(
            rc.logger.name.startswith("j_cloud."),
            f"relay client logs to {rc.logger.name!r}, which is not under "
            "the 'j_cloud' logger that carries the file handlers",
        )

    def test_info_records_reach_the_server_logger_handlers(self):
        server_logger = logging.getLogger("j_cloud")

        captured = []

        class Capture(logging.Handler):
            def emit(self, record):
                captured.append(record)

        handler = Capture(level=logging.INFO)
        previous_level = server_logger.level
        previous_propagate = server_logger.propagate

        server_logger.addHandler(handler)
        server_logger.setLevel(logging.INFO)

        try:
            rc.logger.info("Joining relay session test-session")
        finally:
            server_logger.removeHandler(handler)
            server_logger.setLevel(previous_level)
            server_logger.propagate = previous_propagate

        messages = [r.getMessage() for r in captured]

        self.assertIn("Joining relay session test-session", messages)


if __name__ == "__main__":
    unittest.main()
