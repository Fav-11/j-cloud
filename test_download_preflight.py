"""Tests for the bounded download preflight (Part 1).

These cover the three changes that keep a relay download from waiting on
online checks longer than the phone's head timeout:

* one deadline is set for the download route and shared with the usage call;
* a spent deadline can only return the cached verdict or a coded 503, never
  grant access, and never opens a socket;
* subscription fetches are single-flight and the cache is guarded; and
* the daemon warmer refreshes the token before it expires.

No database server, no network and no FastAPI startup are required.

Run with:

    python -m unittest test_download_preflight -v
"""

import base64
import json
import os
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

TEST_DATA_DIR = os.environ.get("JCLOUD_TEST_DATA_DIR")

if not TEST_DATA_DIR:
    TEST_DATA_DIR = tempfile.mkdtemp(prefix="jcloud_download_preflight_test_")
    os.environ["JCLOUD_TEST_DATA_DIR"] = TEST_DATA_DIR

os.environ["MY_CLOUD_USER_DATA_DIR"] = TEST_DATA_DIR
os.environ["USER_DATA_DIR"] = TEST_DATA_DIR
os.environ["DATABASE_URL"] = (
    "sqlite:///" + os.path.join(TEST_DATA_DIR, "test.db").replace("\\", "/")
)

import server  # noqa: E402


def _cached(plan="BASIC", status="active", checked_at=0):
    return {"plan": plan, "status": status, "checked_at": checked_at}


class DownloadPreflightTestCase(unittest.TestCase):
    def setUp(self):
        self._old_token = server._online_user_token
        self._old_refresh = server._online_refresh_token
        self._old_cache = dict(server._subscription_cache)
        self._old_fetch_ok = server._subscription_last_fetch_ok
        self._old_fetch_lock = server._subscription_fetch_lock
        self._old_generation = server._subscription_cache_generation

        server._online_user_token = "test-access-token"
        server._online_refresh_token = "test-refresh-token"
        server._subscription_cache = _cached()
        server._subscription_last_fetch_ok = True
        server._subscription_fetch_lock = threading.Lock()

    def tearDown(self):
        server._online_user_token = self._old_token
        server._online_refresh_token = self._old_refresh
        server._subscription_cache = self._old_cache
        server._subscription_last_fetch_ok = self._old_fetch_ok
        server._subscription_fetch_lock = self._old_fetch_lock
        server._subscription_cache_generation = self._old_generation


class DeadlineTest(DownloadPreflightTestCase):
    def test_spent_deadline_returns_cached_plan_without_network(self):
        with mock.patch.object(server.requests, "get") as get:
            result = server.get_online_subscription_status(
                deadline=time.monotonic() - 1
            )

        get.assert_not_called()
        self.assertEqual(result, {"plan": "BASIC", "status": "active"})

    def test_spent_deadline_still_fails_closed_for_remote(self):
        with mock.patch.object(server.requests, "get") as get:
            result = server.get_online_subscription_status(
                fail_closed=True,
                deadline=time.monotonic() - 1,
            )

        get.assert_not_called()
        self.assertEqual(result, {"plan": "LOCKED", "status": "inactive"})

    def test_usage_check_returns_coded_timeout_before_posting(self):
        with mock.patch.object(
            server,
            "get_online_subscription_status",
            return_value={"plan": "BASIC", "status": "active"},
        ), mock.patch.object(server.requests, "post") as post:

            with self.assertRaises(server.CodedHTTPException) as raised:
                server.consume_online_usage(
                    "download", deadline=time.monotonic() - 1
                )

        self.assertEqual(raised.exception.status_code, 503)
        self.assertEqual(raised.exception.code, "download_preflight_timeout")
        post.assert_not_called()

    def test_premium_needs_no_backend_even_with_spent_deadline(self):
        with mock.patch.object(
            server,
            "get_online_subscription_status",
            return_value={"plan": "PREMIUM", "status": "active"},
        ), mock.patch.object(server.requests, "post") as post:

            result = server.consume_online_usage(
                "download", deadline=time.monotonic() - 1
            )

        post.assert_not_called()
        self.assertEqual(result["plan"], "PREMIUM")


class DownloadRouteDeadlineTest(DownloadPreflightTestCase):
    def _request(self, path):
        return SimpleNamespace(
            url=SimpleNamespace(path=path),
            headers={},
            state=SimpleNamespace(),
        )

    def test_download_route_sets_and_passes_one_deadline(self):
        request = self._request("/api/v1/files/download")

        before = time.monotonic()

        with mock.patch.object(
            server, "is_remote_cloudflare_request", return_value=False
        ), mock.patch.object(
            server,
            "get_online_subscription_status",
            return_value={"plan": "BASIC", "status": "active"},
        ) as status:

            user = mock.Mock(username="owner")
            self.assertIs(
                server.require_subscription_access(request, current_user=user),
                user,
            )

        deadline = status.call_args.kwargs["deadline"]

        self.assertIsNotNone(deadline)
        self.assertGreaterEqual(
            deadline,
            before + server.DOWNLOAD_PREFLIGHT_BUDGET_SECONDS,
        )
        self.assertEqual(request.state.download_deadline, deadline)

    def test_other_routes_keep_the_unbounded_default(self):
        request = self._request("/api/v1/files/list")

        with mock.patch.object(
            server, "is_remote_cloudflare_request", return_value=False
        ), mock.patch.object(
            server,
            "get_online_subscription_status",
            return_value={"plan": "BASIC", "status": "active"},
        ) as status:

            server.require_subscription_access(
                request, current_user=mock.Mock(username="owner")
            )

        self.assertIsNone(status.call_args.kwargs["deadline"])
        self.assertFalse(hasattr(request.state, "download_deadline"))


class AccountChangeTest(DownloadPreflightTestCase):
    def test_reset_discards_a_fetch_started_under_the_old_account(self):
        started = threading.Event()
        release = threading.Event()
        results = []

        def slow_get(*_args, **_kwargs):
            started.set()
            release.wait(2.0)
            response = mock.Mock(status_code=200)
            response.json.return_value = {
                "plan": "PREMIUM",
                "status": "active",
            }
            return response

        def fetch():
            results.append(
                server.get_online_subscription_status(force=True)
            )

        with mock.patch.object(server.requests, "get", side_effect=slow_get):
            worker = threading.Thread(target=fetch)
            worker.start()
            self.assertTrue(started.wait(2.0))

            # Re-pair to a different account while the old fetch is in
            # flight. Its PREMIUM verdict must not land in the new cache.
            server.reset_subscription_cache()
            release.set()
            worker.join(5.0)

        self.assertFalse(worker.is_alive())
        self.assertEqual(results[0]["plan"], "LOCKED")
        self.assertEqual(server._subscription_cache["plan"], "LOCKED")


class SingleFlightTest(DownloadPreflightTestCase):
    def test_concurrent_refreshes_share_one_fetch(self):
        in_flight = threading.Event()
        calls = []

        def slow_get(*_args, **_kwargs):
            calls.append(1)
            in_flight.set()
            time.sleep(0.3)
            response = mock.Mock(status_code=200)
            response.json.return_value = {
                "plan": "BASIC",
                "status": "active",
            }
            return response

        results = []

        def fetch(fail_closed=False):
            results.append(
                server.get_online_subscription_status(
                    force=True, fail_closed=fail_closed
                )
            )

        with mock.patch.object(server.requests, "get", side_effect=slow_get):
            first = threading.Thread(target=fetch)
            first.start()
            self.assertTrue(in_flight.wait(2.0))

            # The second caller is remote/fail-closed. The first caller's
            # successful fetch is a real check, so the waiter must get its
            # verdict instead of LOCKED.
            second = threading.Thread(
                target=fetch, kwargs={"fail_closed": True}
            )
            second.start()

            first.join(5.0)
            second.join(5.0)

        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0], {"plan": "BASIC", "status": "active"})
        self.assertEqual(results[1], {"plan": "BASIC", "status": "active"})


class CacheWarmerTest(DownloadPreflightTestCase):
    def test_jwt_expiry_is_read_without_verifying_signature(self):
        expiry = int(time.time()) + 120
        payload = base64.urlsafe_b64encode(
            json.dumps({"exp": expiry}).encode("utf-8")
        ).decode("ascii").rstrip("=")

        remaining = server._jwt_seconds_remaining(
            f"header.{payload}.signature"
        )

        self.assertIsNotNone(remaining)
        self.assertAlmostEqual(remaining, 120.0, delta=2.0)

    def test_opaque_token_is_not_decoded(self):
        self.assertIsNone(server._jwt_seconds_remaining("opaque-token"))

    def test_tick_skips_refresh_when_token_has_time_left(self):
        warmer = server.OnlineCacheWarmer()

        with mock.patch.object(
            server, "_jwt_seconds_remaining", return_value=1000.0
        ), mock.patch.object(
            server, "refresh_online_access_token"
        ) as refresh, mock.patch.object(
            server,
            "get_online_subscription_status",
            return_value={"plan": "BASIC", "status": "active"},
        ) as status:

            self.assertTrue(warmer._tick())

        refresh.assert_not_called()
        status.assert_called_once_with(force=True)

    def test_tick_refreshes_token_near_expiry(self):
        warmer = server.OnlineCacheWarmer()

        with mock.patch.object(
            server, "_jwt_seconds_remaining", return_value=100.0
        ), mock.patch.object(
            server, "refresh_online_access_token", return_value=True
        ) as refresh, mock.patch.object(
            server,
            "get_online_subscription_status",
            return_value={"plan": "BASIC", "status": "active"},
        ):

            self.assertTrue(warmer._tick())

        refresh.assert_called_once_with(timeout=10)

    def test_tick_backs_off_when_subscription_fetch_failed(self):
        warmer = server.OnlineCacheWarmer()

        def failed_status(force=False):
            server._subscription_last_fetch_ok = False
            return {"plan": "BASIC", "status": "active"}

        with mock.patch.object(
            server, "_jwt_seconds_remaining", return_value=1000.0
        ), mock.patch.object(
            server, "get_online_subscription_status", side_effect=failed_status
        ):

            self.assertFalse(warmer._tick())


if __name__ == "__main__":
    unittest.main()
