"""Focused tests for _write_secret() token preservation behavior.

Verifies that a failed protected write NEVER destroys the previously
saved secret file, and that the allow_unprotected device-ID path still
works as before.

Run with:
    python -m unittest test_secret_storage -v
"""

import os
import tempfile
import unittest
from unittest import mock

TEST_DATA_DIR = os.environ.get("JCLOUD_TEST_DATA_DIR")

if not TEST_DATA_DIR:
    TEST_DATA_DIR = tempfile.mkdtemp(prefix="jcloud_secret_test_")
    os.environ["JCLOUD_TEST_DATA_DIR"] = TEST_DATA_DIR


def _patch_server_constants():
    os.environ["MY_CLOUD_USER_DATA_DIR"] = TEST_DATA_DIR
    os.environ["USER_DATA_DIR"] = TEST_DATA_DIR
    db_path = os.path.join(TEST_DATA_DIR, "test.db").replace("\\", "/")
    os.environ["DATABASE_URL"] = f"sqlite:///{db_path}"


_patch_server_constants()

import server  # noqa: E402


def _assert_isolated_test_data():
    allowed = os.path.realpath(TEST_DATA_DIR)
    resolved = os.path.realpath(server.USER_DATA_DIR)

    if os.path.commonpath([resolved, allowed]) != allowed:
        raise AssertionError("Credentials escaped the test temp dir.")

    for path in (
        server.DEVICE_ID_FILE,
        server.REFRESH_TOKEN_FILE,
        server.PAIRING_STATE_FILE,
    ):
        if os.path.commonpath([os.path.realpath(path), allowed]) != allowed:
            raise AssertionError(f"Credential path {path!r} escapes the temp dir.")


def setUpModule():
    _assert_isolated_test_data()


def _read_file_bytes(path):
    with open(path, "rb") as f:
        return f.read()


class WriteSecretTest(unittest.TestCase):
    """_write_secret() must preserve the existing file on any failure."""

    def setUp(self):
        _assert_isolated_test_data()

        for path in (
            server.DEVICE_ID_FILE,
            server.REFRESH_TOKEN_FILE,
            server.PAIRING_STATE_FILE,
        ):
            if os.path.exists(path):
                os.remove(path)

        self.value_a = "token-value-A"
        self.value_b = "token-value-B"

        # Write a first protected token so we have an existing file.
        server._write_secret(server.REFRESH_TOKEN_FILE, self.value_a)
        self.before_bytes = _read_file_bytes(server.REFRESH_TOKEN_FILE)

    def tearDown(self):
        server._online_user_token = None
        server._online_refresh_token = None

        for path in (
            server.DEVICE_ID_FILE,
            server.REFRESH_TOKEN_FILE,
            server.PAIRING_STATE_FILE,
        ):
            if os.path.exists(path):
                os.remove(path)

    # ---------- happy path ----------

    def test_successful_write_replaces_previous_value(self):
        server._write_secret(server.REFRESH_TOKEN_FILE, self.value_b)
        self.assertEqual(server._read_secret(server.REFRESH_TOKEN_FILE), self.value_b)

    def test_successful_write_changes_file_bytes(self):
        server._write_secret(server.REFRESH_TOKEN_FILE, self.value_b)
        after_bytes = _read_file_bytes(server.REFRESH_TOKEN_FILE)
        self.assertNotEqual(self.before_bytes, after_bytes)
        self.assertTrue(after_bytes.startswith(server.DPAPI_MAGIC))

    # ---------- DPAPI encryption failure preserves existing file ----------

    def test_dpapi_encrypt_failure_preserves_existing_file(self):
        with mock.patch.object(server, "_dpapi_encrypt", return_value=None):
            with self.assertRaises(server.SecretStorageError):
                server._write_secret(server.REFRESH_TOKEN_FILE, self.value_b)

        # Existing file must be byte-for-byte unchanged.
        after_bytes = _read_file_bytes(server.REFRESH_TOKEN_FILE)
        self.assertEqual(self.before_bytes, after_bytes)
        self.assertEqual(server._read_secret(server.REFRESH_TOKEN_FILE), self.value_a)

    # ---------- temp-file write failure preserves existing file ----------

    def test_temp_file_write_failure_preserves_existing_file(self):
        def failing_open(*args, **kwargs):
            raise OSError("disk full")

        with mock.patch("builtins.open", side_effect=failing_open):
            with self.assertRaises(server.SecretStorageError):
                server._write_secret(server.REFRESH_TOKEN_FILE, self.value_b)

        after_bytes = _read_file_bytes(server.REFRESH_TOKEN_FILE)
        self.assertEqual(self.before_bytes, after_bytes)
        self.assertEqual(server._read_secret(server.REFRESH_TOKEN_FILE), self.value_a)

    # ---------- os.replace failure preserves existing file ----------

    def test_os_replace_failure_preserves_existing_file(self):
        def failing_replace(src, dst):
            raise OSError("cross-device link")

        with mock.patch("os.replace", side_effect=failing_replace):
            with self.assertRaises(server.SecretStorageError):
                server._write_secret(server.REFRESH_TOKEN_FILE, self.value_b)

        after_bytes = _read_file_bytes(server.REFRESH_TOKEN_FILE)
        self.assertEqual(self.before_bytes, after_bytes)
        self.assertEqual(server._read_secret(server.REFRESH_TOKEN_FILE), self.value_a)

    # ---------- no plaintext fallback for secrets ----------

    def test_no_plaintext_fallback_for_refresh_token(self):
        with mock.patch.object(server, "_dpapi_encrypt", return_value=None):
            with self.assertRaises(server.SecretStorageError):
                server._write_secret(server.REFRESH_TOKEN_FILE, self.value_b)

        # File must still be DPAPI-encrypted, not plaintext.
        raw = _read_file_bytes(server.REFRESH_TOKEN_FILE)
        self.assertTrue(raw.startswith(server.DPAPI_MAGIC))
        self.assertEqual(server._read_secret(server.REFRESH_TOKEN_FILE), self.value_a)

    # ---------- allow_unprotected device-ID behavior unchanged ----------

    def test_allow_unprotected_device_id_writes_plain_file(self):
        # Force protection to fail so the allow_unprotected branch runs.
        with mock.patch.object(server, "_dpapi_encrypt", return_value=None):
            device_id = "laptop-test12345"
            server._write_secret(server.DEVICE_ID_FILE, device_id, allow_unprotected=True)

        raw = _read_file_bytes(server.DEVICE_ID_FILE)
        self.assertEqual(raw.decode("utf-8"), device_id)
        self.assertFalse(raw.startswith(server.DPAPI_MAGIC))

    def test_allow_unprotected_overwrites_existing(self):
        with mock.patch.object(server, "_dpapi_encrypt", return_value=None):
            first = "laptop-first"
            second = "laptop-second"
            server._write_secret(server.DEVICE_ID_FILE, first, allow_unprotected=True)
            server._write_secret(server.DEVICE_ID_FILE, second, allow_unprotected=True)

        raw = _read_file_bytes(server.DEVICE_ID_FILE)
        self.assertEqual(raw.decode("utf-8"), second)

    # ---------- intentional empty-token writes still work ----------

    def test_empty_token_write_replaces_previous(self):
        # Revocation path writes "" to clear a token.
        server._write_secret(server.REFRESH_TOKEN_FILE, "")
        self.assertEqual(server._read_secret(server.REFRESH_TOKEN_FILE), "")

    def test_empty_token_write_after_failure_preserves_existing(self):
        with mock.patch.object(server, "_dpapi_encrypt", return_value=None):
            with self.assertRaises(server.SecretStorageError):
                server._write_secret(server.REFRESH_TOKEN_FILE, "")

        self.assertEqual(server._read_secret(server.REFRESH_TOKEN_FILE), self.value_a)


if __name__ == "__main__":
    unittest.main()
