"""Focused tests for the trial-aware subscription resolver.

Pure logic only: no database, no network, no FastAPI startup. The
resolver is the single place every entitlement decision goes through,
so these cases cover paid Premium, active/expired trials, Basic,
Locked, the expiry boundary and the status payload.

Run with:

    venv\\Scripts\\python.exe -m unittest test_trial_entitlement -v
"""

import datetime
import os
import sys
import types
import unittest

# Import-time configuration only. Nothing here connects to a database.
os.environ.setdefault("JWT_SECRET", "test-only-secret")
os.environ.setdefault("PAYSTACK_SECRET_KEY", "test-only-paystack")
os.environ.setdefault(
    "DATABASE_URL",
    "postgresql://test:test@127.0.0.1:5432/test",
)


# online_backend runs open_db_pool() + init_db() at import. Replace only
# ConnectionPool with a no-op so the pure resolver can be imported
# without a live PostgreSQL. No production module is modified.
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

import online_backend as backend


def subscription_row(**overrides):
    """A subscription row with every column the resolver reads."""

    row = {
        "plan_name": "Locked",
        "status": "inactive",
        "basic_owned": 0,
        "premium_active": 0,
        "premium_expires_at": None,
        "trial_started_at": None,
        "trial_expires_at": None,
    }

    row.update(overrides)

    return row


class PlanResolutionTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime.datetime.utcnow()

    def test_missing_row_is_locked_and_not_trial(self):
        result = backend._plan_from_row(None)

        self.assertEqual(result["plan"], "Locked")
        self.assertEqual(result["status"], "inactive")
        self.assertFalse(result["is_trial"])

    def test_paid_premium_wins_over_an_active_trial(self):
        result = backend._plan_from_row(
            subscription_row(
                premium_active=1,
                premium_expires_at=self.now + datetime.timedelta(days=20),
                trial_started_at=self.now - datetime.timedelta(days=1),
                trial_expires_at=self.now + datetime.timedelta(days=6),
            )
        )

        self.assertEqual(result["plan"], "Premium")
        self.assertTrue(result["status"] == "active")
        self.assertFalse(result["is_trial"])

    def test_active_trial_grants_premium_with_trial_metadata(self):
        result = backend._plan_from_row(
            subscription_row(
                trial_started_at=self.now - datetime.timedelta(days=1),
                trial_expires_at=self.now + datetime.timedelta(days=6),
            )
        )

        self.assertEqual(result["plan"], "Premium")
        self.assertEqual(result["status"], "active")
        self.assertTrue(result["is_trial"])
        self.assertEqual(result["trial_days_remaining"], 6)

    def test_trial_and_basic_still_reports_trial(self):
        result = backend._plan_from_row(
            subscription_row(
                basic_owned=1,
                trial_started_at=self.now - datetime.timedelta(days=2),
                trial_expires_at=self.now + datetime.timedelta(days=5),
            )
        )

        self.assertEqual(result["plan"], "Premium")
        self.assertTrue(result["is_trial"])

    def test_trial_expiry_boundary_is_inactive(self):
        result = backend._plan_from_row(
            subscription_row(
                trial_started_at=self.now - datetime.timedelta(days=7),
                trial_expires_at=self.now,
            )
        )

        self.assertEqual(result["plan"], "Locked")
        self.assertFalse(result["is_trial"])

    def test_expired_trial_falls_back_to_basic_when_owned(self):
        result = backend._plan_from_row(
            subscription_row(
                basic_owned=1,
                trial_started_at=self.now - datetime.timedelta(days=8),
                trial_expires_at=self.now - datetime.timedelta(days=1),
            )
        )

        self.assertEqual(result["plan"], "Basic")
        self.assertEqual(result["status"], "active")
        self.assertFalse(result["is_trial"])

    def test_expired_trial_without_a_plan_is_locked(self):
        result = backend._plan_from_row(
            subscription_row(
                trial_started_at=self.now - datetime.timedelta(days=8),
                trial_expires_at=self.now - datetime.timedelta(days=1),
            )
        )

        self.assertEqual(result["plan"], "Locked")
        self.assertEqual(result["status"], "inactive")
        self.assertFalse(result["is_trial"])

    def test_trial_without_a_window_is_not_active(self):
        result = backend._plan_from_row(
            subscription_row(
                trial_started_at=self.now - datetime.timedelta(days=1),
            )
        )

        self.assertEqual(result["plan"], "Locked")
        self.assertFalse(result["is_trial"])

    def test_expired_paid_premium_with_active_trial_stays_premium(self):
        result = backend._plan_from_row(
            subscription_row(
                premium_active=1,
                premium_expires_at=self.now - datetime.timedelta(days=1),
                trial_started_at=self.now - datetime.timedelta(days=2),
                trial_expires_at=self.now + datetime.timedelta(days=5),
            )
        )

        self.assertEqual(result["plan"], "Premium")
        self.assertTrue(result["is_trial"])
        self.assertTrue(result["premium_expired"])

    def test_status_payload_serializes_trial_timestamps(self):
        result = backend._plan_from_row(
            subscription_row(
                trial_started_at=self.now - datetime.timedelta(hours=1),
                trial_expires_at=self.now + datetime.timedelta(days=6),
            )
        )

        payload = backend._subscription_status_payload(result)

        self.assertEqual(
            set(payload),
            {
                "plan",
                "status",
                "is_trial",
                "trial_started_at",
                "trial_expires_at",
                "trial_days_remaining",
                "trial_eligible",
                "can_buy_premium",
            },
        )
        self.assertTrue(payload["is_trial"])
        self.assertIsInstance(payload["trial_started_at"], str)
        self.assertIsInstance(payload["trial_expires_at"], str)
        self.assertEqual(payload["trial_days_remaining"], 6)

    def test_locked_payload_has_no_trial_values(self):
        payload = backend._subscription_status_payload(None)

        self.assertEqual(payload["plan"], "Locked")
        self.assertFalse(payload["is_trial"])
        self.assertIsNone(payload["trial_started_at"])
        self.assertIsNone(payload["trial_expires_at"])
        self.assertIsNone(payload["trial_days_remaining"])
        # No subscription row means Basic was never bought.
        self.assertFalse(payload["can_buy_premium"])

    def test_a_lapsed_trial_must_buy_basic_before_premium(self):
        # The client cannot infer this from plan/is_trial/trial_eligible:
        # a lapsed trial and a never-subscribed account both resolve to
        # Locked. Rule A refuses both, so the payload says so - and the
        # same row becomes buyable the moment Basic is bought on it.
        row = subscription_row(
            trial_started_at=self.now - datetime.timedelta(days=30),
            trial_expires_at=self.now - datetime.timedelta(days=23),
        )

        payload = backend._subscription_status_payload(
            backend._plan_from_row(row),
            can_buy_premium=backend._premium_history_allowed(row),
        )

        self.assertEqual(payload["plan"], "Locked")
        self.assertFalse(payload["can_buy_premium"])

        self.assertTrue(
            backend._premium_history_allowed(dict(row, basic_owned=1))
        )

    def test_a_never_subscribed_account_must_buy_basic_first(self):
        row = subscription_row()

        payload = backend._subscription_status_payload(
            backend._plan_from_row(row),
            can_buy_premium=backend._premium_history_allowed(row),
        )

        self.assertEqual(payload["plan"], "Locked")
        self.assertFalse(payload["can_buy_premium"])


class RelayEntitlementTests(unittest.TestCase):
    class _Cursor:
        def __init__(self, row):
            self.row = row

        def execute(self, *args, **kwargs):
            return None

        def fetchone(self):
            return self.row

    def setUp(self):
        self.now = datetime.datetime.utcnow()

    def _is_premium(self, **overrides):
        row = {
            "premium_active": 0,
            "premium_expires_at": None,
            "trial_started_at": None,
            "trial_expires_at": None,
        }
        row.update(overrides)

        return backend._relay_user_is_premium(
            self._Cursor(row),
            user_id=1,
        )

    def test_paid_premium_is_entitled(self):
        self.assertTrue(
            self._is_premium(
                premium_active=1,
                premium_expires_at=self.now + datetime.timedelta(days=10),
            )
        )

    def test_active_trial_is_entitled(self):
        self.assertTrue(
            self._is_premium(
                trial_started_at=self.now - datetime.timedelta(days=1),
                trial_expires_at=self.now + datetime.timedelta(days=6),
            )
        )

    def test_expired_trial_is_not_entitled(self):
        self.assertFalse(
            self._is_premium(
                trial_started_at=self.now - datetime.timedelta(days=8),
                trial_expires_at=self.now - datetime.timedelta(days=1),
            )
        )

    def test_missing_row_is_not_entitled(self):
        self.assertFalse(
            backend._relay_user_is_premium(
                self._Cursor(None),
                user_id=1,
            )
        )


class TrialInsertTests(unittest.TestCase):
    class _Cursor:
        def __init__(self):
            self.sql = ""
            self.params = None

        def execute(self, sql, params=None):
            self.sql = sql
            self.params = params

    def test_new_account_gets_null_trial_window_eligible_and_no_paid_fields(self):
        # Migration-0011 behaviour: the trial is NOT started at
        # registration. The row is Locked with both trial timestamps
        # NULL and trial_eligible TRUE; activation happens later
        # through /api/v1/subscriptions/trial/activate.
        cursor = self._Cursor()

        backend._insert_subscription_row(cursor, 42)

        self.assertIn("trial_started_at", cursor.sql)
        self.assertIn("trial_expires_at", cursor.sql)
        self.assertIn("trial_eligible", cursor.sql)
        self.assertNotIn("make_interval", cursor.sql)
        self.assertEqual(cursor.params, (42,))

        # The trial must never masquerade as a paid Premium term.
        self.assertNotIn("premium_active", cursor.sql)
        self.assertNotIn("premium_reference", cursor.sql)


class TrialWindowTests(unittest.TestCase):
    def test_window_is_seven_days_from_the_database_clock(self):
        self.assertEqual(backend.TRIAL_DURATION_DAYS, 7)

    def test_days_remaining_rounds_up_and_never_goes_negative(self):
        now = datetime.datetime.utcnow()

        self.assertEqual(
            backend._trial_days_remaining(now + datetime.timedelta(hours=1)),
            1,
        )
        self.assertEqual(
            backend._trial_days_remaining(now + datetime.timedelta(days=7)),
            7,
        )
        self.assertEqual(
            backend._trial_days_remaining(now - datetime.timedelta(seconds=1)),
            0,
        )


if __name__ == "__main__":
    unittest.main()
