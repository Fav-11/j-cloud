"""Tests for laptop online-token recovery through the local renewal flow.

Covers the recovery contract:
  * a laptop that lost its refresh token recovers it when the paired phone
    renews its local session (device-session + access-token refresh);
  * recovery is rejected for revoked, mismatched or superseded devices;
  * recovery over a remote tunnel request is refused (LAN/relay only);
  * ordinary renewal (laptop already signed in) still works.

Run with:
    python -m unittest test_pairing_recovery -v
"""

import os
import tempfile
import unittest
from unittest import mock

import requests  # noqa: E402

TEST_DATA_DIR = os.environ.get("JCLOUD_TEST_DATA_DIR")

if not TEST_DATA_DIR:
    TEST_DATA_DIR = tempfile.mkdtemp(prefix="jcloud_recovery_test_")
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

RENEWAL_PATH = "/api/v1/auth/local-renewal"


def _assert_isolated_test_data():
    allowed = os.path.realpath(TEST_DATA_DIR)
    resolved = os.path.realpath(server.USER_DATA_DIR)

    if os.path.commonpath([resolved, allowed]) != allowed:
        raise AssertionError("Credentials escaped the test temp dir.")

    for path in (
        server.DEVICE_ID_FILE,
        server.REFRESH_TOKEN_FILE,
        server.PAIRING_STATE_FILE,
    ):
        if os.path.commonpath([os.path.realpath(path), allowed]) != allowed:
            raise AssertionError(f"Credential path {path!r} escapes the temp dir.")


def setUpModule():
    _assert_isolated_test_data()


class _Reply:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload
        self.text = str(payload)

    def json(self):
        return self._payload


class PairingRecoveryTest(unittest.TestCase):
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

        for path in (
            server.DEVICE_ID_FILE,
            server.REFRESH_TOKEN_FILE,
            server.PAIRING_STATE_FILE,
        ):
            if os.path.exists(path):
                os.remove(path)

        db = self.SessionLocal()
        try:
            user = server.UserModel(
                username="owner",
                password_hash="x",
                password_salt="y",
            )
            db.add(user)
            db.commit()

            device = server.DeviceModel(
                device_name="TEST-LAPTOP",
                device_token="laptop-recovery1",
                is_active=True,
                user_id=user.id,
            )
            db.add(device)
            db.commit()

            self.local_user_id = user.id
            self.device_id = device.id
        finally:
            db.close()

        server._write_secret(
            server.DEVICE_ID_FILE, "laptop-recovery1", allow_unprotected=True
        )
        server.save_active_pairing(self.local_user_id, online_user_id=20)

        server._online_user_token = "old-access-token"
        server._online_refresh_token = None
        server._last_refresh_failure = None

        self.client = TestClient(server.app)

    def tearDown(self):
        self.sessionlocal_patch.stop()
        self.engine.dispose()
        server._online_user_token = None
        server._online_refresh_token = None

        for path in (
            server.DEVICE_ID_FILE,
            server.REFRESH_TOKEN_FILE,
            server.PAIRING_STATE_FILE,
        ):
            if os.path.exists(path):
                os.remove(path)

    # ---------- helpers ----------

    def _post(self, headers=None):
        merged = {"Authorization": "Bearer phone-online-token"}
        if headers:
            merged.update(headers)

        return self.client.post(RENEWAL_PATH, headers=merged)

    def _run_recovery(self, *, device_status=200, remote=False, relay=False):
        calls = []

        def fake_post(url, **kwargs):
            calls.append(url)

            if url.endswith("/auth/device-session"):
                if device_status != 200:
                    return _Reply(device_status, {"detail": "refused"})
                return _Reply(200, {"refresh_token": "rt-from-device-session"})

            if url.endswith("/auth/refresh"):
                return _Reply(
                    200, {"token": "at-recovered", "refresh_token": "rt-rotated"}
                )

            return _Reply(404, {})

        headers = {"X-JCloud-Relay": "1"} if relay else None

        with mock.patch.object(
            server, "validate_phone_user_token", return_value={"id": 20, "username": "owner"}
        ), mock.patch.object(
            server, "is_remote_cloudflare_request", return_value=remote
        ), mock.patch.object(
            server.requests, "post", side_effect=fake_post
        ):
            res = self._post(headers)

        return res, calls

    # ---------- tests ----------

    def test_01_missing_refresh_token_is_recovered(self):
        res, calls = self._run_recovery()

        self.assertEqual(res.status_code, 200)
        self.assertIn("local_token", res.json())
        self.assertEqual(server._online_user_token, "at-recovered")
        self.assertEqual(server._online_refresh_token, "rt-rotated")
        self.assertEqual(
            server._read_secret(server.REFRESH_TOKEN_FILE), "rt-rotated"
        )
        self.assertTrue(any(url.endswith("/auth/device-session") for url in calls))
        self.assertTrue(any(url.endswith("/auth/refresh") for url in calls))

    def test_02_existing_signin_renews_without_recovery_path(self):
        server._online_refresh_token = "rt-existing"

        res, calls = self._run_recovery()

        self.assertEqual(res.status_code, 200)
        self.assertEqual(server._online_refresh_token, "rt-from-device-session")
        # No access-token refresh is forced by the recovery path.
        self.assertFalse(any(url.endswith("/auth/refresh") for url in calls))

    def test_03_revoked_device_cannot_be_resurrected(self):
        db = self.SessionLocal()
        try:
            device = db.query(server.DeviceModel).filter_by(id=self.device_id).first()
            device.is_active = False
            db.commit()
        finally:
            db.close()

        res, calls = self._run_recovery()

        self.assertEqual(res.status_code, 403)
        self.assertEqual(calls, [])
        self.assertIsNone(server._online_refresh_token)
        self.assertIsNone(server._read_secret(server.REFRESH_TOKEN_FILE))

    def test_04_superseded_local_user_is_rejected(self):
        server.save_active_pairing(self.local_user_id + 999, online_user_id=20)

        res, calls = self._run_recovery()

        self.assertEqual(res.status_code, 401)
        self.assertEqual(calls, [])
        self.assertIsNone(server._online_refresh_token)

    def test_05_mismatched_online_account_is_rejected(self):
        server.save_active_pairing(self.local_user_id, online_user_id=99)

        res, calls = self._run_recovery()

        self.assertEqual(res.status_code, 401)
        self.assertEqual(calls, [])

    def test_06_remote_recovery_is_refused(self):
        res, calls = self._run_recovery(remote=True, relay=False)

        self.assertEqual(res.status_code, 503)
        self.assertEqual(calls, [])
        self.assertIsNone(server._online_refresh_token)

    def test_07_relay_recovery_is_allowed(self):
        res, calls = self._run_recovery(remote=True, relay=True)

        self.assertEqual(res.status_code, 200)
        self.assertEqual(server._online_refresh_token, "rt-rotated")
        self.assertTrue(any(url.endswith("/auth/device-session") for url in calls))

    def test_08_backend_5xx_does_not_persist_a_token(self):
        res, calls = self._run_recovery(device_status=502)

        self.assertEqual(res.status_code, 503)
        self.assertIsNone(server._online_refresh_token)
        self.assertIsNone(server._read_secret(server.REFRESH_TOKEN_FILE))

    def test_09_device_revoked_online_is_permanent(self):
        res, calls = self._run_recovery(device_status=403)

        self.assertEqual(res.status_code, 403)
        self.assertIsNone(server._online_refresh_token)

    def test_10_recovered_refresh_token_survives_restart(self):
        res, _ = self._run_recovery()

        self.assertEqual(res.status_code, 200)

        # Simulate a laptop server restart: memory is empty, startup
        # reloads the persisted token, and the laptop can sign in again
        # without the phone re-pairing or re-sending anything.
        server._online_refresh_token = None
        server._online_user_token = None
        server.load_online_refresh_token()

        self.assertEqual(server._online_refresh_token, "rt-rotated")


if __name__ == "__main__":
    unittest.main()
