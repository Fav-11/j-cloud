"""Regression tests for the relayed-request entitlement decision.

Before this change, only a *successful* subscription fetch wrote the cache.
With a slow or unreachable Online Backend, every later relayed request
(Quick Tunnel upload chunks, download retries, a screen issuing several
requests at once) repeated the fetch and queued on the single-flight lock,
paying one backend timeout each. These tests pin the three properties that
remove that serialisation:

* a failed attempt suppresses the next fetch for a short window and reuses
  the cached verdict, which still fails closed for remote traffic;
* a burst that queues behind one attempt does not repeat that attempt;
* a relayed request that already has a verdict never waits unbounded, while
  a request with no verdict at all keeps the old behaviour and can only be
  denied, never granted, when its budget is spent.

No database server, no network and no FastAPI startup are required.

Run with:

    python -m unittest test_quick_tunnel_subscription_decisions -v
"""

import os
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

TEST_DATA_DIR = os.environ.get("JCLOUD_TEST_DATA_DIR")

if not TEST_DATA_DIR:
    TEST_DATA_DIR = tempfile.mkdtemp(prefix="jcloud_quick_tunnel_test_")
    os.environ["JCLOUD_TEST_DATA_DIR"] = TEST_DATA_DIR

os.environ["MY_CLOUD_USER_DATA_DIR"] = TEST_DATA_DIR
os.environ["USER_DATA_DIR"] = TEST_DATA_DIR
os.environ["DATABASE_URL"] = (
    "sqlite:///" + os.path.join(TEST_DATA_DIR, "test.db").replace("\\", "/")
)

import server  # noqa: E402


def _request(path="/api/v1/files/list", relay=True):
    headers = {"X-JCloud-Relay": "1"} if relay else {}

    return SimpleNamespace(
        url=SimpleNamespace(path=path),
        headers=headers,
        client=SimpleNamespace(host="127.0.0.1"),
        state=SimpleNamespace(),
    )


class RelayDecisionTestCase(unittest.TestCase):
    def setUp(self):
        self._old_token = server._online_user_token
        self._old_refresh = server._online_refresh_token
        self._old_cache = dict(server._subscription_cache)
        self._old_fetch_ok = server._subscription_last_fetch_ok
        self._old_fetch_lock = server._subscription_fetch_lock
        self._old_generation = server._subscription_cache_generation
        self._old_attempt_at = server._subscription_last_attempt_at

        server._online_user_token = "test-access-token"
        server._online_refresh_token = ""
        server._subscription_cache = {
            "plan": "PREMIUM",
            "status": "active",
            "checked_at": time.time() - 301,
        }
        server._subscription_last_fetch_ok = True
        server._subscription_fetch_lock = threading.Lock()
        server._subscription_last_attempt_at = 0.0

    def tearDown(self):
        server._online_user_token = self._old_token
        server._online_refresh_token = self._old_refresh
        server._subscription_cache = self._old_cache
        server._subscription_last_fetch_ok = self._old_fetch_ok
        server._subscription_fetch_lock = self._old_fetch_lock
        server._subscription_cache_generation = self._old_generation
        server._subscription_last_attempt_at = self._old_attempt_at

    def _ok_response(self, plan="PREMIUM", status="active"):
        response = mock.Mock(status_code=200)
        response.json.return_value = {"plan": plan, "status": status}
        return response


class FailedAttemptWindowTest(RelayDecisionTestCase):
    def test_failed_fetch_is_not_repeated_within_the_retry_window(self):
        with mock.patch.object(
            server.requests, "get", side_effect=server.requests.ConnectionError("down")
        ) as get:
            first = server.get_online_subscription_status()
            second = server.get_online_subscription_status()

        self.assertEqual(get.call_count, 1)
        self.assertEqual(first, {"plan": "PREMIUM", "status": "active"})
        self.assertEqual(second, {"plan": "PREMIUM", "status": "active"})

    def test_retry_happens_once_the_window_elapses(self):
        with mock.patch.object(
            server.requests, "get", side_effect=server.requests.ConnectionError("down")
        ) as get:
            server.get_online_subscription_status()
            self.assertEqual(get.call_count, 1)

            server._subscription_last_attempt_at = time.time() - (
                server.SUBSCRIPTION_FETCH_RETRY_SECONDS + 1
            )

            server.get_online_subscription_status()

        self.assertEqual(get.call_count, 2)

    def test_suppressed_fetch_still_fails_closed_for_remote(self):
        with mock.patch.object(
            server.requests, "get", side_effect=server.requests.ConnectionError("down")
        ):
            server.get_online_subscription_status()

            result = server.get_online_subscription_status(
                force=True, fail_closed=True
            )

        self.assertEqual(result, {"plan": "LOCKED", "status": "inactive"})

    def test_force_still_bypasses_the_retry_window(self):
        # Trial activation calls refresh_subscription_cache(), which must not
        # be swallowed by the suppression window.
        with mock.patch.object(
            server.requests,
            "get",
            side_effect=server.requests.ConnectionError("down"),
        ):
            server.get_online_subscription_status()

        server._subscription_cache = {
            "plan": "LOCKED",
            "status": "inactive",
            "checked_at": 0,
        }

        with mock.patch.object(
            server.requests, "get", return_value=self._ok_response("PREMIUM")
        ) as get:
            result = server.refresh_subscription_cache()

        self.assertEqual(get.call_count, 1)
        self.assertEqual(result, {"plan": "PREMIUM", "status": "active"})


class QueuedBurstTest(RelayDecisionTestCase):
    def test_burst_queued_behind_one_attempt_does_not_repeat_it(self):
        backend_delay = 0.4
        calls = []

        def failing_get(*_args, **_kwargs):
            calls.append(1)
            time.sleep(backend_delay)
            raise server.requests.ConnectionError("down")

        results = []

        def worker():
            results.append(
                server.get_online_subscription_status()
            )

        started = time.monotonic()

        with mock.patch.object(server.requests, "get", side_effect=failing_get):
            threads = [threading.Thread(target=worker) for _ in range(5)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(10.0)

        elapsed = time.monotonic() - started

        self.assertEqual(len(calls), 1)
        self.assertLess(elapsed, backend_delay * 2)
        self.assertEqual(len(results), 5)
        self.assertTrue(
            all(result == {"plan": "PREMIUM", "status": "active"} for result in results)
        )


class RelayBudgetTest(RelayDecisionTestCase):
    def test_relayed_request_with_verdict_gets_a_bounded_budget(self):
        before = time.monotonic()
        request = _request()

        with mock.patch.object(
            server,
            "get_online_subscription_status",
            return_value={"plan": "PREMIUM", "status": "active"},
        ) as status:

            server.require_subscription_access(
                request, current_user=mock.Mock(username="owner")
            )

        deadline = status.call_args.kwargs["deadline"]

        self.assertIsNotNone(deadline)
        self.assertGreaterEqual(
            deadline,
            before + server.RELAY_SUBSCRIPTION_DECISION_BUDGET_SECONDS - 0.2,
        )
        self.assertLessEqual(
            deadline,
            time.monotonic() + server.RELAY_SUBSCRIPTION_DECISION_BUDGET_SECONDS,
        )
        # The download route's shared usage budget must not be set for a
        # non-download relayed request.
        self.assertFalse(hasattr(request.state, "download_deadline"))

    def test_relayed_request_without_a_verdict_keeps_the_unbounded_wait(self):
        server._subscription_cache = {
            "plan": "LOCKED",
            "status": "inactive",
            "checked_at": 0,
        }
        request = _request()

        with mock.patch.object(
            server,
            "get_online_subscription_status",
            return_value={"plan": "PREMIUM", "status": "active"},
        ) as status:

            server.require_subscription_access(
                request, current_user=mock.Mock(username="owner")
            )

        self.assertIsNone(status.call_args.kwargs["deadline"])

    def test_relay_without_a_verdict_fails_closed_when_the_fetch_fails(self):
        server._subscription_cache = {
            "plan": "LOCKED",
            "status": "inactive",
            "checked_at": 0,
        }

        with mock.patch.object(
            server.requests,
            "get",
            side_effect=server.requests.ConnectionError("down"),
        ) as get:

            with self.assertRaises(server.HTTPException) as raised:
                server.require_subscription_access(
                    _request(), current_user=mock.Mock(username="owner")
                )

        self.assertEqual(raised.exception.status_code, 403)
        self.assertEqual(get.call_count, 1)

    def test_spent_relay_budget_still_serves_a_cached_verdict(self):
        with mock.patch.object(
            server, "RELAY_SUBSCRIPTION_DECISION_BUDGET_SECONDS", -1.0
        ), mock.patch.object(server.requests, "get") as get:

            user = mock.Mock(username="owner")

            self.assertIs(
                server.require_subscription_access(
                    _request(), current_user=user
                ),
                user,
            )

        get.assert_not_called()

    def test_non_relay_routes_keep_the_unbounded_default(self):
        # No verdict yet (fresh pairing): the LAN immediate-cached-verdict
        # fast path does not apply, so the existing unbounded default must
        # still be used.
        server._subscription_cache = {
            "plan": "LOCKED",
            "status": "inactive",
            "checked_at": 0,
        }
        request = _request(relay=False)

        with mock.patch.object(
            server,
            "get_online_subscription_status",
            return_value={"plan": "PREMIUM", "status": "active"},
        ) as status:

            server.require_subscription_access(
                request, current_user=mock.Mock(username="owner")
            )

        self.assertIsNone(status.call_args.kwargs["deadline"])


class AccountChangeTest(RelayDecisionTestCase):
    def test_reset_clears_the_attempt_window(self):
        server._subscription_last_attempt_at = time.time()

        server.reset_subscription_cache()

        self.assertEqual(server._subscription_last_attempt_at, 0.0)
        self.assertFalse(server._subscription_verdict_available())


if __name__ == "__main__":
    unittest.main()
