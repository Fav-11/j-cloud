"""test_download_resume.py — resumable Range continuation for downloads.

Part 2 / B2 of RELAY_DOWNLOAD_STABILITY_FIX_DESIGN.md: a download whose
body dies mid-transfer (a relay session close, a dropped phone
connection) can continue from the byte the phone already holds instead
of restarting from zero. The server proves the continuation belongs to
the transfer that already paid with a resume token, and charges no
second allowance.

No database server, no network and no FastAPI startup beyond the tests
themselves: the session dependency is overridden, the path gate and
usage call are mocked, and the files live in an isolated temp data dir.

Run with:

    python -m unittest test_download_resume -v
"""

import os
import tempfile
import unittest
from unittest import mock

TEST_DATA_DIR = os.environ.get("JCLOUD_TEST_DATA_DIR")

if not TEST_DATA_DIR:
    TEST_DATA_DIR = tempfile.mkdtemp(prefix="jcloud_download_resume_test_")
    os.environ["JCLOUD_TEST_DATA_DIR"] = TEST_DATA_DIR

os.environ["MY_CLOUD_USER_DATA_DIR"] = TEST_DATA_DIR
os.environ["USER_DATA_DIR"] = TEST_DATA_DIR
os.environ["DATABASE_URL"] = (
    "sqlite:///" + os.path.join(TEST_DATA_DIR, "test.db").replace("\\", "/")
)

import server  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

_TOKEN_HEADER = "x-jcloud-download-token"

_PREMIUM = {"allowed": True, "plan": "PREMIUM", "unlimited": True}


class DownloadResumeTest(unittest.TestCase):
    def setUp(self):
        allowed = os.path.realpath(TEST_DATA_DIR)
        resolved = os.path.realpath(server.USER_DATA_DIR)

        if os.path.commonpath([resolved, allowed]) != allowed:
            raise AssertionError(
                f"Refusing to run: {resolved!r} escaped {allowed!r}."
            )

        self.payload = os.urandom(64 * 1024 + 517)
        self.file_path = os.path.join(TEST_DATA_DIR, "resume.bin")

        with open(self.file_path, "wb") as handle:
            handle.write(self.payload)

        server.app.dependency_overrides[server.require_subscription_access] = (
            lambda: mock.Mock(username="resume-owner")
        )
        server.app.dependency_overrides[server.get_db] = lambda: None

        self.allowed = mock.patch.object(
            server, "is_path_allowed", return_value=True
        ).start()

        self.consume = mock.patch.object(
            server, "consume_online_usage", return_value=dict(_PREMIUM)
        ).start()

        self.client = TestClient(server.app)

    def tearDown(self):
        mock.patch.stopall()
        server.app.dependency_overrides.clear()
        server._download_resume_tokens.clear()

        try:
            os.remove(self.file_path)
        except OSError:
            pass

    # ------------------------------------------------------------- helpers

    def _download(self, **kwargs):
        return self.client.get(
            "/api/v1/files/download",
            params={"file_path": self.file_path},
            **kwargs,
        )

    def _write(self, name, data):
        path = os.path.join(TEST_DATA_DIR, name)

        with open(path, "wb") as handle:
            handle.write(data)

        return path

    def _start(self):
        """A fresh transfer: the request that pays the allowance."""

        response = self._download()

        self.assertEqual(response.status_code, 200)
        self.assertIn("x-jcloud-download-token", response.headers)

        return response.headers["x-jcloud-download-token"]

    def _resume(self, start, token):
        return self._download(
            headers={"Range": f"bytes={start}-", _TOKEN_HEADER: token}
        )

    # -------------------------------------------------- the paid transfer

    def test_first_download_issues_a_token_and_charges_the_allowance(self):
        token = self._start()

        self.assertTrue(token)

        self.consume.assert_called_once()
        self.assertEqual(self.consume.call_args.args[0], "download")

    def test_a_bounded_seek_range_still_works_without_a_token(self):
        response = self._download(headers={"Range": "bytes=10-19"})

        self.assertEqual(response.status_code, 206)
        self.assertEqual(response.content, self.payload[10:20])
        self.assertEqual(
            response.headers["content-range"],
            f"bytes 10-19/{len(self.payload)}",
        )

    # ------------------------------------------------------- continuation

    def test_continuation_with_the_token_serves_the_rest_without_paying_again(self):
        token = self._start()
        self.consume.reset_mock()

        response = self._resume(1024, token)

        self.assertEqual(response.status_code, 206)
        self.assertEqual(response.content, self.payload[1024:])
        self.assertEqual(
            response.headers["content-range"],
            f"bytes 1024-{len(self.payload) - 1}/{len(self.payload)}",
        )
        self.assertTrue(response.headers["x-jcloud-download-token"])

        # The initial request already paid; a continuation never does.
        self.consume.assert_not_called()

    def test_continuation_returns_a_fresh_token_for_the_next_drop(self):
        first = self._start()

        second = self._resume(0, first).headers["x-jcloud-download-token"]

        self.assertTrue(second)
        self.assertNotEqual(first, second)

        # The new token continues the transfer too.
        response = self._resume(2048, second)

        self.assertEqual(response.status_code, 206)
        self.assertEqual(response.content, self.payload[2048:])

    def test_a_second_drop_in_one_transfer_still_pays_once(self):
        token = self._start()

        for start in (512, 2048, 4096):
            response = self._resume(start, token)

            self.assertEqual(response.status_code, 206)
            token = response.headers["x-jcloud-download-token"]

        self.consume.assert_called_once()

    # ------------------------------------------------------------ refusals

    def test_continuation_without_a_token_is_refused(self):
        self._start()

        response = self._resume(1024, "")

        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["code"], "download_session_invalid")
        self.assertNotIn(self.payload[1024:], response.content)

    def test_continuation_with_a_forged_token_is_refused(self):
        self._start()

        forged = "9999999999." + "a" * 16 + "." + "b" * 64

        response = self._resume(1024, forged)

        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["code"], "download_session_invalid")

    def test_a_played_back_token_is_refused(self):
        # Single-transfer: the token that was already spent by a
        # continuation cannot be replayed to start another one.
        token = self._start()

        first = self._resume(1024, token)

        self.assertEqual(first.status_code, 206)

        replay = self._resume(1024, token)

        self.assertEqual(replay.status_code, 403)
        self.assertEqual(replay.json()["code"], "download_session_invalid")

    def test_a_token_is_not_carried_across_to_another_file(self):
        token = self._start()
        other = self._write("other.bin", b"x" * 512)

        response = self.client.get(
            "/api/v1/files/download",
            params={"file_path": other},
            headers={"Range": "bytes=64-", _TOKEN_HEADER: token},
        )

        self.assertEqual(response.status_code, 403)

    def test_a_token_dies_with_the_file_it_was_issued_for(self):
        token = self._start()

        with open(self.file_path, "ab") as handle:
            handle.write(b"changed")

        response = self._resume(1024, token)

        self.assertEqual(response.status_code, 403)

        with open(self.file_path, "wb") as handle:
            handle.write(self.payload)

    def test_an_expired_token_is_refused(self):
        with mock.patch.object(server, "DOWNLOAD_RESUME_TTL_SECONDS", -1):
            token = self._start()

        response = self._resume(1024, token)

        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["code"], "download_session_invalid")

    def test_a_continuation_past_the_end_is_spent_and_answered_416(self):
        token = self._start()

        response = self._resume(len(self.payload), token)

        self.assertEqual(response.status_code, 416)
        # The token is spent, not replayed: a further continuation is
        # refused rather than served again.
        again = self._resume(len(self.payload), token)

        self.assertEqual(again.status_code, 403)
        self.assertEqual(again.json()["code"], "download_session_invalid")

    def test_the_path_gate_still_runs_before_the_token_is_read(self):
        self.allowed.return_value = False

        with self.assertLogs("j_cloud", level="WARNING") as captured:
            response = self._resume(1024, "anything")

        self.assertEqual(response.status_code, 403)
        self.assertIn("detail", response.json())
        self.assertNotIn(
            "code", response.json(), "the gate refused it, not the token"
        )
        self.assertIn("outside allowed folders", "\n".join(captured.output))

    # ------------------------------------------------------------- helpers

    def test_the_token_store_stays_bounded(self):
        nonces = [f"nonce{i}" for i in range(server.DOWNLOAD_RESUME_MAX_ENTRIES + 5)]

        server._download_resume_tokens.clear()

        with mock.patch.object(
            server.secrets, "token_hex", side_effect=nonces
        ):
            for _ in nonces:
                server._issue_download_resume_token(
                    "resume-owner",
                    server._canonical_path(self.file_path),
                    len(self.payload),
                    os.stat(self.file_path).st_mtime_ns,
                )

        self.assertLessEqual(
            len(server._download_resume_tokens),
            server.DOWNLOAD_RESUME_MAX_ENTRIES,
        )

    def test_a_rotated_token_keeps_the_same_binding(self):
        token = self._start()
        canonical = server._canonical_path(self.file_path)
        owner = "resume-owner"
        size = len(self.payload)
        mtime = os.stat(self.file_path).st_mtime_ns

        nonce = server._lookup_download_resume_token(
            token, owner, canonical, size, mtime
        )

        self.assertIsNotNone(nonce)

        server._revoke_download_resume_token(nonce)

        self.assertIsNone(
            server._lookup_download_resume_token(token, owner, canonical, size, mtime)
        )