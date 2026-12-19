"""Regression tests: the Basic-before-Premium (Rule A) gate, end to end.

This suite pins the commercial ladder on the real purchase route rather
than on the helper it calls, because the ladder is only correct if the
route refuses before Paystack is contacted. It drives the real ASGI app
with FastAPI's TestClient (as ``test_download_resume.py`` and
``test_local_renewal.py`` already do), replacing only the database
connection and ``requests.post``.

No database, no network, no FastAPI startup, no live Paystack account.

Covered:

* an anonymous Premium attempt is refused by authentication first and
  never reaches the plan gate or Paystack,
* a Premium attempt from an account that only ever ran a trial is
  refused 403 ``basic_plan_required`` with no Paystack call,
* the same trial account can still buy Basic, which does reach Paystack,
* an account that owns Basic can still buy Premium, which reaches
  Paystack with the Premium amount,
* the email-verification gate still runs before the plan gate.

Not covered (outside this working copy): live Paystack round-trips, the
production database, and the Flutter client's presentation.

Run with:

    python -m unittest test_premium_initialize_gate -v
"""

import os
import sys
import types
import unittest
from unittest import mock

# Import-time configuration only. Nothing here connects to a database.
os.environ.setdefault("JWT_SECRET", "test-only-secret")
os.environ.setdefault("PAYSTACK_SECRET_KEY", "test-only-paystack")
os.environ.setdefault(
    "DATABASE_URL",
    "postgresql://test:test@127.0.0.1:5432/test",
)


# online_backend runs open_db_pool() at import. Replace only
# ConnectionPool with a no-op, exactly as the other suites do, so the
# real module can be imported without a live PostgreSQL.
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


# =========================================================
# Fake database
# =========================================================


class _FakeCursor:
    """Answers the queries this route path actually issues."""

    def __init__(self, state, log):
        self._state = state
        self._log = log
        self._row = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, query, params=None):
        flat = " ".join(query.split())
        self._log.append((flat, params))

        if "revoked_tokens" in flat:
            # get_current_user: never revoked.
            self._row = None
        elif "email_verified_at" in flat:
            # initialize_payment: users LEFT JOIN subscriptions.
            self._row = self._state["gate_row"]
        elif "FROM users" in flat:
            # get_current_user: the account still exists.
            self._row = {"1": 1}
        else:
            self._row = None

    def fetchone(self):
        return self._row

    def fetchall(self):
        return []


class _FakeConnection:
    def __init__(self, state, log):
        self._state = state
        self._log = log

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        return _FakeCursor(self._state, self._log)

    def commit(self):
        pass

    def rollback(self):
        pass


class FakeDB:
    """Callable stand-in for get_db()."""

    def __init__(self):
        self.state = {"gate_row": None}
        self.log = []

    def __call__(self):
        return _FakeConnection(self.state, self.log)


def gate_row(*, verified, basic_owned, trial_started_at=None):
    """The single row the plan-history gate reads."""

    return {
        "email_verified_at": "2026-01-01 00:00:00" if verified else None,
        "basic_owned": basic_owned,
        "trial_started_at": trial_started_at,
        "premium_started_at": None,
    }


# =========================================================
# Paystack recorder
# =========================================================


class _FakePaystackResponse:
    def __init__(self, payload):
        self._payload = payload
        self.status_code = 200

    def json(self):
        return self._payload


def _recording_post(calls):
    """Record the call, then answer as a successful Paystack initialize."""

    def post(url, **kwargs):
        calls.append({"url": url, "json": kwargs.get("json")})
        return _FakePaystackResponse(
            {
                "status": True,
                "message": "Authorization URL created",
                "data": {
                    "authorization_url": "https://checkout.paystack.test/probe",
                    "access_code": "probe_access_code",
                    "reference": "probe_reference",
                },
            },
        )

    return post


def _code_of(body):
    detail = body.get("detail") if isinstance(body, dict) else None
    if isinstance(detail, dict):
        return detail.get("code")
    return None


# =========================================================
# The suite
# =========================================================


class PremiumInitializeGateTests(unittest.TestCase):
    """Rule A on POST /api/v1/subscriptions/initialize."""

    def setUp(self):
        self.fake_db = FakeDB()
        self.paystack_calls = []
        self.headers = {
            "Authorization": "Bearer "
            + backend.create_jwt(
                {
                    "user_id": 7,
                    "email": "probe@example.com",
                    "username": "probe",
                }
            )
        }

    def _client(self):
        from fastapi.testclient import TestClient

        return TestClient(backend.app)

    def _post(self, client, plan):
        return client.post(
            "/api/v1/subscriptions/initialize",
            json={"plan_name": plan},
        )

    def _authenticated_post(self, client, plan):
        return client.post(
            "/api/v1/subscriptions/initialize",
            json={"plan_name": plan},
            headers=self.headers,
        )

    def _drive(self, func):
        """Run func() with the fake database and Paystack recorder in place."""

        with mock.patch.object(backend, "get_db", self.fake_db), mock.patch.object(
            backend.requests,
            "post",
            side_effect=_recording_post(self.paystack_calls),
        ):
            with self._client() as client:
                return func(client)

    # ---- 1. Authentication runs before any plan gate. ----

    def test_anonymous_premium_is_refused_by_authentication_first(self):
        def drive(client):
            self.paystack_calls.clear()
            return self._post(client, "premium")

        response = self._drive(drive)
        self.assertNotEqual(response.status_code, 200)
        self.assertIn(response.status_code, (401, 403))

    def test_authentication_refusal_never_reaches_the_plan_gate_or_paystack(self):
        def drive(client):
            self.paystack_calls.clear()
            return self._post(client, "premium")

        response = self._drive(drive)
        self.assertNotEqual(_code_of(response.json()), "basic_plan_required")
        self.assertEqual(self.paystack_calls, [])

    # ---- 2. THE CASE: trial account tries Premium. ----

    def test_trial_account_premium_attempt_is_refused(self):
        def drive(client):
            self.fake_db.state["gate_row"] = gate_row(
                verified=True,
                basic_owned=0,
                trial_started_at="2026-01-01 00:00:00",
            )
            self.paystack_calls.clear()
            return self._authenticated_post(client, "premium")

        response = self._drive(drive)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(_code_of(response.json()), "basic_plan_required")

    def test_trial_premium_refusal_never_contacts_paystack(self):
        def drive(client):
            self.fake_db.state["gate_row"] = gate_row(
                verified=True,
                basic_owned=0,
                trial_started_at="2026-01-01 00:00:00",
            )
            self.paystack_calls.clear()
            return self._authenticated_post(client, "premium")

        self._drive(drive)
        self.assertEqual(self.paystack_calls, [])

    # ---- 3. Basic is the ungated entry point. ----

    def test_trial_account_can_still_buy_basic(self):
        def drive(client):
            self.fake_db.state["gate_row"] = gate_row(
                verified=True,
                basic_owned=0,
                trial_started_at="2026-01-01 00:00:00",
            )
            self.paystack_calls.clear()
            return self._authenticated_post(client, "basic")

        response = self._drive(drive)
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body.get("plan_name"), "basic")
        self.assertEqual(body.get("amount_kobo"), backend.BASIC_PRICE_NGN * 100)

    def test_basic_purchase_reaches_paystack_once(self):
        def drive(client):
            self.fake_db.state["gate_row"] = gate_row(
                verified=True,
                basic_owned=0,
                trial_started_at="2026-01-01 00:00:00",
            )
            self.paystack_calls.clear()
            return self._authenticated_post(client, "basic")

        self._drive(drive)
        self.assertEqual(len(self.paystack_calls), 1)
        payload = self.paystack_calls[0]["json"]
        self.assertEqual(
            payload["metadata"]["plan_name"], "basic",
        )
        self.assertEqual(payload["amount"], backend.BASIC_PRICE_NGN * 100)

    # ---- 4. Basic owner may still buy Premium. ----

    def test_basic_owner_premium_upgrade_proceeds(self):
        def drive(client):
            self.fake_db.state["gate_row"] = gate_row(verified=True, basic_owned=1)
            self.paystack_calls.clear()
            return self._authenticated_post(client, "premium")

        response = self._drive(drive)
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body.get("plan_name"), "premium")
        self.assertEqual(body.get("amount_kobo"), backend.PREMIUM_PRICE_NGN * 100)

    def test_basic_owner_premium_reaches_paystack_with_the_premium_amount(self):
        def drive(client):
            self.fake_db.state["gate_row"] = gate_row(verified=True, basic_owned=1)
            self.paystack_calls.clear()
            return self._authenticated_post(client, "premium")

        self._drive(drive)
        self.assertEqual(len(self.paystack_calls), 1)
        payload = self.paystack_calls[0]["json"]
        self.assertEqual(payload["metadata"]["plan_name"], "premium")
        self.assertEqual(payload["amount"], backend.PREMIUM_PRICE_NGN * 100)

    # ---- 5. Email verification is still the first gate. ----

    def test_unverified_account_is_still_refused_by_the_email_gate(self):
        def drive(client):
            self.fake_db.state["gate_row"] = gate_row(
                verified=False,
                basic_owned=0,
                trial_started_at="2026-01-01 00:00:00",
            )
            self.paystack_calls.clear()
            return self._authenticated_post(client, "premium")

        response = self._drive(drive)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(
            _code_of(response.json()), "email_verification_required",
        )


if __name__ == "__main__":
    unittest.main()