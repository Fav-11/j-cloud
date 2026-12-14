"""Regression tests for Stage 6 findings S6-1, S6-2 and S6-3.

S6-1: a 200 refresh response with no token must not be read as revocation.
S6-2: revoke_devices_batch must answer the promised 503 (not UnboundLocalError)
      when the lock query fails.
S6-3: the laptop's identity predicate must accept the same laptop ids the
      online backend accepts.

No PostgreSQL, no network, no FastAPI startup and no real credential store is
used: the backend calls a fake connection, `requests` is mocked, and the server
module is pointed at a temporary data directory. Nothing here proves real lock
contention, a real database failure or a real backend.

Run with:
    venv\\Scripts\\python.exe -m unittest test_s6_regression_fixes -v
"""

import os
import sys
import tempfile
import types
import unittest
from unittest import mock

os.environ.setdefault("JWT_SECRET", "test-only-secret")
os.environ.setdefault("PAYSTACK_SECRET_KEY", "test-only-paystack")
os.environ.setdefault(
    "DATABASE_URL",
    "postgresql://test:test@127.0.0.1:5432/test",
)

# server.py derives its sqlite path from this directory; keep every file this
# suite writes out of the user's real profile. Share JCLOUD_TEST_DATA_DIR with
# the other suites (first importer wins) so importing several test files in one
# pytest process cannot point server.DEVICE_ID_FILE at another suite's temp dir.
TEST_DATA_DIR = os.environ.get("JCLOUD_TEST_DATA_DIR")

if not TEST_DATA_DIR:
    TEST_DATA_DIR = tempfile.mkdtemp(prefix="jcloud_s6_test_")
    os.environ["JCLOUD_TEST_DATA_DIR"] = TEST_DATA_DIR

os.environ["MY_CLOUD_USER_DATA_DIR"] = TEST_DATA_DIR
os.environ["USER_DATA_DIR"] = TEST_DATA_DIR


class _NoopCursor:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, *args, **kwargs):
        return None

    def fetchone(self):
        return None

    def fetchall(self):
        return []


class _NoopConnection:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        return _NoopCursor()

    def commit(self):
        pass

    def rollback(self):
        pass


class _NoopPool:
    def __init__(self, *args, **kwargs):
        self.closed = False

    def open(self):
        pass

    def close(self):
        pass

    def getconn(self):
        return _NoopConnection()

    def putconn(self, conn):
        pass


# online_backend builds a connection pool at import time; stubbing the module
# keeps this suite offline (the same approach as test_device_account_lifecycle).
_pool_module = types.ModuleType("psycopg_pool")
_pool_module.ConnectionPool = _NoopPool
sys.modules["psycopg_pool"] = _pool_module

import online_backend as backend  # noqa: E402
import server  # noqa: E402


def _response(status_code=200, payload=None, text=""):
    response = mock.Mock()
    response.status_code = status_code
    response.text = text
    response.json = lambda: {} if payload is None else payload
    return response


class S61RefreshContractTests(unittest.TestCase):
    """A malformed 200 from the refresh endpoint is not a revocation."""

    def setUp(self):
        self.tokens = mock.patch.multiple(
            server,
            _online_user_token="access-token",
            _online_refresh_token="refresh-token-1",
            _last_refresh_failure=None,
        )
        self.tokens.start()
        self.addCleanup(self.tokens.stop)

        self.device_id = mock.patch.object(
            server, "get_or_create_device_id", return_value="laptop-abc12345"
        )
        self.device_id.start()
        self.addCleanup(self.device_id.stop)

        self.handled = mock.patch.object(server, "_handle_revocation")
        self.handle_revocation = self.handled.start()
        self.addCleanup(self.handled.stop)

    def _revocation_check_with_refresh(self, refresh_response):
        """Run the 401 revocation branch once, with a faked refresh answer."""
        get = mock.patch.object(
            server.requests, "get", return_value=_response(401, {}, "unauthorized")
        )
        post = mock.patch.object(
            server.requests, "post", return_value=refresh_response
        )
        with get, post:
            return server._check_revocation_events()

    def test_200_without_token_is_recorded_and_does_not_revoke(self):
        malformed = _response(200, {"refresh_token": "refresh-token-2"})

        with mock.patch.object(server.requests, "post", return_value=malformed):
            self.assertFalse(server.refresh_online_access_token())

        self.assertEqual(server._last_refresh_failure, (-1, 0))

        detected = self._revocation_check_with_refresh(malformed)

        self.assertFalse(detected)
        self.handle_revocation.assert_not_called()
        # The laptop keeps its sign-in: tokens are not wiped by a contract
        # failure that may succeed on the next tick.
        self.assertEqual(server._online_user_token, "access-token")
        self.assertEqual(server._online_refresh_token, "refresh-token-1")
        self.assertEqual(server._last_refresh_failure, (-1, 0))

    def test_no_renewable_credential_does_not_revoke(self):
        """Holding no refresh token is not proof of revocation.

        Runtime evidence, 2026-12-11 09:42:37: the startup check ran with the
        access token restored but no refresh token, concluded "revoked",
        wiped both tokens, disabled the local device, deleted every phone
        session for it and stopped the relay client. A concurrent path saved
        a refresh token ten milliseconds later, and the user had to pair by
        code before the relay would work again.

        A laptop holding no renewable credential is already inert: every
        backend call needs a valid access token, so revoking it grants
        nothing while destroying a pairing that is still valid. Genuine
        refusals still revoke - see the 401/403, 404 and revoked:true cases.
        """
        if os.path.exists(server.REFRESH_TOKEN_FILE):
            os.remove(server.REFRESH_TOKEN_FILE)

        with mock.patch.object(server, "_online_refresh_token", None):
            detected = self._revocation_check_with_refresh(
                _response(200, {"token": "unused"})
            )

            self.assertFalse(detected)
            self.handle_revocation.assert_not_called()
            # The laptop keeps its sign-in: nothing was wiped.
            self.assertEqual(server._online_user_token, "access-token")

    def test_refresh_token_on_disk_is_used_before_deciding(self):
        """A token already in the credential store is not "no credential".

        Startup loads only the access token (load_online_user_token), so a
        refresh token that is on disk can be absent from memory when this
        check runs. It must be loaded and presented rather than counted as
        missing.
        """
        server.save_online_refresh_token("refresh-token-on-disk")
        self.addCleanup(
            lambda: (
                os.path.exists(server.REFRESH_TOKEN_FILE)
                and os.remove(server.REFRESH_TOKEN_FILE)
            )
        )

        rotated = _response(
            200, {"token": "access-token-2", "refresh_token": "refresh-token-2"}
        )

        with mock.patch.object(server, "_online_refresh_token", None):
            detected = self._revocation_check_with_refresh(rotated)

            self.assertFalse(detected)
            self.handle_revocation.assert_not_called()
            # The refresh ran with the stored token, so the laptop is on the
            # rotated access token and asks again instead of being revoked.
            self.assertEqual(server._online_user_token, "access-token-2")

    def test_refused_refresh_still_revokes(self):
        refused = _response(401, {"detail": "revoked"}, "revoked")

        detected = self._revocation_check_with_refresh(refused)

        self.assertTrue(detected)
        self.handle_revocation.assert_called_once()
        self.assertEqual(
            self.handle_revocation.call_args.kwargs.get("kind"),
            "token_refresh_refused",
        )

    def test_unreachable_refresh_does_not_revoke(self):
        with mock.patch.object(
            server.requests,
            "post",
            side_effect=server.requests.RequestException("backend unreachable"),
        ):
            self.assertFalse(server.refresh_online_access_token())

        self.assertEqual(server._last_refresh_failure, (0, 0))

        with mock.patch.object(
            server.requests,
            "post",
            side_effect=server.requests.RequestException("backend unreachable"),
        ):
            detected = server._check_revocation_events()

        self.assertFalse(detected)
        self.handle_revocation.assert_not_called()


class RevocationDecisionTests(unittest.TestCase):
    """Genuine refusals still revoke; only an absent credential does not.

    These are characterization guards for paths the 2026-12-11 change did not
    touch: they assert the behaviour that must survive it.
    """

    def setUp(self):
        self.tokens = mock.patch.multiple(
            server,
            _online_user_token="access-token",
            _online_refresh_token="refresh-token-1",
            _last_refresh_failure=None,
        )
        self.tokens.start()
        self.addCleanup(self.tokens.stop)

        self.device_id = mock.patch.object(
            server, "get_or_create_device_id", return_value="laptop-abc12345"
        )
        self.device_id.start()
        self.addCleanup(self.device_id.stop)

        self.handled = mock.patch.object(server, "_handle_revocation")
        self.handle_revocation = self.handled.start()
        self.addCleanup(self.handled.stop)

    def test_device_not_found_still_revokes(self):
        """A 404 means the account no longer has this device."""
        with mock.patch.object(
            server.requests, "get", return_value=_response(404, {}, "not found")
        ):
            detected = server._check_revocation_events()

        self.assertTrue(detected)
        self.handle_revocation.assert_called_once()
        self.assertEqual(
            self.handle_revocation.call_args.kwargs.get("kind"),
            "account_deleted",
        )

    def test_revoked_answer_still_revokes(self):
        """The backend saying revoked:true is the authoritative signal."""
        payload = {
            "revoked": True,
            "events": [{"kind": "device_revoked", "reason": "revoked by user"}],
        }

        with mock.patch.object(
            server.requests, "get", return_value=_response(200, payload)
        ):
            detected = server._check_revocation_events()

        self.assertTrue(detected)
        self.handle_revocation.assert_called_once()
        self.assertEqual(
            self.handle_revocation.call_args.kwargs.get("kind"),
            "device_revoked",
        )


class _RaisingCursor:
    """Cursor whose first query fails, as a database failure does."""

    def __init__(self, error):
        self.error = error

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, *args, **kwargs):
        raise self.error

    def fetchone(self):
        return None

    def fetchall(self):
        return []


class _RecordingConnection:
    def __init__(self, error):
        self.error = error
        self.committed = False
        self.rolled_back = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        return _RaisingCursor(self.error)

    def commit(self):
        self.committed = True

    def rollback(self):
        self.rolled_back = True


class S62RevokeBatchFailureTests(unittest.TestCase):
    """The batch route's failure envelope must match its docstring."""

    def _run(self, connection):
        request = backend.DeviceRevokeBatchRequest(
            device_ids=["laptop-stable", "laptop-other"]
        )
        with mock.patch.object(backend, "get_db", return_value=connection):
            return backend.revoke_devices_batch(request, user={"user_id": 7})

    def test_lock_failure_answers_503_not_unbound_local_error(self):
        connection = _RecordingConnection(RuntimeError("lock query failed"))

        with self.assertRaises(backend.HTTPException) as raised:
            self._run(connection)

        self.assertEqual(raised.exception.status_code, 503)
        self.assertTrue(connection.rolled_back)
        self.assertFalse(connection.committed)

    def test_ownership_refusal_is_still_re_raised_unchanged(self):
        error = backend.HTTPException(status_code=404, detail="Device not found.")
        connection = _RecordingConnection(error)

        with self.assertRaises(backend.HTTPException) as raised:
            self._run(connection)

        self.assertEqual(raised.exception.status_code, 404)
        self.assertTrue(connection.rolled_back)
        self.assertFalse(connection.committed)


class S63DeviceIdentityAgreementTests(unittest.TestCase):
    """Local acceptance and backend storability must be one set of ids."""

    REJECTED = (
        "laptop-a_b",
        "laptop-a.b",
        "laptop-" + "a" * 59,  # 66 characters, over MAX_DEVICE_ID_LENGTH
        "laptop-",
        "laptop-\u00fcn\u00efcode",
    )
    ACCEPTED = (
        "laptop-abc12345",
        "laptop-0123456789abcdef",
    )

    def setUp(self):
        resolved = os.path.realpath(server.DEVICE_ID_FILE)
        allowed = os.path.realpath(TEST_DATA_DIR)
        if os.path.commonpath([resolved, allowed]) != allowed:
            raise AssertionError(
                f"Refusing to run: {resolved!r} escaped the temp data dir."
            )

    def test_predicate_and_backend_reject_the_same_laptop_ids(self):
        for value in self.REJECTED:
            with self.subTest(device_id=value):
                self.assertFalse(server._is_device_identity(value))

                with self.assertRaises(backend.HTTPException) as raised:
                    backend._normalize_device_id(value)

                self.assertEqual(raised.exception.status_code, 400)

    def test_predicate_and_backend_accept_the_same_laptop_ids(self):
        for value in self.ACCEPTED:
            with self.subTest(device_id=value):
                self.assertTrue(server._is_device_identity(value))
                self.assertEqual(backend._normalize_device_id(value), value)

    def test_unstorable_stored_identity_is_re_minted_not_trusted(self):
        for value in self.REJECTED:
            with self.subTest(device_id=value):
                server._write_secret(
                    server.DEVICE_ID_FILE, value, allow_unprotected=True
                )

                minted = server.get_or_create_device_id()

                self.assertTrue(server._is_device_identity(minted))
                self.assertNotEqual(minted, value)
                self.assertEqual(server._read_secret(server.DEVICE_ID_FILE), minted)
                # The replacement is an id the backend will actually store.
                self.assertEqual(backend._normalize_device_id(minted), minted)


if __name__ == "__main__":
    unittest.main()
