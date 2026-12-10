"""test_upload_resume.py — resumable upload sessions (U1-plain).

A relay session that dies mid-body truncates an upload. Instead of
restarting from zero, the phone opens a session, streams raw bytes with a
token, and after a drop asks the server how many bytes it durably holds
before continuing from that offset. The server never trusts a
client-supplied offset, never commits a partial file, and charges the
daily allowance exactly once, after the atomic commit.

See RELAY_UPLOAD_RESUME_REPORT.md. No database server, no network and no
FastAPI startup beyond the tests themselves: the session dependency is
overridden, the path gate and usage calls are mocked, and the files live
in an isolated temp data dir.

Run with:

    python -m unittest test_upload_resume -v
"""

import os
import tempfile
import unittest
from unittest import mock

TEST_DATA_DIR = os.environ.get("JCLOUD_TEST_DATA_DIR")

if not TEST_DATA_DIR:
    TEST_DATA_DIR = tempfile.mkdtemp(prefix="jcloud_upload_resume_test_")
    os.environ["JCLOUD_TEST_DATA_DIR"] = TEST_DATA_DIR

os.environ["MY_CLOUD_USER_DATA_DIR"] = TEST_DATA_DIR
os.environ["USER_DATA_DIR"] = TEST_DATA_DIR
os.environ["DATABASE_URL"] = (
    "sqlite:///" + os.path.join(TEST_DATA_DIR, "test.db").replace("\\", "/")
)

import server  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

_TOKEN_HEADER = "x-jcloud-upload-token"

_PREMIUM = {"allowed": True, "plan": "PREMIUM", "unlimited": True}


class UploadResumeTest(unittest.TestCase):
    def setUp(self):
        allowed = os.path.realpath(TEST_DATA_DIR)
        resolved = os.path.realpath(server.USER_DATA_DIR)

        if os.path.commonpath([resolved, allowed]) != allowed:
            raise AssertionError(
                f"Refusing to run: {resolved!r} escaped {allowed!r}."
            )

        self.payload = os.urandom(64 * 1024 + 517)

        server.app.dependency_overrides[server.require_subscription_access] = (
            lambda: mock.Mock(username="upload-owner")
        )
        server.app.dependency_overrides[server.get_db] = lambda: None

        self.allowed = mock.patch.object(
            server, "is_path_allowed", return_value=True
        ).start()

        self.allowance = mock.patch.object(
            server, "check_online_usage_allowance", return_value=None
        ).start()

        self.consume = mock.patch.object(
            server, "consume_online_usage", return_value=dict(_PREMIUM)
        ).start()

        self.client = TestClient(server.app)

        self.name = f"upload-{self._testMethodName}.bin"
        self.target = os.path.join(TEST_DATA_DIR, self.name)

    def tearDown(self):
        mock.patch.stopall()
        server.app.dependency_overrides.clear()
        server._upload_resume_sessions.clear()

        for entry in os.listdir(TEST_DATA_DIR):
            if entry.startswith(".part-") or entry == self.name:
                try:
                    os.remove(os.path.join(TEST_DATA_DIR, entry))
                except OSError:
                    pass

    # ------------------------------------------------------------- helpers

    def _create(self, size=None, name=None):
        response = self.client.post(
            "/api/v1/files/upload/session",
            json={
                "filename": name or self.name,
                "destination_directory": TEST_DATA_DIR,
                "size": len(self.payload) if size is None else size,
            },
        )

        return response

    def _token_from(self, response):
        return response.headers[_TOKEN_HEADER]

    def _start(self):
        response = self._create()

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["offset"], 0)

        token = self._token_from(response)

        self.assertTrue(token)

        return token

    def _put(self, token, data):
        return self.client.put(
            "/api/v1/files/upload/session",
            content=data,
            headers={_TOKEN_HEADER: token},
        )

    def _probe(self, token):
        return self.client.get(
            "/api/v1/files/upload/session",
            headers={_TOKEN_HEADER: token},
        )

    def _temps(self):
        return [n for n in os.listdir(TEST_DATA_DIR) if n.startswith(".part-")]

    # ------------------------------------------------------- session setup

    def test_create_session_issues_a_token_and_no_target_file(self):
        token = self._start()

        self.assertTrue(token)
        self.assertFalse(os.path.exists(self.target))
        self.assertEqual(len(self._temps()), 1)
        # Temp files are dotfiles, hidden from the listing by server.py.
        self.assertTrue(self._temps()[0].startswith(".part-"))

    def test_create_rejects_an_oversized_declared_size(self):
        response = self._create(size=server.MAX_UPLOAD_BYTES + 1)

        self.assertEqual(response.status_code, 413)

    def test_create_refuses_an_existing_target_without_touching_it(self):
        with open(self.target, "wb") as handle:
            handle.write(b"already here")

        response = self._create()

        self.assertEqual(response.status_code, 409)

        with open(self.target, "rb") as handle:
            self.assertEqual(handle.read(), b"already here")

    def test_the_path_gate_still_runs_on_session_creation(self):
        self.allowed.return_value = False

        with self.assertLogs("j_cloud", level="WARNING"):
            response = self._create()

        self.assertEqual(response.status_code, 403)

    # ------------------------------------------------- append and resume

    def test_append_partial_then_probe_reports_the_durable_offset(self):
        token = self._start()
        half = len(self.payload) // 2

        first = self._put(token, self.payload[:half])

        self.assertEqual(first.status_code, 200, first.text)
        self.assertFalse(first.json()["complete"])
        self.assertEqual(first.json()["offset"], half)
        self.assertFalse(os.path.exists(self.target), "a partial upload must not commit")

        rotated = self._token_from(first)

        probe = self._probe(rotated)

        self.assertEqual(probe.status_code, 200, probe.text)
        self.assertEqual(probe.json()["offset"], half)
        self.assertEqual(probe.json()["size"], len(self.payload))

    def test_resume_from_the_reported_offset_commits_and_pays_once(self):
        token = self._start()
        half = len(self.payload) // 2

        first = self._put(token, self.payload[:half])
        token = self._token_from(first)

        probe = self._probe(token)
        offset = probe.json()["offset"]
        token = self._token_from(probe)

        second = self._put(token, self.payload[offset:])

        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(second.json()["status"], "success")

        with open(self.target, "rb") as handle:
            self.assertEqual(handle.read(), self.payload)

        self.consume.assert_called_once()
        self.assertEqual(self.consume.call_args.args[0], "upload")
        self.assertEqual(self._temps(), [], "the temp file must be gone after commit")

    def test_a_short_body_is_not_committed_and_stays_resumable(self):
        token = self._start()

        response = self._put(token, self.payload[:1024])

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["complete"])
        self.assertFalse(os.path.exists(self.target))
        self.consume.assert_not_called()

        # The temp holds exactly the bytes received — the next probe can
        # resume from there.
        token = self._token_from(response)
        probe = self._probe(token)

        self.assertEqual(probe.json()["offset"], 1024)

    def test_an_empty_declared_file_commits_zero_bytes(self):
        response = self._create(size=0)
        token = self._token_from(response)

        done = self._put(token, b"")

        self.assertEqual(done.status_code, 200, done.text)
        self.assertTrue(os.path.exists(self.target))
        self.assertEqual(os.path.getsize(self.target), 0)

    # ------------------------------------------------------------ refusals

    def test_append_without_a_token_is_refused(self):
        self._start()

        response = self.client.put(
            "/api/v1/files/upload/session", content=self.payload
        )

        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["code"], "upload_session_invalid")

    def test_append_with_a_forged_token_is_refused(self):
        self._start()

        forged = "9999999999." + "a" * 16 + "." + "b" * 64

        response = self._put(forged, self.payload)

        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["code"], "upload_session_invalid")

    def test_a_played_back_token_is_refused(self):
        token = self._start()

        first = self._put(token, self.payload[:512])
        self.assertEqual(first.status_code, 200)

        replay = self._put(token, self.payload[512:])

        self.assertEqual(replay.status_code, 403)
        self.assertEqual(replay.json()["code"], "upload_session_invalid")

    def test_a_token_is_not_carried_across_to_another_user(self):
        token = self._start()

        server.app.dependency_overrides[server.require_subscription_access] = (
            lambda: mock.Mock(username="someone-else")
        )

        response = self._probe(token)

        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["code"], "upload_session_invalid")

    def test_an_expired_token_is_refused(self):
        with mock.patch.object(server, "UPLOAD_RESUME_TTL_SECONDS", -1):
            token = self._start()

        response = self._probe(token)

        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["code"], "upload_session_invalid")

    def test_a_target_created_mid_upload_is_refused_without_overwrite(self):
        token = self._start()

        with open(self.target, "wb") as handle:
            handle.write(b"raced")

        response = self._put(token, self.payload)

        self.assertEqual(response.status_code, 409)

        with open(self.target, "rb") as handle:
            self.assertEqual(handle.read(), b"raced")
        self.assertEqual(self._temps(), [], "the refused session's temp must be removed")

    def test_a_body_larger_than_the_declared_size_is_refused(self):
        response = self._create(size=10)
        token = self._token_from(response)

        over = self._put(token, b"x" * 20)

        self.assertEqual(over.status_code, 413)
        self.assertFalse(os.path.exists(self.target))
        self.assertEqual(self._temps(), [])

    def test_after_commit_the_session_token_is_dead(self):
        token = self._start()

        done = self._put(token, self.payload)
        self.assertEqual(done.status_code, 200)

        late = self._probe(token)

        self.assertEqual(late.status_code, 403)
        self.assertEqual(late.json()["code"], "upload_session_invalid")

    # ------------------------------------------------------------- helpers

    def test_the_session_store_stays_bounded(self):
        nonces = [f"nonce{i}" for i in range(server.UPLOAD_RESUME_MAX_ENTRIES + 5)]

        server._upload_resume_sessions.clear()

        with mock.patch.object(server.secrets, "token_hex", side_effect=nonces):
            for index in nonces:
                server._issue_upload_resume_token(
                    "upload-owner",
                    server._canonical_path(self.target),
                    len(self.payload),
                    os.path.join(TEST_DATA_DIR, f".part-{index}-{self.name}"),
                )

        self.assertLessEqual(
            len(server._upload_resume_sessions),
            server.UPLOAD_RESUME_MAX_ENTRIES,
        )

    def test_rotation_keeps_the_same_binding_and_temp(self):
        token = self._start()
        canonical = server._canonical_path(self.target)

        nonce = server._lookup_upload_resume_token(token, "upload-owner")

        self.assertIsNotNone(nonce)

        record = server._upload_session_record(nonce)
        self.assertEqual(record["path"], canonical)
        self.assertEqual(record["size"], len(self.payload))

        rotated = server._rotate_upload_resume_token(nonce, "upload-owner")

        self.assertIsNone(server._lookup_upload_resume_token(token, "upload-owner"))
        self.assertIsNotNone(server._lookup_upload_resume_token(rotated, "upload-owner"))


if __name__ == "__main__":
    unittest.main()
