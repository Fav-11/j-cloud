"""test_recent_files_cache.py — the recent-files scan is reused, not repeated.

The Home screen calls /api/v1/files/recent every time it is shown. Each
call used to walk up to 20,000 entries, competing with the disk the
download path is reading (RELAY_MUX_FAIRNESS_DESIGN.md §3, step 4).

These tests pin the cache contract: a repeat call inside the TTL does not
rescan, a changed root set never reuses another set's result, and an
expired entry rescans.

Run with:

    python -m unittest test_recent_files_cache -v
"""

import os
import tempfile
import unittest
from unittest import mock

TEST_DATA_DIR = os.environ.get("JCLOUD_TEST_DATA_DIR")

if not TEST_DATA_DIR:
    TEST_DATA_DIR = tempfile.mkdtemp(prefix="jcloud_recent_cache_test_")
    os.environ["JCLOUD_TEST_DATA_DIR"] = TEST_DATA_DIR

os.environ["MY_CLOUD_USER_DATA_DIR"] = TEST_DATA_DIR
os.environ["USER_DATA_DIR"] = TEST_DATA_DIR
os.environ["DATABASE_URL"] = (
    "sqlite:///" + os.path.join(TEST_DATA_DIR, "test.db").replace("\\", "/")
)

import server  # noqa: E402


class RecentFilesCacheTest(unittest.TestCase):

    def setUp(self):
        server._recent_cache.clear()
        server._recent_key_locks.clear()

    def _scan(self, calls):
        def fake(roots, limit):
            calls.append((tuple(roots), limit))
            return ([], False, 1)

        return mock.patch.object(server, "_scan_recent_files", side_effect=fake)

    def test_repeat_call_inside_ttl_does_not_rescan(self):
        calls = []
        roots = [("/allowed", "/allowed")]

        with self._scan(calls):
            first = server._recent_files_cached(roots, 20)
            second = server._recent_files_cached(roots, 20)

        self.assertEqual(len(calls), 1)
        self.assertIs(first, second)

    def test_a_different_root_set_is_not_served_another_sets_result(self):
        calls = []

        with self._scan(calls):
            server._recent_files_cached([("/allowed", "/allowed")], 20)
            server._recent_files_cached([("/other", "/other")], 20)

        self.assertEqual(len(calls), 2)

        (first_roots, _), (second_roots, _) = calls
        self.assertEqual(first_roots, (("/allowed", "/allowed"),))
        self.assertEqual(second_roots, (("/other", "/other"),))

    def test_expired_entry_rescans(self):
        calls = []
        roots = [("/allowed", "/allowed")]

        with self._scan(calls):
            server._recent_files_cached(roots, 20)

            expired = server.time.monotonic() + (
                server.RECENT_CACHE_TTL_SECONDS + 1.0
            )

            with mock.patch.object(server.time, "monotonic", return_value=expired):
                server._recent_files_cached(roots, 20)

        self.assertEqual(len(calls), 2)


if __name__ == "__main__":
    unittest.main()
