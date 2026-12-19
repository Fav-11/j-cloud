"""Tests for LAN offline access.

Covers the owner-approved LAN offline design:

* a LAN request may continue on a persisted last-verified ACTIVE device
  record when the Online Backend is unreachable, has no token, or returns a
  retryable failure;
* that record is capped at DEVICE_LAST_VERIFIED_MAX_AGE_SECONDS (7 days),
  is bound to the paired online account, and is cleared by explicit
  revocation/404/refresh refusal;
* a LAN fallback decision suppresses repeated online verification for
  DEVICE_STATUS_OFFLINE_RETRY_SECONDS;
* LAN requests with an existing subscription verdict use it immediately
  without a backend call, and the verdict is persisted across restarts;
* that verdict is capped at SUBSCRIPTION_CACHE_MAX_AGE_SECONDS, on the LAN
  immediate path and on every cached-status fallback, so the offline LAN
  window stays bounded by the device cap it shares;
* /system/info reports online_signin = "ok" | "unavailable";
* remote and relay paths keep their strict/budgeted behavior.

No database server, no network and no FastAPI startup are required.

Run with:

    python -m unittest test_lan_offline -v
"""

import json
import os
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

TEST_DATA_DIR = os.environ.get("JCLOUD_TEST_DATA_DIR")

if not TEST_DATA_DIR:
    TEST_DATA_DIR = tempfile.mkdtemp(prefix="jcloud_lan_offline_test_")
    os.environ["JCLOUD_TEST_DATA_DIR"] = TEST_DATA_DIR


def _patch_server_constants():
    os.environ["MY_CLOUD_USER_DATA_DIR"] = TEST_DATA_DIR
    os.environ["USER_DATA_DIR"] = TEST_DATA_DIR
    db_path = os.path.join(TEST_DATA_DIR, "test.db").replace("\\", "/")
    os.environ["DATABASE_URL"] = f"sqlite:///{db_path}"


_patch_server_constants()

import server  # noqa: E402
from fastapi import HTTPException  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

PROTECTED_PATH = "/api/v1/system/info"
LAN_CLIENT = ("127.0.0.1", 50000)
REMOTE_CLIENT = ("8.8.8.8", 50000)
DEVICE_TOKEN = "laptop-lanoffline1"


def _assert_isolated_test_data():
    allowed = os.path.realpath(TEST_DATA_DIR)
    resolved = os.path.realpath(server.USER_DATA_DIR)

    if os.path.commonpath([resolved, allowed]) != allowed:
        raise AssertionError(
            f"Refusing to run: {resolved!r} escaped {allowed!r}."
        )

    production = os.environ.get("LOCALAPPDATA")

    if production:
        production = os.path.realpath(os.path.join(production, "J-Cloud"))
        if resolved == production or resolved.startswith(production + os.sep):
            raise AssertionError(
                f"Refusing to run against production data at {production!r}."
            )

    for path in (
        server.DEVICE_ID_FILE,
        server.REFRESH_TOKEN_FILE,
        server.ONLINE_TOKEN_FILE,
        server.PAIRING_STATE_FILE,
        server.DEVICE_LAST_VERIFIED_FILE,
        server.SUBSCRIPTION_CACHE_FILE,
    ):
        if os.path.commonpath([os.path.realpath(path), allowed]) != allowed:
            raise AssertionError(f"Credential path {path!r} escapes the temp dir.")


def setUpModule():
    _assert_isolated_test_data()


class _Response:
    def __init__(self, status_code, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload or {}
        self.text = text
        self.headers = {}

    def json(self):
        return self._payload


class LanOfflineTest(unittest.TestCase):
    def setUp(self):
        _assert_isolated_test_data()

        db_path = os.path.join(TEST_DATA_DIR, f"test_{id(self)}.db")
        self.engine = create_engine(
            f"sqlite:///{db_path}", connect_args={"check_same_thread": False}
        )
        server.Base.metadata.create_all(self.engine)
        self.SessionLocal = sessionmaker(
            autocommit=False, autoflush=False, bind=self.engine
        )

        self.sessionlocal_patch = mock.patch.object(
            server, "SessionLocal", self.SessionLocal
        )
        self.sessionlocal_patch.start()

        self._old_subscription_cache = dict(server._subscription_cache)
        self._old_subscription_fetch_ok = server._subscription_last_fetch_ok
        self._old_subscription_last_attempt_at = server._subscription_last_attempt_at
        self._old_subscription_generation = server._subscription_cache_generation

        server._online_user_token = None
        server._online_refresh_token = None
        server._last_refresh_failure = None
        server._reactivation_required = False
        server._subscription_cache = {
            "plan": "LOCKED",
            "status": "inactive",
            "checked_at": 0,
        }
        server._subscription_last_fetch_ok = True
        server._subscription_last_attempt_at = 0.0

        with server._device_status_cache_lock:
            server._device_status_cache.clear()
            server._device_status_offline_retry_until.clear()

        self._remove_state_files()

        db = self.SessionLocal()
        try:
            user = server.UserModel(
                username="lan-owner",
                password_hash="x",
                password_salt="y",
            )
            db.add(user)
            db.commit()
            self.user_id = user.id

            device = server.DeviceModel(
                device_name="TEST-LAPTOP",
                device_token=DEVICE_TOKEN,
                is_active=True,
                user_id=user.id,
            )
            db.add(device)
            db.commit()
            self.device_pk = device.id

            self.local_token = server.issue_session(db, user.id, device.id)
        finally:
            db.close()

    def tearDown(self):
        self.sessionlocal_patch.stop()
        self.engine.dispose()

        with server._device_status_cache_lock:
            server._device_status_cache.clear()
            server._device_status_offline_retry_until.clear()

        server._online_user_token = None
        server._online_refresh_token = None
        server._last_refresh_failure = None
        server._subscription_cache = self._old_subscription_cache
        server._subscription_last_fetch_ok = self._old_subscription_fetch_ok
        server._subscription_last_attempt_at = self._old_subscription_last_attempt_at
        server._subscription_cache_generation = self._old_subscription_generation

        self._remove_state_files()

    # ---------- helpers ----------

    def _remove_state_files(self):
        for path in (
            server.PAIRING_STATE_FILE,
            server.DEVICE_LAST_VERIFIED_FILE,
            server.SUBSCRIPTION_CACHE_FILE,
            server.REFRESH_TOKEN_FILE,
            server.ONLINE_TOKEN_FILE,
        ):
            if os.path.exists(path):
                os.remove(path)

    def _client(self, peer=LAN_CLIENT):
        return TestClient(server.app, client=peer)

    def _headers(self, extra=None):
        headers = {"Authorization": f"Bearer {self.local_token}"}
        if extra:
            headers.update(extra)
        return headers

    def _write_last_verified(self, verified_at=None, online_user_id=None):
        payload = {
            "device_token": DEVICE_TOKEN,
            "status": "active",
            "verified_at": (
                time.time() if verified_at is None else verified_at
            ),
            "online_user_id": online_user_id,
        }
        server._write_secret(server.DEVICE_LAST_VERIFIED_FILE, json.dumps(payload))

    def _read_last_verified(self):
        raw = server._read_secret(server.DEVICE_LAST_VERIFIED_FILE)
        return json.loads(raw) if raw else None

    def _write_subscription(self, plan="BASIC", status="active", checked_at=None,
                            online_user_id=None):
        payload = {
            "plan": plan,
            "status": status,
            "checked_at": time.time() if checked_at is None else checked_at,
            "online_user_id": online_user_id,
        }
        server._write_secret(
            server.SUBSCRIPTION_CACHE_FILE, json.dumps(payload)
        )

    def _request(self, path="/api/v1/files/list", peer="127.0.0.1",
                 headers=None):
        return SimpleNamespace(
            url=SimpleNamespace(path=path),
            headers=headers or {},
            client=SimpleNamespace(host=peer),
            state=SimpleNamespace(),
        )

    # ---------- device status fallback ----------

    def test_lan_without_token_uses_persisted_active_and_reports_unavailable(self):
        self._write_last_verified()

        res = self._client().get(PROTECTED_PATH, headers=self._headers())

        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json().get("online_signin"), "unavailable")

    def test_lan_without_token_and_no_record_is_retryable_503(self):
        res = self._client().get(PROTECTED_PATH, headers=self._headers())

        self.assertEqual(res.status_code, 503)
        self.assertEqual(res.json().get("code"), "laptop_signin_unavailable")

    def test_remote_without_token_never_uses_persisted_fallback(self):
        self._write_last_verified()

        res = self._client(REMOTE_CLIENT).get(
            PROTECTED_PATH, headers=self._headers()
        )

        self.assertEqual(res.status_code, 503)
        self.assertEqual(res.json().get("code"), "laptop_signin_unavailable")

    def test_relay_without_token_never_uses_persisted_fallback(self):
        self._write_last_verified()

        res = self._client().get(
            PROTECTED_PATH,
            headers=self._headers({"X-JCloud-Relay": "1"}),
        )

        self.assertEqual(res.status_code, 503)
        self.assertEqual(res.json().get("code"), "laptop_signin_unavailable")

    def test_lan_connection_error_falls_back_without_extending_record_age(self):
        verified_at = time.time() - 2 * 24 * 60 * 60
        self._write_last_verified(verified_at=verified_at)
        server._online_user_token = "access-token"

        with mock.patch.object(
            server.requests, "get", side_effect=server.requests.ConnectionError("down")
        ) as get:
            res = self._client().get(PROTECTED_PATH, headers=self._headers())

        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json().get("online_signin"), "unavailable")
        get.assert_called_once()
        self.assertEqual(
            get.call_args.kwargs["timeout"], server.LAN_DEVICE_STATUS_VERIFY_TIMEOUT
        )
        record = self._read_last_verified()
        self.assertAlmostEqual(record["verified_at"], verified_at, places=3)

    def test_lan_status_5xx_falls_back_to_persisted_active(self):
        self._write_last_verified()
        server._online_user_token = "access-token"

        with mock.patch.object(
            server.requests, "get", return_value=_Response(503, {"detail": "down"})
        ):
            res = self._client().get(PROTECTED_PATH, headers=self._headers())

        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json().get("online_signin"), "unavailable")

    def test_lan_connection_error_without_record_is_503_online_unreachable(self):
        server._online_user_token = "access-token"

        with mock.patch.object(
            server.requests, "get", side_effect=server.requests.ConnectionError("down")
        ):
            res = self._client().get(PROTECTED_PATH, headers=self._headers())

        self.assertEqual(res.status_code, 503)
        self.assertEqual(res.json().get("code"), "online_unreachable")

    def test_lan_status_404_revokes_and_clears_persisted_record(self):
        self._write_last_verified()
        server._online_user_token = "access-token"

        with mock.patch.object(
            server.requests, "get", return_value=_Response(404, {"detail": "gone"})
        ):
            res = self._client().get(PROTECTED_PATH, headers=self._headers())

        self.assertEqual(res.status_code, 401)
        self.assertIsNone(self._read_last_verified())

    def test_lan_non_active_verdict_clears_persisted_record(self):
        self._write_last_verified()
        server._online_user_token = "access-token"

        with mock.patch.object(
            server.requests, "get",
            return_value=_Response(200, {"status": "revoked"}),
        ):
            res = self._client().get(PROTECTED_PATH, headers=self._headers())

        self.assertEqual(res.status_code, 401)
        self.assertIsNone(self._read_last_verified())

    def test_lan_refresh_refusal_does_not_fall_back_and_clears_record(self):
        self._write_last_verified()
        server._online_user_token = "access-token"
        server._online_refresh_token = "refresh-token"

        with mock.patch.object(
            server.requests, "get", return_value=_Response(401, {"detail": "expired"})
        ), mock.patch.object(
            server.requests, "post",
            return_value=_Response(401, {"detail": "Refresh token has been revoked."}),
        ):
            res = self._client().get(PROTECTED_PATH, headers=self._headers())

        self.assertEqual(res.status_code, 503)
        self.assertEqual(res.json().get("code"), "laptop_signin_unavailable")
        self.assertIsNone(self._read_last_verified())
        self.assertIsNone(server._online_refresh_token)

    def test_lan_transient_refresh_failure_falls_back(self):
        self._write_last_verified()
        server._online_user_token = "access-token"
        server._online_refresh_token = "refresh-token"

        with mock.patch.object(
            server.requests, "get", return_value=_Response(401, {"detail": "expired"})
        ), mock.patch.object(
            server.requests, "post",
            side_effect=server.requests.ConnectionError("down"),
        ):
            res = self._client().get(PROTECTED_PATH, headers=self._headers())

        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json().get("online_signin"), "unavailable")
        self.assertIsNotNone(self._read_last_verified())

    def test_lan_backoff_skips_repeated_checks_then_retries(self):
        self._write_last_verified()
        server._online_user_token = "access-token"

        with mock.patch.object(
            server.requests,
            "get",
            side_effect=[
                server.requests.ConnectionError("down"),
                _Response(200, {"status": "active"}),
            ],
        ) as get:
            first = self._client().get(PROTECTED_PATH, headers=self._headers())
            second = self._client().get(PROTECTED_PATH, headers=self._headers())

            self.assertEqual(first.status_code, 200)
            self.assertEqual(first.json().get("online_signin"), "unavailable")
            self.assertEqual(second.status_code, 200)
            self.assertEqual(second.json().get("online_signin"), "unavailable")
            self.assertEqual(get.call_count, 1)

            server._device_status_offline_retry_until[DEVICE_TOKEN] = time.time() - 1

            third = self._client().get(PROTECTED_PATH, headers=self._headers())

        self.assertEqual(third.status_code, 200)
        self.assertEqual(third.json().get("online_signin"), "ok")
        self.assertEqual(get.call_count, 2)

    def test_expired_persisted_record_refuses_lan_fallback(self):
        self._write_last_verified(
            verified_at=time.time()
            - (server.DEVICE_LAST_VERIFIED_MAX_AGE_SECONDS + 1)
        )

        res = self._client().get(PROTECTED_PATH, headers=self._headers())

        self.assertEqual(res.status_code, 503)
        self.assertEqual(res.json().get("code"), "laptop_signin_unavailable")

    def test_restart_clears_memory_but_persisted_record_still_allows_lan(self):
        self._write_last_verified()

        with server._device_status_cache_lock:
            server._device_status_cache.clear()
            server._device_status_offline_retry_until.clear()

        res = self._client().get(PROTECTED_PATH, headers=self._headers())

        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json().get("online_signin"), "unavailable")

    def test_fresh_cache_skip_does_not_extend_persisted_timestamp(self):
        verified_at = time.time() - 100
        self._write_last_verified(verified_at=verified_at)
        server._online_user_token = "access-token"

        with server._device_status_cache_lock:
            server._device_status_cache[DEVICE_TOKEN] = {
                "status": "active",
                "checked_at": time.time(),
            }

        with mock.patch.object(server.requests, "get") as get:
            res = self._client().get(PROTECTED_PATH, headers=self._headers())

        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json().get("online_signin"), "ok")
        get.assert_not_called()
        record = self._read_last_verified()
        self.assertAlmostEqual(record["verified_at"], verified_at, places=3)

    def test_persisted_record_account_mismatch_is_rejected(self):
        server.save_active_pairing(self.user_id, 111)
        self._write_last_verified(online_user_id=222)

        res = self._client().get(PROTECTED_PATH, headers=self._headers())

        self.assertEqual(res.status_code, 503)
        self.assertEqual(res.json().get("code"), "laptop_signin_unavailable")

    def test_clear_device_status_removes_persisted_record(self):
        server._cache_device_status(DEVICE_TOKEN, "active")
        self.assertIsNotNone(self._read_last_verified())

        server._clear_device_status(DEVICE_TOKEN)

        self.assertIsNone(self._read_last_verified())

    # ---------- subscription cache ----------

    def test_lan_request_with_cached_subscription_serves_immediately(self):
        server._subscription_cache = {
            "plan": "BASIC",
            "status": "active",
            "checked_at": time.time() - 1000,
        }
        server._online_user_token = None
        request = self._request()
        user = mock.Mock(username="owner")

        with mock.patch.object(server.requests, "get") as get:
            returned = server.require_subscription_access(
                request, current_user=user
            )

        self.assertIs(returned, user)
        get.assert_not_called()

    def test_lan_request_with_subscription_verdict_past_cap_is_refused(self):
        # The verdict is older than the cap: the laptop has not reached My
        # Cloud for longer than the offline window the owner approved, so
        # serving it would make that window unbounded. The LAN immediate
        # path must refuse instead of granting from a stale verdict.
        server._subscription_cache = {
            "plan": "PREMIUM",
            "status": "active",
            "checked_at": time.time()
            - (server.SUBSCRIPTION_CACHE_MAX_AGE_SECONDS + 1),
        }
        request = self._request()
        user = mock.Mock(username="owner")

        with self.assertRaises(HTTPException) as caught:
            server.require_subscription_access(request, current_user=user)

        self.assertEqual(caught.exception.status_code, 403)

    def test_lan_request_with_fresh_verdict_past_5_minutes_still_serves(self):
        # Control for the test above: a verdict inside the cap keeps the LAN
        # immediate path even though the 5-minute freshness window has long
        # passed, so the cap bounds the window rather than disabling the
        # optimisation.
        server._subscription_cache = {
            "plan": "PREMIUM",
            "status": "active",
            "checked_at": time.time() - 1000,
        }
        request = self._request()
        user = mock.Mock(username="owner")

        with mock.patch.object(server.requests, "get") as get:
            returned = server.require_subscription_access(
                request, current_user=user
            )

        self.assertIs(returned, user)
        get.assert_not_called()

    def test_subscription_retry_window_does_not_serve_a_verdict_past_the_cap(self):
        # The failed-attempt retry window used to hand back the cached
        # verdict while the backend was unreachable. An aged verdict must
        # not be served through it either.
        server._online_user_token = "access-token"
        server._subscription_cache = {
            "plan": "PREMIUM",
            "status": "active",
            "checked_at": time.time()
            - (server.SUBSCRIPTION_CACHE_MAX_AGE_SECONDS + 1),
        }
        server._subscription_last_attempt_at = time.time()

        with mock.patch.object(server.requests, "get") as get:
            result = server.get_online_subscription_status()

        get.assert_not_called()
        self.assertEqual(result, {"plan": "LOCKED", "status": "inactive"})

    def test_remote_request_still_forces_fail_closed_check(self):
        server._subscription_cache = {
            "plan": "BASIC",
            "status": "active",
            "checked_at": time.time() - 1000,
        }
        request = self._request(peer="8.8.8.8")
        user = mock.Mock(username="owner")

        with mock.patch.object(
            server,
            "get_online_subscription_status",
            return_value={"plan": "PREMIUM", "status": "active"},
        ) as status:
            returned = server.require_subscription_access(
                request, current_user=user
            )

        self.assertIs(returned, user)
        self.assertTrue(status.call_args.kwargs["force"])
        self.assertTrue(status.call_args.kwargs["fail_closed"])

    def test_relay_request_keeps_its_bounded_budget_path(self):
        server._subscription_cache = {
            "plan": "PREMIUM",
            "status": "active",
            "checked_at": time.time() - 1000,
        }
        request = self._request(
            peer="8.8.8.8", headers={"X-JCloud-Relay": "1"}
        )
        user = mock.Mock(username="owner")

        with mock.patch.object(
            server,
            "get_online_subscription_status",
            return_value={"plan": "PREMIUM", "status": "active"},
        ) as status:
            returned = server.require_subscription_access(
                request, current_user=user
            )

        self.assertIs(returned, user)
        deadline = status.call_args.kwargs["deadline"]
        self.assertIsNotNone(deadline)
        self.assertLessEqual(
            deadline,
            time.monotonic()
            + server.RELAY_SUBSCRIPTION_DECISION_BUDGET_SECONDS
            + 0.2,
        )

    def test_successful_fetch_persists_and_load_restores(self):
        server._online_user_token = "access-token"

        with mock.patch.object(
            server.requests,
            "get",
            return_value=_Response(
                200, {"plan": "PREMIUM", "status": "active"}
            ),
        ) as get:
            result = server.get_online_subscription_status(force=True)

        self.assertEqual(result, {"plan": "PREMIUM", "status": "active"})
        get.assert_called_once()
        raw = server._read_secret(server.SUBSCRIPTION_CACHE_FILE)
        self.assertIsNotNone(raw)
        persisted = json.loads(raw)
        self.assertEqual(persisted["plan"], "PREMIUM")
        self.assertEqual(persisted["status"], "active")
        self.assertGreater(persisted["checked_at"], 0)

        server._subscription_cache = {
            "plan": "LOCKED",
            "status": "inactive",
            "checked_at": 0,
        }

        self.assertTrue(server._load_persisted_subscription_cache())
        self.assertEqual(server._subscription_cache["plan"], "PREMIUM")
        self.assertEqual(server._subscription_cache["status"], "active")

    def test_expired_persisted_subscription_is_not_restored(self):
        self._write_subscription(
            plan="PREMIUM",
            status="active",
            checked_at=time.time()
            - (server.SUBSCRIPTION_CACHE_MAX_AGE_SECONDS + 1),
        )
        server._subscription_cache = {
            "plan": "LOCKED",
            "status": "inactive",
            "checked_at": 0,
        }

        self.assertFalse(server._load_persisted_subscription_cache())
        self.assertEqual(server._subscription_cache["plan"], "LOCKED")
        self.assertEqual(server._subscription_cache["checked_at"], 0)

    def test_fresh_persisted_subscription_is_restored(self):
        # Control for the test above: a record inside the cap still restores
        # across a restart, so the cap bounds the window rather than
        # disabling persistence.
        self._write_subscription(plan="PREMIUM", status="active")
        server._subscription_cache = {
            "plan": "LOCKED",
            "status": "inactive",
            "checked_at": 0,
        }

        self.assertTrue(server._load_persisted_subscription_cache())
        self.assertEqual(server._subscription_cache["plan"], "PREMIUM")
        self.assertEqual(server._subscription_cache["status"], "active")

    def test_persisted_subscription_account_mismatch_is_ignored(self):
        server.save_active_pairing(self.user_id, 111)
        self._write_subscription(plan="PREMIUM", status="active", online_user_id=222)

        server._subscription_cache = {
            "plan": "LOCKED",
            "status": "inactive",
            "checked_at": 0,
        }

        self.assertFalse(server._load_persisted_subscription_cache())
        self.assertEqual(server._subscription_cache["plan"], "LOCKED")
        self.assertEqual(server._subscription_cache["checked_at"], 0)

    def test_reset_subscription_cache_clears_persisted_file(self):
        self._write_subscription()

        server.reset_subscription_cache()

        self.assertFalse(os.path.exists(server.SUBSCRIPTION_CACHE_FILE))
        self.assertFalse(server._subscription_verdict_available())

    def test_handle_revocation_clears_persisted_device_and_subscription_records(self):
        server._cache_device_status(DEVICE_TOKEN, "active")
        self._write_subscription()
        self.assertIsNotNone(self._read_last_verified())
        self.assertTrue(os.path.exists(server.SUBSCRIPTION_CACHE_FILE))

        with mock.patch.object(server, "_notify_tray"), mock.patch(
            "relay_client.stop_relay_client"
        ):
            server._handle_revocation(DEVICE_TOKEN)

        self.assertIsNone(self._read_last_verified())
        self.assertFalse(os.path.exists(server.SUBSCRIPTION_CACHE_FILE))


if __name__ == "__main__":
    unittest.main()
