"""Contract test: password reset via emailed code (online_backend).

Pins the behaviour the client and the owner-approved design rely on, so a
future "relax the generic 202" or "store the code" patch fails here first.
No database, no network, no FastAPI startup: the DB is scripted and the
email provider is patched out, the same way test_google_email_contract.py
and test_payment_verification_gate.py do it.

Cases:

* request for an unknown address answers exactly like a known one and
  issues no code (no enumeration),
* request for a known address stores only the SHA-256 hash, deletes the
  previous code first, and delivers the code once,
* delivery failure still answers 202 - reachability is not an oracle,
* an attached phone proof that belongs to the SAME account delivers the
  code in the response (Option A', STAGE6): the code is still hashed at
  rest and superseded exactly as before, and is returned once,
* every other caller - no proof fields, a proof for a different account,
  a dead session, a guard mismatch, a malformed proof - gets the
  byte-identical generic answer with no code, and the reset limiter
  still fires on the proof path,
* confirm rejects a short new password before touching the database,
* a wrong code increments `attempts` and commits that increment before
  the 400 (the miss must survive the rollback),
* an expired or exhausted code is rejected without an increment,
* success writes an Argon2 hash, consumes the code, and revokes the
  refresh tokens and phone sessions,
* the code is five digits,
* `jcloud_password_reset.codes` keeps its 0019 lockdown in every future
  deploy: row level security on, PUBLIC/anon/authenticated revoked, and no
  migration - or backend start-up code - reopens it (reads migrations only).

Run with:

    venv\\Scripts\\python.exe -m unittest test_password_reset -v
"""

import datetime
import hashlib
import os
import pathlib
import re
import sys
import types
import unittest
from unittest import mock

# Paths used only to READ repo sources (migrations, backend). This test never
# connects to anything.
REPO_ROOT = pathlib.Path(__file__).resolve().parent
MIGRATIONS_DIR = REPO_ROOT / "migrations" / "versions"
RESET_SCHEMA = "jcloud_password_reset"

# Import-time configuration only. Nothing here connects to anything.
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
        return None

    def rollback(self):
        return None


class _NoopPool:
    closed = False

    def __init__(self, *args, **kwargs):
        return None

    def open(self):
        return None

    def getconn(self):
        return _NoopConnection()

    def putconn(self, conn):
        return None


_pool_module = types.ModuleType("psycopg_pool")
_pool_module.ConnectionPool = _NoopPool
sys.modules.setdefault("psycopg_pool", _pool_module)

import online_backend as backend  # noqa: E402


RESET_GENERIC = (
    "If an account exists for that email, "
    "a reset code has been sent."
)


class _FakeCursor:
    """Records executed SQL and serves queued fetchone results."""

    def __init__(self, results, log):
        self._results = list(results)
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
        return self._last_key

    def fetchall(self):
        return []


class _FakeConnection:
    def __init__(self, results=None):
        self._results = list(results or [])
        self.log = []
        self.committed = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        return _FakeCursor(self._results, self.log)

    def commit(self):
        self.committed = True


class _FakeDB:
    def __init__(self, *connections):
        self._connections = list(connections)
        self.handed_out = []

    def __call__(self):
        conn = (
            self._connections.pop(0)
            if self._connections
            else _FakeConnection()
        )
        self.handed_out.append(conn)
        return conn


def _limiter_rows(count=2):
    """One row per recorded failure: the limiter's RETURNING row."""
    return [
        {"failure_count": 1, "locked_until": None}
        for _ in range(count)
    ]


def _fake_request():
    return types.SimpleNamespace(
        client=types.SimpleNamespace(host="203.0.113.9"),
        headers={},
    )


def _sql_of(conn):
    return [entry[0] for entry in conn.log]


def _find(conn, fragment):
    for sql, params in conn.log:
        if fragment in sql:
            return sql, params
    return None, None


class PasswordResetRequestTests(unittest.TestCase):
    def _run(self, user_row, delivery=None, user=None):
        limiter = _FakeConnection(_limiter_rows())
        main = _FakeConnection([user_row])
        fake_db = _FakeDB(limiter, main)

        with mock.patch.object(
            backend, "_send_reset_email", return_value=True
        ) as send:
            with mock.patch.object(backend, "get_db", new=fake_db):
                result = backend.password_reset_request(
                    backend.PasswordResetRequest(
                        email="User@Example.com"
                    ),
                    request=_fake_request(),
                    user=user,
                )

        return result, fake_db, send

    def test_unknown_address_answers_like_a_known_one(self):
        result, fake_db, send = self._run(None)
        main = fake_db.handed_out[1]

        self.assertEqual(result["ok"], True)
        self.assertEqual(result["message"], RESET_GENERIC)
        self.assertIsNone(_find(main, "INSERT INTO jcloud_password_reset")[0])
        self.assertEqual(send.call_count, 0)
        self.assertTrue(main.committed)

    def test_known_address_stores_only_the_hash(self):
        result, fake_db, send = self._run({"id": 7})
        main = fake_db.handed_out[1]

        insert_sql, insert_params = _find(
            main, "INSERT INTO jcloud_password_reset"
        )
        delete_sql, _ = _find(
            main, "DELETE FROM jcloud_password_reset"
        )

        self.assertIsNotNone(insert_sql)
        self.assertIsNotNone(delete_sql)
        # The supersede must happen before the insert.
        self.assertLess(
            _sql_of(main).index(delete_sql),
            _sql_of(main).index(insert_sql),
        )

        stored_hash = insert_params[1]
        self.assertEqual(len(stored_hash), 64)
        self.assertNotIn(
            stored_hash, str(send.call_args_list), "code never logged"
        )

        sent_code = send.call_args[0][1] if send.call_args else None
        self.assertIsNotNone(sent_code)
        self.assertNotIn(sent_code, str(insert_params))
        self.assertEqual(result["message"], RESET_GENERIC)

    def test_delivery_failure_still_answers_the_same_202(self):
        result, _, send = self._run(
            {"id": 7}, delivery=False
        )
        send.return_value = False

        self.assertEqual(result["ok"], True)
        self.assertEqual(result["message"], RESET_GENERIC)

    def test_code_is_five_digits(self):
        for _ in range(50):
            code = backend._generate_reset_code()
            self.assertEqual(len(code), backend.RESET_CODE_LENGTH)
            self.assertTrue(code.isdigit())


class SendResetEmailTransportTests(unittest.TestCase):
    """The REAL _send_reset_email, not a stub: a transport failure to the
    email provider must be logged under RESET_DELIVERY_FAILED and reported
    as False, never raised.

    Regression: the except clause once read `except requests.RequestException:`
    while the handler referenced `type(e).__name__` (Pylance
    reportUndefinedVariable, online_backend.py:4260). Entering that handler
    raised NameError, so the failure escaped the function instead of being
    contained. Every other test patches _send_reset_email out entirely,
    which is why this path had no coverage.
    """

    def test_transport_failure_returns_false_and_logs(self):
        with mock.patch.object(backend, "RESEND_API_KEY", "re_test"), \
                mock.patch.object(
                    backend, "PASSWORD_RESET_FROM", "no-reply@example.com"
                ), \
                mock.patch.object(
                    backend.requests,
                    "post",
                    side_effect=backend.requests.RequestException(
                        "simulated outage"
                    ),
                ):
            with self.assertLogs("my_cloud_online", level="ERROR") as logs:
                result = backend._send_reset_email(
                    "user@example.com", "12345"
                )

        self.assertIs(result, False)
        text = "\n".join(logs.output)
        self.assertIn("RESET_DELIVERY_FAILED", text)
        self.assertIn("reason=transport", text)
        self.assertIn("error=RequestException", text)
        # Neither the code nor the API key may appear in the log.
        self.assertNotIn("12345", text)
        self.assertNotIn("re_test", text)


class PasswordResetInAppDeliveryTests(unittest.TestCase):
    """Option A' (STAGE6): the code rides the phone proof back in-app.

    The proof is the B1 triple (registration id, guard, phone refresh
    token) plus a live access token; the endpoint must return the code
    only when all of them resolve to the account the email matched.
    """

    # OPAQUE in jcloud_push_b1 is exactly 43 chars of [A-Za-z0-9_-].
    REG_ID = "r" + "a" * 42
    GUARD = "g" + "b" * 42
    REFRESH = "t" * 64

    def _body(self, with_proof=True):
        kwargs = {"email": "user@example.com"}
        if with_proof:
            kwargs.update(
                phone_refresh_token=backend.SecretStr(self.REFRESH),
                registration_id=self.REG_ID,
                guard=backend.SecretStr(self.GUARD),
            )
        return backend.PasswordResetRequest(**kwargs)

    def _valid_proof_rows(self, uid=7, family="fam-1"):
        """Queued fetchone results for _reset_phone_proof_confirms."""
        return [
            {"id": uid},                            # users FOR KEY SHARE
            {"user_id": uid, "family_id": family},  # phone_sessions FOR UPDATE
            None,                                   # advisory lock
            {                                       # registration FOR UPDATE
                "user_id": uid,
                "family_id": family,
                "state": "active",
                "guard_hash": hashlib.sha256(
                    self.GUARD.encode("utf-8")
                ).hexdigest(),
            },
        ]

    def _run(self, account_row, user, proof_results, body=None):
        limiter = _FakeConnection(_limiter_rows())
        main = _FakeConnection([account_row, *proof_results])
        fake_db = _FakeDB(limiter, main)

        with mock.patch.object(
            backend, "_send_reset_email", return_value=True
        ) as send:
            with mock.patch.object(backend, "get_db", new=fake_db):
                try:
                    result = backend.password_reset_request(
                        body or self._body(),
                        request=_fake_request(),
                        user=user,
                    )
                except backend.HTTPException as exc:
                    return exc, fake_db, send

        return result, fake_db, send

    def test_valid_proof_for_the_same_account_gets_the_code_in_app(self):
        result, fake_db, _ = self._run(
            {"id": 7}, {"user_id": 7}, self._valid_proof_rows()
        )
        main = fake_db.handed_out[1]

        code = result.get("reset_code")
        self.assertIsNotNone(code, "the proved caller receives the code")
        self.assertEqual(len(code), backend.RESET_CODE_LENGTH)
        self.assertTrue(code.isdigit())
        self.assertEqual(result["expires_in"], backend.RESET_CODE_TTL_S)
        self.assertEqual(result["ok"], True)
        self.assertEqual(result["message"], RESET_GENERIC)

        # Still exactly one live code: supersede first, then insert, and
        # only the hash of the returned code is stored - never plaintext.
        delete_sql, delete_params = _find(
            main, "DELETE FROM jcloud_password_reset"
        )
        insert_sql, insert_params = _find(
            main, "INSERT INTO jcloud_password_reset"
        )
        self.assertIsNotNone(delete_sql)
        self.assertIsNotNone(insert_sql)
        self.assertLess(
            _sql_of(main).index(delete_sql), _sql_of(main).index(insert_sql)
        )
        self.assertEqual(delete_params, (7,))
        self.assertEqual(insert_params[0], 7)
        self.assertEqual(insert_params[1], backend._hash_reset_code(code))
        self.assertNotIn(code, str(insert_params))

    def test_proof_for_a_different_account_gets_the_generic_answer(self):
        result, fake_db, _ = self._run(
            {"id": 7}, {"user_id": 99}, self._valid_proof_rows(uid=99)
        )
        main = fake_db.handed_out[1]

        self.assertNotIn("reset_code", result)
        self.assertEqual(set(result.keys()), {"ok", "message"})
        self.assertEqual(result["message"], RESET_GENERIC)
        # The proof is never even consulted for a foreign account...
        self.assertIsNone(_find(main, "phone_sessions")[0])
        # ...but the code is still issued and hashed exactly as before.
        self.assertIsNotNone(
            _find(main, "INSERT INTO jcloud_password_reset")[0]
        )

    def test_dead_phone_session_gets_the_generic_answer(self):
        rows = self._valid_proof_rows()
        rows[1] = None  # no live session for this refresh token

        result, fake_db, _ = self._run({"id": 7}, {"user_id": 7}, rows)
        main = fake_db.handed_out[1]

        self.assertNotIn("reset_code", result)
        self.assertEqual(result["message"], RESET_GENERIC)
        self.assertIsNotNone(
            _find(main, "INSERT INTO jcloud_password_reset")[0]
        )

    def test_guard_mismatch_gets_the_generic_answer(self):
        rows = self._valid_proof_rows()
        rows[3]["guard_hash"] = hashlib.sha256(b"other-guard").hexdigest()

        result, _, _ = self._run({"id": 7}, {"user_id": 7}, rows)

        self.assertNotIn("reset_code", result)
        self.assertEqual(result["message"], RESET_GENERIC)

    def test_malformed_proof_never_reaches_the_phone_tables(self):
        body = self._body()
        body.registration_id = "not-opaque"

        result, fake_db, _ = self._run(
            {"id": 7}, {"user_id": 7}, [], body=body
        )
        main = fake_db.handed_out[1]

        self.assertNotIn("reset_code", result)
        self.assertEqual(result["message"], RESET_GENERIC)
        self.assertIsNone(_find(main, "phone_sessions")[0])
        self.assertIsNone(_find(main, "jcloud_push_registrations")[0])

    def test_no_proof_fields_answers_exactly_like_before(self):
        result, fake_db, _ = self._run(
            {"id": 7}, {"user_id": 7}, [], body=self._body(with_proof=False)
        )
        main = fake_db.handed_out[1]

        self.assertEqual(set(result.keys()), {"ok", "message"})
        self.assertEqual(result["message"], RESET_GENERIC)
        self.assertIsNone(_find(main, "phone_sessions")[0])

    def test_no_access_token_still_gets_the_generic_answer(self):
        result, _, _ = self._run(
            {"id": 7}, None, self._valid_proof_rows()
        )
        self.assertEqual(set(result.keys()), {"ok", "message"})
        self.assertEqual(result["message"], RESET_GENERIC)

    def test_limiter_still_fires_on_the_proof_path(self):
        locked_until = datetime.datetime.utcnow() + datetime.timedelta(
            minutes=5
        )
        locked = _FakeConnection(
            [
                {"failure_count": 9, "locked_until": locked_until}
                for _ in range(2)
            ]
        )
        main = _FakeConnection([{"id": 7}, *self._valid_proof_rows()])
        fake_db = _FakeDB(locked, main)

        with mock.patch.object(
            backend, "_send_reset_email", return_value=True
        ):
            with mock.patch.object(backend, "get_db", new=fake_db):
                with self.assertRaises(backend.HTTPException) as caught:
                    backend.password_reset_request(
                        self._body(),
                        request=_fake_request(),
                        user={"user_id": 7},
                    )

        self.assertEqual(caught.exception.status_code, 429)
        self.assertEqual(
            len(fake_db.handed_out), 1, "the main connection is never opened"
        )


class PasswordResetConfirmTests(unittest.TestCase):
    def _run(
        self,
        user_row,
        code_row,
        new_password="brand-new-password",
        code="12345",
        deleted=False,
    ):
        limiter = _FakeConnection(_limiter_rows())
        # Two lookups of the account itself: the e-mail match, then the
        # `FOR KEY SHARE` re-read that follows it (Stage 5 §11). The fake
        # cursor pops one queued row on every execute, so the re-read
        # needs its own entry. `deleted=True` models the account going
        # away between the two: the lookup still sees it, the lock does
        # not, which is the deletion-during-confirm race.
        lock_row = None if deleted else user_row
        main = _FakeConnection([user_row, lock_row, code_row])
        fake_db = _FakeDB(limiter, main)

        with mock.patch.object(
            backend, "_send_reset_email", return_value=True
        ):
            with mock.patch.object(backend, "get_db", new=fake_db):
                try:
                    result = backend.password_reset_confirm(
                        backend.PasswordResetConfirm(
                            email="user@example.com",
                            code=code,
                            new_password=new_password,
                        ),
                        request=_fake_request(),
                    )
                except backend.HTTPException as exc:
                    return exc, fake_db

        return result, fake_db

    def _code_row(self, **overrides):
        row = {
            "id": 11,
            "code_hash": backend._hash_reset_code("12345"),
            "attempts": 0,
            "expires_at": datetime.datetime.utcnow()
            + datetime.timedelta(minutes=10),
        }
        row.update(overrides)
        return row

    def test_short_password_is_rejected_before_any_db_access(self):
        fake_db = _FakeDB()

        with mock.patch.object(backend, "get_db", new=fake_db):
            with self.assertRaises(backend.HTTPException) as caught:
                backend.password_reset_confirm(
                    backend.PasswordResetConfirm(
                        email="user@example.com",
                        code="12345",
                        new_password="short",
                    ),
                    request=_fake_request(),
                )

        self.assertEqual(caught.exception.status_code, 400)
        self.assertEqual(fake_db.handed_out, [])

    def test_unknown_address_gets_the_generic_400(self):
        error, fake_db = self._run(None, None)

        self.assertEqual(error.status_code, 400)
        self.assertEqual(error.detail, "Invalid or expired reset code")
        self.assertEqual(fake_db.handed_out[1].log[0][0][:6], "SELECT")

    def test_wrong_code_increments_attempts_and_commits_the_miss(self):
        row = self._code_row()
        original_hash = row["code_hash"]

        error, fake_db = self._run({"id": 7}, dict(row), code="99999")

        self.assertEqual(error.status_code, 400)
        self.assertEqual(error.detail, "Invalid or expired reset code")

        main = fake_db.handed_out[1]
        _, params = _find(
            main, "UPDATE jcloud_password_reset.codes"
        )
        self.assertEqual(params, (row["id"],))
        # The increment must be committed before the 400 rollback.
        self.assertTrue(main.committed)
        # The stored hash is of the issued code, not of the guess.
        self.assertEqual(original_hash, backend._hash_reset_code("12345"))

    def test_expired_code_is_rejected_without_an_increment(self):
        row = self._code_row(
            expires_at=datetime.datetime.utcnow()
            - datetime.timedelta(minutes=1)
        )

        error, fake_db = self._run({"id": 7}, row)

        self.assertEqual(error.status_code, 400)
        self.assertIsNone(
            _find(fake_db.handed_out[1], "SET attempts = attempts + 1")[0]
        )

    def test_exhausted_attempts_are_rejected(self):
        row = self._code_row(attempts=backend.RESET_CODE_MAX_ATTEMPTS)

        error, _ = self._run({"id": 7}, row)

        self.assertEqual(error.status_code, 400)

    def test_success_writes_argon2_and_revokes_sessions(self):
        row = self._code_row()

        result, fake_db = self._run({"id": 7}, row)

        self.assertEqual(result["ok"], True)
        main = fake_db.handed_out[1]
        self.assertTrue(main.committed)

        _, user_params = _find(main, "UPDATE users")
        self.assertTrue(user_params[0].startswith("$argon2"))
        self.assertEqual(user_params[1], 7)

        self.assertIsNotNone(
            _find(main, "SET consumed_at")[0],
            "the used code is consumed",
        )
        self.assertIsNotNone(
            _find(main, "DELETE FROM jcloud_password_reset.codes")[0],
        )
        self.assertIsNotNone(
            _find(main, "UPDATE refresh_tokens")[0],
            "laptop refresh sessions are revoked",
        )
        self.assertIsNotNone(
            _find(main, "UPDATE phone_sessions")[0],
            "phone sessions are revoked",
        )
        self.assertIsNotNone(
            _find(main, "DELETE FROM revoked_tokens")[0],
        )
        # The proven reset clears the reset limiter, like a login does.
        self.assertIsNotNone(
            _find(main, "DELETE FROM rate_limit_events")[0]
        )

    def test_the_account_lock_precedes_every_child_row_write(self):
        """Stage 5 §11: the reset joins the shared lock order.

        `password_reset_confirm` revokes the same child rows account
        deletion cascades through, so it must take the parent account
        `FOR KEY SHARE` before writing any of them, exactly like
        `refresh_access_token` and friends. Source evidence alone is not
        enough: this runs the handler and asserts the emitted order.
        """
        row = self._code_row()

        result, fake_db = self._run({"id": 7}, row)
        self.assertEqual(result["ok"], True)

        main = fake_db.handed_out[1]
        statements = _sql_of(main)
        lock_index = next(
            index
            for index, sql in enumerate(statements)
            if "FOR KEY SHARE" in sql
        )
        self.assertGreaterEqual(lock_index, 0)
        for child in (
            "UPDATE refresh_tokens",
            "UPDATE phone_sessions",
        ):
            child_index = next(
                index
                for index, sql in enumerate(statements)
                if sql.startswith(child)
            )
            self.assertLess(
                lock_index,
                child_index,
                "%s must not precede the account lock" % child,
            )

    def test_a_deleted_account_answers_401_and_revokes_nothing(self):
        """The race the lock exists for: deletion commits mid-confirm.

        The e-mail lookup still sees the account, so the 400 would be
        the wrong answer; the `FOR KEY SHARE` re-read finds it gone and
        the handler must stop with 401 before any child row is touched.
        """
        # The e-mail lookup still finds the account; the re-read does not.
        error, fake_db = self._run({"id": 7}, None, deleted=True)

        self.assertEqual(error.status_code, 401)
        self.assertEqual(error.detail, "User account no longer exists.")

        main = fake_db.handed_out[1]
        self.assertIsNone(
            _find(main, "UPDATE refresh_tokens")[0],
            "a vanished account revokes nothing",
        )
        self.assertIsNone(_find(main, "UPDATE users")[0])
        self.assertFalse(main.committed)


# ---------------------------------------------------------------------------
# `jcloud_password_reset.codes` must stay RLS-locked.
#
# The table holds a credential-adjacent hash (a hash that, if matched, changes
# an account password), so 0014's rule for jcloud_recovery applies to it as
# well: its own schema, row level security enabled, and every default grant
# (PUBLIC plus both Data API roles) revoked in the same migration that creates
# it. These cases read the migration and backend sources only - no database, no
# network - so a later "let the Data API read the codes" patch, or a 0020 table
# added to the schema without the same lockdown, fails here first.

# A real SQL grant, not the word "grant" in a migration's own prose: a
# privilege list must follow the keyword. The checks below scan literal text,
# and these migrations carry long docstrings describing their lockdowns.
GRANT_PRIV = re.compile(
    r"\bGRANT\s+(?:ALL|SELECT|INSERT|UPDATE|DELETE|USAGE|TRIGGER|REFERENCES|"
    r"TRUNCATE|EXECUTE|CONNECT|TEMP)\b",
    re.IGNORECASE,
)
DISABLE_RLS = re.compile(r"\bDISABLE\s+ROW\s+LEVEL\s+SECURITY\b", re.IGNORECASE)


def _upgrade_part(text):
    """The source between `def upgrade(` and `def downgrade(` in a migration."""
    start = text.find("def upgrade(")
    if start == -1:
        return ""
    end = text.find("def downgrade(", start)
    return text[start : end if end != -1 else len(text)]


def _downgrade_part(text):
    """The source from `def downgrade(` to the end of a migration."""
    start = text.find("def downgrade(")
    return text[start:] if start != -1 else ""


def _statement(text, index):
    """The SQL statement around `index`, bounded by the nearest semicolons."""
    start = text.rfind(";", 0, index) + 1
    end = text.find(";", index)
    return text[start : end if end != -1 else len(text)]


def _is_locked(text, table):
    """True when this migration source locks RESET_SCHEMA.table.

    Both spellings 0014/0019 use are accepted: the shared `_secure("table")`
    helper, and the literal SQL it would expand to. `{table}` placeholders are
    expanded first, so an f-string helper body is checked against the real
    table rather than against the placeholder.
    """
    literal = text.replace("{table}", table)
    expected_alter = f"ALTER TABLE {RESET_SCHEMA}.{table} ENABLE ROW LEVEL SECURITY"
    expected_revoke = re.compile(
        rf"REVOKE\s+ALL\s+ON\s+TABLE\s+{RESET_SCHEMA}\.{table}\s+"
        rf"FROM\s+PUBLIC,\s*anon,\s*authenticated",
        re.IGNORECASE,
    )
    return expected_alter in literal and expected_revoke.search(literal) is not None


def _grants_on(text, schema):
    """The SQL statements in `text` that grant something on `schema`."""
    found = []
    for match in GRANT_PRIV.finditer(text):
        statement = _statement(text, match.start())
        if schema in statement:
            found.append(" ".join(statement.split()))
    return found


class PasswordResetCodesLockdownTests(unittest.TestCase):
    """`codes` stays RLS-locked with no anon/authenticated grants."""

    @classmethod
    def setUpClass(cls):
        cls.migrations = {p.name: p.read_text(encoding="utf-8") for p in cls._migration_files()}

    @staticmethod
    def _migration_files():
        if not MIGRATIONS_DIR.is_dir():
            return []
        return sorted(p for p in MIGRATIONS_DIR.glob("*.py") if p.name != "env.py")

    def _one(self, name):
        self.assertIn(name, self.migrations)
        return self.migrations[name]

    def test_0019_declares_the_0018_succession(self):
        # A renumbered or re-parented 0019 would change what HEAD applies.
        text = self._one("0019_password_reset_codes.py")
        self.assertIn('revision = "0019"', text)
        self.assertIn('down_revision = "0018"', text)

    def test_0019_creates_the_table_and_locks_it_in_upgrade(self):
        text = self._one("0019_password_reset_codes.py")
        upgrade = _upgrade_part(text)
        self.assertIn(
            "CREATE TABLE jcloud_password_reset.codes",
            upgrade,
            "0019 must create the codes table, not some other one",
        )
        self.assertIn(
            '_secure("codes")',
            upgrade,
            "0019 must secure codes while upgrading - the same transaction",
        )
        self.assertTrue(_is_locked(text, "codes"), "codes must end up RLS-locked")

    def test_the_lock_is_not_left_to_the_downgrade(self):
        # Downgrade drops the schema, so it cannot be where the lock lives: a
        # migration that only secured the table while removing it would leave
        # the table it created open. The create-side proof is the pair above:
        # upgrade() calls `_secure("codes")`, and `_secure` executes the
        # ENABLE ROW LEVEL SECURITY plus the REVOKE of all three role holders.
        text = self._one("0019_password_reset_codes.py")
        self.assertIn("DROP TABLE IF EXISTS jcloud_password_reset.codes", text)
        self.assertNotIn(
            "_secure(",
            _downgrade_part(text),
            "the lock belongs to upgrade(), not to the drop",
        )

    def test_no_migration_grants_on_the_reset_schema(self):
        # Checked across every migration file, both halves: a grant on this
        # schema hands the codes to the Data API roles, and no legitimate
        # migration needs one - 0019 revokes on the way up and drops on the way
        # down.
        for name, text in self.migrations.items():
            self.assertEqual(
                _grants_on(text, RESET_SCHEMA),
                [],
                f"{name} grants on {RESET_SCHEMA}; the codes stay RLS-locked",
            )

    def test_no_migration_disables_rls_on_the_reset_schema(self):
        for name, text in self.migrations.items():
            for match in DISABLE_RLS.finditer(_upgrade_part(text)):
                self.assertNotIn(
                    RESET_SCHEMA,
                    _statement(text, match.start()),
                    f"{name} disables RLS on {RESET_SCHEMA} while upgrading",
                )

    def test_every_table_the_schema_gains_is_locked_where_it_is_created(self):
        # The future case: 0020 adding a table to this schema must lock it in
        # the same migration, or the schema drifts open one table at a time.
        created = re.compile(rf"CREATE TABLE (?:IF NOT EXISTS )?{RESET_SCHEMA}\.(\w+)")
        self.assertTrue(self.migrations, "no migration files found to check")
        for name, text in self.migrations.items():
            for table in sorted(set(created.findall(_upgrade_part(text)))):
                self.assertTrue(
                    _is_locked(text, table),
                    f"{name} creates {RESET_SCHEMA}.{table} without enabling row "
                    "level security and revoking PUBLIC/anon/authenticated",
                )

    def test_backend_code_never_grants_on_the_reset_schema(self):
        # init_db() must not reopen at start-up what the migration locked.
        for path in sorted(REPO_ROOT.glob("*.py")):
            if path.name.startswith("test_"):
                continue  # this suite talks about the SQL, it never runs it
            text = path.read_text(encoding="utf-8")
            self.assertEqual(
                _grants_on(text, RESET_SCHEMA),
                [],
                f"{path.name} grants on {RESET_SCHEMA}",
            )


if __name__ == "__main__":
    unittest.main()