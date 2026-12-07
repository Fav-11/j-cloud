"""test_download_timing.py — measurement-only instrumentation on downloads.

The download route is the only one that waits on the online usage check
before it can send response headers. These tests pin the diagnostic lines
that make that wait visible, and prove the instrumentation did not change
FileResponse behavior (body, headers, Range/206).

No database server, no network and no FastAPI startup: the session
dependency is overridden, the path gate and usage call are mocked, and the
file lives in an isolated temp data dir.

Run with:

    python -m unittest test_download_timing -v
"""

import os
import re
import tempfile
import time
import unittest
from unittest import mock

TEST_DATA_DIR = os.environ.get("JCLOUD_TEST_DATA_DIR")

if not TEST_DATA_DIR:
    TEST_DATA_DIR = tempfile.mkdtemp(prefix="jcloud_download_timing_test_")
    os.environ["JCLOUD_TEST_DATA_DIR"] = TEST_DATA_DIR

os.environ["MY_CLOUD_USER_DATA_DIR"] = TEST_DATA_DIR
os.environ["USER_DATA_DIR"] = TEST_DATA_DIR
os.environ["DATABASE_URL"] = (
    "sqlite:///" + os.path.join(TEST_DATA_DIR, "test.db").replace("\\", "/")
)

import server  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

_CHUNK = 64 * 1024


class DownloadTimingTest(unittest.TestCase):
    def setUp(self):
        allowed = os.path.realpath(TEST_DATA_DIR)
        resolved = os.path.realpath(server.USER_DATA_DIR)

        if os.path.commonpath([resolved, allowed]) != allowed:
            raise AssertionError(
                f"Refusing to run: {resolved!r} escaped {allowed!r}."
            )

        # Two chunks plus a partial third: enough to exercise streaming
        # without making the test slow.
        self.payload = os.urandom(_CHUNK * 2 + 517)
        self.file_path = os.path.join(TEST_DATA_DIR, "payload.bin")

        with open(self.file_path, "wb") as handle:
            handle.write(self.payload)

        server.app.dependency_overrides[server.require_subscription_access] = (
            lambda: mock.Mock(username="timing-owner")
        )
        server.app.dependency_overrides[server.get_db] = lambda: None

        self.allowed = mock.patch.object(
            server, "is_path_allowed", return_value=True
        ).start()

        self.consume = mock.patch.object(
            server,
            "consume_online_usage",
            return_value={"allowed": True, "plan": "PREMIUM", "unlimited": True},
        ).start()

        self.client = TestClient(server.app)

    def tearDown(self):
        mock.patch.stopall()
        server.app.dependency_overrides.clear()

        try:
            os.remove(self.file_path)
        except OSError:
            pass

    def _get(self, **kwargs):
        with self.assertLogs("j_cloud", level="INFO") as captured:
            response = self.client.get(
                "/api/v1/files/download",
                params={"file_path": self.file_path},
                **kwargs,
            )
        return response, "\n".join(captured.output)

    def test_download_logs_usage_and_header_timing_with_one_request_id(self):
        response, logs = self._get()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, self.payload)
        self.assertEqual(response.headers["accept-ranges"], "bytes")
        self.assertEqual(
            response.headers["content-length"], str(len(self.payload))
        )
        self.assertIn("attachment", response.headers["content-disposition"])

        self.assertIn("Download timing", logs)
        self.assertIn("response headers after", logs)
        self.assertIn("body finished after", logs)
        self.assertIn("Download usage check", logs)

        # This module overrides require_subscription_access, so no
        # request.state.download_deadline is set and the endpoint passes
        # None. The real dependency's deadline is covered in
        # test_download_preflight.py.
        self.consume.assert_called_once()
        self.assertEqual(self.consume.call_args.args[0], "download")
        self.assertIsNone(self.consume.call_args.kwargs.get("deadline"))

        request_ids = set(
            re.findall(
                r"Download (?:timing|usage check) \[([0-9a-f]{8})\]", logs
            )
        )
        self.assertEqual(len(request_ids), 1, logs)

    def test_range_request_still_returns_partial_content(self):
        response, _ = self._get(headers={"Range": "bytes=10-19"})

        self.assertEqual(response.status_code, 206)
        self.assertEqual(response.content, self.payload[10:20])
        self.assertEqual(
            response.headers["content-range"],
            f"bytes 10-19/{len(self.payload)}",
        )

    def test_usage_log_records_measured_elapsed_time(self):
        def slow_usage(operation, deadline=None):
            time.sleep(0.12)
            return {"allowed": True, "plan": "PREMIUM"}

        with mock.patch.object(
            server, "consume_online_usage", side_effect=slow_usage
        ):
            _, logs = self._get()

        match = re.search(
            r"Download usage check \[[0-9a-f]{8}\] for payload\.bin "
            r"took ([0-9.]+) ms",
            logs,
        )

        self.assertIsNotNone(match, logs)
        self.assertGreaterEqual(float(match.group(1)), 100.0)
