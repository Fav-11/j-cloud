"""Identity reconciliation tests for J-Cloud Server.

Verifies that a lost .device_id / .pairing_state is recovered only from
unambiguous verified local DB state, that a known (including revoked)
identity is never replaced, and that no new identity is minted while an
existing pairing is present.

Run with:
    python -m unittest test_pairing_identity -v
"""

import os
import threading
import tempfile
import unittest
from contextlib import contextmanager
from datetime import timedelta
from unittest import mock

import requests  # noqa: E402

TEST_DATA_DIR = os.environ.get("JCLOUD_TEST_DATA_DIR")

if not TEST_DATA_DIR:
    TEST_DATA_DIR = tempfile.mkdtemp(prefix="jcloud_identity_test_")
    os.environ["JCLOUD_TEST_DATA_DIR"] = TEST_DATA_DIR


def _patch_server_constants():
    os.environ["MY_CLOUD_USER_DATA_DIR"] = TEST_DATA_DIR
    os.environ["USER_DATA_DIR"] = TEST_DATA_DIR
    db_path = os.path.join(TEST_DATA_DIR, "test.db").replace("\\", "/")
    os.environ["DATABASE_URL"] = f"sqlite:///{db_path}"


_patch_server_constants()

import server  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402


def _assert_isolated_test_data():
    allowed = os.path.realpath(TEST_DATA_DIR)
    resolved = os.path.realpath(server.USER_DATA_DIR)

    if os.path.commonpath([resolved, allowed]) != allowed:
        raise AssertionError(
            "Refusing to run: server.USER_DATA_DIR escaped the temp dir."
        )

    for path in (
        server.DEVICE_ID_FILE,
        server.REFRESH_TOKEN_FILE,
        server.PAIRING_STATE_FILE,
    ):
        if os.path.commonpath([os.path.realpath(path), allowed]) != allowed:
            raise AssertionError(f"Credential path {path!r} escapes the temp dir.")


def setUpModule():
    _assert_isolated_test_data()


class _FakeResponse:
    """Minimal requests.Response stand-in for registration classification."""

    def __init__(self, status_code, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload
        self.text = text
        self.headers = {}

    def json(self):
        if self._payload is None:
            raise ValueError("no JSON body")
        return self._payload


class PairingIdentityTest(unittest.TestCase):
    def setUp(self):
        server._pair_session = None
        _assert_isolated_test_data()

        db_path = os.path.join(TEST_DATA_DIR, f"test_{id(self)}.db")
        self.engine = create_engine(
            f"sqlite:///{db_path}", connect_args={"check_same_thread": False}
        )
        server.Base.metadata.create_all(self.engine)
        self.SessionLocal = sessionmaker(
            autocommit=False, autoflush=False, bind=self.engine
        )

        from unittest import mock

        self.sessionlocal_patch = mock.patch.object(
            server, "SessionLocal", self.SessionLocal
        )
        self.sessionlocal_patch.start()

        for path in (
            server.DEVICE_ID_FILE,
            server.PAIRING_STATE_FILE,
            server.REFRESH_TOKEN_FILE,
        ):
            if os.path.exists(path):
                os.remove(path)

    def tearDown(self):
        server._pair_session = None
        self.sessionlocal_patch.stop()
        self.engine.dispose()

        for path in (
            server.DEVICE_ID_FILE,
            server.PAIRING_STATE_FILE,
            server.REFRESH_TOKEN_FILE,
        ):
            if os.path.exists(path):
                os.remove(path)

    # ---------- helpers ----------

    def _add_user(self, username="owner"):
        db = self.SessionLocal()
        try:
            user = server.UserModel(
                username=username,
                password_hash="x",
                password_salt="y",
            )
            db.add(user)
            db.commit()
            return user.id
        finally:
            db.close()

    def _add_device(self, user_id, token, active=True):
        db = self.SessionLocal()
        try:
            device = server.DeviceModel(
                device_name="TEST-LAPTOP",
                device_token=token,
                is_active=active,
                user_id=user_id,
            )
            db.add(device)
            db.commit()
            return device.id
        finally:
            db.close()

    def _add_session(self, user_id, device_id, expired=False):
        db = self.SessionLocal()
        try:
            now = server._utcnow()
            session = server.SessionModel(
                token=f"session-{user_id}-{device_id}-{now.timestamp()}",
                user_id=user_id,
                device_id=device_id,
                expires_at=now - timedelta(days=1)
                if expired
                else now + timedelta(days=30),
            )
            db.add(session)
            db.commit()
            return session.token
        finally:
            db.close()

    def _read_device_file(self):
        return server._read_secret(server.DEVICE_ID_FILE)

    def _post_local_registration(self, user_id, device_token, extra=None):
        db = self.SessionLocal()
        user = db.query(server.UserModel).filter_by(id=user_id).one()
        payload = {"device_name": "TEST-LAPTOP", "device_token": device_token}
        payload.update(extra or {})
        server.app.dependency_overrides[server.require_auth] = lambda: user
        try:
            return TestClient(server.app).post("/api/v1/devices/register", json=payload)
        finally:
            server.app.dependency_overrides.pop(server.require_auth, None)
            db.close()

    def _run_full_pairing(self, device_token, pairing_state_saved=True):
        events = []
        real_save = server.save_active_pairing
        real_try_pair = server.try_pair_device
        real_issue = server.issue_session

        def record_save(*args, **kwargs):
            events.append("pairing-state")
            return real_save(*args, **kwargs) if pairing_state_saved else False

        def record_transfer(*args, **kwargs):
            events.append("local-transfer")
            return real_try_pair(*args, **kwargs)

        def record_issue(*args, **kwargs):
            events.append("local-session")
            return real_issue(*args, **kwargs)

        with (
            mock.patch.object(
                server,
                "check_pairing_session_attempt",
                side_effect=lambda *args: events.append("code"),
            ) as check_code,
            mock.patch.object(
                server,
                "get_online_user",
                side_effect=lambda token: events.append("account")
                or {"id": 102, "username": "new-online-owner"},
            ),
            mock.patch.object(
                server,
                "register_with_online_backend",
                side_effect=lambda *args: events.append("online-registration")
                or True,
            ),
            mock.patch.object(server, "get_tunnel_url", return_value=None),
            mock.patch.object(server, "save_online_user_token"),
            mock.patch.object(server, "save_online_refresh_token"),
            mock.patch.object(
                server, "save_active_pairing", side_effect=record_save
            ),
            mock.patch.object(
                server,
                "request_online_refresh_token",
                side_effect=lambda *args: events.append("device-session")
                or "fresh-online-refresh",
            ) as device_session,
            mock.patch.object(
                server, "try_pair_device", side_effect=record_transfer
            ),
            mock.patch.object(server, "issue_session", side_effect=record_issue),
            mock.patch.object(server, "_online_user_token", None),
        ):
            response = TestClient(server.app).post(
                "/api/v1/system/pair",
                json={
                    "session_id": "pair-session-1",
                    "pairing_code": "123456",
                    "user_token": "online-new-token",
                },
            )

        check_code.assert_called_once_with(
            "pair-session-1", "123456", mock.ANY
        )
        return response, events, device_session

    def _seed_pair_session(self, session_id="pair-claim-1", code="123456"):
        session = {
            "id": session_id,
            "source": "testclient",
            "nonce": b"test-only-nonce",
            "code": code,
            "expires": server._utcnow() + timedelta(minutes=5),
            "wrong": 0,
            "in_progress": False,
        }
        server._pair_session = session
        return session

    def _pair_payload(self, session_id="pair-claim-1", code="123456"):
        return {
            "session_id": session_id,
            "pairing_code": code,
            "user_token": "test-online-token",
        }

    def _prepare_paired_laptop(self, device_token="laptop-claim01"):
        user_id = self._add_user("claim-owner")
        device_pk = self._add_device(user_id, device_token)
        server._write_secret(
            server.DEVICE_ID_FILE, device_token, allow_unprotected=True
        )
        self.assertTrue(server.save_active_pairing(user_id, 102))
        return user_id, device_pk

    @contextmanager
    def _mock_pairing_downstream(self, register_side_effect=None):
        if register_side_effect is None:
            register_side_effect = lambda *args: True
        with (
            mock.patch.object(
                server,
                "get_online_user",
                return_value={"id": 102, "username": "claim-owner"},
            ),
            mock.patch.object(
                server,
                "register_with_online_backend",
                side_effect=register_side_effect,
            ) as register,
            mock.patch.object(server, "get_tunnel_url", return_value=None),
            mock.patch.object(server, "save_online_user_token"),
            mock.patch.object(server, "save_online_refresh_token"),
            mock.patch.object(
                server, "save_active_pairing", wraps=server.save_active_pairing
            ) as save_pairing,
            mock.patch.object(
                server,
                "request_online_refresh_token",
                return_value="test-refresh-token",
            ) as device_session,
            mock.patch.object(
                server, "try_pair_device", wraps=server.try_pair_device
            ) as transfer,
            mock.patch.object(
                server, "issue_session", wraps=server.issue_session
            ) as issue,
            mock.patch.object(server, "_online_user_token", None),
            mock.patch.object(server, "_lan_cert_sha256", "ab" * 32),
        ):
            yield {
                "register": register,
                "save_pairing": save_pairing,
                "device_session": device_session,
                "transfer": transfer,
                "issue": issue,
            }

    # ---------- tests ----------

    def test_01_recovers_identity_from_single_live_pairing(self):
        user_id = self._add_user()
        device_id = self._add_device(user_id, "laptop-recovered1")
        self._add_session(user_id, device_id)

        self.assertTrue(server.reconcile_pairing_identity())

        self.assertEqual(self._read_device_file(), "laptop-recovered1")
        self.assertEqual(server.get_or_create_device_id(), "laptop-recovered1")

        record = server.load_pairing_record()
        self.assertIsNotNone(record)
        self.assertEqual(record["local_user_id"], user_id)

    def test_02_ambiguous_live_pairings_never_guessed(self):
        user_a = self._add_user("owner-a")
        user_b = self._add_user("owner-b")
        dev_a = self._add_device(user_a, "laptop-account-a")
        dev_b = self._add_device(user_b, "laptop-account-b")
        self._add_session(user_a, dev_a)
        self._add_session(user_b, dev_b)

        self.assertFalse(server.reconcile_pairing_identity())
        self.assertIsNone(self._read_device_file())

        # Refuses to mint a new identity while pairing evidence exists.
        self.assertEqual(server.get_or_create_device_id(), "")
        self.assertIsNone(self._read_device_file())

        # Re-pairing must not turn unresolved evidence into a new laptop.
        self.assertEqual(server.get_or_create_device_id(), "")
        self.assertIsNone(self._read_device_file())

    def test_03_unpaired_install_still_mints(self):
        device_id = server.get_or_create_device_id()

        self.assertTrue(device_id.startswith("laptop-"))
        self.assertEqual(self._read_device_file(), device_id)

    def test_04_known_revoked_identity_is_never_replaced(self):
        user_id = self._add_user()
        device_id = self._add_device(user_id, "laptop-revoked01", active=False)
        self._add_session(user_id, device_id)  # even a live session
        server._write_secret(
            server.DEVICE_ID_FILE, "laptop-revoked01", allow_unprotected=True
        )

        server.reconcile_pairing_identity()

        self.assertEqual(self._read_device_file(), "laptop-revoked01")
        self.assertIsNone(server.load_pairing_record())

    def test_05_known_active_identity_is_not_overwritten_by_another_row(self):
        user = self._add_user()
        other = self._add_user("other")
        known = self._add_device(user, "laptop-known0001")
        second = self._add_device(other, "laptop-other0001")
        self._add_session(user, known)
        self._add_session(other, second)
        server._write_secret(
            server.DEVICE_ID_FILE, "laptop-known0001", allow_unprotected=True
        )

        server.reconcile_pairing_identity()

        self.assertEqual(self._read_device_file(), "laptop-known0001")

    def test_06_expired_session_is_not_pairing_evidence(self):
        user_id = self._add_user()
        device_id = self._add_device(user_id, "laptop-expired001")
        self._add_session(user_id, device_id, expired=True)

        self.assertFalse(server.reconcile_pairing_identity())

        minted = server.get_or_create_device_id()
        self.assertTrue(minted.startswith("laptop-"))
        self.assertNotEqual(minted, "laptop-expired001")

    def test_07_system_status_does_not_create_identity(self):
        client = TestClient(server.app)

        res = client.get("/api/v1/system/status")

        self.assertEqual(res.status_code, 200)
        self.assertFalse(res.json()["paired"])
        self.assertIsNone(self._read_device_file())

    def test_corrupted_device_identity_is_reconciled_not_returned(self):
        """A present-but-corrupt .device_id is never handed out as identity.

        get_or_create_device_id() used to return any non-empty value, so a
        corrupted file reached the online backend as this laptop's id. The
        renewal path was safe only because get_persisted_device_id()
        validated. Both accessors now share one predicate.
        """
        user_id = self._add_user()
        device_pk = self._add_device(user_id, "laptop-reconcile1")
        self._add_session(user_id, device_pk)

        for corrupt in ("garbage-not-laptop-prefix", "laptop-"):
            with self.subTest(device_id=corrupt):
                server._write_secret(
                    server.DEVICE_ID_FILE,
                    corrupt,
                    allow_unprotected=True,
                )

                self.assertEqual(
                    server.get_or_create_device_id(), "laptop-reconcile1"
                )
                self.assertEqual(self._read_device_file(), "laptop-reconcile1")

    def test_corrupted_identity_without_evidence_mints_a_valid_id(self):
        """Corruption is not an identity: with no pairing evidence, mint one."""
        for corrupt in ("garbage-not-laptop-prefix", "laptop-"):
            with self.subTest(device_id=corrupt):
                server._write_secret(
                    server.DEVICE_ID_FILE,
                    corrupt,
                    allow_unprotected=True,
                )

                device_id = server.get_or_create_device_id()

                self.assertTrue(device_id.startswith("laptop-"))
                self.assertGreater(len(device_id), len("laptop-"))
                self.assertNotEqual(device_id, corrupt)
                self.assertEqual(self._read_device_file(), device_id)


    def test_08_authorized_repair_transfers_active_device_and_revokes_sessions(self):
        old_user = self._add_user("deleted-owner")
        new_user = self._add_user("new-owner")
        device_pk = self._add_device(old_user, "laptop-stable01")
        self._add_session(old_user, device_pk)

        db = self.SessionLocal()
        try:
            user = db.query(server.UserModel).filter_by(id=new_user).one()
            device = server.try_pair_device(
                db,
                user,
                "TEST-LAPTOP",
                "laptop-stable01",
                allow_account_transfer=True,
            )

            self.assertEqual(device.id, device_pk)
            self.assertEqual(device.user_id, new_user)
            self.assertTrue(device.is_active)
            remaining_sessions = (
                db.query(server.SessionModel)
                .filter(server.SessionModel.device_id == device_pk)
                .count()
            )
            self.assertEqual(remaining_sessions, 0)
        finally:
            db.close()

    def test_09_local_registration_cannot_transfer_active_device(self):
        old_user = self._add_user("current-owner")
        other_user = self._add_user("other-owner")
        device_pk = self._add_device(old_user, "laptop-owned001")
        self._add_session(old_user, device_pk)

        db = self.SessionLocal()
        try:
            user = db.query(server.UserModel).filter_by(id=other_user).one()
            with self.assertRaises(server.HTTPException) as raised:
                server.try_pair_device(
                    db,
                    user,
                    "TEST-LAPTOP",
                    "laptop-owned001",
                )

            self.assertEqual(raised.exception.status_code, 403)
            device = db.query(server.DeviceModel).filter_by(id=device_pk).one()
            self.assertEqual(device.user_id, old_user)
            self.assertTrue(device.is_active)
            self.assertEqual(
                db.query(server.SessionModel)
                .filter(server.SessionModel.device_id == device_pk)
                .count(),
                1,
            )
        finally:
            db.close()

    def test_10_authorized_repair_reclaims_revoked_device(self):
        old_user = self._add_user("revoking-owner")
        new_user = self._add_user("claiming-owner")
        device_pk = self._add_device(
            old_user, "laptop-revoked02", active=False
        )

        db = self.SessionLocal()
        try:
            user = db.query(server.UserModel).filter_by(id=new_user).one()
            device = server.try_pair_device(
                db,
                user,
                "TEST-LAPTOP",
                "laptop-revoked02",
                allow_account_transfer=True,
            )

            self.assertEqual(device.id, device_pk)
            self.assertEqual(device.user_id, new_user)
            self.assertTrue(device.is_active)
        finally:
            db.close()


    def test_11_local_registration_cannot_transfer_revoked_device(self):
        old_user = self._add_user("revoked-owner")
        other_user = self._add_user("ordinary-caller")
        device_pk = self._add_device(old_user, "laptop-revoked03", active=False)
        self._add_session(old_user, device_pk)

        response = self._post_local_registration(other_user, "laptop-revoked03")

        self.assertEqual(response.status_code, 403)
        db = self.SessionLocal()
        try:
            device = db.query(server.DeviceModel).filter_by(id=device_pk).one()
            self.assertEqual(device.user_id, old_user)
            self.assertFalse(device.is_active)
            self.assertEqual(db.query(server.SessionModel).filter(
                server.SessionModel.device_id == device_pk).count(), 1)
        finally:
            db.close()

    def test_12_full_pairing_reclaims_revoked_device_and_scopes_session_revocation(self):
        old_user = self._add_user("deleted-owner")
        device_pk = self._add_device(old_user, "laptop-revoked04", active=False)
        other_device = self._add_device(old_user, "laptop-unrelated01")
        old_session = self._add_session(old_user, device_pk)
        unrelated_session = self._add_session(old_user, other_device)
        server._write_secret(server.DEVICE_ID_FILE, "laptop-revoked04",
                             allow_unprotected=True)
        self.assertTrue(server.save_active_pairing(old_user, 101))

        response, events, device_session = self._run_full_pairing("laptop-revoked04")

        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["local_token"])
        self.assertEqual(events, [
            "code", "account", "online-registration", "pairing-state",
            "device-session", "local-transfer", "local-session",
        ])
        device_session.assert_called_once_with("online-new-token", "laptop-revoked04")

        db = self.SessionLocal()
        try:
            device = db.query(server.DeviceModel).filter_by(id=device_pk).one()
            self.assertTrue(device.is_active)
            self.assertNotEqual(device.user_id, old_user)
            self.assertEqual(db.query(server.SessionModel).filter(
                server.SessionModel.token == old_session).count(), 0)
            self.assertEqual(db.query(server.SessionModel).filter(
                server.SessionModel.token == unrelated_session).count(), 1)
            new_sessions = db.query(server.SessionModel).filter(
                server.SessionModel.device_id == device_pk).all()
            self.assertEqual(len(new_sessions), 1)
            self.assertEqual(new_sessions[0].user_id, device.user_id)
        finally:
            db.close()
        self.assertEqual(server.load_pairing_record(), {
            "local_user_id": device.user_id, "online_user_id": 102,
        })


    def test_13_pairing_state_failure_issues_no_new_session(self):
        old_user = self._add_user("previous-owner")
        device_pk = self._add_device(old_user, "laptop-revoked05", active=False)
        other_device = self._add_device(old_user, "laptop-unrelated02")
        old_session = self._add_session(old_user, device_pk)
        unrelated_session = self._add_session(old_user, other_device)
        server._write_secret(server.DEVICE_ID_FILE, "laptop-revoked05",
                             allow_unprotected=True)
        self.assertTrue(server.save_active_pairing(old_user, 101))

        response, events, device_session = self._run_full_pairing(
            "laptop-revoked05", pairing_state_saved=False)

        self.assertEqual(response.status_code, 503, response.text)
        self.assertEqual(events, [
            "code", "account", "online-registration", "pairing-state",
        ])
        device_session.assert_not_called()
        self.assertEqual(server.load_pairing_record(), {
            "local_user_id": old_user, "online_user_id": 101,
        })
        db = self.SessionLocal()
        try:
            device = db.query(server.DeviceModel).filter_by(id=device_pk).one()
            self.assertEqual(device.user_id, old_user)
            self.assertFalse(device.is_active)
            self.assertEqual(db.query(server.SessionModel).filter(
                server.SessionModel.token == old_session).count(), 0)
            self.assertEqual(db.query(server.SessionModel).filter(
                server.SessionModel.token == unrelated_session).count(), 1)
            self.assertEqual(db.query(server.SessionModel).count(), 1)
        finally:
            db.close()

    def test_14_client_cannot_forge_transfer_authorization(self):
        old_user = self._add_user("protected-owner")
        other_user = self._add_user("forging-caller")
        device_pk = self._add_device(old_user, "laptop-revoked06", active=False)

        response = self._post_local_registration(
            other_user, "laptop-revoked06",
            extra={"allow_account_transfer": True})

        self.assertEqual(response.status_code, 403)
        db = self.SessionLocal()
        try:
            device = db.query(server.DeviceModel).filter_by(id=device_pk).one()
            self.assertEqual(device.user_id, old_user)
            self.assertFalse(device.is_active)
        finally:
            db.close()


    def test_15_concurrent_same_session_is_rejected_without_side_effects(self):
        user_id, device_pk = self._prepare_paired_laptop()
        session = self._seed_pair_session()
        payload = self._pair_payload()
        entered_registration = threading.Event()
        release_registration = threading.Event()
        claim_observed = []
        responses_a = []
        errors_a = []

        def paused_registration(*args):
            claim_observed.append(session["in_progress"])
            entered_registration.set()
            if not release_registration.wait(timeout=5):
                raise RuntimeError("Test timed out waiting to release request A")
            return True

        def run_request_a():
            try:
                responses_a.append(
                    TestClient(server.app).post("/api/v1/system/pair", json=payload)
                )
            except BaseException as exc:
                errors_a.append(exc)

        with self._mock_pairing_downstream(paused_registration) as calls:
            thread = threading.Thread(target=run_request_a)
            thread.start()
            try:
                self.assertTrue(entered_registration.wait(timeout=3))
                self.assertEqual(claim_observed, [True])
                response_b = TestClient(server.app).post(
                    "/api/v1/system/pair", json=payload
                )

                self.assertEqual(response_b.status_code, 409, response_b.text)
                self.assertEqual(response_b.json().get("code"), "pairing_in_progress")
                self.assertEqual(
                    response_b.headers.get("X-JCloud-Error"),
                    "pairing_in_progress",
                )
                self.assertEqual(calls["register"].call_count, 1)
                calls["device_session"].assert_not_called()
                calls["save_pairing"].assert_not_called()
                calls["transfer"].assert_not_called()
                calls["issue"].assert_not_called()
                db = self.SessionLocal()
                try:
                    self.assertEqual(db.query(server.SessionModel).count(), 0)
                    self.assertEqual(
                        db.query(server.DeviceModel).filter_by(id=device_pk).one().user_id,
                        user_id,
                    )
                finally:
                    db.close()
            finally:
                release_registration.set()
                thread.join(timeout=5)

            self.assertFalse(thread.is_alive())
            if errors_a:
                raise errors_a[0]
            self.assertEqual(len(responses_a), 1)
            self.assertEqual(responses_a[0].status_code, 200, responses_a[0].text)
            self.assertIsNone(server._pair_session)
            self.assertEqual(calls["register"].call_count, 1)
            self.assertEqual(calls["device_session"].call_count, 1)
            self.assertEqual(calls["save_pairing"].call_count, 1)
            self.assertEqual(calls["issue"].call_count, 1)

            replay = TestClient(server.app).post("/api/v1/system/pair", json=payload)
            self.assertEqual(replay.status_code, 400, replay.text)
            self.assertEqual(replay.json().get("code"), "pairing_session_ended")
            self.assertEqual(calls["register"].call_count, 1)
            self.assertEqual(calls["device_session"].call_count, 1)
            self.assertEqual(calls["issue"].call_count, 1)


    def test_16_registration_conflict_ends_claim_without_reactivation(self):
        self._prepare_paired_laptop("laptop-claim02")
        self._seed_pair_session()
        payload = self._pair_payload()

        def other_account(*args):
            server._last_registration_failure = (
                "device_conflict",
                "This laptop is already registered to another active account.",
            )
            return False

        with self._mock_pairing_downstream(other_account) as calls:
            first = TestClient(server.app).post("/api/v1/system/pair", json=payload)
            self.assertEqual(first.status_code, 409, first.text)
            self.assertEqual(
                first.json().get("code"), "device_registered_to_other_account"
            )
            self.assertIsNone(server._pair_session)

            detail = str(first.json().get("detail", "")).lower()
            for forbidden in ("removed", "reactivate", "rollback", "success"):
                self.assertNotIn(forbidden, detail)

            # Decision 29: no automatic or user-triggered same-code retry
            # survives a failure response.
            retry = TestClient(server.app).post("/api/v1/system/pair", json=payload)
            self.assertEqual(retry.status_code, 400, retry.text)
            self.assertEqual(retry.json().get("code"), "pairing_session_ended")
            self.assertEqual(calls["register"].call_count, 1)
            calls["device_session"].assert_not_called()
            calls["issue"].assert_not_called()

    def test_17_unexpected_exception_ends_ambiguous_pairing_session(self):
        self._prepare_paired_laptop("laptop-claim03")
        self._seed_pair_session()
        payload = self._pair_payload()

        def unexpected_failure(*args):
            raise RuntimeError("controlled test exception")

        with self._mock_pairing_downstream(unexpected_failure) as calls:
            client = TestClient(server.app, raise_server_exceptions=False)
            first = client.post("/api/v1/system/pair", json=payload)
            self.assertEqual(first.status_code, 500, first.text)
            self.assertIsNone(server._pair_session)

            retry = client.post("/api/v1/system/pair", json=payload)
            self.assertEqual(retry.status_code, 400, retry.text)
            self.assertEqual(retry.json().get("code"), "pairing_session_ended")
            self.assertEqual(calls["register"].call_count, 1)
            calls["device_session"].assert_not_called()
            calls["issue"].assert_not_called()

    def test_18_expired_session_is_cleared_instead_of_released(self):
        self._prepare_paired_laptop("laptop-claim04")
        session = self._seed_pair_session()
        payload = self._pair_payload()

        def expire_during_registration(*args):
            session["expires"] = server._utcnow() - timedelta(seconds=1)
            server._last_registration_failure = (
                "device_conflict",
                "This laptop is already registered to another active account.",
            )
            return False

        with self._mock_pairing_downstream(expire_during_registration) as calls:
            first = TestClient(server.app).post("/api/v1/system/pair", json=payload)
            self.assertEqual(first.status_code, 409, first.text)
            self.assertEqual(
                first.json().get("code"), "device_registered_to_other_account"
            )
            self.assertIsNone(server._pair_session)

            retry = TestClient(server.app).post("/api/v1/system/pair", json=payload)
            self.assertEqual(retry.status_code, 400, retry.text)
            self.assertEqual(retry.json().get("code"), "pairing_session_ended")
            self.assertEqual(calls["register"].call_count, 1)

    def test_19_new_session_claim_is_not_globally_blocked(self):
        first = self._seed_pair_session("pair-claim-old", "111111")
        server.check_pairing_session_attempt("pair-claim-old", "111111", "testclient")
        self.assertTrue(first["in_progress"])

        second = self._seed_pair_session("pair-claim-new", "222222")
        server.check_pairing_session_attempt("pair-claim-new", "222222", "testclient")
        self.assertTrue(second["in_progress"])

        # Late cleanup from the old request cannot disturb the replacement.
        server._release_pairing_session_claim("pair-claim-old")
        self.assertIs(server._pair_session, second)
        self.assertTrue(second["in_progress"])
        server._release_pairing_session_claim("pair-claim-new")
        self.assertFalse(second["in_progress"])

    def test_20_bare_409_registration_is_never_classified_as_removal(self):
        server._last_registration_failure = None

        server._record_registration_failure(
            _FakeResponse(409, None, "Conflict")
        )

        kind, detail = server._last_registration_failure
        self.assertEqual(kind, "device_conflict")
        self.assertEqual(detail, "Conflict")

        with self.assertRaises(server.CodedHTTPException) as raised:
            server.raise_registration_error()

        self.assertEqual(raised.exception.status_code, 409)
        self.assertEqual(
            raised.exception.code, "device_registered_to_other_account"
        )
        text = str(raised.exception.detail).lower()
        for forbidden in ("removed", "reactivate", "rollback", "success"):
            self.assertNotIn(forbidden, text)

    def test_21_coded_registration_conflict_is_read_from_the_envelope(self):
        server._record_registration_failure(
            _FakeResponse(
                409,
                {
                    "detail": "This laptop is already registered to another "
                    "active account.",
                    "code": "device_registered_to_other_account",
                },
            )
        )

        self.assertEqual(
            server._last_registration_failure[0], "device_conflict"
        )
        self.assertEqual(
            server._registration_code(
                _FakeResponse(
                    409,
                    {"code": "device_registered_to_other_account"},
                )
            ),
            "device_registered_to_other_account",
        )

    def test_22_invalid_check_code_is_machine_readable(self):
        server._pairing_sources.clear()
        server._pairing_code_wrong = 0
        self._seed_pair_session()

        with self.assertRaises(server.HTTPException) as raised:
            server.check_pairing_session_attempt(
                "pair-claim-1", "999999", "testclient"
            )

        self.assertEqual(raised.exception.status_code, 400)
        self.assertEqual(raised.exception.code, "pairing_code_invalid")

    def test_23_recovery_prefixed_refusal_passes_through_and_ends_session(self):
        self._prepare_paired_laptop("laptop-claim05")
        self._seed_pair_session()
        payload = self._pair_payload()
        payload["recovery"] = {
            "attempt_secret": "test-only-recovery-secret",
            "phone_device_id": "test-phone-1",
        }

        refusal = server.CodedHTTPException(
            status_code=409,
            code="recovery_already_started",
            detail="This pairing recovery is already running.",
        )

        with self._mock_pairing_downstream():
            with (
                mock.patch.object(
                    server.pairing_recovery,
                    "parse_pairing_recovery",
                    return_value={
                        "attempt_secret": "test-only-recovery-secret",
                        "phone_device_id": "test-phone-1",
                    },
                ),
                mock.patch.object(
                    server.PairingRecovery, "begin", side_effect=refusal
                ),
            ):
                response = TestClient(server.app).post(
                    "/api/v1/system/pair", json=payload
                )

        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(
            response.json().get("code"), "recovery_already_started"
        )
        self.assertIsNone(server._pair_session)


    def test_23b_abandoned_account_call_is_attributed_in_the_log(self):
        """A 503 from /pair must say which account call was abandoned.

        The coded reason lives in the response body only. Without a log line
        naming the step, the account's status and how long the call ran, the
        operator cannot tell a timeout the account is still executing from a
        definite refusal, which is exactly the distinction that decides
        whether Resume pairing may simply continue.
        """
        self._prepare_paired_laptop("laptop-claim06")
        self._seed_pair_session()
        payload = self._pair_payload()
        payload["recovery"] = {
            "attempt_secret": "test-only-recovery-secret",
            "phone_device_id": "test-phone-1",
        }

        failure = server.pairing_recovery.RecoveryError(
            0, "recovery_unreachable", cause="ReadTimeout", elapsed=45.4
        )

        class _StalledClient:
            def intent(self, attempt_id, step, key, evidence, work):
                raise failure

        def _stalled_recovery(*args, **kwargs):
            return server.PairingRecovery(
                client=_StalledClient(),
                attempt={"attempt_id": "attempt-claim06", "device_id": "laptop-claim06"},
                work="test-work-authorization",
                phase="initial",
            )

        with self._mock_pairing_downstream():
            with (
                mock.patch.object(
                    server.pairing_recovery,
                    "parse_pairing_recovery",
                    return_value={
                        "attempt_secret": "test-only-recovery-secret",
                        "phone_device_id": "test-phone-1",
                    },
                ),
                mock.patch.object(
                    server.PairingRecovery, "begin", side_effect=_stalled_recovery
                ),
            ):
                with self.assertLogs(server.logger, level="WARNING") as logged:
                    response = TestClient(server.app).post(
                        "/api/v1/system/pair", json=payload
                    )

        text = "\n".join(logged.output)
        self.assertEqual(response.status_code, 503, response.text)
        self.assertEqual(response.json().get("code"), "recovery_unreachable")
        self.assertIn(server.pairing_recovery.STEP_DEVICE, text)
        self.assertIn("unknown", text)
        self.assertIn("45.4s", text)
        self.assertIn("ReadTimeout", text)
        # Attribution must never leak the work authorization or the secret.
        self.assertNotIn("test-work-authorization", text)
        self.assertNotIn("test-only-recovery-secret", text)
        self.assertIsNone(server._pair_session)

    def test_23c_definite_recovery_refusal_is_attributed_in_the_log(self):
        """A refusal is logged as a refusal, not as an unknown outcome.

        Here the account answered, so the outcome is established: the log must
        not suggest the pairing is still running, and no transport cause may
        be invented for a call the account answered.
        """
        self._prepare_paired_laptop("laptop-claim07")
        self._seed_pair_session()
        payload = self._pair_payload()
        payload["recovery"] = {
            "attempt_secret": "test-only-recovery-secret",
            "phone_device_id": "test-phone-1",
        }

        refusal = server.pairing_recovery.RecoveryError(
            409, "recovery_secret_mismatch", elapsed=0.2
        )

        class _RefusingClient:
            def intent(self, attempt_id, step, key, evidence, work):
                raise refusal

        def _refusing_recovery(*args, **kwargs):
            return server.PairingRecovery(
                client=_RefusingClient(),
                attempt={"attempt_id": "attempt-claim07", "device_id": "laptop-claim07"},
                work="test-work-authorization",
                phase="initial",
            )

        with self._mock_pairing_downstream():
            with (
                mock.patch.object(
                    server.pairing_recovery,
                    "parse_pairing_recovery",
                    return_value={
                        "attempt_secret": "test-only-recovery-secret",
                        "phone_device_id": "test-phone-1",
                    },
                ),
                mock.patch.object(
                    server.PairingRecovery, "begin", side_effect=_refusing_recovery
                ),
            ):
                with self.assertLogs(server.logger, level="WARNING") as logged:
                    response = TestClient(server.app).post(
                        "/api/v1/system/pair", json=payload
                    )

        text = "\n".join(logged.output)
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json().get("code"), "recovery_secret_mismatch")
        self.assertIn(server.pairing_recovery.STEP_DEVICE, text)
        self.assertIn("refused", text)
        self.assertIn("0.2s", text)
        self.assertNotIn("unknown", text)
        self.assertNotIn("transport", text)
        self.assertIsNone(server._pair_session)

    # ---------- Package C: laptop-wide single pairing transaction ----------

    def test_19b_pair_start_refuses_a_second_phone_while_a_live_session_exists(self):
        """Scope B: a live session is permission to hold the pairing."""

        self._seed_pair_session("pair-claim-old", "111111")

        with (
            mock.patch.object(server, "_lan_cert_sha256", "ab" * 32),
            mock.patch.object(server, "pairing_source", return_value="other-phone"),
        ):
            response = TestClient(server.app).post("/api/v1/system/pair/start")

        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json().get("code"), "pairing_in_progress")
        self.assertEqual(
            response.headers.get("X-JCloud-Error"), "pairing_in_progress"
        )
        self.assertIsNotNone(server._pair_session)
        self.assertEqual(server._pair_session["id"], "pair-claim-old")

    def test_19c_pair_start_lets_the_owning_phone_restart_its_session(self):
        """A retry from the same source must not need the TTL to run out."""

        self._seed_pair_session("pair-claim-old", "111111")

        with mock.patch.object(server, "_lan_cert_sha256", "ab" * 32):
            response = TestClient(server.app).post("/api/v1/system/pair/start")

        self.assertEqual(response.status_code, 200, response.text)
        self.assertIsNotNone(server._pair_session)
        self.assertNotEqual(server._pair_session["id"], "pair-claim-old")

    def test_24_competing_pairing_routes_are_refused_while_a_transaction_holds_the_lock(
        self,
    ):
        """One /pair executes; start, resume and reveal are refused as busy."""

        self._prepare_paired_laptop()
        self._seed_pair_session()
        payload = self._pair_payload()
        entered_registration = threading.Event()
        release_registration = threading.Event()

        def paused_registration(*args):
            entered_registration.set()
            if not release_registration.wait(timeout=5):
                raise RuntimeError("Test timed out waiting to release request A")
            return True

        def run_request_a():
            TestClient(server.app).post("/api/v1/system/pair", json=payload)

        with self._mock_pairing_downstream(paused_registration) as calls:
            thread = threading.Thread(target=run_request_a)
            thread.start()
            try:
                self.assertTrue(entered_registration.wait(timeout=3))

                with (
                    mock.patch.object(server, "_lan_cert_sha256", "ab" * 32),
                    mock.patch.object(
                        server, "pairing_source", return_value="other-phone"
                    ),
                ):
                    start = TestClient(server.app).post(
                        "/api/v1/system/pair/start"
                    )

                resume = TestClient(server.app).post(
                    "/api/v1/system/pair/resume",
                    json={
                        "attempt_id": "attempt-1",
                        "ticket": "ticket-1",
                        "user_token": "token-1",
                    },
                )

                reveal = TestClient(server.app).post(
                    "/api/v1/system/pair/reveal",
                    json={
                        "session_id": "pair-claim-1",
                        "phone_nonce": "00" * 32,
                    },
                )

                for response in (start, resume, reveal):
                    self.assertEqual(response.status_code, 409, response.text)
                    self.assertEqual(
                        response.json().get("code"), "pairing_in_progress"
                    )
                    self.assertEqual(
                        response.headers.get("X-JCloud-Error"),
                        "pairing_in_progress",
                    )

                # Nothing ran behind the refusal.
                self.assertEqual(calls["register"].call_count, 1)
                calls["device_session"].assert_not_called()
                calls["save_pairing"].assert_not_called()
                calls["transfer"].assert_not_called()
                calls["issue"].assert_not_called()
            finally:
                release_registration.set()
                thread.join(timeout=5)

        self.assertFalse(thread.is_alive())

    def test_25_lock_is_released_after_success_failure_and_exception(self):
        with server._pairing_transaction():
            pass

        with self.assertRaises(server.CodedHTTPException):
            with server._pairing_transaction():
                raise server._busy_pairing_error()

        with self.assertRaises(RuntimeError):
            with server._pairing_transaction():
                raise RuntimeError("boom")

        # Usable again after every exit path, including an unexpected error.
        with server._pairing_transaction():
            pass

    def test_26_competing_transaction_is_refused_without_waiting(self):
        with server._pairing_transaction():
            with self.assertRaises(server.CodedHTTPException) as raised:
                with server._pairing_transaction():
                    pass

        self.assertEqual(raised.exception.status_code, 409)
        self.assertEqual(raised.exception.code, "pairing_in_progress")


    # ----------------------------------------------------------------
    # A refused pairing must change no credential (measured defect:
    # account B's token was persisted while the laptop stayed paired to A).
    # ----------------------------------------------------------------

    def _refused_registration(self):
        def other_account(*args):
            server._last_registration_failure = (
                "device_conflict",
                "This laptop is already registered to another active account.",
            )
            return False

        return other_account

    @contextmanager
    def _pairing_with_real_token_storage(self, register_side_effect, saved_token):
        """Patch the online calls but keep the real token read/write.

        Every other pairing test mocks save_online_user_token, which would
        hide exactly the defect these tests exist for.
        """
        with (
            mock.patch.object(
                server,
                "get_online_user",
                return_value={"id": 999, "username": "pkgd_beta"},
            ),
            mock.patch.object(
                server,
                "register_with_online_backend",
                side_effect=register_side_effect,
            ) as register,
            mock.patch.object(server, "get_tunnel_url", return_value=None),
            mock.patch.object(
                server, "request_online_refresh_token"
            ) as device_session,
            mock.patch.object(server, "try_pair_device") as transfer,
            mock.patch.object(server, "issue_session") as issue,
            mock.patch.object(server, "_online_user_token", saved_token),
            mock.patch.object(server, "_lan_cert_sha256", "ab" * 32),
        ):
            yield {
                "register": register,
                "device_session": device_session,
                "transfer": transfer,
                "issue": issue,
            }

    def test_27_refused_cross_account_pairing_keeps_the_paired_account_token(self):
        user_id, _device_pk = self._prepare_paired_laptop("laptop-refused01")
        server.save_online_user_token("token-of-account-a")
        self.assertEqual(
            server._read_secret(server.ONLINE_TOKEN_FILE), "token-of-account-a"
        )

        self._seed_pair_session("pair-refused-1", "123456")
        payload = self._pair_payload("pair-refused-1", "123456")

        with self._pairing_with_real_token_storage(
            self._refused_registration(), "token-of-account-a"
        ) as calls:
            response = TestClient(server.app).post(
                "/api/v1/system/pair", json=payload
            )

            self.assertEqual(response.status_code, 409, response.text)
            self.assertEqual(
                response.json().get("code"), "device_registered_to_other_account"
            )

            # Neither the in-memory identity nor the file changed.
            self.assertEqual(server._online_user_token, "token-of-account-a")
            self.assertEqual(
                server._read_secret(server.ONLINE_TOKEN_FILE),
                "token-of-account-a",
            )

            calls["register"].assert_called_once()
            calls["device_session"].assert_not_called()
            calls["transfer"].assert_not_called()
            calls["issue"].assert_not_called()

        self.assertEqual(
            server.load_pairing_record(),
            {"local_user_id": user_id, "online_user_id": 102},
        )

    def test_28_refused_pairing_on_an_unpaired_laptop_leaves_no_token(self):
        if os.path.exists(server.ONLINE_TOKEN_FILE):
            os.remove(server.ONLINE_TOKEN_FILE)

        self._seed_pair_session("pair-refused-2", "123456")
        payload = self._pair_payload("pair-refused-2", "123456")

        with self._pairing_with_real_token_storage(
            self._refused_registration(), None
        ) as calls:
            response = TestClient(server.app).post(
                "/api/v1/system/pair", json=payload
            )

            self.assertEqual(response.status_code, 409, response.text)
            self.assertIsNone(server._online_user_token)
            self.assertIsNone(server._read_secret(server.ONLINE_TOKEN_FILE))

            calls["register"].assert_called_once()
            calls["device_session"].assert_not_called()

        self.assertIsNone(server.load_pairing_record())

    def test_29_successful_pairing_still_commits_the_new_token(self):
        self._prepare_paired_laptop("laptop-commit01")
        server.save_online_user_token("token-of-account-a")

        self._seed_pair_session("pair-commit-1", "123456")
        payload = self._pair_payload("pair-commit-1", "123456")

        with (
            mock.patch.object(
                server,
                "get_online_user",
                return_value={"id": 102, "username": "claim-owner"},
            ),
            mock.patch.object(
                server, "register_with_online_backend", return_value=True
            ),
            mock.patch.object(server, "get_tunnel_url", return_value=None),
            mock.patch.object(
                server,
                "request_online_refresh_token",
                return_value="test-refresh-token",
            ),
            mock.patch.object(
                server, "try_pair_device", wraps=server.try_pair_device
            ),
            mock.patch.object(
                server, "issue_session", wraps=server.issue_session
            ),
            mock.patch.object(server, "_online_user_token", None),
            mock.patch.object(server, "_lan_cert_sha256", "ab" * 32),
        ):
            response = TestClient(server.app).post(
                "/api/v1/system/pair", json=payload
            )

            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(server._online_user_token, "test-online-token")
            self.assertEqual(
                server._read_secret(server.ONLINE_TOKEN_FILE),
                "test-online-token",
            )


if __name__ == "__main__":
    unittest.main()
