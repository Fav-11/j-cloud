"""Local state-machine tests for the account-side recovery service.

These tests use a bounded in-memory fake database and call the FastAPI
handler functions directly. They prove local transitions, idempotency,
exact-id revocation, and error mapping. They do NOT prove PostgreSQL
locking, isolation, RLS, or real contention.

Run with:
    venv\\Scripts\\python.exe -m unittest test_recovery_state_machine -v
"""

import datetime
import hashlib
import os
import sys
import types
import unittest
import uuid
from unittest import mock

os.environ.setdefault("JWT_SECRET", "test-only-secret")
os.environ.setdefault("PAYSTACK_SECRET_KEY", "test-only-paystack")
os.environ.setdefault("DATABASE_URL", "postgresql://test:test@127.0.0.1:5432/test")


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

USER = {"user_id": 7, "email": "owner@example.com", "username": "owner"}


def _now():
    return datetime.datetime.now(datetime.timezone.utc)


def _aware(value):
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=datetime.timezone.utc)
    return value


class _FakeRecoveryDb:
    def __init__(self):
        self.attempts = {}
        self.steps = {}
        self.keys = {}
        self.tickets = {}
        self.devices = {
            "laptop-1": {"device_id": "laptop-1", "status": "active", "user_id": USER["user_id"]}
        }
        self.tokens = {}
        self.next_token_id = 100
        self.committed = 0
        self.rolled_back = 0

    def db(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        return _FakeCursor(self)

    def commit(self):
        self.committed += 1

    def rollback(self):
        self.rolled_back += 1

    # -- helpers -------------------------------------------------
    def add_token(self, revoked=False, token_hash=None):
        token_id = self.next_token_id
        self.next_token_id += 1
        self.tokens[token_id] = {
            "id": token_id,
            "user_id": USER["user_id"],
            "device_id": "laptop-1",
            "token_hash": token_hash or ("hash-" + str(token_id)),
            "revoked": revoked,
            "expires_at": _now() + datetime.timedelta(days=90),
            "family_id": None,
        }
        return token_id

    def pending_attempt(self):
        return next(a for a in self.attempts.values() if a["state"] == "pending")


class _FakeCursor:
    def __init__(self, fake):
        self.fake = fake
        self._one = None
        self._all = []
        self.rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, query, params=None):
        sql = " ".join(query.split())
        self._one = None
        self._all = []
        self.rowcount = 0
        fake = self.fake
        params = () if params is None else params

        if (sql.startswith("SET LOCAL lock_timeout")
                or sql.startswith("SET TRANSACTION")
                or sql.startswith("SELECT set_config('lock_timeout'")):
            return
        if "SELECT id, email, username FROM users" in sql:
            self._one = {"id": USER["user_id"], "email": USER["email"], "username": USER["username"]}
            return
        if "SELECT device_id, status, device_type FROM devices" in sql:
            row = fake.devices.get(params[0])
            if row and row["user_id"] == params[1]:
                picked = dict(row)
                picked.setdefault("device_type", "laptop")
                self._one = picked
            return
        if "FROM jcloud_recovery.attempts" in sql and "pairing_session_id = %s" in sql:
            for attempt in fake.attempts.values():
                if (attempt["laptop_device_id"] == params[0]
                        and attempt["pairing_session_id"] == params[1]):
                    self._one = attempt
            return
        if "FROM jcloud_recovery.attempts" in sql and "state = 'pending'" in sql and "SELECT id" in sql:
            for attempt in fake.attempts.values():
                if attempt["laptop_device_id"] == params[0] and attempt["state"] == "pending":
                    self._one = {
                        "id": attempt["id"],
                        "expires_at": attempt["expires_at"],
                    }
            return
        if "FROM jcloud_recovery.attempts" in sql and "WHERE id = %s AND user_id = %s" in sql:
            attempt = fake.attempts.get(str(params[0]))
            if attempt and attempt["user_id"] == params[1]:
                self._one = attempt
            return
        if sql.startswith("INSERT INTO jcloud_recovery.attempts"):
            (attempt_id, user_id, laptop, phone, secret_hash, pair,
             ttl, work_hash, work_exp) = params
            fake.attempts[attempt_id] = {
                "id": attempt_id,
                "user_id": user_id,
                "laptop_device_id": laptop,
                "phone_device_id": phone,
                "phone_secret_hash": secret_hash,
                "verifier_version": 1,
                "pairing_session_id": pair,
                "created_at": _now(),
                "expires_at": _now() + ttl,
                "state": "pending",
                "ended_at": None,
                "ended_by": None,
                "version": 1,
                "initial_work_token_hash": work_hash,
                "initial_work_expires_at": _aware(work_exp),
            }
            return
        if sql.startswith("UPDATE jcloud_recovery.attempts SET state"):
            attempt = fake.attempts.get(str(params[2]))
            if attempt:
                attempt.update(state=params[0], ended_by=params[1], ended_at=_now())
                attempt["version"] += 1
                self.rowcount = 1
            return
        if sql.startswith("DELETE FROM jcloud_recovery.attempts WHERE id"):
            if fake.attempts.pop(str(params[0]), None) is not None:
                self.rowcount = 1
                fake.steps = {k: v for k, v in fake.steps.items() if k[0] != str(params[0])}
                fake.keys = {k: v for k, v in fake.keys.items() if k[0] != str(params[0])}
                fake.tickets = {k: v for k, v in fake.tickets.items() if v["attempt_id"] != str(params[0])}
            return
        if sql.startswith("SELECT id, state, expires_at FROM jcloud_recovery.attempts"):
            matches = [
                a for a in fake.attempts.values()
                if a["user_id"] == params[0] and a["phone_device_id"] == params[1]
                and a["state"] == "pending"
            ]
            matches.sort(key=lambda a: a["created_at"], reverse=True)
            self._one = matches[0] if matches else None
            return
        if "FROM jcloud_recovery.resume_tickets" in sql and "ended_at IS NULL" in sql and "SELECT id" in sql:
            for ticket in fake.tickets.values():
                if ticket["attempt_id"] == str(params[0]) and ticket["ended_at"] is None:
                    self._one = {
                        "id": ticket["id"],
                        "claimed_at": ticket["claimed_at"],
                        "expires_at": ticket["expires_at"],
                        "work_expires_at": ticket["work_expires_at"],
                    }
            return
        if sql.startswith("UPDATE jcloud_recovery.resume_tickets SET ended_at"):
            ticket = fake.tickets.get(str(params[0]))
            if ticket and ticket["ended_at"] is None:
                ticket["ended_at"] = _now()
                self.rowcount = 1
            return
        if sql.startswith("INSERT INTO jcloud_recovery.resume_tickets"):
            ticket_id, attempt_id, ticket_hash, expires_at = params
            fake.tickets[ticket_id] = {
                "id": ticket_id,
                "attempt_id": str(attempt_id),
                "ticket_hash": ticket_hash,
                "issued_at": _now(),
                "expires_at": _aware(expires_at),
                "claimed_at": None,
                "claimed_by_device_id": None,
                "work_token_hash": None,
                "work_expires_at": None,
                "ended_at": None,
            }
            return
        if "FROM jcloud_recovery.resume_tickets" in sql and "ticket_hash = %s" in sql:
            for ticket in fake.tickets.values():
                if ticket["attempt_id"] == str(params[0]) and ticket["ticket_hash"] == params[1]:
                    self._one = ticket
            return
        if "FROM jcloud_recovery.resume_tickets" in sql and "work_token_hash = %s" in sql:
            for ticket in fake.tickets.values():
                if (ticket["attempt_id"] == str(params[0])
                        and ticket["work_token_hash"] == params[1]
                        and ticket["ended_at"] is None
                        and ticket["work_expires_at"] is not None
                        and ticket["work_expires_at"] > _now()):
                    self._one = {"id": ticket["id"]}
            return
        if sql.startswith("UPDATE jcloud_recovery.resume_tickets SET claimed_at"):
            ticket = fake.tickets.get(str(params[3]))
            if ticket and ticket["claimed_at"] is None and ticket["ended_at"] is None:
                ticket["claimed_at"] = _now()
                ticket["claimed_by_device_id"] = params[0]
                ticket["work_token_hash"] = params[1]
                ticket["work_expires_at"] = _aware(params[2])
                self.rowcount = 1
            return
        if sql.startswith("SELECT step, state, generation") and "FROM jcloud_recovery.attempt_steps" in sql:
            self._all = [
                row for (attempt_id, _step), row in fake.steps.items()
                if attempt_id == str(params[0])
            ]
            self._all.sort(key=lambda row: row["step"])
            return
        if sql.startswith("SELECT outcome FROM jcloud_recovery.step_keys"):
            outcome = fake.keys.get((str(params[0]), params[1], str(params[2])))
            self._one = {"outcome": outcome} if outcome is not None else None
            return
        if "FROM jcloud_recovery.attempt_steps" in sql and "step = %s" in sql and "SELECT *" in sql:
            self._one = fake.steps.get((str(params[0]), params[1]))
            return
        if sql.startswith("UPDATE jcloud_recovery.attempt_steps SET state = 'intent'"):
            generation, key, evidence_json, attempt_id, step = params
            row = fake.steps[(str(attempt_id), step)]
            row.update(
                state="intent",
                generation=generation,
                current_key=key,
                intent_at=_now(),
                completed_at=None,
                evidence=__import__("json").loads(evidence_json),
            )
            return
        if sql.startswith("INSERT INTO jcloud_recovery.attempt_steps"):
            attempt_id, step, key, evidence_json = params
            fake.steps[(str(attempt_id), step)] = {
                "step": step,
                "state": "intent",
                "generation": 0,
                "current_key": key,
                "intent_at": _now(),
                "completed_at": None,
                "evidence": __import__("json").loads(evidence_json),
            }
            return
        if sql.startswith("INSERT INTO jcloud_recovery.step_keys"):
            attempt_id, step, key, outcome_json = params
            fake.keys[(str(attempt_id), step, str(key))] = __import__("json").loads(outcome_json)
            return
        if sql.startswith("UPDATE jcloud_recovery.attempt_steps SET evidence"):
            evidence_json, attempt_id, step = params
            row = fake.steps[(str(attempt_id), step)]
            row["evidence"] = __import__("json").loads(evidence_json)
            return
        if sql.startswith("UPDATE jcloud_recovery.attempt_steps SET state = 'completed'"):
            evidence_json, attempt_id, step = params
            row = fake.steps[(str(attempt_id), step)]
            row.update(state="completed", completed_at=_now(), evidence=__import__("json").loads(evidence_json))
            return
        if sql.startswith("SELECT step FROM jcloud_recovery.attempt_steps"):
            self._all = [
                {"step": row["step"]} for (attempt_id, _step), row in fake.steps.items()
                if attempt_id == str(params[0]) and row["state"] == "completed"
            ]
            return
        if "FROM refresh_tokens" in sql and "revoked = FALSE" in sql and "SELECT id" in sql:
            self._all = [
                {"id": token["id"]} for token in fake.tokens.values()
                if token["user_id"] == params[0] and token["device_id"] == params[1]
                and not token["revoked"]
            ]
            self._all.sort(key=lambda row: row["id"])
            return
        if sql.startswith("UPDATE refresh_tokens SET revoked = TRUE"):
            ids = [int(value) for value in (params[2] or [])]
            for token in fake.tokens.values():
                if (token["user_id"] == params[0] and token["device_id"] == params[1]
                        and token["id"] in ids):
                    token["revoked"] = True
            self.rowcount = len(ids)
            return
        if sql.startswith("INSERT INTO refresh_tokens"):
            user_id, device_id, token_hash, expires_at = params[:4]
            token_id = fake.add_token(token_hash=token_hash)
            fake.tokens[token_id]["expires_at"] = _aware(expires_at)
            self._one = {"id": token_id}
            return
        if "FROM refresh_tokens" in sql and "SELECT id, token_hash, revoked, expires_at" in sql:
            token = fake.tokens.get(int(params[0]))
            if (token and token["user_id"] == params[1] and token["device_id"] == params[2]):
                self._one = dict(token)
            return
        if "FROM refresh_tokens" in sql and "id = ANY" in sql and "revoked = FALSE" in sql:
            ids = [int(value) for value in (params[0] or [])]
            for token in fake.tokens.values():
                if token["id"] in ids and not token["revoked"]:
                    self._one = {"id": token["id"]}
                    break
            return
        raise AssertionError("Unexpected SQL: " + sql)

    def fetchone(self):
        return self._one

    def fetchall(self):
        return self._all


def _create(fake, secret="s" * 43, pairing="pair-1", replace=None, device="laptop-1"):
    request = backend.RecoveryAttemptCreate(
        device_id=device,
        pairing_session_id=pairing,
        phone_device_id="phone-1",
        phone_secret=secret,
        replace_attempt_id=replace,
    )
    return backend.create_recovery_attempt(request, USER)


class RecoveryStateMachineTests(unittest.TestCase):
    def setUp(self):
        self.fake = _FakeRecoveryDb()
        patcher = mock.patch.object(backend, "get_db", self.fake.db)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _created(self, **kwargs):
        response = _create(self.fake, **kwargs)
        attempt = self.fake.attempts[response["attempt_id"]]
        return response, attempt

    def test_creation_is_idempotent_and_never_reissues_work(self):
        first, attempt = self._created()
        self.assertEqual(first["state"], "pending")
        self.assertTrue(first["initial_work_token"])
        second = _create(self.fake)
        self.assertEqual(second["attempt_id"], first["attempt_id"])
        self.assertIsNone(second["initial_work_token"])
        self.assertEqual(len(self.fake.attempts), 1)
        self.assertEqual(attempt["state"], "pending")

    def test_creation_rejects_a_different_secret_for_the_same_pair(self):
        self._created()
        with self.assertRaises(backend.HTTPException) as raised:
            _create(self.fake, secret="x" * 43)
        self.assertEqual(raised.exception.status_code, 409)
        self.assertEqual(raised.exception.detail, "recovery_secret_mismatch")

    def test_second_pending_laptop_requires_explicit_replacement(self):
        first, _ = self._created()
        with self.assertRaises(backend.HTTPException) as raised:
            _create(self.fake, pairing="pair-2")
        self.assertEqual(raised.exception.status_code, 409)
        self.assertEqual(raised.exception.detail, "recovery_attempt_pending")
        second, _ = self._created(
            pairing="pair-2", replace=first["attempt_id"]
        )
        self.assertNotEqual(second["attempt_id"], first["attempt_id"])
        self.assertNotIn(first["attempt_id"], self.fake.attempts)

    def test_expired_pending_attempt_does_not_block_a_new_pairing(self):
        """An expired attempt grants nothing, not a permanent 409.

        The phone's existence check already reports an expired attempt as
        "none", so the laptop must not be refused forever by the row.
        """
        first, _ = self._created()
        self.fake.attempts[first["attempt_id"]]["expires_at"] = (
            _now() - datetime.timedelta(minutes=1)
        )
        second, attempt = self._created(pairing="pair-2")
        self.assertEqual(second["state"], "pending")
        self.assertTrue(second["initial_work_token"])
        self.assertNotEqual(second["attempt_id"], first["attempt_id"])
        self.assertNotIn(first["attempt_id"], self.fake.attempts)
        self.assertEqual(attempt["state"], "pending")

    def test_expired_same_pair_attempt_creates_a_fresh_attempt(self):
        """A replay of an expired attempt is not answered as resumable."

        The idempotent reply carries no work token, which the laptop turns
        into "already recorded, tap Resume"; Resume would then refuse the
        expired attempt, so the replay must start a new attempt instead.
        """
        first, _ = self._created()
        self.fake.attempts[first["attempt_id"]]["expires_at"] = (
            _now() - datetime.timedelta(minutes=1)
        )
        replay, attempt = self._created()
        self.assertTrue(replay["initial_work_token"])
        self.assertNotEqual(replay["attempt_id"], first["attempt_id"])
        self.assertEqual(len(self.fake.attempts), 1)
        self.assertEqual(attempt["state"], "pending")

    def test_resume_requires_exact_secret_and_is_single_use(self):
        created, _ = self._created()
        bad = backend.RecoveryResumeRequest(phone_device_id="phone-1", phone_secret="x" * 43)
        with self.assertRaises(backend.HTTPException) as raised:
            backend.resume_recovery_attempt(created["attempt_id"], bad, USER)
        self.assertEqual(raised.exception.status_code, 403)
        good = backend.RecoveryResumeRequest(phone_device_id="phone-1", phone_secret="s" * 43)
        ticket = backend.resume_recovery_attempt(created["attempt_id"], good, USER)
        self.assertTrue(ticket["ticket"])
        with self.assertRaises(backend.HTTPException) as raised:
            backend.resume_recovery_attempt(created["attempt_id"], good, USER)
        self.assertEqual(raised.exception.detail, "recovery_already_running")

    def test_resume_waits_for_a_claimed_ticket_that_is_still_working(self):
        created, _ = self._created()
        good = backend.RecoveryResumeRequest(phone_device_id="phone-1", phone_secret="s" * 43)
        first = backend.resume_recovery_attempt(created["attempt_id"], good, USER)
        backend.claim_recovery_ticket(
            created["attempt_id"],
            backend.RecoveryClaimRequest(device_id="laptop-1", ticket=first["ticket"]),
            USER,
        )
        with self.assertRaises(backend.HTTPException) as raised:
            backend.resume_recovery_attempt(created["attempt_id"], good, USER)
        self.assertEqual(raised.exception.status_code, 409)
        self.assertEqual(raised.exception.detail, "recovery_already_running")

    def test_resume_retires_a_claimed_ticket_whose_work_window_ended(self):
        """A failed Resume must not lock the attempt out of any later Resume.

        The one-active-ticket index covers every row with ended_at NULL, so an
        abandoned ticket has to be ended before the replacement is inserted;
        otherwise the phone's retry becomes a unique violation, not a Resume.
        """
        created, _ = self._created()
        good = backend.RecoveryResumeRequest(phone_device_id="phone-1", phone_secret="s" * 43)
        first = backend.resume_recovery_attempt(created["attempt_id"], good, USER)
        backend.claim_recovery_ticket(
            created["attempt_id"],
            backend.RecoveryClaimRequest(device_id="laptop-1", ticket=first["ticket"]),
            USER,
        )
        stale = next(iter(self.fake.tickets.values()))
        stale["work_expires_at"] = _now() - datetime.timedelta(seconds=1)
        second = backend.resume_recovery_attempt(created["attempt_id"], good, USER)
        self.assertTrue(second["ticket"])
        self.assertNotEqual(second["ticket"], first["ticket"])
        self.assertIsNotNone(stale["ended_at"])
        open_tickets = [t for t in self.fake.tickets.values() if t["ended_at"] is None]
        self.assertEqual(len(open_tickets), 1)
        self.assertNotEqual(open_tickets[0]["id"], stale["id"])

    def test_resume_retires_an_unclaimed_ticket_after_its_delivery_window(self):
        created, _ = self._created()
        good = backend.RecoveryResumeRequest(phone_device_id="phone-1", phone_secret="s" * 43)
        first = backend.resume_recovery_attempt(created["attempt_id"], good, USER)
        stale = next(iter(self.fake.tickets.values()))
        stale["expires_at"] = _now() - datetime.timedelta(seconds=1)
        second = backend.resume_recovery_attempt(created["attempt_id"], good, USER)
        self.assertNotEqual(second["ticket"], first["ticket"])
        self.assertIsNotNone(stale["ended_at"])

    def test_claim_binds_device_and_returns_work_once(self):
        created, _ = self._created()
        good = backend.RecoveryResumeRequest(phone_device_id="phone-1", phone_secret="s" * 43)
        ticket = backend.resume_recovery_attempt(created["attempt_id"], good, USER)
        wrong = backend.RecoveryClaimRequest(device_id="another-laptop", ticket=ticket["ticket"])
        with self.assertRaises(backend.HTTPException) as raised:
            backend.claim_recovery_ticket(created["attempt_id"], wrong, USER)
        self.assertEqual(raised.exception.status_code, 403)
        claim = backend.claim_recovery_ticket(
            created["attempt_id"],
            backend.RecoveryClaimRequest(device_id="laptop-1", ticket=ticket["ticket"]),
            USER,
        )
        self.assertTrue(claim["work_token"])
        again = backend.RecoveryClaimRequest(device_id="laptop-1", ticket=ticket["ticket"])
        with self.assertRaises(backend.HTTPException) as raised:
            backend.claim_recovery_ticket(created["attempt_id"], again, USER)
        self.assertEqual(raised.exception.detail, "recovery_ticket_used")

    def test_intent_replay_and_conflicting_payload(self):
        created, _ = self._created()
        work = created["initial_work_token"]
        intent = backend.RecoveryStepIntent(key=str(uuid.uuid4()))
        first = backend.recovery_step_intent(
            created["attempt_id"], "local_user_resolved", intent, USER, work
        )
        self.assertEqual(first["state"], "intent")
        replay = backend.recovery_step_intent(
            created["attempt_id"], "local_user_resolved", intent, USER, work
        )
        self.assertTrue(replay["replayed"])
        conflict = backend.RecoveryStepIntent(
            key=intent.key, evidence={"local_user_id": "different"}
        )
        with self.assertRaises(backend.HTTPException) as raised:
            backend.recovery_step_intent(
                created["attempt_id"], "local_user_resolved", conflict, USER, work
            )
        self.assertEqual(raised.exception.detail, "recovery_step_key_conflict")

    def test_intent_rejects_unknown_evidence_and_wrong_work(self):
        created, _ = self._created()
        intent = backend.RecoveryStepIntent(
            key=str(uuid.uuid4()), evidence={"refresh_token": "not-allowed"}
        )
        with self.assertRaises(backend.HTTPException) as raised:
            backend.recovery_step_intent(
                created["attempt_id"], "online_device_registered", intent, USER,
                created["initial_work_token"],
            )
        self.assertEqual(raised.exception.status_code, 422)
        good = backend.RecoveryStepIntent(key=str(uuid.uuid4()))
        with self.assertRaises(backend.HTTPException) as raised:
            backend.recovery_step_intent(
                created["attempt_id"], "online_device_registered", good, USER, "wrong"
            )
        self.assertEqual(raised.exception.status_code, 401)

    def test_refresh_perform_revokes_only_snapshot_and_returns_token_once(self):
        created, _ = self._created()
        old = self.fake.add_token()
        work = created["initial_work_token"]
        intent = backend.RecoveryStepIntent(key=str(uuid.uuid4()))
        snap = backend.recovery_step_intent(
            created["attempt_id"], "online_refresh_session_created", intent, USER, work
        )
        self.assertEqual(snap["evidence"]["old_token_ids"], [str(old)])
        performed = backend.recovery_step_perform(
            created["attempt_id"],
            "online_refresh_session_created",
            backend.RecoveryStepKey(key=intent.key),
            USER,
            work,
        )
        self.assertTrue(performed["refresh_token"])
        self.assertTrue(self.fake.tokens[old]["revoked"])
        new_id = int(performed["new_token_id"])
        self.assertFalse(self.fake.tokens[new_id]["revoked"])
        repeat = backend.RecoveryStepKey(key=intent.key)
        with self.assertRaises(backend.HTTPException) as raised:
            backend.recovery_step_perform(
                created["attempt_id"], "online_refresh_session_created", repeat, USER, work
            )
        self.assertEqual(raised.exception.detail["code"], "recovery_step_already_performed")

    def test_refresh_perform_stops_when_a_newer_token_exists(self):
        created, _ = self._created()
        old = self.fake.add_token()
        work = created["initial_work_token"]
        intent = backend.RecoveryStepIntent(key=str(uuid.uuid4()))
        backend.recovery_step_intent(
            created["attempt_id"], "online_refresh_session_created", intent, USER, work
        )
        newer = self.fake.add_token()
        with self.assertRaises(backend.HTTPException) as raised:
            backend.recovery_step_perform(
                created["attempt_id"],
                "online_refresh_session_created",
                backend.RecoveryStepKey(key=intent.key),
                USER,
                work,
            )
        self.assertEqual(raised.exception.detail["code"], "recovery_superseded")
        self.assertFalse(self.fake.tokens[old]["revoked"])
        self.assertFalse(self.fake.tokens[newer]["revoked"])

    def test_cancel_requires_the_bound_phone_or_laptop(self):
        created, _ = self._created()
        with self.assertRaises(backend.HTTPException) as raised:
            backend.cancel_recovery_attempt(
                created["attempt_id"],
                backend.RecoveryCancelRequest(device_id="other"),
                USER,
            )
        self.assertEqual(raised.exception.status_code, 403)
        response = backend.cancel_recovery_attempt(
            created["attempt_id"],
            backend.RecoveryCancelRequest(
                phone_device_id="phone-1", phone_secret="s" * 43
            ),
            USER,
        )
        self.assertEqual(response["state"], "cancelled")
        with self.assertRaises(backend.HTTPException) as raised:
            backend.cancel_recovery_attempt(
                created["attempt_id"],
                backend.RecoveryCancelRequest(device_id="laptop-1"),
                USER,
            )
        self.assertEqual(raised.exception.status_code, 404)


class RecoveryAttemptTtlTests(unittest.TestCase):
    """Package D decision D4: the shortening override is staging-only."""

    KEYS = ("JCLOUD_RECOVERY_ATTEMPT_TTL_SECONDS", "JCLOUD_ENV")

    def _ttl(self, **env):
        with mock.patch.dict(os.environ, env, clear=False):
            for key in self.KEYS:
                if key not in env:
                    os.environ.pop(key, None)
            return backend._recovery_attempt_ttl()

    def test_default_is_the_one_day_policy(self):
        self.assertEqual(self._ttl(), datetime.timedelta(hours=24))

    def test_staging_honours_the_override(self):
        self.assertEqual(
            self._ttl(JCLOUD_ENV="staging",
                      JCLOUD_RECOVERY_ATTEMPT_TTL_SECONDS="180"),
            datetime.timedelta(seconds=180),
        )

    def test_staging_accepts_the_one_day_boundary(self):
        self.assertEqual(
            self._ttl(JCLOUD_ENV="staging",
                      JCLOUD_RECOVERY_ATTEMPT_TTL_SECONDS="86400"),
            datetime.timedelta(seconds=86400),
        )

    def test_production_ignores_the_override(self):
        with self.assertLogs("my_cloud_online", level="WARNING"):
            self.assertEqual(
                self._ttl(JCLOUD_ENV="production",
                          JCLOUD_RECOVERY_ATTEMPT_TTL_SECONDS="180"),
                datetime.timedelta(hours=24),
            )

    def test_unset_environment_ignores_the_override(self):
        with self.assertLogs("my_cloud_online", level="WARNING"):
            self.assertEqual(
                self._ttl(JCLOUD_RECOVERY_ATTEMPT_TTL_SECONDS="180"),
                datetime.timedelta(hours=24),
            )

    def test_invalid_and_out_of_range_values_fall_back(self):
        for seconds in ("abc", "30", "90000"):
            with self.subTest(seconds=seconds), \
                    self.assertLogs("my_cloud_online", level="WARNING"):
                self.assertEqual(
                    self._ttl(JCLOUD_ENV="staging",
                              JCLOUD_RECOVERY_ATTEMPT_TTL_SECONDS=seconds),
                    datetime.timedelta(hours=24),
                )


if __name__ == "__main__":
    unittest.main()
