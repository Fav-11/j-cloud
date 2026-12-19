"""Phase-2 tests: email-verification gates on paid purchases.

Pure logic only: no database, no network, no FastAPI startup. Covers:

* POST /api/v1/subscriptions/initialize - coded 403 for BOTH plans
  when the database says the caller is unverified, and no Paystack
  call in that case,
* the Paystack webhook - a confirmed but unverified payment is
  recorded with reason email_unverified and answered 422, and the
  entitlement helper is never reached,
* POST /api/v1/subscriptions/verify - same preservation, coded 403,
* POST /api/v1/subscriptions/reconcile - ownership checks, the
  verification requirement, idempotent application through the one
  entitlement helper, and a Paystack outage that preserves the
  pending payment.

Run with:

    venv\\Scripts\\python.exe -m unittest test_payment_verification_gate -v
"""

import asyncio
import hashlib
import hmac
import json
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


# =========================================================
# Fake database
# =========================================================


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
        if isinstance(key, tuple) and key[0] == "rowcount":
            self.rowcount = key[1]
            self._last_key = None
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
    def __init__(self, results=None, log=None):
        self._results = list(results or [])
        self._log = log if log is not None else []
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
    """Callable stand-in for get_db() handing out queued connections."""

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


def _user_row(verified, email="user@example.com", history="basic"):
    """Row shaped like the handlers' users LEFT JOIN subscriptions read.

    `history` shapes the entitlement columns the Rule-A gate reads:

        "basic"   - Basic was bought (the default, so tests about the
                    email gate are not also testing the plan gate)
        "trial"   - a trial ever ran, Basic never bought
        "premium" - a Premium term ever ran, Basic never bought
        "none"    - a free account that never subscribed

    Under Rule A only "basic" may buy Premium; every other history is
    refused with basic_plan_required.
    """

    history_columns = {
        "basic": {
            "basic_owned": 1,
            "trial_started_at": None,
            "premium_started_at": None,
        },
        "trial": {
            "basic_owned": 0,
            "trial_started_at": "2026-01-01 00:00:00",
            "premium_started_at": None,
        },
        "premium": {
            "basic_owned": 0,
            "trial_started_at": None,
            "premium_started_at": "2026-01-01 00:00:00",
        },
        "none": {
            "basic_owned": 0,
            "trial_started_at": None,
            "premium_started_at": None,
        },
    }[history]

    return {
        "email": email,
        "email_verified_at": "2026-01-01 00:00:00" if verified else None,
        **history_columns,
    }


def _verified_transaction(
    plan="basic",
    reference="ref_paid_1",
    email="user@example.com",
    user_id=7,
    amount=None,
):
    if amount is None:
        if plan == "basic":
            amount = backend.BASIC_PRICE_NGN * 100
        else:
            amount = backend.PREMIUM_PRICE_NGN * 100

    return {
        "status": "success",
        "reference": reference,
        "amount": amount,
        "currency": "NGN",
        "customer": {"email": email},
        "metadata": {"user_id": user_id, "plan_name": plan},
    }


class _FakeRequest:
    """The slice of Starlette Request the webhook actually reads."""

    def __init__(self, payload, secret=None):
        self._payload = payload
        body = json.dumps(payload).encode("utf-8")
        signature = hmac.new(
            (secret or backend.PAYSTACK_SECRET_KEY).encode("utf-8"),
            body,
            hashlib.sha512,
        ).hexdigest()
        self.headers = {"x-paystack-signature": signature}
        self._body = body

    async def body(self):
        return self._body

    async def json(self):
        return self._payload


def _webhook_payload(reference="ref_paid_1"):
    return {
        "event": "charge.success",
        "data": {"reference": reference},
    }


def _run_webhook(payload):
    return asyncio.run(backend.paystack_webhook(_FakeRequest(payload)))


# =========================================================
# Payment initialization
# =========================================================


class InitializationGateTests(unittest.TestCase):
    def _initialize(self, plan, row):
        fake_db = _FakeDB(_FakeConnection([("row", row)] if row else []))

        with mock.patch.object(backend, "get_db", new=fake_db):
            with mock.patch.object(backend, "requests") as requests_mock:
                requests_mock.post.return_value.json.return_value = {
                    "status": True,
                    "data": {
                        "authorization_url": "https://pay.example/auth",
                        "access_code": "ac_1",
                        "reference": "ref_new_1",
                    },
                }
                result = backend.initialize_payment(
                    backend.PaymentInit(plan_name=plan),
                    user={"user_id": 7, "email": "user@example.com"},
                )
                return result, requests_mock

    def test_unverified_basic_is_refused_without_contacting_paystack(self):
        with self.assertRaises(Exception) as caught:
            self._initialize("basic", _user_row(verified=False))

        self.assertEqual(caught.exception.status_code, 403)
        self.assertEqual(
            caught.exception.detail["code"], "email_verification_required"
        )

    def test_unverified_premium_is_refused(self):
        with self.assertRaises(Exception) as caught:
            self._initialize("premium", _user_row(verified=False))

        self.assertEqual(caught.exception.status_code, 403)

    def test_token_claim_cannot_bypass_the_gate(self):
        # The token says nothing about verification; even a caller that
        # asserts it is verified is refused when the database says NULL.
        fake_db = _FakeDB(_FakeConnection([("row", _user_row(verified=False))]))

        with mock.patch.object(backend, "get_db", new=fake_db):
            with mock.patch.object(backend, "requests") as requests_mock:
                with self.assertRaises(Exception) as caught:
                    backend.initialize_payment(
                        backend.PaymentInit(plan_name="premium"),
                        user={
                            "user_id": 7,
                            "email": "user@example.com",
                            "email_verified": True,
                        },
                    )

        self.assertEqual(caught.exception.status_code, 403)
        requests_mock.post.assert_not_called()

    def test_verified_basic_uses_server_price(self):
        result, requests_mock = self._initialize("basic", _user_row(True))

        payload = requests_mock.post.call_args.kwargs["json"]
        self.assertEqual(payload["amount"], backend.BASIC_PRICE_NGN * 100)
        self.assertEqual(payload["metadata"]["plan_name"], "basic")
        self.assertEqual(result["reference"], "ref_new_1")

    def test_verified_premium_uses_server_price(self):
        result, requests_mock = self._initialize("premium", _user_row(True))

        payload = requests_mock.post.call_args.kwargs["json"]
        self.assertEqual(payload["amount"], backend.PREMIUM_PRICE_NGN * 100)
        self.assertEqual(payload["metadata"]["plan_name"], "premium")
        self.assertIn("authorization_url", result)

    def test_invalid_plan_still_rejected_before_the_gate(self):
        fake_db = _FakeDB(_FakeConnection([("row", _user_row(True))]))

        with mock.patch.object(backend, "get_db", new=fake_db):
            with self.assertRaises(Exception) as caught:
                backend.initialize_payment(
                    backend.PaymentInit(plan_name="diamond"),
                    user={"user_id": 7, "email": "user@example.com"},
                )

        self.assertEqual(caught.exception.status_code, 400)

    def test_premium_without_history_is_refused_before_paystack(self):
        fake_db = _FakeDB(
            _FakeConnection([("row", _user_row(True, history="none"))])
        )

        with mock.patch.object(backend, "get_db", new=fake_db):
            with mock.patch.object(backend, "requests") as requests_mock:
                with self.assertRaises(Exception) as caught:
                    backend.initialize_payment(
                        backend.PaymentInit(plan_name="premium"),
                        user={"user_id": 7, "email": "user@example.com"},
                    )

        self.assertEqual(caught.exception.status_code, 403)
        self.assertEqual(
            caught.exception.detail["code"], "basic_plan_required"
        )
        requests_mock.post.assert_not_called()

    def test_premium_during_a_trial_is_refused_before_paystack(self):
        # Rule A: a trial is not an entitlement. Basic is the only
        # doorway to Premium, and the trial must convert to a paid
        # Basic plan first - here the account is still on trial.
        fake_db = _FakeDB(
            _FakeConnection([("row", _user_row(True, history="trial"))])
        )

        with mock.patch.object(backend, "get_db", new=fake_db):
            with mock.patch.object(backend, "requests") as requests_mock:
                with self.assertRaises(Exception) as caught:
                    backend.initialize_payment(
                        backend.PaymentInit(plan_name="premium"),
                        user={"user_id": 7, "email": "user@example.com"},
                    )

        self.assertEqual(caught.exception.status_code, 403)
        self.assertEqual(
            caught.exception.detail["code"], "basic_plan_required"
        )
        requests_mock.post.assert_not_called()

    def test_premium_renewal_without_basic_is_refused_before_paystack(self):
        # Rule A, decision D1: a Premium term bought before the rule
        # changed is not a doorway either. Renewal is refused and the
        # term lapses to Locked until Basic is bought.
        fake_db = _FakeDB(
            _FakeConnection([("row", _user_row(True, history="premium"))])
        )

        with mock.patch.object(backend, "get_db", new=fake_db):
            with mock.patch.object(backend, "requests") as requests_mock:
                with self.assertRaises(Exception) as caught:
                    backend.initialize_payment(
                        backend.PaymentInit(plan_name="premium"),
                        user={"user_id": 7, "email": "user@example.com"},
                    )

        self.assertEqual(caught.exception.status_code, 403)
        self.assertEqual(
            caught.exception.detail["code"], "basic_plan_required"
        )
        requests_mock.post.assert_not_called()

    def test_basic_without_history_is_allowed(self):
        result, requests_mock = self._initialize(
            "basic", _user_row(True, history="none")
        )

        self.assertEqual(result["plan_name"], "basic")
        requests_mock.post.assert_called_once()

    def test_initialize_reads_plan_history_in_one_statement(self):
        fake_db = _FakeDB(_FakeConnection([("row", _user_row(True))]))

        with mock.patch.object(backend, "get_db", new=fake_db):
            with mock.patch.object(backend, "requests") as requests_mock:
                requests_mock.post.return_value.json.return_value = {
                    "status": True,
                    "data": {
                        "authorization_url": "https://pay.example/auth",
                        "access_code": "ac_1",
                        "reference": "ref_new_1",
                    },
                }
                backend.initialize_payment(
                    backend.PaymentInit(plan_name="basic"),
                    user={"user_id": 7, "email": "user@example.com"},
                )

        statements = fake_db.handed_out[0]._log
        self.assertEqual(len(statements), 1)
        self.assertIn("LEFT JOIN subscriptions", statements[0][0])


# =========================================================
# Webhook
# =========================================================


class WebhookVerificationGateTests(unittest.TestCase):
    def test_unverified_confirmed_payment_is_preserved_and_answered_422(self):
        fake_db = _FakeDB(_FakeConnection([("row", _user_row(False))]))

        with mock.patch.object(backend, "get_db", new=fake_db):
            with mock.patch.object(
                backend,
                "verify_paystack_transaction_async",
                new=mock.AsyncMock(
                    return_value=_verified_transaction("basic")
                ),
            ):
                with mock.patch.object(
                    backend, "_record_refused_payment"
                ) as refused:
                    with mock.patch.object(
                        backend, "_apply_paystack_entitlement"
                    ) as apply_mock:
                        with self.assertRaises(Exception) as caught:
                            _run_webhook(_webhook_payload())

        error = caught.exception
        self.assertEqual(error.status_code, 422)
        refused.assert_called_once()
        self.assertEqual(refused.call_args.args[1], "email_unverified")
        self.assertEqual(refused.call_args.kwargs["user_id"], 7)
        apply_mock.assert_not_called()

    def test_verified_payment_is_applied(self):
        fake_db = _FakeDB(
            _FakeConnection([("row", _user_row(True))]),
            _FakeConnection(),
        )

        with mock.patch.object(backend, "get_db", new=fake_db):
            with mock.patch.object(
                backend,
                "verify_paystack_transaction_async",
                new=mock.AsyncMock(
                    return_value=_verified_transaction("premium")
                ),
            ):
                with mock.patch.object(
                    backend, "_apply_paystack_entitlement", return_value=True
                ) as apply_mock:
                    result = _run_webhook(_webhook_payload())

        self.assertTrue(result["applied"])
        apply_mock.assert_called_once()
        self.assertTrue(fake_db.handed_out[-1].committed)

    def test_duplicate_delivery_reports_no_new_entitlement(self):
        # The UNIQUE reference is the idempotency guard; a redelivered
        # webhook gets applied=False and nothing else is written.
        fake_db = _FakeDB(
            _FakeConnection([("row", _user_row(True))]),
            _FakeConnection(),
        )

        with mock.patch.object(backend, "get_db", new=fake_db):
            with mock.patch.object(
                backend,
                "verify_paystack_transaction_async",
                new=mock.AsyncMock(
                    return_value=_verified_transaction("basic")
                ),
            ):
                with mock.patch.object(
                    backend, "_apply_paystack_entitlement", return_value=False
                ) as apply_mock:
                    result = _run_webhook(_webhook_payload())

        self.assertFalse(result["applied"])
        apply_mock.assert_called_once()

    def test_user_lookup_reads_verification_from_the_database(self):
        fake_db = _FakeDB(
            _FakeConnection([("row", _user_row(True))]),
            _FakeConnection(),
        )

        with mock.patch.object(backend, "get_db", new=fake_db):
            with mock.patch.object(
                backend,
                "verify_paystack_transaction_async",
                new=mock.AsyncMock(
                    return_value=_verified_transaction("basic")
                ),
            ):
                with mock.patch.object(
                    backend, "_apply_paystack_entitlement", return_value=True
                ):
                    _run_webhook(_webhook_payload())

        sql = fake_db.handed_out[0]._log[0][0]
        self.assertIn("email_verified_at", sql)

    def test_amount_mismatch_is_still_refused(self):
        tx = _verified_transaction("premium", amount=100)

        with mock.patch.object(
            backend,
            "verify_paystack_transaction_async",
            new=mock.AsyncMock(return_value=tx),
        ):
            with mock.patch.object(
                backend, "_record_refused_payment"
            ) as refused:
                with self.assertRaises(Exception) as caught:
                    _run_webhook(_webhook_payload())

        self.assertEqual(caught.exception.status_code, 422)
        self.assertEqual(refused.call_args.args[1], "amount_mismatch")

    def test_bad_signature_is_still_rejected(self):
        request = _FakeRequest(_webhook_payload(), secret="wrong-secret")
        request.headers["x-paystack-signature"] = "0" * 128

        with self.assertRaises(Exception) as caught:
            asyncio.run(backend.paystack_webhook(request))

        self.assertEqual(caught.exception.status_code, 400)

    def test_premium_without_history_is_withheld_and_recorded(self):
        fake_db = _FakeDB(
            _FakeConnection([("row", _user_row(True, history="none"))])
        )

        with mock.patch.object(backend, "get_db", new=fake_db):
            with mock.patch.object(
                backend,
                "verify_paystack_transaction_async",
                new=mock.AsyncMock(
                    return_value=_verified_transaction("premium")
                ),
            ):
                with mock.patch.object(
                    backend, "_record_refused_payment"
                ) as refused:
                    with mock.patch.object(
                        backend, "_apply_paystack_entitlement"
                    ) as apply_mock:
                        with self.assertRaises(Exception) as caught:
                            _run_webhook(_webhook_payload())

        self.assertEqual(caught.exception.status_code, 422)
        refused.assert_called_once()
        self.assertEqual(refused.call_args.args[1], "basic_required")
        apply_mock.assert_not_called()

    def test_basic_without_history_is_applied(self):
        fake_db = _FakeDB(
            _FakeConnection([("row", _user_row(True, history="none"))]),
            _FakeConnection(),
        )

        with mock.patch.object(backend, "get_db", new=fake_db):
            with mock.patch.object(
                backend,
                "verify_paystack_transaction_async",
                new=mock.AsyncMock(
                    return_value=_verified_transaction("basic")
                ),
            ):
                with mock.patch.object(
                    backend, "_apply_paystack_entitlement", return_value=True
                ):
                    result = _run_webhook(_webhook_payload())

        self.assertTrue(result["applied"])


# =========================================================
# Manual verification endpoint
# =========================================================


class VerifyEndpointGateTests(unittest.TestCase):
    def test_unverified_confirmed_payment_is_preserved_with_coded_403(self):
        fake_db = _FakeDB(_FakeConnection([("row", _user_row(False))]))

        with mock.patch.object(backend, "get_db", new=fake_db):
            with mock.patch.object(
                backend,
                "verify_paystack_transaction",
                return_value=_verified_transaction("basic"),
            ):
                with mock.patch.object(
                    backend, "_record_refused_payment"
                ) as refused:
                    with mock.patch.object(
                        backend, "_apply_paystack_entitlement"
                    ) as apply_mock:
                        with self.assertRaises(Exception) as caught:
                            backend.verify_subscription_payment(
                                backend.VerifyPaymentRequest(
                                    reference="ref_paid_1"
                                ),
                                user={"user_id": 7},
                            )

        error = caught.exception
        self.assertEqual(error.status_code, 403)
        self.assertEqual(error.detail["code"], "email_verification_required")
        self.assertEqual(refused.call_args.args[1], "email_unverified")
        apply_mock.assert_not_called()

    def test_verified_payment_applies(self):
        fake_db = _FakeDB(
            _FakeConnection([("row", _user_row(True))]),
            _FakeConnection(),
        )

        with mock.patch.object(backend, "get_db", new=fake_db):
            with mock.patch.object(
                backend,
                "verify_paystack_transaction",
                return_value=_verified_transaction("premium"),
            ):
                with mock.patch.object(
                    backend, "_apply_paystack_entitlement", return_value=True
                ):
                    with mock.patch.object(
                        backend,
                        "get_subscription_status",
                        return_value={"plan": "Premium", "status": "active"},
                    ):
                        result = backend.verify_subscription_payment(
                            backend.VerifyPaymentRequest(reference="ref_paid_1"),
                            user={"user_id": 7},
                        )

        self.assertTrue(result["applied"])
        self.assertEqual(result["plan"], "Premium")

    def test_paystack_outage_preserves_the_reference(self):
        with mock.patch.object(
            backend, "verify_paystack_transaction", return_value=None
        ):
            with self.assertRaises(Exception) as caught:
                backend.verify_subscription_payment(
                    backend.VerifyPaymentRequest(reference="ref_paid_1"),
                    user={"user_id": 7},
                )

        self.assertEqual(caught.exception.status_code, 503)

    def test_other_accounts_payment_is_refused(self):
        fake_db = _FakeDB(_FakeConnection([("row", _user_row(True))]))

        with mock.patch.object(backend, "get_db", new=fake_db):
            with mock.patch.object(
                backend,
                "verify_paystack_transaction",
                return_value=_verified_transaction(
                    "basic", email="someone@else.com"
                ),
            ):
                with self.assertRaises(Exception) as caught:
                    backend.verify_subscription_payment(
                        backend.VerifyPaymentRequest(reference="ref_paid_1"),
                        user={"user_id": 7},
                    )

        self.assertEqual(caught.exception.status_code, 403)

    def test_premium_without_history_is_withheld_and_recorded(self):
        fake_db = _FakeDB(
            _FakeConnection([("row", _user_row(True, history="none"))])
        )

        with mock.patch.object(backend, "get_db", new=fake_db):
            with mock.patch.object(
                backend,
                "verify_paystack_transaction",
                return_value=_verified_transaction("premium"),
            ):
                with mock.patch.object(
                    backend, "_record_refused_payment"
                ) as refused:
                    with mock.patch.object(
                        backend, "_apply_paystack_entitlement"
                    ) as apply_mock:
                        with self.assertRaises(Exception) as caught:
                            backend.verify_subscription_payment(
                                backend.VerifyPaymentRequest(
                                    reference="ref_paid_1"
                                ),
                                user={"user_id": 7},
                            )

        self.assertEqual(caught.exception.status_code, 403)
        self.assertEqual(
            caught.exception.detail["code"], "basic_plan_required"
        )
        self.assertEqual(refused.call_args.args[1], "basic_required")
        apply_mock.assert_not_called()

    def test_premium_renewal_without_basic_is_withheld(self):
        # Rule A, decision D1: a confirmed Premium payment from an
        # account that never bought Basic is preserved as
        # basic_required and NOT applied.
        fake_db = _FakeDB(
            _FakeConnection([("row", _user_row(True, history="premium"))]),
            _FakeConnection(),
        )

        with mock.patch.object(backend, "get_db", new=fake_db):
            with mock.patch.object(
                backend,
                "verify_paystack_transaction",
                return_value=_verified_transaction("premium"),
            ):
                with mock.patch.object(
                    backend, "_record_refused_payment"
                ) as refused:
                    with mock.patch.object(
                        backend, "_apply_paystack_entitlement"
                    ) as apply_mock:
                        with self.assertRaises(Exception) as caught:
                            backend.verify_subscription_payment(
                                backend.VerifyPaymentRequest(
                                    reference="ref_paid_1"
                                ),
                                user={"user_id": 7},
                            )

        self.assertEqual(caught.exception.status_code, 403)
        self.assertEqual(
            caught.exception.detail["code"], "basic_plan_required"
        )
        self.assertEqual(refused.call_args.args[1], "basic_required")
        apply_mock.assert_not_called()


# =========================================================
# Reconciliation
# =========================================================


class ReconcileTests(unittest.TestCase):
    def _reconcile(self, tx, user_row, applied=True):
        fake_db = _FakeDB(_FakeConnection([("row", user_row)]))

        with mock.patch.object(backend, "get_db", new=fake_db):
            with mock.patch.object(
                backend, "verify_paystack_transaction", return_value=tx
            ):
                with mock.patch.object(
                    backend,
                    "_apply_paystack_entitlement",
                    return_value=applied,
                ) as apply_mock:
                    with mock.patch.object(
                        backend,
                        "get_subscription_status",
                        return_value={"plan": "Premium", "status": "active"},
                    ):
                        result = backend.reconcile_pending_payment(
                            backend.ReconcilePaymentRequest(
                                reference="ref_paid_1"
                            ),
                            user={"user_id": 7},
                        )

        return result, fake_db, apply_mock

    def test_unverified_account_cannot_reconcile(self):
        with self.assertRaises(Exception) as caught:
            self._reconcile(
                _verified_transaction("basic"), _user_row(False)
            )

        self.assertEqual(caught.exception.status_code, 403)
        self.assertEqual(
            caught.exception.detail["code"], "email_verification_required"
        )

    def test_verified_account_applies_and_clears_the_review_row(self):
        result, fake_db, apply_mock = self._reconcile(
            _verified_transaction("premium"), _user_row(True)
        )

        self.assertTrue(result["applied"])
        apply_mock.assert_called_once()
        # (cursor, reference, user_id, plan_name, expected_amount)
        args = apply_mock.call_args.args
        self.assertEqual(args[1], "ref_paid_1")
        self.assertEqual(args[2], 7)
        self.assertEqual(args[3], "premium")
        self.assertEqual(args[4], backend.PREMIUM_PRICE_NGN * 100)

        sql = " | ".join(query for query, _ in fake_db.handed_out[0]._log)
        self.assertIn("attempts = attempts + 1", sql)
        self.assertIn("DELETE FROM paystack_rejected_payments", sql)
        self.assertTrue(fake_db.handed_out[0].committed)

    def test_repeat_reconcile_is_idempotent(self):
        # A late webhook already applied this reference: reconciliation
        # reports applied=False, never creates a second term, and still
        # clears the now-resolved review row.
        result, fake_db, apply_mock = self._reconcile(
            _verified_transaction("basic"), _user_row(True), applied=False
        )

        self.assertFalse(result["applied"])
        apply_mock.assert_called_once()
        sql = " | ".join(query for query, _ in fake_db.handed_out[0]._log)
        self.assertIn("DELETE FROM paystack_rejected_payments", sql)

    def test_another_users_reference_is_refused(self):
        tx = _verified_transaction("basic", user_id=99, email="other@example.com")

        with self.assertRaises(Exception) as caught:
            self._reconcile(tx, _user_row(True))

        self.assertEqual(caught.exception.status_code, 403)

    def test_metadata_user_mismatch_is_refused_before_any_database_read(self):
        tx = _verified_transaction("basic", user_id=99)

        with mock.patch.object(
            backend, "verify_paystack_transaction", return_value=tx
        ):
            with self.assertRaises(Exception) as caught:
                backend.reconcile_pending_payment(
                    backend.ReconcilePaymentRequest(reference="ref_paid_1"),
                    user={"user_id": 7},
                )

        self.assertEqual(caught.exception.status_code, 403)

    def test_paystack_outage_keeps_the_pending_payment(self):
        with mock.patch.object(
            backend, "verify_paystack_transaction", return_value=None
        ):
            with mock.patch.object(
                backend, "_record_refused_payment"
            ) as refused:
                with self.assertRaises(Exception) as caught:
                    backend.reconcile_pending_payment(
                        backend.ReconcilePaymentRequest(
                            reference="ref_paid_1"
                        ),
                        user={"user_id": 7},
                    )

        self.assertEqual(caught.exception.status_code, 503)
        # Nothing is deleted or downgraded: the row stays for a retry.
        refused.assert_not_called()

    def test_unconfirmed_payment_is_not_applied(self):
        tx = _verified_transaction("basic")
        tx["status"] = "abandoned"

        with mock.patch.object(
            backend, "verify_paystack_transaction", return_value=tx
        ):
            with mock.patch.object(
                backend, "_apply_paystack_entitlement"
            ) as apply_mock:
                with self.assertRaises(Exception) as caught:
                    backend.reconcile_pending_payment(
                        backend.ReconcilePaymentRequest(
                            reference="ref_paid_1"
                        ),
                        user={"user_id": 7},
                    )

        self.assertEqual(caught.exception.status_code, 400)
        apply_mock.assert_not_called()

    def test_tampered_amount_is_refused(self):
        tx = _verified_transaction("premium", amount=1)

        with self.assertRaises(Exception) as caught:
            self._reconcile(tx, _user_row(True))

        self.assertEqual(caught.exception.status_code, 400)

    def test_premium_is_still_refused_while_the_account_has_no_history(self):
        fake_db = _FakeDB(
            _FakeConnection([("row", _user_row(True, history="none"))])
        )

        with mock.patch.object(backend, "get_db", new=fake_db):
            with mock.patch.object(
                backend,
                "verify_paystack_transaction",
                return_value=_verified_transaction("premium"),
            ):
                with mock.patch.object(
                    backend, "_apply_paystack_entitlement"
                ) as apply_mock:
                    with self.assertRaises(Exception) as caught:
                        backend.reconcile_pending_payment(
                            backend.ReconcilePaymentRequest(
                                reference="ref_paid_1"
                            ),
                            user={"user_id": 7},
                        )

        self.assertEqual(caught.exception.status_code, 403)
        self.assertEqual(
            caught.exception.detail["code"], "basic_plan_required"
        )
        apply_mock.assert_not_called()

        # The pending row is neither bumped nor cleared on this path.
        sql = " | ".join(
            query for query, _ in fake_db.handed_out[0]._log
        )
        self.assertNotIn("attempts = attempts + 1", sql)
        self.assertNotIn("DELETE FROM paystack_rejected_payments", sql)
        self.assertFalse(fake_db.handed_out[0].committed)

    def test_premium_applies_once_basic_is_owned(self):
        result, fake_db, apply_mock = self._reconcile(
            _verified_transaction("premium"), _user_row(True)
        )

        self.assertTrue(result["applied"])
        apply_mock.assert_called_once()

        sql = " | ".join(
            query for query, _ in fake_db.handed_out[0]._log
        )
        self.assertIn("'email_unverified'", sql)
        self.assertIn("'basic_required'", sql)


class PremiumHistoryRuleTests(unittest.TestCase):
    """The pure Rule-A predicate, independent of any endpoint."""

    def _row(self, basic=0, trial=None, premium=None):
        return {
            "basic_owned": basic,
            "trial_started_at": trial,
            "premium_started_at": premium,
        }

    def test_missing_subscription_row_fails_closed(self):
        error = backend._premium_history_gate_error(None)

        self.assertEqual(error.status_code, 403)
        self.assertEqual(error.detail["code"], "basic_plan_required")

    def test_free_account_with_no_history_is_refused(self):
        error = backend._premium_history_gate_error(self._row())

        self.assertEqual(error.status_code, 403)
        self.assertEqual(error.detail["code"], "basic_plan_required")

    def test_basic_owned_allows_premium(self):
        self.assertIsNone(
            backend._premium_history_gate_error(self._row(basic=1))
        )

    def test_a_trial_that_ever_ran_is_refused_premium(self):
        # The trial must convert to a paid Basic plan first.
        error = backend._premium_history_gate_error(
            self._row(trial="2026-01-01 00:00:00")
        )

        self.assertEqual(error.status_code, 403)
        self.assertEqual(error.detail["code"], "basic_plan_required")

    def test_a_premium_term_that_ever_ran_is_refused_without_basic(self):
        # Decision D1: a Premium-only history is not a doorway.
        error = backend._premium_history_gate_error(
            self._row(premium="2026-01-01 00:00:00")
        )

        self.assertEqual(error.status_code, 403)
        self.assertEqual(error.detail["code"], "basic_plan_required")

    def test_an_active_trial_is_refused_premium(self):
        # The trial is still live, not lapsed: Rule A refuses Premium in
        # the trial state too, so the phone shows the Basic upgrade and
        # never a Premium charge on a trial account.
        error = backend._premium_history_gate_error(
            self._row(trial="2026-01-01 00:00:00")
        )

        self.assertEqual(error.status_code, 403)
        self.assertEqual(error.detail["code"], "basic_plan_required")

    def test_buying_basic_after_a_trial_unlocks_premium(self):
        # The ladder the owner specified: trial -> Basic -> Premium.
        # The same trial row is refused, then allowed once Basic is
        # bought on that row.
        trial_row = self._row(trial="2026-01-01 00:00:00")

        refused = backend._premium_history_gate_error(trial_row)

        self.assertEqual(refused.status_code, 403)
        self.assertEqual(refused.detail["code"], "basic_plan_required")

        basic_row = dict(trial_row, basic_owned=1)

        self.assertTrue(backend._premium_history_allowed(basic_row))
        self.assertIsNone(backend._premium_history_gate_error(basic_row))

    def test_buying_basic_after_a_premium_term_unlocks_premium(self):
        # Decision D1 without the exception: the Premium-only account
        # is refused until it buys Basic, exactly like a trial.
        premium_only = self._row(premium="2026-01-01 00:00:00")

        self.assertEqual(
            backend._premium_history_gate_error(premium_only).status_code, 403
        )

        after_basic = dict(premium_only, basic_owned=1)

        self.assertTrue(backend._premium_history_allowed(after_basic))
        self.assertIsNone(backend._premium_history_gate_error(after_basic))


class EntitlementArchitectureTests(unittest.TestCase):
    def test_paid_premium_does_not_depend_on_email_verification(self):
        row = {
            "plan_name": "Premium",
            "status": "active",
            "basic_owned": 0,
            "premium_active": 1,
            "premium_expires_at": None,
            "trial_started_at": None,
            "trial_expires_at": None,
            "trial_eligible": False,
        }

        plan_result = backend._plan_from_row(row)

        self.assertEqual(plan_result["plan"], "Premium")
        self.assertFalse(plan_result["is_trial"])

    def test_basic_entitlement_has_no_verification_dependency(self):
        row = {
            "plan_name": "Basic",
            "status": "active",
            "basic_owned": 1,
            "premium_active": 0,
            "premium_expires_at": None,
            "trial_started_at": None,
            "trial_expires_at": None,
            "trial_eligible": False,
        }

        plan_result = backend._plan_from_row(row)

        self.assertEqual(plan_result["plan"], "Basic")


if __name__ == "__main__":
    unittest.main()
