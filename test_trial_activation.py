"""Focused tests for migration-0011 trial eligibility and activation.

Pure logic only: no database, no network, no FastAPI startup. Covers:

* the new-account subscription insert (NULL trial timestamps,
  trial_eligible TRUE),
* every precondition branch of _trial_activation_error (unverified,
  ineligible, already-activated, active paid Premium, happy path),
* the activate_free_trial endpoint end-to-end against an in-memory
  fake database, including concurrent-activation losers and the
  immutable-expired-trial case.

Run with:

    venv\\Scripts\\python.exe -m unittest test_trial_activation -v
"""

import datetime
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


def subscription_row(**overrides):
    """A subscription row with every column the activation path reads."""

    row = {
        "plan_name": "Locked",
        "status": "inactive",
        "basic_owned": 0,
        "premium_active": 0,
        "premium_expires_at": None,
        "trial_started_at": None,
        "trial_expires_at": None,
        "trial_eligible": True,
    }

    row.update(overrides)

    return row


class _FakeCursor:
    """Records executes and serves queued fetchone results."""

    def __init__(self, results, log):
        self._results = results
        self._log = log
        self.rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, query, params=None):
        self._log.append((" ".join(query.split()), params))
        key = self._results.pop(0) if self._results else None
        if isinstance(key, tuple) and key[0] == "rowcount":
            self.rowcount = key[1]
        else:
            self.rowcount = 1 if key is not None else 0
        self._last_key = key

    def fetchone(self):
        if self._last_key is None:
            return None
        return self._last_key[1] if isinstance(self._last_key, tuple) else None

    def fetchall(self):
        return []


class _FakeConnection:
    def __init__(self, results, log):
        self._results = results
        self._log = log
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


class NewAccountInsertTests(unittest.TestCase):
    def test_insert_row_writes_null_trial_and_eligible(self):
        log = []

        cursor = _FakeCursor([None], log)

        backend._insert_subscription_row(cursor, 42)

        sql, params = log[0]

        self.assertIn("INSERT INTO subscriptions", sql)
        self.assertIn("trial_eligible", sql)
        self.assertNotIn("make_interval", sql)
        self.assertEqual(params, (42,))

    def test_legacy_helper_is_gone(self):
        self.assertFalse(hasattr(backend, "_insert_subscription_with_trial"))
        self.assertTrue(hasattr(backend, "_insert_subscription_row"))


class TrialActivationPreconditionTests(unittest.TestCase):
    """_trial_activation_error(sub_row, email_verified_at)."""

    def test_unverified_gets_coded_403(self):
        error = backend._trial_activation_error(subscription_row(), None)

        self.assertEqual(error.status_code, 403)
        self.assertEqual(error.detail["code"], "email_verification_required")

    def test_verified_eligible_inactive_passes(self):
        error = backend._trial_activation_error(
            subscription_row(), datetime.datetime.utcnow()
        )

        self.assertIsNone(error)

    def test_ineligible_marker_is_rejected(self):
        error = backend._trial_activation_error(
            subscription_row(trial_eligible=False),
            datetime.datetime.utcnow(),
        )

        self.assertEqual(error.status_code, 403)

    def test_already_activated_timestamps_are_rejected(self):
        now = datetime.datetime.utcnow()

        for started, expires in (
            (now - datetime.timedelta(days=1), now + datetime.timedelta(days=6)),
            # An EXPIRED trial keeps its non-NULL timestamps.
            (now - datetime.timedelta(days=30), now - datetime.timedelta(days=23)),
        ):
            error = backend._trial_activation_error(
                subscription_row(
                    trial_started_at=started,
                    trial_expires_at=expires,
                    trial_eligible=False,
                ),
                datetime.datetime.utcnow(),
            )

            self.assertEqual(error.status_code, 409)

    def test_missing_subscription_row_is_404(self):
        error = backend._trial_activation_error(None, datetime.datetime.utcnow())

        self.assertEqual(error.status_code, 404)

    def test_active_paid_premium_blocks_activation(self):
        now = datetime.datetime.utcnow()

        error = backend._trial_activation_error(
            subscription_row(
                premium_active=1,
                premium_expires_at=now + datetime.timedelta(days=20),
            ),
            datetime.datetime.utcnow(),
        )

        self.assertEqual(error.status_code, 409)

    def test_expired_paid_premium_does_not_block(self):
        now = datetime.datetime.utcnow()

        error = backend._trial_activation_error(
            subscription_row(
                premium_active=1,
                premium_expires_at=now - datetime.timedelta(days=20),
            ),
            datetime.datetime.utcnow(),
        )

        self.assertIsNone(error)

    def test_basic_owner_eligible_can_activate(self):
        error = backend._trial_activation_error(
            subscription_row(basic_owned=1, plan_name="Basic", status="active"),
            datetime.datetime.utcnow(),
        )

        self.assertIsNone(error)


class TrialActivationEndpointTests(unittest.TestCase):
    """activate_free_trial against an in-memory fake database."""

    def _run(self, results):
        log = []

        conn = _FakeConnection(list(results), log)

        with mock.patch.object(backend, "get_db", return_value=conn):
            response = backend.activate_free_trial(user={"user_id": 7})

        return response, conn, log

    def test_successful_activation_writes_trial_once(self):
        now = datetime.datetime.utcnow()

        response, conn, log = self._run(
            [
                # SELECT email_verified_at
                ("row", {"email_verified_at": now}),
                # SELECT subscriptions FOR UPDATE
                ("row", subscription_row()),
                # UPDATE ... WHERE eligible/NULL -> one row
                ("rowcount", 1),
                # SELECT trial timestamps back
                (
                    "row",
                    {
                        "trial_started_at": now,
                        "trial_expires_at": now + datetime.timedelta(days=7),
                    },
                ),
            ]
        )

        self.assertTrue(conn.committed)
        self.assertEqual(response["plan"], "Premium")
        self.assertTrue(response["is_trial"])
        self.assertFalse(response["trial_eligible"])

        update_sql = next(sql for sql, _ in log if sql.startswith("UPDATE subscriptions"))
        self.assertIn("trial_eligible = TRUE", update_sql)
        self.assertIn("trial_started_at IS NULL", update_sql)
        self.assertIn("make_interval", update_sql)

    def test_unverified_activation_raises_coded_403_and_rolls_back(self):
        conn_result = _FakeConnection(
            [
                ("row", {"email_verified_at": None}),
            ],
            [],
        )

        with mock.patch.object(backend, "get_db", return_value=conn_result):
            with self.assertRaises(Exception) as caught:
                backend.activate_free_trial(user={"user_id": 7})

        error = caught.exception
        self.assertEqual(error.status_code, 403)
        self.assertEqual(error.detail["code"], "email_verification_required")
        self.assertTrue(conn_result.rolled_back)
        self.assertFalse(conn_result.committed)

    def test_concurrent_loser_gets_409_and_writes_nothing(self):
        # The UPDATE matched zero rows: a parallel request already
        # activated (trial_eligible flipped / timestamps written).
        conn_result = _FakeConnection(
            [
                ("row", {"email_verified_at": datetime.datetime.utcnow()}),
                ("row", subscription_row()),
                ("rowcount", 0),
            ],
            [],
        )

        with mock.patch.object(backend, "get_db", return_value=conn_result):
            with self.assertRaises(Exception) as caught:
                backend.activate_free_trial(user={"user_id": 7})

        self.assertEqual(caught.exception.status_code, 409)
        self.assertTrue(conn_result.rolled_back)

    def test_expired_trial_cannot_be_reactivated(self):
        now = datetime.datetime.utcnow()

        conn_result = _FakeConnection(
            [
                ("row", {"email_verified_at": now}),
                (
                    "row",
                    subscription_row(
                        trial_started_at=now - datetime.timedelta(days=30),
                        trial_expires_at=now - datetime.timedelta(days=23),
                        trial_eligible=False,
                    ),
                ),
            ],
            [],
        )

        with mock.patch.object(backend, "get_db", return_value=conn_result):
            with self.assertRaises(Exception) as caught:
                backend.activate_free_trial(user={"user_id": 7})

        self.assertEqual(caught.exception.status_code, 409)
        self.assertTrue(conn_result.rolled_back)

    def test_unknown_user_is_401(self):
        conn_result = _FakeConnection([("row", None)], [])

        with mock.patch.object(backend, "get_db", return_value=conn_result):
            with self.assertRaises(Exception) as caught:
                backend.activate_free_trial(user={"user_id": 7})

        self.assertEqual(caught.exception.status_code, 401)


if __name__ == "__main__":
    unittest.main()
