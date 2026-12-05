"""Contract test: Google email verification for the Flutter client.

Pins the behaviour the client must satisfy, so a future "just relax the
5-minute rule" patch fails here first. No database, no network, no
FastAPI startup: the tokeninfo call is faked and the DB is scripted,
the same way test_payment_verification_gate.py does it.

Cases:

* a token minted more than GOOGLE_REAUTH_MAX_AGE_S ago -> 401
  google_reauth_required, before any database access,
* the exact 300 s boundary is allowed (the rule is `>`, not `>=`),
* a fresh token whose verified email matches the account -> the success
  payload (ok / email_verified / email_verified_at) and a committed
  COALESCE write,
* a verified Google account whose email differs from the J-Cloud
  account -> 403 google_email_mismatch, no write,
* a token whose email_verified claim is false -> 403
  google_email_unverified (raised before freshness and email checks).

_google_ip_gate is patched out: it is a rate-limit side path with its
own behaviour, needs a live DB, and is not part of this contract.

Run with:

    venv\\Scripts\\python.exe -m unittest test_google_email_contract -v
"""

import os
import sys
import time
import types
import unittest
from unittest import mock

# Import-time configuration only. Nothing here connects to anything.
os.environ.setdefault("JWT_SECRET", "test-only-secret")
os.environ.setdefault("PAYSTACK_SECRET_KEY", "test-only-paystack")
os.environ.setdefault(
    "DATABASE_URL",
    "postgresql://test:test@127.0.0.1:5432/test",
)
os.environ.setdefault(
    "GOOGLE_WEB_CLIENT_ID",
    "test-client-id.apps.googleusercontent.com",
)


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


_pool_module = types.ModuleType("psycopg_pool")
_pool_module.ConnectionPool = _NoopPool
sys.modules["psycopg_pool"] = _pool_module

import online_backend as backend  # noqa: E402


FIXED_NOW = 1_800_000_000

# Patched onto the module for every case. The env var above only helps
# a standalone run: when another test module imports online_backend
# first, the real global is empty and these tests must not depend on
# import order.
TEST_CLIENT_ID = "test-client-id.apps.googleusercontent.com"


class _FakeCursor:
    """Records executed SQL and serves queued fetchone results."""

    def __init__(self, results, log):
        self._results = results
        self._log = log
        self.rowcount = 0
        self._last_key = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, query, params=None):
        self._log.append((" ".join(query.split()), params))
        key = self._results.pop(0) if self._results else None
        self.rowcount = 1 if key is not None else 0
        self._last_key = key

    def fetchone(self):
        if self._last_key is None:
            return None
        return self._last_key[1] if isinstance(self._last_key, tuple) else None


class _FakeConnection:
    def __init__(self, results=None):
        self._results = list(results or [])
        self._log = []
        self.committed = False
        self.rolled_back = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        return _FakeCursor(self._results, self._log)

    def commit(self):
        self.committed = True

    def rollback(self):
        self.rolled_back = True


class _FakeDB:
    def __init__(self, *connections):
        self._connections = list(connections)
        self.handed_out = []

    def __call__(self):
        if self._connections:
            conn = self._connections.pop(0)
        else:
            conn = _FakeConnection()
        self.handed_out.append(conn)
        return conn


class _FakeResponse:
    def __init__(self, status_code, payload=None):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        if self._payload is None:
            raise ValueError("no JSON body")
        return self._payload


def _claims(
    iat,
    email="user@example.com",
    verified="true",
    sub="google-sub-1",
):
    return {
        "aud": TEST_CLIENT_ID,
        "iss": "https://accounts.google.com",
        "exp": FIXED_NOW + 3600,
        "iat": iat,
        "sub": sub,
        "email": email,
        "email_verified": verified,
    }


class GoogleEmailVerificationContractTests(unittest.TestCase):
    def _run(self, claims, *, user_email="user@example.com", fake_db=None):
        if fake_db is None:
            fake_db = _FakeDB(_FakeConnection())

        token = "header.payload.signature"

        with mock.patch.object(
            backend, "GOOGLE_WEB_CLIENT_ID", TEST_CLIENT_ID
        ):
            with mock.patch.object(
                backend.time, "time", return_value=FIXED_NOW
            ):
                with mock.patch.object(backend, "requests") as requests_mock:
                    requests_mock.get.return_value = _FakeResponse(
                        200, claims
                    )
                    with mock.patch.object(backend, "_google_ip_gate"):
                        with mock.patch.object(
                            backend, "get_db", new=fake_db
                        ):
                            result = backend.verify_email(
                                backend.VerifyEmailRequest(
                                    id_token=token
                                ),
                                request=mock.Mock(),
                                user={
                                    "user_id": 7,
                                    "email": user_email,
                                },
                            )

        return result, fake_db

    def test_stale_token_is_refused_with_google_reauth_required(self):
        fake_db = _FakeDB(_FakeConnection())

        with self.assertRaises(Exception) as caught:
            self._run(
                _claims(FIXED_NOW - backend.GOOGLE_REAUTH_MAX_AGE_S - 1),
                fake_db=fake_db,
            )

        self.assertEqual(caught.exception.status_code, 401)
        self.assertEqual(
            caught.exception.detail["code"], "google_reauth_required"
        )
        self.assertEqual(fake_db.handed_out, [])

    def test_the_exact_freshness_boundary_is_allowed(self):
        fake_db = _FakeDB(
            _FakeConnection(
                [("row", {"email_verified_at": "2026-01-01 00:00:00"})]
            )
        )

        result, _ = self._run(
            _claims(FIXED_NOW - backend.GOOGLE_REAUTH_MAX_AGE_S),
            fake_db=fake_db,
        )

        self.assertTrue(result["ok"])
        self.assertTrue(result["email_verified"])

    def test_fresh_matching_email_is_accepted_and_written_once(self):
        fake_db = _FakeDB(
            _FakeConnection(
                [("row", {"email_verified_at": "2026-01-01 00:00:00"})]
            )
        )

        result, _ = self._run(_claims(FIXED_NOW - 30), fake_db=fake_db)

        self.assertTrue(result["ok"])
        self.assertTrue(result["email_verified"])
        self.assertEqual(
            result["email_verified_at"], "2026-01-01 00:00:00"
        )

        sql = " | ".join(query for query, _ in fake_db.handed_out[0]._log)
        self.assertIn("COALESCE", sql)
        self.assertTrue(fake_db.handed_out[0].committed)

    def test_a_different_google_account_is_refused(self):
        fake_db = _FakeDB(_FakeConnection())

        with self.assertRaises(Exception) as caught:
            self._run(
                _claims(FIXED_NOW - 30, email="other@example.com"),
                fake_db=fake_db,
            )

        self.assertEqual(caught.exception.status_code, 403)
        self.assertEqual(
            caught.exception.detail["code"], "google_email_mismatch"
        )
        self.assertEqual(fake_db.handed_out, [])

    def test_a_google_unverified_email_is_refused(self):
        fake_db = _FakeDB(_FakeConnection())

        with self.assertRaises(Exception) as caught:
            self._run(
                _claims(FIXED_NOW - 30, verified="false"),
                fake_db=fake_db,
            )

        self.assertEqual(caught.exception.status_code, 403)
        self.assertEqual(
            caught.exception.detail["code"], "google_email_unverified"
        )
        self.assertEqual(fake_db.handed_out, [])

    def test_a_token_for_another_audience_is_refused(self):
        fake_db = _FakeDB(_FakeConnection())
        claims = _claims(FIXED_NOW - 30)
        claims["aud"] = "someone-elses-client.apps.googleusercontent.com"

        with self.assertRaises(Exception) as caught:
            self._run(claims, fake_db=fake_db)

        self.assertEqual(caught.exception.status_code, 401)
        self.assertEqual(
            caught.exception.detail["code"], "google_token_invalid"
        )
        self.assertEqual(fake_db.handed_out, [])


if __name__ == "__main__":
    unittest.main()
