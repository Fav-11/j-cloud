"""Contract test: change-password for signed-in users (Option D, STAGE6 §2).

Pins the behaviour the approved design relies on, so a future "drop the
current-password check" or "revoke everything including the caller" patch
fails here first. No database, no network, no FastAPI startup: the DB is
scripted with the same faked harness test_password_reset.py uses, and the
endpoint is called directly with an explicit `user` payload, the way the
other suites do.

Cases:

* a too-short or too-long new password is rejected before any DB access,
* a wrong current password answers 401 and never reaches `UPDATE users`,
* a Google-only (password-less) account gets the same 401 as a wrong
  password, so the two cannot be told apart,
* a deleted account answers 401 at the parent lock, before any write,
* success writes an Argon2 hash through the conditional update (a parallel
  change gets 409 and revokes nothing),
* on success every other live refresh/phone session is revoked while the
  caller's own `keep_refresh_token` session stays alive; without a keep
  token everything is revoked (fail-safe default),
* the account-scope limiter fires before the password is even checked, and
  a successful change clears it exactly like a successful login.

Run with:

    venv\\Scripts\\python.exe -m unittest test_change_password -v
"""

import datetime
import unittest
from unittest import mock

from pydantic import SecretStr

from test_password_reset import (  # reuses the faked-DB harness
    _FakeConnection,
    _FakeDB,
    _find,
    _fake_request,
    _limiter_rows,
    backend,
)

USER = {"user_id": 7, "email": "user@example.com", "username": "user"}
OLD_PASSWORD = "old-password-1"
NEW_PASSWORD = "new-password-2"
KEEP_TOKEN = "k" * 64


class ChangePasswordTests(unittest.TestCase):
    def _body(self, **overrides):
        fields = {
            "current_password": OLD_PASSWORD,
            "new_password": NEW_PASSWORD,
            "keep_refresh_token": SecretStr(KEEP_TOKEN),
        }
        fields.update(overrides)
        return backend.ChangePasswordRequest(**fields)

    def _run(self, main_rows, body=None, limiter_rows=None, user=USER):
        limiter = _FakeConnection(
            limiter_rows if limiter_rows is not None else _limiter_rows(1)
        )
        main = _FakeConnection(list(main_rows))
        fake_db = _FakeDB(limiter, main)

        with mock.patch.object(backend, "get_db", new=fake_db):
            try:
                result = backend.change_password(
                    body or self._body(),
                    request=_fake_request(),
                    user=user,
                )
            except backend.HTTPException as exc:
                return exc, fake_db

        return result, fake_db

    def _lock_row(self):
        return {"id": 7, "email": "user@example.com", "username": "user"}

    def _hash_row(self, password=OLD_PASSWORD):
        return {"password_hash": backend.hash_password_argon2(password)}

    # -----------------------------------------------------
    # Pre-DB validation
    # -----------------------------------------------------

    def test_short_new_password_is_rejected_before_any_db_access(self):
        fake_db = _FakeDB()

        with mock.patch.object(backend, "get_db", new=fake_db):
            with self.assertRaises(backend.HTTPException) as caught:
                backend.change_password(
                    self._body(new_password="short"),
                    request=_fake_request(),
                    user=USER,
                )

        self.assertEqual(caught.exception.status_code, 400)
        self.assertEqual(fake_db.handed_out, [])

    def test_too_long_new_password_is_rejected_before_any_db_access(self):
        fake_db = _FakeDB()

        with mock.patch.object(backend, "get_db", new=fake_db):
            with self.assertRaises(backend.HTTPException) as caught:
                backend.change_password(
                    self._body(
                        new_password="x" * (backend.MAX_PASSWORD_LENGTH + 1)
                    ),
                    request=_fake_request(),
                    user=USER,
                )

        self.assertEqual(caught.exception.status_code, 400)
        self.assertEqual(fake_db.handed_out, [])

    # -----------------------------------------------------
    # Current-password check
    # -----------------------------------------------------

    def test_wrong_current_password_answers_401_and_writes_nothing(self):
        error, fake_db = self._run(
            [self._lock_row(), self._hash_row()],
            body=self._body(current_password="not-the-password"),
        )
        main = fake_db.handed_out[1]

        self.assertEqual(error.status_code, 401)
        self.assertIsNone(_find(main, "UPDATE users")[0])
        self.assertIsNone(_find(main, "UPDATE refresh_tokens")[0])
        self.assertIsNone(_find(main, "UPDATE phone_sessions")[0])

    def test_google_only_account_gets_the_same_401_as_a_wrong_password(self):
        error, fake_db = self._run(
            [self._lock_row(), {"password_hash": "!google-only"}]
        )
        main = fake_db.handed_out[1]

        self.assertEqual(error.status_code, 401)
        self.assertIsNone(_find(main, "UPDATE users")[0])

    def test_deleted_account_answers_401_at_the_parent_lock(self):
        error, fake_db = self._run([None])
        main = fake_db.handed_out[1]

        self.assertEqual(error.status_code, 401)
        self.assertIsNone(_find(main, "UPDATE users")[0])
        self.assertIsNone(_find(main, "UPDATE refresh_tokens")[0])

    # -----------------------------------------------------
    # Success path
    # -----------------------------------------------------

    def test_success_writes_argon2_and_revokes_every_session_but_the_keep_token(self):
        old_hash = backend.hash_password_argon2(OLD_PASSWORD)
        # Queued fetchone results, in execute order: parent lock, hash
        # read, the conditional UPDATE (rowcount 1), the two revocations,
        # the account-limiter clear.
        rows = [self._lock_row(), {"password_hash": old_hash}, {"id": 7}]
        result, fake_db = self._run(rows)
        main = fake_db.handed_out[1]

        self.assertEqual(result["ok"], True)
        self.assertTrue(main.committed)

        update_sql, update_params = _find(main, "UPDATE users")
        self.assertIsNotNone(update_sql)
        self.assertIn("password_hash = %s", update_sql)
        self.assertIn("WHERE id = %s AND password_hash = %s", update_sql)
        self.assertTrue(
            backend.verify_password(NEW_PASSWORD, update_params[0]),
            "the stored hash is the NEW password, argon2-hashed",
        )
        self.assertEqual(update_params[1], 7)
        self.assertEqual(update_params[2], old_hash)

        keep_hash = backend.hash_refresh_token(KEEP_TOKEN)
        for table in ("refresh_tokens", "phone_sessions"):
            sql, params = _find(main, f"UPDATE {table}")
            self.assertIsNotNone(sql)
            self.assertIn("revoked = TRUE", sql)
            self.assertIn("token_hash <> %s", sql)
            self.assertEqual(params, (7, keep_hash))

        # A successful change clears the account limiter, like a login.
        clear_sql, clear_params = _find(main, "DELETE FROM rate_limit_events")
        self.assertIsNotNone(clear_sql)
        self.assertEqual(clear_params[0], "account")

    def test_success_without_a_keep_token_revokes_every_session(self):
        rows = [self._lock_row(), self._hash_row(), {"id": 7}]
        result, fake_db = self._run(rows, body=self._body(keep_refresh_token=None))
        main = fake_db.handed_out[1]

        self.assertEqual(result["ok"], True)
        for table in ("refresh_tokens", "phone_sessions"):
            sql, params = _find(main, f"UPDATE {table}")
            self.assertIsNotNone(sql)
            self.assertNotIn("<>", sql)
            self.assertEqual(params, (7,))

    def test_parallel_change_gets_409_and_revokes_nothing(self):
        # The conditional UPDATE finds no queued row, so rowcount is 0:
        # the password moved between the read and the write.
        error, fake_db = self._run([self._lock_row(), self._hash_row()])
        main = fake_db.handed_out[1]

        self.assertEqual(error.status_code, 409)
        self.assertIsNone(_find(main, "UPDATE refresh_tokens")[0])
        self.assertIsNone(_find(main, "UPDATE phone_sessions")[0])

    # -----------------------------------------------------
    # Limiter
    # -----------------------------------------------------

    def test_locked_account_limiter_fires_before_the_password_is_checked(self):
        locked_until = datetime.datetime.utcnow() + datetime.timedelta(
            minutes=5
        )
        limiter_rows = [
            {"failure_count": 9, "locked_until": locked_until}
            for _ in range(1)
        ]

        error, fake_db = self._run(
            [self._lock_row(), self._hash_row()],
            limiter_rows=limiter_rows,
        )

        self.assertEqual(error.status_code, 429)
        self.assertEqual(
            len(fake_db.handed_out), 1, "the main connection is never opened"
        )


if __name__ == "__main__":
    unittest.main()
