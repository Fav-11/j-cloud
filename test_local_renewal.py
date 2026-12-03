"""Tests for POST /api/v1/auth/local-renewal and GET /api/v1/system/status.

Run with:
    python -m unittest test_local_renewal -v
"""

import os
import threading
import tempfile
import unittest
from unittest import mock

import requests  # noqa: E402

# Point secrets at a temp dir so we don't touch real credential files.
#
# Every test module in one unittest run shares the same directory: server.py
# resolves its paths once at import, so a per-module temp dir would make the
# second module's isolation guard fail (or, worse, silently point at the
# first module's data).
TEST_DATA_DIR = os.environ.get("JCLOUD_TEST_DATA_DIR")

if not TEST_DATA_DIR:
    TEST_DATA_DIR = tempfile.mkdtemp(prefix="jcloud_test_")
    os.environ["JCLOUD_TEST_DATA_DIR"] = TEST_DATA_DIR


def _patch_server_constants():
    """Patch server module constants before importing server."""
    os.environ["MY_CLOUD_USER_DATA_DIR"] = TEST_DATA_DIR
    os.environ["USER_DATA_DIR"] = TEST_DATA_DIR
    db_path = os.path.join(TEST_DATA_DIR, "test.db").replace("\\", "/")
    os.environ["DATABASE_URL"] = f"sqlite:///{db_path}"


_patch_server_constants()

import server  # noqa: E402
from server import app, SESSION_LIFETIME, DEVICE_ID_FILE, REFRESH_TOKEN_FILE  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402


def _assert_isolated_test_data():
    """Fail loudly if any credential path escapes TEST_DATA_DIR.

    server.py resolves its state files once, at import time. If that ever
    regresses to the live %LOCALAPPDATA%\\J-Cloud directory, these tests
    would delete the user's real pairing and refresh token; refuse to run
    instead of proceeding.
    """
    allowed = os.path.realpath(TEST_DATA_DIR)

    def inside(path):
        try:
            return os.path.commonpath([os.path.realpath(path), allowed]) == allowed
        except ValueError:
            return False

    resolved = os.path.realpath(server.USER_DATA_DIR)

    if not inside(resolved):
        raise AssertionError(
            "Refusing to run: server.USER_DATA_DIR escaped the test temp dir "
            f"({resolved!r} is outside {allowed!r})."
        )

    local_app_data = os.environ.get("LOCALAPPDATA")

    if local_app_data:
        production = os.path.realpath(os.path.join(local_app_data, "J-Cloud"))

        if resolved == production or resolved.startswith(production + os.sep):
            raise AssertionError(
                "Refusing to run: credentials resolved to the live "
                f"production directory {production!r}."
            )

    for path in (DEVICE_ID_FILE, REFRESH_TOKEN_FILE, server.PAIRING_STATE_FILE):
        if not inside(path):
            raise AssertionError(
                f"Refusing to run: credential file {path!r} escapes {allowed!r}."
            )


def setUpModule():
    _assert_isolated_test_data()


def _write_secret(path, value):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(value)


class LocalRenewalTest(unittest.TestCase):
    """Phase 1: Verify the local renewal flow."""

    def setUp(self):
        _assert_isolated_test_data()

        # Create a dedicated engine/session for this test
        db_path = os.path.join(TEST_DATA_DIR, f"test_{id(self)}.db").replace("\\", "/")
        self.engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
        server.Base.metadata.create_all(self.engine)
        self.SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)

        # Patch module-level engine and SessionLocal BEFORE creating TestClient
        self.engine_patch = mock.patch.object(server, "engine", self.engine)
        self.sessionlocal_patch = mock.patch.object(server, "SessionLocal", self.SessionLocal)
        self.engine_patch.start()
        self.sessionlocal_patch.start()

        # Patch discovery listener to avoid port binding conflicts
        self.discovery_patch = mock.patch.object(server, "start_discovery_listener", lambda: None)
        self.discovery_patch.start()

        # Clear in-memory token state
        server._online_user_token = None
        server._online_refresh_token = None
        server._last_refresh_failure = None

        # Clean secret files and pairing state so each test starts fresh
        for f in (DEVICE_ID_FILE, REFRESH_TOKEN_FILE, server.PAIRING_STATE_FILE):
            if os.path.exists(f):
                os.remove(f)

        # Reset module-level state
        server._reactivation_required = False
        server._lan_cert_sha256 = None

        # Loopback peer: the renewal contract treats the request as local,
        # which is what a phone on the laptop's LAN/hotspot really is.
        # Starlette's default "testclient" peer is unparseable and would
        # (correctly) be classified as remote.
        self.client = TestClient(app, client=("127.0.0.1", 50000))

        # Local ownership evidence: the renewal contract requires the
        # persisted device identity to match an ACTIVE local device row.
        # A real pairing always has one; tests that exercise renewal must
        # seed it too, otherwise the endpoint correctly refuses.
        from server import UserModel, DeviceModel

        db = self.SessionLocal()
        try:
            user = UserModel(
                username="renewal-owner",
                password_hash="x",
                password_salt="y",
            )
            db.add(user)
            db.commit()
            self.local_user_id = user.id

            device = DeviceModel(
                device_name="TEST-LAPTOP",
                device_token="laptop-abc12345",
                is_active=True,
                user_id=user.id,
            )
            db.add(device)
            db.commit()
            self.device_pk = device.id
        finally:
            db.close()

        # Online account id this laptop is paired to. Deliberately
        # different from the local row id so the two identities cannot be
        # confused by a bug.
        self.online_user_id = 4242

    def tearDown(self):
        self.discovery_patch.stop()
        self.sessionlocal_patch.stop()
        self.engine_patch.stop()
        self.engine.dispose()
        for f in (DEVICE_ID_FILE, REFRESH_TOKEN_FILE, server.PAIRING_STATE_FILE):
            if os.path.exists(f):
                os.remove(f)

    # ---------- PHASE 1: Local renewal flow ----------

    def test_01_valid_online_token_renews_local_session(self):
        """1. A valid phone online access token belonging to the laptop owner
        successfully renews the local session."""
        with mock.patch.object(server, "validate_phone_user_token") as m_validate:
            m_validate.return_value = {"id": 42, "username": "alice"}
            _write_secret(DEVICE_ID_FILE, "laptop-abc12345")
            # Mock requests.post to online backend device-session
            with mock.patch("server.requests.post") as m_post:
                m_post.return_value.status_code = 200
                m_post.return_value.json.return_value = {"refresh_token": "new-refresh-token"}
                res = self.client.post(
                    "/api/v1/auth/local-renewal",
                    headers={"Authorization": "Bearer valid-phone-token"},
                )
                self.assertEqual(res.status_code, 200)
                data = res.json()
                self.assertIn("local_token", data)
                self.assertIn("expires_at", data)
                self.assertTrue(data["local_token"])

    def test_02_expired_phone_token_rejected(self):
        """2. An expired phone online access token is rejected appropriately."""
        with mock.patch.object(server, "validate_phone_user_token") as m_validate:
            m_validate.return_value = None
            _write_secret(DEVICE_ID_FILE, "laptop-abc12345")
            res = self.client.post(
                "/api/v1/auth/local-renewal",
                headers={"Authorization": "Bearer expired-token"},
            )
            self.assertEqual(res.status_code, 401)

    def test_03_other_user_cannot_renew(self):
        """3. A phone authenticated as another user cannot renew the laptop session."""
        with mock.patch.object(server, "validate_phone_user_token") as m_validate:
            m_validate.return_value = {"id": 99, "username": "bob"}
            _write_secret(DEVICE_ID_FILE, "laptop-abc12345")
            # device-session returns 404: device not registered to this user
            with mock.patch("server.requests.post") as m_post:
                m_post.return_value.status_code = 404
                res = self.client.post(
                    "/api/v1/auth/local-renewal",
                    headers={"Authorization": "Bearer bob-token"},
                )
                self.assertEqual(res.status_code, 404)

    def test_04_revoked_device_cannot_renew(self):
        """4. A revoked laptop device cannot renew its session."""
        with mock.patch.object(server, "validate_phone_user_token") as m_validate:
            m_validate.return_value = {"id": 42, "username": "alice"}
            _write_secret(DEVICE_ID_FILE, "laptop-abc12345")
            with mock.patch("server.requests.post") as m_post:
                m_post.return_value.status_code = 403
                res = self.client.post(
                    "/api/v1/auth/local-renewal",
                    headers={"Authorization": "Bearer alice-token"},
                )
                self.assertEqual(res.status_code, 403)

    def test_05_deleted_unregistered_device_cannot_renew(self):
        """5. A deleted or unregistered device cannot renew its session."""
        # Valid token, but no device identity file at all
        with mock.patch.object(server, "validate_phone_user_token") as m_validate:
            m_validate.return_value = {"id": 42, "username": "alice"}
            res = self.client.post(
                "/api/v1/auth/local-renewal",
                headers={"Authorization": "Bearer some-token"},
            )
            self.assertEqual(res.status_code, 404)

    def test_06_corrupted_device_identity_fails_safely(self):
        """6. Missing or corrupted persisted laptop device identity fails safely."""
        _write_secret(DEVICE_ID_FILE, "garbage-not-laptop-prefix")
        with mock.patch.object(server, "validate_phone_user_token") as m_validate:
            m_validate.return_value = {"id": 42, "username": "alice"}
            res = self.client.post(
                "/api/v1/auth/local-renewal",
                headers={"Authorization": "Bearer alice-token"},
            )
            self.assertEqual(res.status_code, 404)

    def test_07_backend_unavailable_no_unauthorized_session(self):
        """7. Backend unavailability does not result in an unauthorized local session
        being issued."""
        with mock.patch.object(server, "validate_phone_user_token") as m_validate:
            m_validate.side_effect = requests.RequestException("connection refused")
            _write_secret(DEVICE_ID_FILE, "laptop-abc12345")
            res = self.client.post(
                "/api/v1/auth/local-renewal",
                headers={"Authorization": "Bearer alice-token"},
            )
            self.assertEqual(res.status_code, 503)

    def test_08_endpoint_does_not_create_new_device_identity(self):
        """8. The endpoint does not silently create a new device identity."""
        # Ensure no device file exists
        if os.path.exists(DEVICE_ID_FILE):
            os.remove(DEVICE_ID_FILE)
        with mock.patch.object(server, "validate_phone_user_token") as m_validate:
            m_validate.return_value = {"id": 42, "username": "alice"}
            res = self.client.post(
                "/api/v1/auth/local-renewal",
                headers={"Authorization": "Bearer alice-token"},
            )
            self.assertEqual(res.status_code, 404)
            # Device identity file must NOT have been created
            self.assertFalse(os.path.exists(DEVICE_ID_FILE))

    def test_09_successful_renewal_creates_valid_local_session(self):
        """9. A successful renewal creates a valid local session that can access
        protected laptop endpoints."""
        with mock.patch.object(server, "validate_phone_user_token") as m_validate:
            m_validate.return_value = {"id": 42, "username": "alice"}
            _write_secret(DEVICE_ID_FILE, "laptop-abc12345")
            with mock.patch("server.requests.post") as m_post:
                m_post.return_value.status_code = 200
                m_post.return_value.json.return_value = {"refresh_token": "new-refresh-token"}
                res = self.client.post(
                    "/api/v1/auth/local-renewal",
                    headers={"Authorization": "Bearer alice-token"},
                )
                self.assertEqual(res.status_code, 200)
                token = res.json()["local_token"]
                # The renewed token should access a protected endpoint
                # (GET / is protected by require_auth)
                res2 = self.client.get("/", headers={"Authorization": f"Bearer {token}"})
                self.assertEqual(res2.status_code, 200)

    def test_10_existing_sessions_remain_usable(self):
        """10. Existing valid local sessions remain usable after another session
        is renewed."""
        # First renewal
        with mock.patch.object(server, "validate_phone_user_token") as m_validate:
            m_validate.return_value = {"id": 42, "username": "alice"}
            _write_secret(DEVICE_ID_FILE, "laptop-abc12345")
            with mock.patch("server.requests.post") as m_post:
                m_post.return_value.status_code = 200
                m_post.return_value.json.return_value = {"refresh_token": "rt-1"}
                res1 = self.client.post(
                    "/api/v1/auth/local-renewal",
                    headers={"Authorization": "Bearer alice-token"},
                )
                token1 = res1.json()["local_token"]

        # Second renewal with different token
        with mock.patch.object(server, "validate_phone_user_token") as m_validate:
            m_validate.return_value = {"id": 42, "username": "alice"}
            with mock.patch("server.requests.post") as m_post:
                m_post.return_value.status_code = 200
                m_post.return_value.json.return_value = {"refresh_token": "rt-2"}
                res2 = self.client.post(
                    "/api/v1/auth/local-renewal",
                    headers={"Authorization": "Bearer alice-token-2"},
                )
                token2 = res2.json()["local_token"]

        # First token still works
        res3 = self.client.get("/", headers={"Authorization": f"Bearer {token1}"})
        self.assertEqual(res3.status_code, 200)

        # Second token works too
        res4 = self.client.get("/", headers={"Authorization": f"Bearer {token2}"})
        self.assertEqual(res4.status_code, 200)

    # ---------- PHASE 1: Refresh-token rotation audit ----------

    def test_11_new_refresh_token_persisted(self):
        """Newly issued refresh token is persisted securely."""
        with mock.patch.object(server, "validate_phone_user_token") as m_validate:
            m_validate.return_value = {"id": 42, "username": "alice"}
            _write_secret(DEVICE_ID_FILE, "laptop-abc12345")
            with mock.patch("server.requests.post") as m_post:
                m_post.return_value.status_code = 200
                m_post.return_value.json.return_value = {"refresh_token": "rotated-rt-123"}
                res = self.client.post(
                    "/api/v1/auth/local-renewal",
                    headers={"Authorization": "Bearer alice-token"},
                )
                self.assertEqual(res.status_code, 200)
                # Check the token was persisted to disk (DPAPI-encrypted on Windows)
                self.assertTrue(os.path.exists(REFRESH_TOKEN_FILE))
                saved = server._read_secret(REFRESH_TOKEN_FILE)
                self.assertEqual(saved, "rotated-rt-123")

    def test_12_concurrent_renewals_safe(self):
        """Concurrent renewal requests cannot corrupt refresh-token state.

        Setup rules this test follows, so a failure means a production
        race and not a fixture race:

        * The local user exists BEFORE any request runs.
        * A pairing record links the online account id to that local
          user, so get_or_create_local_user() reuses it instead of
          creating one user per concurrent request (concurrent inserts
          of the same username would collide on the UNIQUE index).
        * The device identity is written with the server's own
          protected writer. Writing plain text here would make the
          first _read_secret() call _upgrade_plain_secret() while other
          threads read the same path.

        device-session revokes the laptop's previous refresh session and
        issues a new token, so the renewal endpoint serialises that call
        and its persistence under _online_refresh_lock. This test then
        asserts the persisted token is the newest one issued.
        """
        import json

        # The seeded local user/device from setUp is the pairing target.
        # online_user_id is the phone's online account id, which is a
        # different namespace from the local row id.
        server._write_secret(
            server.PAIRING_STATE_FILE,
            json.dumps(
                {
                    "local_user_id": self.local_user_id,
                    "online_user_id": self.online_user_id,
                }
            ),
        )

        # Write device identity with server's protected writer so the file
        # is DPAPI-encrypted on Windows. Writing plain text would trigger
        # _upgrade_plain_secret() on first read, which rewrites the file
        # non-atomically and races under concurrent reads — causing
        # intermittent 404s in this test.
        server._write_secret(DEVICE_ID_FILE, "laptop-abc12345")

        results = []
        lock = threading.Lock()
        issued_refresh_tokens = []

        shared_validate = mock.MagicMock(
            return_value={"id": self.online_user_id, "username": "concurrent-user"}
        )

        class DeviceSessionResponse:
            status_code = 200
            text = ""

            def __init__(self, token):
                self._token = token

            def json(self):
                return {"refresh_token": self._token}

        class AccessTokenResponse:
            status_code = 200
            text = ""

            def json(self):
                return {"access_token": "new-access-token"}

        def device_session_side_effect(*args, **kwargs):
            url = str(args[0]) if args else ""

            # The recovery branch exchanges the new refresh token for an
            # access token on the separate /auth/refresh endpoint. That is
            # not a device-session rotation and must not consume a token
            # from the rotation sequence.
            if url.endswith("/api/v1/auth/refresh"):
                return AccessTokenResponse()

            # Each device-session call issues a NEW refresh token,
            # mirroring the backend (which first revokes the previous
            # refresh session).
            with lock:
                issued_refresh_tokens.append(f"rt-{len(issued_refresh_tokens) + 1}")
                token = issued_refresh_tokens[-1]
            return DeviceSessionResponse(token)

        def do_renewal():
            # NOTE: the mocks below are installed ONCE, outside the threads,
            # around the whole start/join barrier. Entering and exiting a
            # mock.patch context manager inside each thread is not safe:
            # mock keeps a global stack, so the first thread to leave its
            # with-block restores the ORIGINAL requests.post for every
            # thread, including the ones still inside their own patched
            # region. The request still in flight then calls the live online
            # backend with a test token, which answers 401
            # ("Token has expired or is invalid"), and the endpoint converts
            # that into 503 online_error -- a fixture race that looked like a
            # 10% product failure (5/50 runs, exactly one thread of five).
            # Hoisting the patches removes the race without changing any
            # assertion or the product's lock serialisation.
            res = self.client.post(
                "/api/v1/auth/local-renewal",
                headers={"Authorization": "Bearer concurrent-token"},
            )
            with lock:
                results.append(
                    (
                        res.status_code,
                        res.json().get("local_token") if res.status_code == 200 else None,
                    )
                )

        # Patches applied once for the whole barrier (see do_renewal note).
        with mock.patch.object(server, "validate_phone_user_token", shared_validate):
            with mock.patch("server.requests.post", side_effect=device_session_side_effect):
                threads = [threading.Thread(target=do_renewal) for _ in range(5)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()

        # 1. All five concurrent renewals succeed.
        self.assertEqual(len(results), 5)
        self.assertEqual([s for s, _ in results], [200] * 5)

        # 2. Each response carries a distinct, non-empty local token.
        tokens = [t for _, t in results]
        self.assertEqual(len(set(tokens)), 5)
        self.assertTrue(all(tokens))

        # 3. Every issued local token opens a protected endpoint: all
        #    requests end up with a valid local session.
        for token in tokens:
            res = self.client.get("/", headers={"Authorization": f"Bearer {token}"})
            self.assertEqual(res.status_code, 200)

        # 4. Rotation happened once per request, in order, and the token
        #    left on disk is the NEWEST one issued — never a token that a
        #    later device-session call already revoked.
        self.assertEqual(len(issued_refresh_tokens), 5)
        self.assertEqual(server._read_secret(REFRESH_TOKEN_FILE), "rt-5")

    def test_13_no_old_refresh_token_reused(self):
        """No old refresh token is accidentally restored or reused after rotation."""
        with mock.patch.object(server, "validate_phone_user_token") as m_validate:
            m_validate.return_value = {"id": 42, "username": "alice"}
            _write_secret(DEVICE_ID_FILE, "laptop-abc12345")
            with mock.patch("server.requests.post") as m_post:
                m_post.return_value.status_code = 200
                m_post.return_value.json.return_value = {"refresh_token": "new-rt"}
                res = self.client.post(
                    "/api/v1/auth/local-renewal",
                    headers={"Authorization": "Bearer alice-token"},
                )
                self.assertEqual(res.status_code, 200)
                saved = server._read_secret(REFRESH_TOKEN_FILE)
                self.assertEqual(saved, "new-rt")

    def test_14_no_credentials_in_logs(self):
        """Credentials are never written to logs."""
        with mock.patch.object(server, "validate_phone_user_token") as m_validate:
            m_validate.return_value = {"id": 42, "username": "alice"}
            _write_secret(DEVICE_ID_FILE, "laptop-abc12345")
            with mock.patch("server.requests.post") as m_post:
                m_post.return_value.status_code = 200
                m_post.return_value.json.return_value = {"refresh_token": "rt-secret"}
                # Capture log records
                import logging
                log_capture = []

                class CaptureHandler(logging.Handler):
                    def emit(self, record):
                        log_capture.append(self.format(record))

                handler = CaptureHandler()
                server.logger.addHandler(handler)
                try:
                    res = self.client.post(
                        "/api/v1/auth/local-renewal",
                        headers={"Authorization": "Bearer secret-phone-token"},
                    )
                    self.assertEqual(res.status_code, 200)
                finally:
                    server.logger.removeHandler(handler)

                all_logs = " ".join(log_capture)
                self.assertNotIn("secret-phone-token", all_logs)
                self.assertNotIn("rt-secret", all_logs)


if __name__ == "__main__":
    unittest.main()
