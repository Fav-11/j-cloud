"""Tests for GET /api/v1/system/status.

Run with:
    python -m unittest test_system_status -v
"""

import os
import tempfile
import unittest
from unittest import mock

TEST_DATA_DIR = os.environ.get("JCLOUD_TEST_DATA_DIR")

if not TEST_DATA_DIR:
    TEST_DATA_DIR = tempfile.mkdtemp(prefix="jcloud_status_test_")
    os.environ["JCLOUD_TEST_DATA_DIR"] = TEST_DATA_DIR


def _patch_server_constants():
    os.environ["MY_CLOUD_USER_DATA_DIR"] = TEST_DATA_DIR
    os.environ["USER_DATA_DIR"] = TEST_DATA_DIR
    db_path = os.path.join(TEST_DATA_DIR, "test.db").replace("\\", "/")
    os.environ["DATABASE_URL"] = f"sqlite:///{db_path}"


_patch_server_constants()

import server  # noqa: E402
from server import app, DEVICE_ID_FILE  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402


def _assert_isolated_test_data():
    """Fail loudly if any credential path escapes TEST_DATA_DIR."""
    allowed = os.path.realpath(TEST_DATA_DIR)

    def inside(path):
        try:
            return os.path.commonpath([os.path.realpath(path), allowed]) == allowed
        except ValueError:
            return False

    resolved = os.path.realpath(server.USER_DATA_DIR)

    if not inside(resolved):
        raise AssertionError(
            "Refusing to run: server.USER_DATA_DIR escaped the test temp dir "
            f"({resolved!r} is outside {allowed!r})."
        )

    local_app_data = os.environ.get("LOCALAPPDATA")

    if local_app_data:
        production = os.path.realpath(os.path.join(local_app_data, "J-Cloud"))

        if resolved == production or resolved.startswith(production + os.sep):
            raise AssertionError(
                "Refusing to run: credentials resolved to the live "
                f"production directory {production!r}."
            )

    for path in (DEVICE_ID_FILE, server.REFRESH_TOKEN_FILE, server.PAIRING_STATE_FILE):
        if not inside(path):
            raise AssertionError(
                f"Refusing to run: credential file {path!r} escapes {allowed!r}."
            )


def setUpModule():
    _assert_isolated_test_data()


class SystemStatusTest(unittest.TestCase):
    """Phase 2: System status endpoint."""

    def setUp(self):
        _assert_isolated_test_data()

        db_path = os.path.join(TEST_DATA_DIR, f"test_{id(self)}.db").replace("\\", "/")
        self.engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
        server.Base.metadata.create_all(self.engine)
        self.SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)

        self.engine_patch = mock.patch.object(server, "engine", self.engine)
        self.sessionlocal_patch = mock.patch.object(server, "SessionLocal", self.SessionLocal)
        self.engine_patch.start()
        self.sessionlocal_patch.start()

        self.discovery_patch = mock.patch.object(server, "start_discovery_listener", lambda: None)
        self.discovery_patch.start()

        server._reactivation_required = False
        server._lan_cert_sha256 = None

        self.client = TestClient(app)

    def tearDown(self):
        self.discovery_patch.stop()
        self.sessionlocal_patch.stop()
        self.engine_patch.stop()
        self.engine.dispose()

    def test_01_returns_status_ok_with_default_fields(self):
        """The endpoint returns status 'ok' with all required fields."""
        res = self.client.get("/api/v1/system/status")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["service"], "j-cloud-laptop")
        self.assertEqual(data["version"], app.version)
        self.assertFalse(data["paired"])
        self.assertFalse(data["lan_tls_available"])
        self.assertIsNone(data["lan_https_port"])

    def test_02_paired_true_when_device_identity_exists(self):
        """paired is true when a laptop device identity file exists and a device record is in the DB."""
        # A hyphen in the suffix is not a device identity: the online
        # backend's _normalize_device_id rejects it (S5-2/S6-3), so a
        # fixture using one would be asserting on an id the product can
        # never hold. Use the same shape both sides mint: alphanumeric.
        with open(server.DEVICE_ID_FILE, "w", encoding="utf-8") as f:
            f.write("laptop-token12345")
        db = self.SessionLocal()
        try:
            dev = server.DeviceModel(device_name="test-device", device_token="laptop-token12345", is_active=True)
            db.add(dev)
            db.commit()
        finally:
            db.close()
        try:
            res = self.client.get("/api/v1/system/status")
            self.assertEqual(res.status_code, 200)
            data = res.json()
            self.assertTrue(data["paired"])
        finally:
            os.remove(server.DEVICE_ID_FILE)

    def test_03_paired_false_without_matching_device_record(self):
        """paired is false when device identity file exists but no matching
        DeviceModel record exists (divergence scenario)."""
        with open(server.DEVICE_ID_FILE, "w", encoding="utf-8") as f:
            f.write("laptop-divergence")
        try:
            res = self.client.get("/api/v1/system/status")
            self.assertEqual(res.status_code, 200)
            data = res.json()
            self.assertTrue(data["local_pairing_record_exists"])
            self.assertFalse(data["paired"])
        finally:
            os.remove(server.DEVICE_ID_FILE)

    def test_04_lan_tls_available_true_when_cert_present(self):
        """lan_tls_available is true when a LAN certificate hash is set."""
        server._lan_cert_sha256 = "abc123def456"
        try:
            res = self.client.get("/api/v1/system/status")
            self.assertEqual(res.status_code, 200)
            data = res.json()
            self.assertTrue(data["lan_tls_available"])
            self.assertEqual(data["lan_https_port"], server.LAN_HTTPS_PORT)
        finally:
            server._lan_cert_sha256 = None

    def test_04_lan_tls_available_false_when_no_cert(self):
        """lan_tls_available is false when no LAN certificate exists."""
        server._lan_cert_sha256 = None
        res = self.client.get("/api/v1/system/status")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertFalse(data["lan_tls_available"])
        self.assertIsNone(data["lan_https_port"])

    def test_05_no_device_ids_or_tokens_leaked(self):
        """No device IDs, tokens, or sensitive data are leaked in the response."""
        with open(server.DEVICE_ID_FILE, "w", encoding="utf-8") as f:
            f.write("super-secret-device-token-xyz")
        try:
            res = self.client.get("/api/v1/system/status")
            self.assertEqual(res.status_code, 200)
            body = res.text
            self.assertNotIn("super-secret-device-token-xyz", body)
            self.assertNotIn("device_token", body.lower())
        finally:
            os.remove(server.DEVICE_ID_FILE)

    def test_06_response_is_json(self):
        """The endpoint returns a JSON content type."""
        res = self.client.get("/api/v1/system/status")
        self.assertEqual(res.status_code, 200)
        self.assertIn("application/json", res.headers.get("content-type", ""))

    def test_07_paired_false_when_device_file_missing(self):
        """paired is false when no device identity file exists at all."""
        if os.path.exists(server.DEVICE_ID_FILE):
            os.remove(server.DEVICE_ID_FILE)
        res = self.client.get("/api/v1/system/status")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertFalse(data["paired"])


if __name__ == "__main__":
    unittest.main()
