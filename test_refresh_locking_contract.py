"""Local SQL/AST and mocked checks for the shared account/device lock order.

These tests do not access PostgreSQL and do not prove real lock contention,
foreign-key behavior, deadlock detection, or transaction isolation.

The same order covers the `phone_sessions` child table: a writer that touches
a `users`-FK child row without the parent account lock is reported, not
silently allowed. See STAGE5_PHONE_SESSIONS_LOCKING_FINDINGS.md.
"""
import ast
import datetime
import os
import re
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

from pydantic import SecretStr

import jcloud_push_b1
from test_device_account_lifecycle import backend


TOKEN_MUTATION = re.compile(
    r"\b(?:INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s+(?:public\.)?refresh_tokens\b",
    re.IGNORECASE,
)
DEVICE_MUTATION = re.compile(
    r"\b(?:INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s+(?:public\.)?devices\b",
    re.IGNORECASE,
)
PHONE_SESSION_MUTATION = re.compile(
    r"\b(?:INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s+(?:public\.)?phone_sessions\b",
    re.IGNORECASE,
)
LOCKED_WRITERS = {
    "refresh_access_token": "_lock_device_for_mutation",
    "create_device_session": "_lock_device_for_mutation",
    "revoke_device": "_lock_device_for_mutation",
    "reactivate_device": "_lock_device_for_mutation",
    "register_device": "_lock_registration_user",
    "delete_account": "_lock_account_for_deletion",
    "recovery_step_perform": "_lock_device_for_mutation",
    "revoke_devices_batch": "_lock_devices_for_mutation",
    "password_reset_confirm": "_lock_user_key_share",
    "phone_refresh": "_lock_user_key_share",
    "change_password": "_lock_user_key_share",
}
LOW_LEVEL_HELPERS = {"create_refresh_token", "_issue_rotated_refresh_token", "_revoke_family"}

# `phone_sessions` writers that are NOT registered on `LOCKED_WRITERS`, each
# with the reason it cannot join the parent-account lock order. Every entry is
# re-checked against the source by
# `test_phone_session_exemptions_are_still_structurally_safe`; an entry
# whose reason no longer holds fails the suite instead of quietly swallowing a
# writer.
#
# One write is invisible to every source check here: `_revoke_family` revokes
# whatever table it is handed, so its `phone_sessions` UPDATE exists only as
# the string `UPDATE {table}`. `phone_refresh` is the route that reaches it, so
# the lock order for that path is asserted directly on `phone_refresh`.
PHONE_SESSION_EXEMPTIONS = {
    "create_phone_refresh_token": "one INSERT in its own transaction: it holds no pre-existing child-row lock, and its only users-row lock is the FK trigger's own FOR KEY SHARE, taken inside that INSERT on a row the deletion cannot already be cascading through",
    "logout": "the UPDATE does not assign user_id, so no FK re-check runs and no users lock is requested, and the follow-on write targets revoked_tokens, which has no users FK",
    "logout_all": "same as logout: no re-activation and no user_id assignment in the UPDATE",
}


def function_sources(source):
    tree = ast.parse(source)
    lines = source.splitlines()
    return {
        node.name: ast.get_source_segment(source, node)
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and ast.get_source_segment(source, node)
    }


def unprotected_mutations(source):
    """Return writers outside the small audited helper/route allowlist."""
    failures = []
    for name, body in function_sources(source).items():
        token = TOKEN_MUTATION.search(body)
        device = DEVICE_MUTATION.search(body)
        phone = PHONE_SESSION_MUTATION.search(body)
        if not token and not device and not phone:
            continue
        if name in LOW_LEVEL_HELPERS or name.startswith("_lock_"):
            continue
        if phone and name in PHONE_SESSION_EXEMPTIONS:
            continue
        required = LOCKED_WRITERS.get(name)
        if required is None:
            failures.append(
                f"{name}: unregistered token/device/phone_sessions writer"
            )
            continue
        lock = body.find(required + "(")
        first_write = min(
            match.start() for match in (token, device, phone) if match
        )
        if lock < 0 or lock > first_write:
            failures.append(f"{name}: {required} does not precede mutation")
    return failures


class _Cursor:
    def __init__(self, log, session=None):
        self.log = log
        self.session = session or {
            "user_id": 7,
            "device_id": "laptop-1",
            "expires_at": datetime.datetime.utcnow() + datetime.timedelta(hours=1),
            "revoked": False,
            "family_id": "family-1",
        }
        self._one = None
        self._all = []
        self.rowcount = 1

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, query, params=None):
        sql = " ".join(query.split())
        self.log.append(sql)
        self._one = None
        self._all = []
        if "SELECT id, email, username FROM users" in sql:
            self._one = {"id": 7, "email": "owner@example.com", "username": "owner"}
        elif "SELECT device_id, status, device_type FROM devices" in sql:
            self._one = {
                "device_id": "laptop-1",
                "status": "active",
                "device_type": "laptop",
            }
        elif "SELECT rt.user_id, rt.device_id, rt.family_id" in sql:
            self._one = dict(self.session)
        elif "SELECT user_id FROM phone_sessions" in sql:
            self._one = {"user_id": 7}
        elif "SELECT user_id,expires_at,revoked,family_id FROM phone_sessions" in sql:
            self._one = dict(self.session)
        elif "SELECT user_id,device_id,expires_at,revoked,family_id FROM refresh_tokens" in sql:
            self._one = dict(self.session)
        elif "INSERT INTO refresh_tokens" in sql and "RETURNING id" in sql:
            self._one = {"id": 91}
        elif "SELECT device_id FROM devices" in sql:
            self._all = [{"device_id": "laptop-a"}, {"device_id": "laptop-b"}]

    def fetchone(self):
        return self._one

    def fetchall(self):
        return self._all


class _Reply:
    def __init__(self, status_code, body=None, headers=None):
        self.status_code = status_code
        self._body = body or {}
        self.headers = headers or {}
        self.text = str(self._body)

    def json(self):
        return self._body


class _Connection:
    def __init__(self, session=None):
        self.log = []
        self.session = session
        self.commits = 0
        self.rollbacks = 0

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def cursor(self):
        return _Cursor(self.log, self.session)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


class _DeletedAccountCursor(_Cursor):
    """The account row is gone, so the parent lock shares nothing."""

    def execute(self, query, params=None):
        sql = " ".join(query.split())
        if "FROM public.users" in sql:
            self.log.append(sql)
            self._one = None
            self._all = []
            return
        super().execute(query, params)


class _DeletedAccountConnection(_Connection):
    def cursor(self):
        return _DeletedAccountCursor(self.log)


class _PushApp:
    def __init__(self):
        self.routes = {}

    def post(self, path):
        def register(handler):
            self.routes[path] = handler
            return handler
        return register


class LockingContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = Path("online_backend.py").read_text(encoding="utf-8")
        cls.functions = function_sources(cls.source)

    def test_no_unregistered_or_inverted_token_device_writer(self):
        self.assertEqual(unprotected_mutations(self.source), [])

    def test_guard_detects_a_future_direct_writer(self):
        unsafe = self.source + '''\ndef future_unsafe_route(cursor):
    cursor.execute("UPDATE refresh_tokens SET revoked = TRUE")
'''
        self.assertIn(
            "future_unsafe_route: unregistered token/device/phone_sessions "
            "writer",
            unprotected_mutations(unsafe),
        )

    def test_guard_detects_a_future_direct_phone_session_writer(self):
        """STAGE5 phone_sessions §4: a new writer cannot silently skip the lock.

        The `phone_sessions` revocation in `phone_refresh` is the inverse of
        `_revoke_family`, which account deletion runs through its exclusive
        account lock. A future route that writes those rows directly, without
        the parent account lock, must be reported rather than allowed.
        """
        unsafe = self.source + '''
def future_unsafe_phone_route(cursor):
    cursor.execute("UPDATE phone_sessions SET revoked = TRUE WHERE id = %s")
'''
        self.assertIn(
            "future_unsafe_phone_route: unregistered token/device/phone_sessions "
            "writer",
            unprotected_mutations(unsafe),
        )

    def test_phone_refresh_locks_the_account_before_the_session_revocation(self):
        """STAGE5 phone_sessions §3: the rotation joins the shared lock order.

        `phone_refresh` revokes a `phone_sessions` row and replaces it -- the
        same child rows account deletion cascades through -- so its locked
        re-read (`FOR KEY SHARE` on `users`) must precede that revocation. The
        discovery read stays a plain SELECT, which only shares the deletion's
        lock instead of requesting an `UPDATE` lock.
        """
        route = self.functions["phone_refresh"]
        lock = route.index("_lock_user_key_share(")
        self.assertLess(
            route.index("WHERE token_hash=%s AND revoked=FALSE"),
            lock,
            "the discovery read stays a plain, unguarded SELECT",
        )
        self.assertLess(
            lock,
            route.index("UPDATE phone_sessions SET revoked=TRUE"),
            "the session revocation must not precede the account lock",
        )
        self.assertLess(
            lock,
            route.index("FOR UPDATE"),
            "the locked re-read follows the account lock",
        )

    def test_phone_session_exemptions_are_still_structurally_safe(self):
        """STAGE5 phone_sessions §4: every exemption keeps proving its reason.

        An exemption is a documented claim about the code, not a suppression:
        if a future edit breaks the fact that keeps a `phone_sessions` writer
        out of the parent-account lock order, this suite says so instead of
        quietly widening the hole.
        """
        for name, reason in PHONE_SESSION_EXEMPTIONS.items():
            body = self.functions[name]
            with self.subTest(handler=name):
                self.assertTrue(
                    reason.strip(),
                    "an exemption must state why it cannot take the lock",
                )
                self.assertIsNotNone(
                    PHONE_SESSION_MUTATION.search(body),
                    "only phone_sessions writers may be exempt",
                )
                # No exempt handler reads the parent account row, so none of
                # them can be waiting on the deletion's exclusive lock.
                self.assertNotIn("FROM users", body)
                # No exempt handler requests a stronger lock of its own.
                self.assertNotIn("FOR UPDATE", body)
                self.assertNotIn("FOR KEY SHARE", body)
        # Deletion is what these all argue against: the exclusive lock holder.
        deletion = self.functions["_lock_account_for_deletion"]
        self.assertRegex(deletion, r"FROM users[^\n]*FOR UPDATE")

    def test_phone_session_exemptions_write_no_other_users_child_row(self):
        """STAGE5 phone_sessions §4: the exemption is not a blanket pardon.

        A handler that also writes `refresh_tokens`, `devices`,
        `relay_sessions` or `recovery_attempts` cannot stay exempt: deleting
        the account holds the owner of those rows, and this handler would wait
        on it.
        """
        forbidden = re.compile(
            r"\b(?:INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s+"
            r"(?:public\.)?(?:refresh_tokens|devices|relay_sessions|recovery_attempts)\b",
            re.IGNORECASE,
        )
        for name in PHONE_SESSION_EXEMPTIONS:
            with self.subTest(handler=name):
                self.assertIsNone(
                    forbidden.search(self.functions[name]),
                    "%s writes another users-FK child row and must join the "
                    "parent-account lock order" % name,
                )

    def test_device_lock_is_user_first(self):
        body = self.functions["_lock_device_for_mutation"]
        self.assertLess(body.index("_lock_user_key_share("), body.index("FOR UPDATE"))
        self.assertIn("WHERE device_id = %s AND user_id = %s", body)

    def test_registration_advisory_then_user_then_upsert(self):
        helper = self.functions["_lock_registration_user"]
        self.assertLess(helper.index("pg_advisory_xact_lock"), helper.index("_lock_user_key_share("))
        route = self.functions["register_device"]
        self.assertLess(route.index("_lock_registration_user("), route.index("INSERT INTO devices"))
        self.assertNotIn("FOR UPDATE", route.split("INSERT INTO devices", 1)[0])

    def test_deletion_locks_user_then_sorted_devices(self):
        body = self.functions["_lock_account_for_deletion"]
        self.assertLess(body.index("FROM users"), body.index("FROM devices"))
        self.assertRegex(body, r"ORDER BY device_id\s+FOR UPDATE")
        self.assertLess(body.index("FOR UPDATE"), body.index("ORDER BY device_id"))

    def test_batch_revocation_locks_user_then_devices_in_device_id_order(self):
        """S4-6: the batch route takes the same locks, in the same order.

        The batch writer is registered with its own helper because it
        locks SEVERAL device rows, not one: the parent account first,
        then every named device sorted by device_id, so two concurrent
        batches for the same account can never deadlock against each
        other. The lock must still precede the first write.
        """
        helper = self.functions["_lock_devices_for_mutation"]
        self.assertLess(
            helper.index("_lock_user_key_share("), helper.index("FOR UPDATE")
        )
        # The device rows are taken in a deterministic order, and the parent
        # account is locked before the first of them.
        self.assertRegex(helper, r"ORDER BY device_id\s+FOR UPDATE")
        self.assertLess(
            helper.index("ORDER BY device_id"), helper.index("FOR UPDATE")
        )
        self.assertIn("WHERE user_id = %s AND device_id = ANY(%s)", helper)

        route = self.functions["revoke_devices_batch"]
        lock = route.index("_lock_devices_for_mutation(")
        self.assertLess(
            lock,
            route.index("UPDATE devices SET status='revoked'"),
        )
        self.assertLess(
            route.index("UPDATE refresh_tokens SET revoked=TRUE"),
            route.index("UPDATE relay_sessions"),
        )

    def test_refresh_locks_before_locked_reread_and_rotation(self):
        body = self.functions["refresh_access_token"]
        lock = body.index("_lock_device_for_mutation(")
        reread = body.index("FROM refresh_tokens WHERE token_hash=%s FOR UPDATE")
        rotation = body.index("_issue_rotated_refresh_token(")
        self.assertLess(lock, reread)
        self.assertLess(reread, rotation)
        self.assertIn("conn.rollback()", body)

    def test_phone_refresh_locks_user_before_phone_session(self):
        body = self.functions["phone_refresh"]
        lock = body.index("_lock_user_key_share(")
        locked_session = body.index("FROM phone_sessions")
        locked_session = body.index("FOR UPDATE", locked_session)
        self.assertLess(lock, locked_session)

    def test_password_reset_locks_account_before_child_rows(self):
        """Stage 5 §11: the reset joins the shared lock order, not a new one.

        The reset writes the account password and expires the very child
        rows account deletion cascades through (refresh_tokens,
        phone_sessions, jcloud_password_reset.codes), so its parent
        lock must precede every one of those reads and writes: a
        deletion holding those children cannot otherwise interleave
        with a reset that writes them unlocked.

        A 401 from the lock is the correct answer for an account that
        went away while the code was still live, which is why the
        helper raises it rather than returning None.
        """
        route = self.functions["password_reset_confirm"]
        lock = route.index("_lock_user_key_share(")

        # The lock is a shared key lock on the parent account, and it
        # is taken by the same helper the other writers use - so this
        # route cannot drift into a second, different order.
        helper = self.functions["_lock_user_key_share"]
        self.assertIn("FOR KEY SHARE", helper)
        self.assertIn("FROM users", helper)
        self.assertIn("WHERE id = %s", helper)
        self.assertIn("status_code=401", helper)

        # The e-m ail lookup legitimately precedes the lock (it is what
        # finds the account); every read and write after it does not.
        for write in (
            "SELECT id, code_hash, attempts, expires_at",
            "FROM jcloud_password_reset.codes",
            "UPDATE jcloud_password_reset.codes",
            "DELETE FROM jcloud_password_reset.codes",
            "UPDATE users",
            "UPDATE refresh_tokens",
            "UPDATE phone_sessions",
            "DELETE FROM revoked_tokens",
        ):
            self.assertLess(lock, route.index(write), write)

    def test_reset_in_app_proof_locks_account_before_phone_child_rows(self):
        """STAGE6 A': the optional proof joins the shared lock order.

        The reset request may now read the phone proof B1 authenticates
        with, so it takes the same parent lock before the same child
        lock - a proof-checking reset cannot interleave with account
        deletion a new way - and the proof check stays before any
        jcloud_password_reset.codes write, exactly the way
        password_reset_confirm's lock does.
        """
        proof = self.functions["_reset_phone_proof_confirms"]
        self.assertIn("FOR KEY SHARE", proof)
        self.assertLess(
            proof.index("FOR KEY SHARE"),
            proof.index("FOR UPDATE"),
            "the parent lock must precede the phone_sessions lock",
        )
        self.assertLess(
            proof.index("FROM users"),
            proof.index("FROM public.phone_sessions"),
            "the parent account is locked before the child session",
        )
        route = self.functions["password_reset_request"]
        self.assertLess(
            route.index("_reset_phone_proof_confirms("),
            route.index("INSERT INTO jcloud_password_reset.codes"),
            "the proof check must not follow the code insert",
        )
        self.assertLess(
            route.index("_reset_phone_proof_confirms("),
            route.index("DELETE FROM jcloud_password_reset.codes"),
            "the proof check must not follow the code supersede",
        )

    def test_push_phone_proof_locks_user_before_phone_session(self):
        source = Path("jcloud_push_b1.py").read_text(encoding="utf-8")
        body = function_sources(source)["phone"]
        self.assertLess(body.index("FROM public.users"), body.index("FROM public.phone_sessions"))
        self.assertIn("FOR KEY SHARE", body)

    def test_push_rejects_a_deleted_account_before_child_rows(self):
        """A gone account is refused at the user lock, before any child lock.

        The parent lock is only useful if the transaction stops there: a request
        for a deleted account must not take the phone-session row lock or the
        account-wide advisory lock, because those are exactly the waits a
        deletion cascade is holding.
        """
        app = _PushApp()
        connection = _DeletedAccountConnection()
        jcloud_push_b1.install_push_b1(app, lambda: None, lambda: connection)
        handler = app.routes["/api/v1/notifications/b1/status"]
        proof = jcloud_push_b1.PhoneProof(
            refresh_token=SecretStr("t" * 42),
            registration_id="r" * 43,
            guard=SecretStr("g" * 43),
        )
        with self.assertRaises(backend.HTTPException) as raised:
            handler(proof, {"user_id": 7})
        self.assertEqual(raised.exception.status_code, 401)
        log = connection.log
        self.assertIn("SELECT 1 FROM public.users", log[2])
        self.assertFalse(any("phone_sessions" in sql for sql in log))
        self.assertFalse(any("pg_advisory_xact_lock" in sql for sql in log))
        self.assertFalse(any("INSERT INTO public.jcloud_push" in sql for sql in log))

    def test_device_session_revoke_and_insert_have_one_commit(self):
        connection = _Connection()
        with mock.patch.object(backend, "get_db", return_value=connection):
            result = backend.create_device_session(
                types.SimpleNamespace(device_id="laptop-1"), {"user_id": 7}
            )
        self.assertIn("refresh_token", result)
        self.assertEqual(connection.commits, 1)
        self.assertEqual(connection.rollbacks, 0)
        statements = connection.log
        self.assertLess(
            next(i for i, sql in enumerate(statements) if "FOR KEY SHARE" in sql),
            next(i for i, sql in enumerate(statements) if "FROM devices" in sql and "FOR UPDATE" in sql),
        )
        self.assertLess(
            next(i for i, sql in enumerate(statements) if "UPDATE refresh_tokens" in sql),
            next(i for i, sql in enumerate(statements) if "INSERT INTO refresh_tokens" in sql),
        )
        self.assertIn("RETURNING id", statements[-1])

    def test_device_session_failure_rolls_back_without_success(self):
        connection = _Connection()
        with mock.patch.object(backend, "get_db", return_value=connection), mock.patch.object(
            backend, "create_refresh_token", side_effect=TimeoutError("lock timeout")
        ), self.assertRaises(backend.HTTPException) as raised:
            backend.create_device_session(
                types.SimpleNamespace(device_id="laptop-1"), {"user_id": 7}
            )
        self.assertEqual(raised.exception.status_code, 503)
        self.assertEqual(connection.commits, 0)
        self.assertEqual(connection.rollbacks, 1)

    def test_refresh_executes_locked_reread_and_single_rotation_commit(self):
        rate_connection = _Connection()
        connection = _Connection()
        with mock.patch.object(
            backend, "get_db", side_effect=[rate_connection, connection]
        ), mock.patch.object(backend, "_check_and_record"), mock.patch.object(
            backend, "_client_ip", return_value="127.0.0.1"
        ), mock.patch.object(backend, "create_jwt", return_value="access"), mock.patch.object(
            backend, "_issue_rotated_refresh_token", return_value="replacement"
        ):
            result = backend.refresh_access_token(
                types.SimpleNamespace(refresh_token="presented"),
                types.SimpleNamespace(),
            )
        self.assertEqual(result["refresh_token"], "replacement")
        self.assertEqual(connection.commits, 1)
        self.assertEqual(connection.rollbacks, 0)
        lock_index = next(i for i, sql in enumerate(connection.log) if "FROM devices" in sql and "FOR UPDATE" in sql)
        reread_index = next(i for i, sql in enumerate(connection.log) if "FROM refresh_tokens WHERE token_hash=%s FOR UPDATE" in sql)
        self.assertLess(lock_index, reread_index)

    def test_refresh_rotation_failure_is_not_reported_as_success(self):
        connection = _Connection()
        with mock.patch.object(
            backend, "get_db", side_effect=[_Connection(), connection]
        ), mock.patch.object(backend, "_check_and_record"), mock.patch.object(
            backend, "_client_ip", return_value="127.0.0.1"
        ), mock.patch.object(
            backend, "_issue_rotated_refresh_token", side_effect=RuntimeError("deadlock")
        ), self.assertRaises(backend.HTTPException) as raised:
            backend.refresh_access_token(
                types.SimpleNamespace(refresh_token="presented"),
                types.SimpleNamespace(),
            )
        self.assertEqual(raised.exception.status_code, 503)
        self.assertEqual(connection.commits, 0)
        self.assertEqual(connection.rollbacks, 1)

    def test_phone_refresh_rotation_preserves_response_and_lock_order(self):
        connection = _Connection()
        with mock.patch.object(
            backend, "get_db", side_effect=[_Connection(), connection]
        ), mock.patch.object(backend, "_check_and_record"), mock.patch.object(
            backend, "_client_ip", return_value="127.0.0.1"
        ), mock.patch.object(backend, "create_jwt", return_value="access"), mock.patch.object(
            backend, "_issue_rotated_refresh_token", return_value="phone-replacement"
        ):
            result = backend.phone_refresh(
                types.SimpleNamespace(refresh_token="phone-presented"),
                types.SimpleNamespace(),
            )
        self.assertEqual(result["refresh_token"], "phone-replacement")
        self.assertEqual(connection.commits, 1)
        user_lock = next(i for i, sql in enumerate(connection.log) if "FOR KEY SHARE" in sql)
        session_lock = next(i for i, sql in enumerate(connection.log) if "FROM phone_sessions" in sql and "FOR UPDATE" in sql)
        self.assertLess(user_lock, session_lock)

    def test_phone_refresh_reuse_still_revokes_only_its_family(self):
        session = {
            "user_id": 7,
            "device_id": "laptop-1",
            "expires_at": datetime.datetime.utcnow() + datetime.timedelta(hours=1),
            "revoked": True,
            "family_id": "phone-family",
        }
        connection = _Connection(session)
        with mock.patch.object(
            backend, "get_db", side_effect=[_Connection(), connection]
        ), mock.patch.object(backend, "_check_and_record"), mock.patch.object(
            backend, "_client_ip", return_value="127.0.0.1"
        ), mock.patch.object(backend, "_revoke_family", return_value=2) as revoke, self.assertRaises(
            backend.HTTPException
        ) as raised:
            backend.phone_refresh(
                types.SimpleNamespace(refresh_token="spent"),
                types.SimpleNamespace(),
            )
        self.assertEqual(raised.exception.status_code, 401)
        revoke.assert_called_once_with(mock.ANY, "phone_sessions", 7, "phone-family")
        self.assertEqual(connection.commits, 1)
        self.assertFalse(any("UPDATE refresh_tokens" in sql for sql in connection.log))



class LaptopRefreshContractTests(unittest.TestCase):
    """Package E: the laptop half of refresh rotation, against a fake backend.

    E-4 Option B keeps fail-closed reuse detection and adds no replay cache, so
    the contract is: one HTTP attempt per call, the rotated token replaces the
    spent one, a transient failure keeps the unspent token for a later attempt,
    and a lost success response ends in a reuse refusal that deletes the token
    instead of retrying it.
    """

    @classmethod
    def setUpClass(cls):
        if not os.environ.get("JCLOUD_TEST_DATA_DIR"):
            cls._data_dir = tempfile.mkdtemp(prefix="jcloud_refresh_contract_")
            os.environ["JCLOUD_TEST_DATA_DIR"] = cls._data_dir
            os.environ["MY_CLOUD_USER_DATA_DIR"] = cls._data_dir
            os.environ["USER_DATA_DIR"] = cls._data_dir
            os.environ["DATABASE_URL"] = (
                "sqlite:///" + (Path(cls._data_dir) / "refresh_contract.db").as_posix()
            )
        import server

        cls.server = server

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.token_file = Path(self.tmp.name) / "online_refresh.token"
        self.token_file.write_text("rt-1", encoding="utf-8")
        self.patches = [
            mock.patch.object(self.server, "REFRESH_TOKEN_FILE", str(self.token_file)),
            mock.patch.object(self.server, "save_online_refresh_token", return_value=True),
            mock.patch.object(self.server, "save_online_user_token"),
        ]
        for patch in self.patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.server._online_refresh_token = "rt-1"
        self.server._online_user_token = "at-0"
        self.server._last_refresh_failure = None

    def tearDown(self):
        self.server._online_refresh_token = None
        self.server._online_user_token = None
        self.server._last_refresh_failure = None

    def _rotating_reply(self):
        return _Reply(200, {"token": "at-1", "refresh_token": "rt-2"})

    def test_concurrent_refresh_rotates_once_and_shares_the_new_token(self):
        posted = threading.Event()
        release = threading.Event()
        calls = []

        def fake_post(url, **kwargs):
            calls.append(kwargs["json"]["refresh_token"])
            posted.set()
            self.assertTrue(release.wait(10), "the fake backend was never released")
            return self._rotating_reply()

        results = {}

        def refresh(name):
            results[name] = self.server.refresh_online_access_token()

        with mock.patch.object(self.server.requests, "post", side_effect=fake_post):
            first = threading.Thread(target=refresh, args=("first",))
            first.start()
            self.assertTrue(posted.wait(10), "the first refresh never reached the backend")
            second = threading.Thread(target=refresh, args=("second",))
            second.start()
            release.set()
            first.join(10)
            second.join(10)

        self.assertEqual(calls, ["rt-1"])
        self.assertEqual(results, {"first": True, "second": True})
        self.assertEqual(self.server._online_refresh_token, "rt-2")
        self.assertEqual(self.server._online_user_token, "at-1")
        self.server.save_online_refresh_token.assert_called_once_with("rt-2")

    def test_transient_failure_keeps_the_unspent_token_for_a_later_attempt(self):
        replies = [
            self.server.requests.ConnectionError("connection reset"),
            self._rotating_reply(),
        ]
        with mock.patch.object(self.server.requests, "post", side_effect=replies) as post:
            self.assertFalse(self.server.refresh_online_access_token())
            self.assertEqual(self.server._online_refresh_token, "rt-1")
            self.assertEqual(self.server._last_refresh_failure, (0, 0))
            self.assertTrue(self.token_file.exists())

            self.assertTrue(self.server.refresh_online_access_token())

        self.assertEqual(post.call_count, 2)
        self.assertEqual(self.server._online_refresh_token, "rt-2")

    def test_lost_success_response_ends_in_reuse_refusal_and_no_retry(self):
        """The accepted E-4 outcome, stated as a test rather than a hope.

        The backend rotates and revokes the presented row, then the 200 is lost.
        The laptop still holds the now-spent token. Retrying it is refused as
        reuse, the family is revoked and the laptop deletes the token. Nothing
        replays the rotation outcome and no call issues a second request.
        """
        attempts = []

        def fake_post(url, **kwargs):
            attempts.append(kwargs["json"]["refresh_token"])
            if len(attempts) == 1:
                # Server-side rotation happened; the response never arrived.
                raise self.server.requests.ConnectionError("response lost")
            return _Reply(401, {"detail": "refresh token reuse detected"})

        with mock.patch.object(self.server.requests, "post", side_effect=fake_post):
            self.assertFalse(self.server.refresh_online_access_token())
            self.assertEqual(self.server._online_refresh_token, "rt-1")
            self.assertTrue(self.token_file.exists())

            self.assertFalse(self.server.refresh_online_access_token())

        self.assertEqual(attempts, ["rt-1", "rt-1"])
        self.assertIsNone(self.server._online_refresh_token)
        self.assertEqual(self.server._last_refresh_failure[0], 401)
        self.assertFalse(self.token_file.exists())
        self.server.save_online_refresh_token.assert_not_called()

    def test_one_refresh_attempt_per_call(self):
        body = function_sources(
            Path("server.py").read_text(encoding="utf-8")
        )["_refresh_online_access_token_locked"]
        self.assertEqual(body.count("requests.post("), 1)
        self.assertNotIn("while ", body)


if __name__ == "__main__":
    unittest.main()
