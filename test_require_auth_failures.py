"""Tests for require_auth() temporary-failure vs permanent-revocation handling.

Contract under test:
  * a laptop that cannot confirm its own online sign-in (missing refresh
    token, backend 5xx, backend unreachable) answers with a RETRYABLE 503
    and keeps the paired device + local session intact;
  * a confirmed revocation answers 401 and deactivates the device;
  * the bounded LAN/relay cached-ACTIVE grace survives, and is never
    granted to a remote request.

Run with:
    python -m unittest test_require_auth_failures -v
"""

import os
import tempfile
import unittest
from datetime import timedelta
from unittest import mock

import requests  # noqa: E402

TEST_DATA_DIR = os.environ.get("JCLOUD_TEST_DATA_DIR")

if not TEST_DATA_DIR:
    TEST_DATA_DIR = tempfile.mkdtemp(prefix="jcloud_auth_test_")
    os.environ["JCLOUD_TEST_DATA_DIR"] = TEST_DATA_DIR


def _patch_server_constants():
    os.environ["MY_CLOUD_USER_DATA_DIR"] = TEST_DATA_DIR
    os.environ["USER_DATA_DIR"] = TEST_DATA_DIR
    db_path = os.path.join(TEST_DATA_DIR, "test.db").replace("\\", "/")
    os.environ["DATABASE_URL"] = f"sqlite:///{db_path}"


_patch_server_constants()

import server  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

PROTECTED_PATH = "/api/v1/system/tunnel-url"
LAN_CLIENT = ("127.0.0.1", 50000)
REMOTE_CLIENT = ("8.8.8.8", 50000)


def _assert_isolated_test_data():
    """Fail loudly if credentials resolved outside the test temp dir."""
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

    def json(self):
        return self._payload


class RequireAuthFailureTest(unittest.TestCase):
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

        server._online_user_token = None
        server._online_refresh_token = None
        server._last_refresh_failure = None
        server._reactivation_required = False

        with server._device_status_cache_lock:
            server._device_status_cache.clear()
            server._device_status_offline_retry_until.clear()

        for path in (
            server.PAIRING_STATE_FILE,
            server.DEVICE_LAST_VERIFIED_FILE,
            server.SUBSCRIPTION_CACHE_FILE,
        ):
            if os.path.exists(path):
                os.remove(path)

        db = self.SessionLocal()
        try:
            user = server.UserModel(
                username="auth-owner",
                password_hash="x",
                password_salt="y",
            )
            db.add(user)
            db.commit()
            self.user_id = user.id

            device = server.DeviceModel(
                device_name="TEST-LAPTOP",
                device_token="laptop-auth-test",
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

        for path in (
            server.PAIRING_STATE_FILE,
            server.DEVICE_LAST_VERIFIED_FILE,
            server.SUBSCRIPTION_CACHE_FILE,
        ):
            if os.path.exists(path):
                os.remove(path)

    # ---------- helpers ----------

    def _client(self, peer=LAN_CLIENT):
        return TestClient(server.app, client=peer)

    def _headers(self, extra=None):
        headers = {"Authorization": f"Bearer {self.local_token}"}

        if extra:
            headers.update(extra)

        return headers

    def _device(self):
        db = self.SessionLocal()
        try:
            return (
                db.query(server.DeviceModel)
                .filter(server.DeviceModel.id == self.device_pk)
                .first()
            )
        finally:
            db.close()

    def _session_exists(self):
        db = self.SessionLocal()
        try:
            return (
                db.query(server.SessionModel)
                .filter(server.SessionModel.token == self.local_token)
                .first()
                is not None
            )
        finally:
            db.close()

    def _assert_retryable(self, response, expected_code):
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json().get("code"), expected_code)

        # The paired device and the phone's local session survive.
        self.assertTrue(self._device().is_active)
        self.assertTrue(self._session_exists())

    # ---------- retryable failures ----------

    def test_missing_online_access_token_is_retryable(self):
        res = self._client().get(PROTECTED_PATH, headers=self._headers())

        self._assert_retryable(res, "laptop_signin_unavailable")

    def test_missing_refresh_token_is_retryable(self):
        server._online_user_token = "expired-access-token"
        server._online_refresh_token = None

        with mock.patch("server.requests.get") as m_get:
            m_get.return_value = _Response(401)

            res = self._client().get(PROTECTED_PATH, headers=self._headers())

        self._assert_retryable(res, "laptop_signin_unavailable")

    def test_backend_5xx_is_retryable(self):
        server._online_user_token = "access-token"

        with mock.patch("server.requests.get") as m_get:
            m_get.return_value = _Response(502, {"detail": "bad gateway"})

            res = self._client().get(PROTECTED_PATH, headers=self._headers())

        self._assert_retryable(res, "online_error")

    def test_backend_unreachable_is_retryable(self):
        server._online_user_token = "access-token"

        with mock.patch("server.requests.get") as m_get:
            m_get.side_effect = requests.ConnectionError("refused")

            res = self._client().get(PROTECTED_PATH, headers=self._headers())

        self._assert_retryable(res, "online_unreachable")

    # ---------- permanent revocation ----------

    def test_confirmed_revocation_is_permanent_401(self):
        server._online_user_token = "access-token"

        with mock.patch("server.requests.get") as m_get:
            m_get.return_value = _Response(200, {"status": "revoked"})

            res = self._client().get(PROTECTED_PATH, headers=self._headers())

        self.assertEqual(res.status_code, 401)
        self.assertFalse(self._device().is_active)
        self.assertFalse(self._session_exists())

    def test_status_404_is_permanent_401(self):
        server._online_user_token = "access-token"

        with mock.patch("server.requests.get") as m_get:
            m_get.return_value = _Response(404, {"detail": "not found"})

            res = self._client().get(PROTECTED_PATH, headers=self._headers())

        self.assertEqual(res.status_code, 401)
        self.assertFalse(self._device().is_active)
        self.assertFalse(self._session_exists())

    # ---------- bounded LAN/relay grace ----------

    def test_lan_uses_cached_active_grace_without_online_call(self):
        server._online_user_token = "access-token"
        server._cache_device_status("laptop-auth-test", "active")

        with mock.patch("server.requests.get") as m_get:
            res = self._client().get(PROTECTED_PATH, headers=self._headers())

        self.assertEqual(res.status_code, 200)
        m_get.assert_not_called()

    def test_remote_request_never_gets_grace(self):
        server._online_user_token = "access-token"
        server._cache_device_status("laptop-auth-test", "active")

        with mock.patch("server.requests.get") as m_get:
            m_get.return_value = _Response(502, {"detail": "bad gateway"})

            res = self._client(REMOTE_CLIENT).get(
                PROTECTED_PATH, headers=self._headers()
            )

        self.assertEqual(res.status_code, 503)
        m_get.assert_called_once()

    def test_relay_request_gets_lan_grace(self):
        server._online_user_token = "access-token"
        server._cache_device_status("laptop-auth-test", "active")

        with mock.patch("server.requests.get") as m_get:
            res = self._client(REMOTE_CLIENT).get(
                PROTECTED_PATH,
                headers=self._headers({"X-JCloud-Relay": "1"}),
            )

        self.assertEqual(res.status_code, 200)
        m_get.assert_not_called()


if __name__ == "__main__":
    unittest.main()
