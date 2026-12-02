"""Regression tests for Basic device registration and account deletion.

The fake database records the endpoint's SQL and returns bounded test rows.
No network, production database, migration, or FastAPI startup is used.

Run with:
    venv\\Scripts\\python.exe -m unittest test_device_account_lifecycle -v
"""

import asyncio
import datetime
import json
import os
import sys
import types
import unittest
from unittest import mock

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
import jcloud_notification_events as notification_events  # noqa: E402


def _basic_plan():
    return {
        "plan_name": "Basic",
        "status": "active",
        "basic_owned": 1,
        "premium_active": 0,
        "premium_expires_at": None,
        "trial_started_at": None,
        "trial_expires_at": None,
    }


class _Cursor:
    def __init__(
        self,
        log,
        *,
        plan=None,
        active_other_devices=0,
        laptop_other_devices=None,
        phone_rows=(),
        listed_devices=(),
        register_rowcount=1,
        reactivate_rowcount=1,
        device_status="active",
        device_type="laptop",
        devices_for_deletion=None,
    ):
        self.log = log
        self.plan = plan
        self.active_other_devices = active_other_devices
        # The laptop-scoped count answer. None means "no scoped count was
        # configured, answer with the type-blind count" so tests written
        # before 0016 keep their original meaning.
        self.laptop_other_devices = laptop_other_devices
        self.phone_rows = list(phone_rows)
        self.listed_devices = list(listed_devices)
        self.register_rowcount = register_rowcount
        self.reactivate_rowcount = reactivate_rowcount
        self.device_status = device_status
        self.device_type = device_type
        self.devices_for_deletion = list(devices_for_deletion or [])
        self.rowcount = 0
        self._one = None
        self._all = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, query, params=None):
        sql = " ".join(query.split())
        self.log.append((sql, params))
        self.rowcount = 0
        self._one = None
        self._all = []

        if "FROM subscriptions" in sql:
            self._one = self.plan
        elif "SELECT id, email, username FROM users WHERE id = %s FOR KEY SHARE" in sql:
            self._one = {
                "id": params[0],
                "email": "owner@example.com",
                "username": "owner",
            }
        elif "SELECT id FROM users WHERE id = %s FOR UPDATE" in sql:
            self._one = {"id": params[0]}
        elif "SELECT device_id, status, device_type FROM devices" in sql and "FOR UPDATE" in sql:
            self._one = {
                "device_id": params[0],
                "status": self.device_status,
                "device_type": self.device_type,
            }
        elif "UPDATE devices SET status = 'active'" in sql:
            self.rowcount = self.reactivate_rowcount
        elif "SELECT COUNT(*) AS device_count FROM devices" in sql:
            if "device_type = 'laptop'" in sql:
                count = (
                    self.active_other_devices
                    if self.laptop_other_devices is None
                    else self.laptop_other_devices
                )
            else:
                count = self.active_other_devices
            self._one = {"device_count": count}
        elif "SELECT device_id FROM devices WHERE user_id = %s AND status = 'active'" in sql:
            # Phone-row probe behind the Premium-ended notice.
            self._one = self.phone_rows[0] if self.phone_rows else None
        elif "SELECT device_id FROM devices WHERE user_id = %s" in sql:
            self._all = [
                {"device_id": device_id}
                for device_id in self.devices_for_deletion
            ]
        elif "FROM devices WHERE user_id = %s ORDER BY last_seen DESC" in sql:
            self._all = list(self.listed_devices)
        elif "INSERT INTO devices" in sql:
            self.rowcount = self.register_rowcount
        elif "DELETE FROM users" in sql:
            self.rowcount = 1

    def fetchone(self):
        return self._one

    def fetchall(self):
        return self._all


class _Connection:
    def __init__(self, **cursor_options):
        self.cursor_options = cursor_options
        self.log = []
        self.committed = False
        self.rolled_back = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        return _Cursor(self.log, **self.cursor_options)

    def commit(self):
        self.committed = True

    def rollback(self):
        self.rolled_back = True


def _device(device_id="laptop-stable", device_type=None):
    payload = {
        "device_id": device_id,
        "device_name": "TEST-LAPTOP",
        "local_ip": "192.0.2.10",
        "tunnel_url": None,
    }
    if device_type is not None:
        payload["device_type"] = device_type
    return backend.DeviceRegister(**payload)


class DeviceAccountLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.user = {"user_id": 7, "email": "owner@example.com"}
        self.env_patch = mock.patch.dict(
            os.environ,
            {"JCLOUD_B2_DURABLE_TESTS_ENABLED": "0"},
            clear=False,
        )
        self.env_patch.start()

    def tearDown(self):
        self.env_patch.stop()

    def _register(self, connection, device=None, user=None):
        with mock.patch.object(backend, "get_db", return_value=connection):
            return backend.register_device(
                device or _device(),
                user or self.user,
            )

    def test_basic_same_device_is_not_counted_as_another_laptop(self):
        connection = _Connection(
            plan=_basic_plan(),
            active_other_devices=0,
            register_rowcount=1,
        )

        result = self._register(connection)

        self.assertEqual(result["device_id"], "laptop-stable")
        self.assertTrue(connection.committed)
        count_sql, count_params = next(
            (sql, params)
            for sql, params in connection.log
            if "SELECT COUNT(*) AS device_count" in sql
        )
        self.assertIn("device_id != %s", count_sql)
        self.assertIn("status = 'active'", count_sql)
        self.assertEqual(count_params, (7, "laptop-stable"))

    def test_malformed_device_id_is_refused_before_any_database_work(self):
        """A corrupted local identity must not become a device row."""
        connection = _Connection(plan=_basic_plan(), register_rowcount=1)

        with self.assertRaises(backend.HTTPException) as raised:
            self._register(connection, _device("garbage-not-laptop-prefix"))

        self.assertEqual(raised.exception.status_code, 400)
        self.assertEqual(connection.log, [])
        self.assertFalse(connection.committed)

    def test_device_id_must_be_a_known_class_with_an_alphanumeric_suffix(self):
        for value in (
            "laptop-",
            "-abc",
            "laptop-bad suffix",
            "laptop-" + "a" * 64,
            "phone_underscore",
            "sqlite:///j_cloud.db",
        ):
            with self.subTest(device_id=value):
                connection = _Connection(plan=_basic_plan(), register_rowcount=1)

                with self.assertRaises(backend.HTTPException) as raised:
                    self._register(connection, _device(value))

                self.assertEqual(raised.exception.status_code, 400)
                self.assertEqual(connection.log, [])

    def test_phone_identity_is_still_accepted(self):
        connection = _Connection(plan=_basic_plan(), register_rowcount=1)

        result = self._register(
            connection, _device("phone-1a2b3c4d", device_type="phone")
        )

        self.assertEqual(result["device_id"], "phone-1a2b3c4d")
        self.assertTrue(connection.committed)

    def test_basic_genuinely_different_second_laptop_is_rejected(self):
        connection = _Connection(
            plan=_basic_plan(),
            active_other_devices=1,
            register_rowcount=1,
        )

        with self.assertRaises(backend.HTTPException) as raised:
            self._register(connection, _device("laptop-different"))

        self.assertEqual(raised.exception.status_code, 403)
        self.assertTrue(connection.rolled_back)
        self.assertFalse(
            any("INSERT INTO devices" in sql for sql, _ in connection.log)
        )

    def test_active_device_owned_by_another_account_remains_blocked(self):
        connection = _Connection(
            plan=_basic_plan(),
            active_other_devices=0,
            register_rowcount=0,
        )

        with self.assertRaises(backend.HTTPException) as raised:
            self._register(connection)

        self.assertEqual(raised.exception.status_code, 409)
        self.assertEqual(
            raised.exception.code, "device_registered_to_other_account"
        )
        self.assertTrue(connection.rolled_back)

    def test_registration_conflict_code_is_in_the_error_envelope(self):
        exc = backend.CodedHTTPException(
            status_code=409,
            code="device_registered_to_other_account",
            detail=(
                "This laptop is already registered to another active account."
            ),
        )

        self.assertIsInstance(exc, backend.HTTPException)
        self.assertIs(
            backend.app.exception_handlers.get(backend.CodedHTTPException),
            backend.coded_http_exception_handler,
        )

        response = asyncio.run(
            backend.coded_http_exception_handler(None, exc)
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(
            response.headers["X-JCloud-Error"],
            "device_registered_to_other_account",
        )
        body = json.loads(response.body)
        self.assertEqual(
            body["code"], "device_registered_to_other_account"
        )
        self.assertEqual(
            body["detail"],
            "This laptop is already registered to another active account.",
        )

    def test_revoked_device_can_be_claimed_by_another_account(self):
        connection = _Connection(
            plan=_basic_plan(),
            active_other_devices=0,
            register_rowcount=1,
        )
        new_owner = {"user_id": 24, "email": "new-owner@example.com"}

        result = self._register(connection, user=new_owner)

        self.assertEqual(result["device_id"], "laptop-stable")
        self.assertTrue(connection.committed)
        upsert_sql, upsert_params = next(
            (sql, params)
            for sql, params in connection.log
            if "INSERT INTO devices" in sql
        )
        self.assertIn("user_id = EXCLUDED.user_id", upsert_sql)
        self.assertIn("status = 'active'", upsert_sql)
        self.assertIn("devices.status = 'revoked'", upsert_sql)
        self.assertEqual(upsert_params[0], 24)

    def test_account_deletion_revokes_devices_before_deleting_user(self):
        connection = _Connection(
            devices_for_deletion=["laptop-one", "laptop-two"]
        )
        deleted_user = {"user_id": 20, "email": "deleted@example.com"}

        with mock.patch.object(backend, "get_db", return_value=connection):
            result = backend.delete_account(deleted_user)

        self.assertEqual(result["status"], "success")
        self.assertTrue(connection.committed)
        statements = [sql for sql, _ in connection.log]
        self.assertEqual(
            sum("UPDATE devices SET status = 'revoked'" in sql for sql in statements),
            2,
        )
        self.assertEqual(
            sum("UPDATE refresh_tokens SET revoked = TRUE" in sql for sql in statements),
            2,
        )
        self.assertEqual(
            sum("UPDATE relay_sessions SET status = 'revoked'" in sql for sql in statements),
            2,
        )
        self.assertEqual(
            sum(
                "INSERT INTO jcloud_notify_private.revocation_events" in sql
                for sql in statements
            ),
            3,
        )
        self.assertEqual(
            sum("DELETE FROM users WHERE id = %s" in sql for sql in statements),
            1,
        )
        self.assertGreater(
            statements.index("DELETE FROM users WHERE id = %s"),
            max(
                index
                for index, sql in enumerate(statements)
                if "INSERT INTO jcloud_notify_private.revocation_events" in sql
            ),
        )


class BasicReactivationLimitTests(unittest.TestCase):
    """The Basic one-laptop limit must be applied on reactivation too.

    register_device already enforces BASIC_LAPTOP_LIMIT, but
    reactivation is a separate write path: it flips a revoked row back
    to 'active' without going through the register upsert. If it did
    not recount the account's other active devices, a Basic user could
    revoke one laptop and reactivate another and end up holding two
    active laptops.
    """

    def setUp(self):
        self.user = {"user_id": 7, "email": "owner@example.com"}
        self.env_patch = mock.patch.dict(
            os.environ,
            {"JCLOUD_B2_DURABLE_TESTS_ENABLED": "0"},
            clear=False,
        )
        self.env_patch.start()

    def tearDown(self):
        self.env_patch.stop()

    def _reactivate(self, connection, device_id="laptop-revoked"):
        with mock.patch.object(backend, "get_db", return_value=connection):
            return backend.reactivate_device(device_id, self.user)

    def test_basic_reactivation_with_another_active_laptop_is_rejected(self):
        connection = _Connection(
            plan=_basic_plan(),
            active_other_devices=1,
            device_status="revoked",
        )

        with self.assertRaises(backend.HTTPException) as raised:
            self._reactivate(connection)

        self.assertEqual(raised.exception.status_code, 403)
        self.assertTrue(connection.rolled_back)
        reactivations = [
            sql
            for sql, _ in connection.log
            if "UPDATE devices SET status = 'active'" in sql
        ]
        self.assertEqual(reactivations, [])

        count_sql, count_params = next(
            (sql, params)
            for sql, params in connection.log
            if "SELECT COUNT(*) AS device_count" in sql
        )
        self.assertIn("device_id != %s", count_sql)
        self.assertEqual(count_params, (7, "laptop-revoked"))

    def test_basic_reactivation_of_the_only_laptop_succeeds(self):
        connection = _Connection(
            plan=_basic_plan(),
            active_other_devices=0,
            device_status="revoked",
        )

        result = self._reactivate(connection)

        self.assertEqual(result["reactivated"], True)
        self.assertTrue(connection.committed)
        self.assertFalse(connection.rolled_back)
        count_sql, _ = next(
            (sql, params)
            for sql, params in connection.log
            if "SELECT COUNT(*) AS device_count" in sql
        )
        self.assertIn("status = 'active'", count_sql)

    def test_premium_reactivation_ignores_laptop_count(self):
        connection = _Connection(
            plan={
                "plan_name": "Premium",
                "status": "active",
                "basic_owned": 0,
                "premium_active": 1,
                "premium_expires_at": None,
                "trial_started_at": None,
                "trial_expires_at": None,
            },
            active_other_devices=9,
            device_status="revoked",
        )

        result = self._reactivate(connection)

        self.assertEqual(result["reactivated"], True)
        self.assertFalse(
            any(
                "SELECT COUNT(*) AS device_count" in sql
                for sql, _ in connection.log
            )
        )

class BasicDeviceTypeScopeTests(unittest.TestCase):
    """Stage 3, S3-2: what the Basic one-laptop limit counts.

    The limit is defined on laptops: the count query carries an explicit
    `device_type = 'laptop'` predicate, and the registering client's
    class is validated and persisted. A phone row therefore no longer
    consumes the account's laptop slot when Premium lapses, while a
    genuine second laptop is still refused.

    The roadmap escalates the RULE itself as E-6 - whether a Basic
    account should be entitled to a phone client at all. That is a
    product decision these tests deliberately do not settle: they pin
    only that the limit is applied to the class it names, and that every
    other gate (relay/session pairing) is untouched.
    """

    def setUp(self):
        self.user = {"user_id": 7, "email": "owner@example.com"}
        self.env_patch = mock.patch.dict(
            os.environ,
            {"JCLOUD_B2_DURABLE_TESTS_ENABLED": "0"},
            clear=False,
        )
        self.env_patch.start()

    def tearDown(self):
        self.env_patch.stop()

    def _register(self, connection, device=None):
        with mock.patch.object(backend, "get_db", return_value=connection):
            return backend.register_device(
                device or _device(),
                self.user,
            )

    def _reactivate(self, connection, device_id="laptop-revoked"):
        with mock.patch.object(backend, "get_db", return_value=connection):
            return backend.reactivate_device(device_id, self.user)

    def test_phone_row_does_not_consume_the_basic_laptop_slot(self):
        """A phone row is not counted, so the laptop may register.

        The phone creates a row with an unpredictable `phone-<base36>`
        id (relay_service.dart:_ensurePhoneDeviceId), so for a Basic
        account holding one such row the laptop is still accepted. The
        account DOES have one other active row; the laptop-scoped
        count is what answers zero for it.
        """
        connection = _Connection(
            plan=_basic_plan(),
            active_other_devices=1,
            laptop_other_devices=0,
            register_rowcount=1,
        )

        result = self._register(connection)

        self.assertEqual(result["device_id"], "laptop-stable")
        self.assertTrue(connection.committed)

        count_sql, count_params = next(
            (sql, params)
            for sql, params in connection.log
            if "SELECT COUNT(*) AS device_count" in sql
        )
        self.assertIn("device_type = 'laptop'", count_sql)
        self.assertEqual(count_params, (7, "laptop-stable"))

    def test_second_active_laptop_is_still_refused(self):
        """The limit still refuses a genuine second laptop.

        Scoping the count is not an entitlement widening: an ACTIVE
        laptop row still consumes the slot and still blocks.
        """
        connection = _Connection(
            plan=_basic_plan(),
            laptop_other_devices=1,
            register_rowcount=1,
        )

        with self.assertRaises(backend.HTTPException) as raised:
            self._register(connection, _device("laptop-different"))

        self.assertEqual(raised.exception.status_code, 403)
        # The message names a laptop because the count that raised it is
        # now laptop-scoped: the row it asks the user to revoke can only
        # be another laptop, never the account's phone (0016, unapplied).
        self.assertEqual(
            raised.exception.detail,
            "Basic plan supports one active laptop only. "
            "Revoke your other laptop in your device list, "
            "then try again.",
        )
        self.assertTrue(connection.rolled_back)
        self.assertFalse(
            any("INSERT INTO devices" in sql for sql, _ in connection.log)
        )

    def test_reactivation_counts_laptops_only(self):
        """Reactivation applies the same laptop-scoped limit.

        Reactivation is the other write path that flips a row back to
        active, so it must count what registration counts: revoking a
        laptop and reactivating a phone row must not be blocked, and
        reactivating a second laptop must be.
        """
        connection = _Connection(
            plan=_basic_plan(),
            active_other_devices=1,
            laptop_other_devices=0,
            device_status="revoked",
        )

        result = self._reactivate(connection)

        self.assertEqual(result["reactivated"], True)
        self.assertTrue(connection.committed)
        count_sql, count_params = next(
            (sql, params)
            for sql, params in connection.log
            if "SELECT COUNT(*) AS device_count" in sql
        )
        self.assertIn("device_type = 'laptop'", count_sql)
        self.assertEqual(count_params, (7, "laptop-revoked"))

    def test_reactivation_of_a_second_active_laptop_is_refused(self):
        connection = _Connection(
            plan=_basic_plan(),
            laptop_other_devices=1,
            device_status="revoked",
        )

        with self.assertRaises(backend.HTTPException) as raised:
            self._reactivate(connection)

        self.assertEqual(raised.exception.status_code, 403)
        self.assertFalse(
            any(
                "UPDATE devices SET status = 'active'" in sql
                for sql, _ in connection.log
            )
        )

    def test_phone_registration_is_not_blocked_by_an_active_laptop(self):
        """A phone never occupies the laptop slot, so it cannot be refused by it.

        The Basic guard exists to keep a second LAPTOP out. Applying it to a
        phone registration refused the account's own phone whenever its one
        laptop was active, with a message telling the user to revoke that
        laptop - a false 403 the scoped count alone did not remove.
        """
        connection = _Connection(
            plan=_basic_plan(),
            laptop_other_devices=1,
            register_rowcount=1,
        )

        result = self._register(connection, _device("phone-stable", "phone"))

        self.assertEqual(result["device_id"], "phone-stable")
        self.assertTrue(connection.committed)
        self.assertFalse(
            any(
                "SELECT COUNT(*) AS device_count" in sql
                for sql, _ in connection.log
            )
        )

    def test_reactivation_of_a_phone_is_not_blocked_by_an_active_laptop(self):
        """Reactivation follows the same class rule as registration."""
        connection = _Connection(
            plan=_basic_plan(),
            laptop_other_devices=1,
            device_status="revoked",
            device_type="phone",
        )

        result = self._reactivate(connection, "phone-revoked")

        self.assertEqual(result["reactivated"], True)
        self.assertTrue(connection.committed)
        self.assertFalse(
            any(
                "SELECT COUNT(*) AS device_count" in sql
                for sql, _ in connection.log
            )
        )

    def test_phone_registration_persists_its_device_type(self):
        """The declared class is stored, not inferred later.

        The limit is only as honest as the stored value, so the upsert
        must carry it through on both insert and update.
        """
        connection = _Connection(
            plan=_basic_plan(),
            phone_rows=[{"device_id": "phone-other"}],
            register_rowcount=1,
        )

        result = self._register(
            connection, _device("phone-stable", "phone"),
        )

        self.assertEqual(result["device_id"], "phone-stable")
        upsert_sql, upsert_params = next(
            (sql, params)
            for sql, params in connection.log
            if "INSERT INTO devices" in sql
        )
        self.assertIn("device_type", upsert_sql)
        self.assertIn("device_type = EXCLUDED.device_type", upsert_sql)
        self.assertEqual(upsert_params[-1], "phone")

    def test_unknown_device_type_is_rejected_before_any_query(self):
        """An unrecognized class is a 400, never a silent fallback.

        Falling back to 'laptop' would widen the limit accounting for
        whatever the client actually is, so the value is rejected before
        a single statement runs.
        """
        connection = _Connection(plan=_basic_plan())

        with self.assertRaises(backend.HTTPException) as raised:
            self._register(connection, _device("tablet-stable", "tablet"))

        self.assertEqual(raised.exception.status_code, 400)
        self.assertEqual(connection.log, [])

    def test_list_devices_reports_each_rows_type(self):
        """The device list exposes the stored class.

        The client needs the stored value to label its own rows; if the
        response hid it, the limit would be invisible in the UI that
        enforces it.
        """
        connection = _Connection(
            listed_devices=[
                {
                    "id": 1,
                    "device_id": "laptop-stable",
                    "device_name": "TEST-LAPTOP",
                    "device_type": "laptop",
                    "local_ip": "192.0.2.10",
                    "tunnel_url": None,
                    "status": "active",
                    "last_seen": "2026-11-14 00:00:00",
                },
                {
                    "id": 2,
                    "device_id": "phone-other",
                    "device_name": "Pixel",
                    "device_type": "phone",
                    "local_ip": None,
                    "tunnel_url": None,
                    "status": "active",
                    "last_seen": "2026-11-13 00:00:00",
                },
            ]
        )

        with mock.patch.object(backend, "get_db", return_value=connection):
            result = backend.list_devices(self.user)

        select_sql, _ = next(
            (sql, params)
            for sql, params in connection.log
            if "FROM devices" in sql
        )
        self.assertIn("device_type", select_sql)
        self.assertEqual(
            [row["device_type"] for row in result["devices"]],
            ["laptop", "phone"],
        )

    def test_premium_lapse_resolves_the_effective_plan_to_basic(self):
        """Lapsing Premium lands the account on Basic while it holds
        whatever device rows Premium allowed it to create.

        _plan_from_row is a pure function: the plan downgrade happens
        in memory first and is persisted separately, so the device rows
        are untouched by either step.
        """
        expired = datetime.datetime.utcnow() - datetime.timedelta(days=1)
        row = {
            "premium_active": 1,
            "premium_expires_at": expired,
            "basic_owned": 1,
            "trial_started_at": None,
            "trial_expires_at": None,
        }

        plan_result = backend._plan_from_row(row)

        self.assertEqual(plan_result["plan"], "Basic")
        self.assertEqual(plan_result["status"], "active")
        self.assertTrue(plan_result["premium_expired"])

    def test_premium_lapse_write_revokes_no_device_row(self):
        """The persisted downgrade writes only subscription columns.

        This is the evidence that a phone row created under Premium or
        trial survives into Basic: the downgrade has no statement that
        revokes, deletes or reassigns a device row. Since 0016 keeps
        that row out of the laptop count, what the user is owed is a
        truthful notification, not a silent revocation.
        """
        log = []
        cursor = _Cursor(log, phone_rows=[{"device_id": "phone-other"}])
        plan_result = {
            "plan": "Basic",
            "status": "active",
            "premium_expired": True,
            "premium_expires_at": "2026-11-01T00:00:00",
        }

        backend._apply_premium_expiry(cursor, 7, plan_result)

        writes = [
            (sql, params)
            for sql, params in log
            if sql.startswith(("UPDATE", "DELETE", "INSERT"))
        ]
        self.assertTrue(writes, "expected the lapse to be persisted")
        for sql, _ in writes:
            self.assertIn("UPDATE subscriptions", sql)

        # The only devices statement is the read that decides whether a
        # notice is owed; it is a SELECT with the phone class, nothing
        # is written to the table.
        device_statements = [
            (sql, params) for sql, params in log if "FROM devices" in sql
        ]
        self.assertTrue(device_statements, "expected the phone-row probe")
        for sql, params in device_statements:
            self.assertTrue(sql.startswith("SELECT"), sql)
            self.assertTrue("status = 'active'" in sql, sql)
            self.assertEqual(params, (7, "phone"))

    def test_premium_lapse_queues_one_notice_when_a_phone_row_is_active(self):
        """A lapsed account still holding a phone row gets a notice.

        The notice is what tells the user that the phone's access ended
        with Premium; without it the row outlives Premium in silence.
        The event id is keyed to the account plus the Premium term, so a
        retried request that re-detects the same lapse re-queues the
        same id and the outbox's ON CONFLICT keeps it to one notice.
        """
        log = []
        cursor = _Cursor(log, phone_rows=[{"device_id": "phone-other"}])
        plan_result = {
            "plan": "Basic",
            "status": "active",
            "premium_expired": True,
            "premium_expires_at": "2026-11-01T00:00:00",
        }

        with mock.patch.object(
            notification_events, "enqueue_premium_ended"
        ) as enqueue:
            backend._apply_premium_expiry(cursor, 7, plan_result)

        self.assertEqual(enqueue.call_count, 1)
        called_cursor, called_user, source_ref = enqueue.call_args[0]
        self.assertIs(called_cursor, cursor)
        self.assertEqual(called_user, 7)
        self.assertEqual(
            source_ref, "premium-ended:7:2026-11-01T00:00:00"
        )

    def test_premium_lapse_queues_no_notice_without_a_phone_row(self):
        """An account with no phone row gets nothing to be told.

        The probe decides; downgrading a laptop-only account must not
        queue a phone notice.
        """
        log = []
        cursor = _Cursor(log, phone_rows=[])
        plan_result = {
            "plan": "Basic",
            "status": "active",
            "premium_expired": True,
            "premium_expires_at": "2026-11-01T00:00:00",
        }

        with mock.patch.object(
            notification_events, "enqueue_premium_ended"
        ) as enqueue:
            backend._apply_premium_expiry(cursor, 7, plan_result)

        self.assertEqual(enqueue.call_count, 0)
        self.assertEqual(
            [sql for sql, _ in log if sql.startswith("UPDATE")][0][:60],
            "UPDATE subscriptions SET premium_active = 0, plan_name = "
            "%s,",
        )


if __name__ == "__main__":
    unittest.main()
