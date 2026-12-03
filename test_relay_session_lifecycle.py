"""Focused tests for the relay session lifecycle endpoints (P0/P2).

Coverage: the ADDITIVE endpoints added for connection reliability -

  * GET    /api/v1/relay/sessions/{id}  (owner-only status poll)
  * DELETE /api/v1/relay/sessions/{id}  (owner-only, pending-only)
  * created_at / last_token_at in the pending-session list
  * per-user pending cap with oldest-purge in POST /relay/sessions

No database, no network, no FastAPI startup: the endpoints are called
directly (their auth is a plain argument here) against a scripted fake
connection. Same strategy as test_trial_entitlement.py: stub the pool
at import time, never touch a production module.

Also asserts the ORDER of statements in the capped create so the
lock -> count -> purge -> insert sequence is protected as a contract.

Run with:

    python -m unittest test_relay_session_lifecycle -v
"""

import datetime
import os
import sys
import types
import unittest
import uuid

# Import-time configuration only. Nothing here connects to a database.
os.environ.setdefault("JWT_SECRET", "test-only-secret")
os.environ.setdefault("PAYSTACK_SECRET_KEY", "test-only-paystack")
os.environ.setdefault(
    "DATABASE_URL",
    "postgresql://test:test@127.0.0.1:5432/test",
)
os.environ.setdefault("RELAY_SERVER_SECRET", "test-only-relay")


# online_backend runs open_db_pool() + init_db() at import. Replace only
# ConnectionPool with a no-op so the module imports without a live
# PostgreSQL. No production module is modified.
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

import online_backend as backend               # noqa: E402
from fastapi import HTTPException             # noqa: E402

# Make the cap deterministic regardless of the machine's env.
backend.RELAY_MAX_PENDING_SESSIONS_PER_USER = 3


# ---------------------------------------------------------------------------
# Scripted fake connection
# ---------------------------------------------------------------------------

class _FakeCursor:
    """Executes against the owning connection's script."""

    def __init__(self, conn):
        self._conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self._conn.dispatch(sql, params, self)

    def fetchone(self):
        return self._conn.fetchone()

    def fetchall(self):
        return self._conn.fetchall()


class _FakeConn:
    """
    A connection whose behaviour is a script of per-statement fixtures.

    Handlers are matched by a distinctive substring of the normalised
    SQL. Statements are recorded in order so tests can assert the
    lock -> count -> purge -> insert sequence.
    """

    def __init__(self):
        self.statements = []          # (normalised_sql, params)
        self.commits = 0
        self.rollbacks = 0
        self._rows_one = {}           # substring -> dict|None
        self._rows_all = {}           # substring -> [dict, ...]
        self._counts = {}             # substring -> rowcount int
        self._pending_one = None
        self._pending_all = []

    # -- scripting --------------------------------------------------------

    def fetchone_returns(self, substring, row):
        self._rows_one[substring] = row

    def fetchall_returns(self, substring, rows):
        self._rows_all[substring] = rows

    def rowcount_returns(self, substring, rowcount):
        self._counts[substring] = rowcount

    # -- runtime ----------------------------------------------------------

    def dispatch(self, sql, params, cursor):
        normalised = " ".join(sql.split())
        self.statements.append((normalised, params))

        self._pending_one = None
        self._pending_all = []
        cursor.rowcount = 0

        for substring, row in self._rows_one.items():
            if substring in normalised:
                self._pending_one = row

        for substring, rows in self._rows_all.items():
            if substring in normalised:
                self._pending_all = rows

        for substring, count in self._counts.items():
            if substring in normalised:
                cursor.rowcount = count

    def fetchone(self):
        return self._pending_one

    def fetchall(self):
        return self._pending_all

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def cursor(self):
        return _FakeCursor(self)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is not None:
            self.rollbacks += 1
        return False


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def make_session(
    *,
    status="pending",
    created_delta=datetime.timedelta(seconds=10),
    expires_in=datetime.timedelta(seconds=590),
    established_delta=None,
    revoked_at=None,
    expires_from_now=True,
):

    now = datetime.datetime.utcnow()

    row = {
        "created_at": now - created_delta,
        "established_at": (
            now - established_delta if established_delta is not None else None
        ),
        "expires_at": (
            (now + expires_in) if expires_from_now else (now - expires_in)
        ),
        "revoked_at": revoked_at,
        "status": status,
    }

    return row


class _Base(unittest.TestCase):

    def setUp(self):

        self.conn = _FakeConn()

        original = backend.get_db

        def fake_get_db():
            return self.conn

        backend.get_db = fake_get_db

        self.addCleanup(lambda: setattr(backend, "get_db", original))


def expect_http(self, status_code, fn, *args, **kwargs):
    """Run fn, assert HTTPException with the given status, return (exc,false)."""

    with self.assertRaises(HTTPException) as ctx:
        fn(*args, **kwargs)

    self.assertEqual(ctx.exception.status_code, status_code)

    return ctx.exception


# ---------------------------------------------------------------------------
# GET /api/v1/relay/sessions/{id}
# ---------------------------------------------------------------------------

class TestGetSessionStatus(_Base):

    def test_owner_sees_pending_status_with_expiry(self):

        self.conn.fetchone_returns(
            "SELECT status, created_at, established_at", make_session()
        )

        session_id = str(uuid.uuid4())

        response = backend.get_relay_session(
            session_id, {"user_id": 7}
        )

        self.assertEqual(response["status"], "pending")
        self.assertEqual(
            response["relay_session_id"], session_id
        )
        self.assertTrue(585 <= response["seconds_remaining"] <= 590)
        self.assertIsNotNone(response["created_at"])
        self.assertIsNone(response["established_at"])

        # Normalised SQL: scoped by user_id - never another account's row.
        sql = self.conn.statements[0][0]
        self.assertIn("WHERE id = %s AND user_id = %s", sql)

    def test_owner_sees_established_status(self):

        self.conn.fetchone_returns(
            "SELECT status, created_at, established_at",
            make_session(status="established", established_delta=datetime.timedelta(seconds=5)),
        )

        response = backend.get_relay_session(
            str(uuid.uuid4()), {"user_id": 7}
        )

        self.assertEqual(response["status"], "established")
        self.assertIsNotNone(response["established_at"])

    def test_owner_sees_expired_status_past_ttl(self):

        self.conn.fetchone_returns(
            "SELECT status, created_at, established_at",
            make_session(status="pending", expires_in=datetime.timedelta(seconds=5), expires_from_now=False),
        )

        response = backend.get_relay_session(
            str(uuid.uuid4()), {"user_id": 7}
        )

        self.assertEqual(response["status"], "expired")
        self.assertEqual(response["seconds_remaining"], 0)

    def test_owner_sees_revoked_status(self):

        self.conn.fetchone_returns(
            "SELECT status, created_at, established_at",
            make_session(status="revoked", revoked_at=datetime.datetime.utcnow()),
        )

        response = backend.get_relay_session(
            str(uuid.uuid4()), {"user_id": 7}
        )

        self.assertEqual(response["status"], "revoked")

    def test_missing_session_is_404(self):

        self.conn.fetchone_returns(
            "SELECT status, created_at, established_at", None
        )

        expect_http(
            self, 404,
            backend.get_relay_session, str(uuid.uuid4()), {"user_id": 7},
        )

    def test_cross_user_is_404_not_403(self):
        """Foreign session id: indistinguishable from nonexistent."""

        self.conn.fetchone_returns(
            "SELECT status, created_at, established_at", None
        )

        expect_http(
            self, 404,
            backend.get_relay_session, str(uuid.uuid4()), {"user_id": 999},
        )

    def test_response_never_contains_tokens_or_devices(self):

        self.conn.fetchone_returns(
            "SELECT status, created_at, established_at", make_session()
        )

        response = backend.get_relay_session(
            str(uuid.uuid4()), {"user_id": 7}
        )

        banned = {
            "relay_token", "tokens", "session_key",
            "phone_device_id", "laptop_device_id", "user_id",
        }

        self.assertEqual(set(response) & banned, set())

    def test_invalid_uuid_is_404(self):

        expect_http(
            self, 404,
            backend.get_relay_session, "not-a-uuid", {"user_id": 7},
        )


# ---------------------------------------------------------------------------
# DELETE /api/v1/relay/sessions/{id}
# ---------------------------------------------------------------------------

class TestDeleteSession(_Base):

    def test_owner_deletes_pending_session(self):

        self.conn.fetchone_returns(
            "SELECT status, revoked_at", make_session(status="pending")
        )
        self.conn.rowcount_returns("DELETE FROM relay_sessions", 1)

        session_id = str(uuid.uuid4())

        response = backend.delete_relay_session(
            session_id, {"user_id": 7}
        )

        self.assertEqual(response["status"], "deleted")
        self.assertEqual(response["relay_session_id"], session_id)
        self.assertEqual(self.conn.commits, 1)

        sql = self.conn.statements[-1][0]

        # The actual delete is pending-only AND owner-scoped.
        self.assertIn("status = 'pending'", sql)
        self.assertIn("user_id = %s", sql)

    def test_delete_missing_is_404(self):

        self.conn.fetchone_returns("SELECT status, revoked_at", None)

        expect_http(
            self, 404,
            backend.delete_relay_session, str(uuid.uuid4()), {"user_id": 7},
        )

        # No delete was attempted.
        self.assertEqual(len(self.conn.statements), 1)

    def test_delete_cross_user_is_404(self):
        """Owner check runs first; the DELETE never fires for others."""

        self.conn.fetchone_returns("SELECT status, revoked_at", None)

        expect_http(
            self, 404,
            backend.delete_relay_session, str(uuid.uuid4()), {"user_id": 999},
        )

        self.assertFalse(
            any("DELETE FROM relay_sessions" in s for s, _ in self.conn.statements)
        )

    def test_cannot_delete_established_session(self):

        self.conn.fetchone_returns(
            "SELECT status, revoked_at",
            make_session(status="established", established_delta=datetime.timedelta(seconds=5)),
        )

        expect_http(
            self, 409,
            backend.delete_relay_session, str(uuid.uuid4()), {"user_id": 7},
        )

        self.assertFalse(
            any("DELETE FROM relay_sessions" in s for s, _ in self.conn.statements)
        )

    def test_cannot_delete_revoked_session(self):

        self.conn.fetchone_returns(
            "SELECT status, revoked_at", make_session(status="revoked")
        )

        expect_http(
            self, 409,
            backend.delete_relay_session, str(uuid.uuid4()), {"user_id": 7},
        )

    def test_cannot_delete_session_with_revocation_timestamp(self):

        self.conn.fetchone_returns(
            "SELECT status, revoked_at",
            make_session(
                status="pending",
                revoked_at=datetime.datetime.utcnow(),
            ),
        )

        expect_http(
            self, 409,
            backend.delete_relay_session, str(uuid.uuid4()), {"user_id": 7},
        )

    def test_delete_is_idempotent_when_row_already_gone(self):
        """Second call after success: the row is gone -> 404, harmless."""

        # First call: pending row, delete succeeds.
        first = _FakeConn()
        first.fetchone_returns(
            "SELECT status, revoked_at", make_session(status="pending")
        )
        first.rowcount_returns("DELETE FROM relay_sessions", 1)

        backend_backup = backend.get_db
        backend.get_db = lambda: first

        try:
            response = backend.delete_relay_session(
                str(uuid.uuid4()), {"user_id": 7}
            )
        finally:
            backend.get_db = backend_backup
        self.assertEqual(response["status"], "deleted")

        # Second call: the row is gone -> 404, no delete attempted.
        self.conn.fetchone_returns("SELECT status, revoked_at", None)

        expect_http(
            self, 404,
            backend.delete_relay_session, str(uuid.uuid4()), {"user_id": 7},
        )

    def test_invalid_uuid_is_404(self):

        expect_http(
            self, 404,
            backend.delete_relay_session, "nope", {"user_id": 7},
        )


# ---------------------------------------------------------------------------
# Pending list: created_at + last_token_at
# ---------------------------------------------------------------------------

class TestPendingListFields(_Base):

    def test_pending_list_includes_created_and_last_token(self):

        now = datetime.datetime.utcnow()

        self.conn.fetchall_returns(
            "FROM relay_sessions s",
            [
                {
                    "id": uuid.uuid4(),
                    "expires_at": now + datetime.timedelta(seconds=500),
                    "created_at": now - datetime.timedelta(seconds=100),
                    "last_token_at": now - datetime.timedelta(seconds=40),
                },
                {
                    "id": uuid.uuid4(),
                    "expires_at": now + datetime.timedelta(seconds=590),
                    "created_at": now - datetime.timedelta(seconds=10),
                    "last_token_at": None,
                },
            ],
        )

        response = backend.list_pending_relay_sessions(
            "laptop-1", {"user_id": 7}
        )

        first, second = response["sessions"]

        self.assertIn("created_at", first)
        self.assertIn("last_token_at", first)
        self.assertIsNotNone(first["last_token_at"])
        self.assertIsNone(second["last_token_at"])

        # Existing keys preserved for older clients.
        self.assertIn("relay_session_id", first)
        self.assertIn("expires_at", first)


# ---------------------------------------------------------------------------
# Per-user pending cap in POST /api/v1/relay/sessions
# ---------------------------------------------------------------------------

def _create_body(role="phone"):
    return backend.RelaySessionCreate(
        role=role,
        device_id="phone-1" if role == "phone" else "laptop-1",
        peer_device_id="laptop-1" if role == "phone" else "phone-1",
    )


class TestCreatePendingCap(_Base):

    def setUp(self):

        super().setUp()

        # Premium + device checks run on the same connection.
        self.conn.fetchone_returns(
            "SELECT id FROM users WHERE id = %s FOR UPDATE",
            {"id": 7},
        )
        # Premium gate + device-ownership gate run inside create.
        self.conn.fetchone_returns(
            "FROM subscriptions",
            {
                "premium_active": 1,
                "premium_expires_at": None,
                "trial_started_at": None,
                "trial_expires_at": None,
            },
        )
        self.conn.fetchall_returns(
            "FROM devices",
            [
                {"device_id": "phone-1", "status": "active"},
                {"device_id": "laptop-1", "status": "active"},
            ],
        )
        self.conn.rowcount_returns("INSERT INTO relay_sessions", 1)
        self.conn.rowcount_returns("DELETE FROM relay_sessions", 1)

    COUNT_SQL_KEY = "ORDER BY created_at, id"

    def count_rows(self, ids):
        return [{"id": session_id} for session_id in ids]

    def test_under_cap_no_purge(self):

        self.conn.fetchall_returns(
            self.COUNT_SQL_KEY, self.count_rows([uuid.uuid4()]),
        )

        response = backend.create_relay_session(
            _create_body(), {"user_id": 7}
        )

        self.assertTrue(uuid.UUID(response["relay_session_id"]))
        self.assertEqual(response["role"], "phone")

        purges = [s for s, _ in self.conn.statements if "WHERE id = ANY(%s)" in s]

        self.assertEqual(len(purges), 0)

    def test_full_cap_purges_oldest_then_inserts(self):

        oldest = uuid.uuid4()
        middle = uuid.uuid4()
        newest = uuid.uuid4()

        self.conn.fetchall_returns(
            self.COUNT_SQL_KEY,
            self.count_rows([oldest, middle, newest]),
        )

        backend.create_relay_session(_create_body(), {"user_id": 7})

        purge = next(
            (p for (s, p) in self.conn.statements if "WHERE id = ANY(%s)" in s),
            None,
        )

        self.assertIsNotNone(purge)

        # Exactly the OLDEST pending row was purged: cap 3 - insert leaves
        # room for 1 new row.
        self.assertEqual(purge[0], [oldest])

        # Correct statement ORDER: lock, count, purge, insert.
        kinds = [s for s, _ in self.conn.statements]

        self.assertLess(
            kinds.index(next(k for k in kinds if "FOR UPDATE" in k)),
            kinds.index(next(k for k in kinds if self.COUNT_SQL_KEY in k)),
        )
        self.assertLess(
            kinds.index(next(k for k in kinds if self.COUNT_SQL_KEY in k)),
            kinds.index(next(k for k in kinds if "WHERE id = ANY(%s)" in k)),
        )
        self.assertLess(
            kinds.index(next(k for k in kinds if "WHERE id = ANY(%s)" in k)),
            kinds.index(next(k for k in kinds if "INSERT INTO" in k)),
        )

    def test_cap_count_is_genuinely_pending_only(self):
        """The counting query excludes expired/revoked/established rows."""

        self.conn.fetchall_returns(self.COUNT_SQL_KEY, [])

        backend.create_relay_session(_create_body(), {"user_id": 7})

        count_sql = next(
            s for s, _ in self.conn.statements if self.COUNT_SQL_KEY in s
        )

        self.assertIn("status = 'pending'", count_sql)
        self.assertIn("revoked_at IS NULL", count_sql)
        self.assertIn("expires_at > %s", count_sql)

        lock_sql = next(
            s for s, _ in self.conn.statements if "FOR UPDATE" in s
        )

        self.assertIn("users", lock_sql)


if __name__ == "__main__":
    unittest.main()
