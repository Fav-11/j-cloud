"""Phase 1 tests: Android app release registry and migration 0020 contract.

Pure logic only: no database, no network, no FastAPI startup. Covers:

* GET /api/v1/app/update - public manifest, null when no release exists,
* POST /api/v1/app/releases - 503 when APP_RELEASE_SECRET is unset/blank,
  403 for a missing/wrong header, 400 for invalid fields, 409 for a
  non-increasing version_code, and a successful insert of the exact values,
* the migration 0020 revision chain and table/RLS lockdown text.

Run with:

    python -m unittest test_app_update_release -v
"""

import datetime
import inspect
import os
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

# Import-time configuration only. Nothing here connects to a database.
os.environ.setdefault("JWT_SECRET", "test-only-secret")
os.environ.setdefault("PAYSTACK_SECRET_KEY", "test-only-paystack")
os.environ.setdefault(
    "DATABASE_URL",
    "postgresql://test:test@127.0.0.1:5432/test",
)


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

ROOT = Path(__file__).resolve().parent
MIGRATION = ROOT / "migrations" / "versions" / "0020_app_releases.py"
RELEASE_SECRET = "test-app-release-secret"
SHA = "a" * 64
APK_URL = (
    "https://github.com/Fav-11/j-cloud-releases/releases/download/"
    "v1.0.1/jcloud-1.0.1.apk"
)


class _FakeCursor:
    """Records SQL and serves queued fetchone results."""

    def __init__(self, results, log):
        self._results = list(results)
        self._log = log
        self.rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, query, params=None):
        self._log.append((" ".join(str(query).split()), params))

    def fetchone(self):
        return self._results.pop(0) if self._results else None

    def fetchall(self):
        return []


class _FakeConnection:
    def __init__(self, results=None, log=None):
        self._results = list(results or [])
        self._log = log if log is not None else []
        self.committed = False
        self.rolled_back = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        if exc and exc[0] is not None:
            self.rolled_back = True
        return False

    def cursor(self):
        return _FakeCursor(self._results, self._log)

    def commit(self):
        self.committed = True

    def rollback(self):
        self.rolled_back = True


class _FakeDB:
    """Callable stand-in for get_db() handing out queued connections."""

    def __init__(self, *connections):
        self._connections = list(connections)
        self.handed_out = []

    def __call__(self):
        conn = (
            self._connections.pop(0)
            if self._connections
            else _FakeConnection()
        )
        self.handed_out.append(conn)
        return conn


def _row(
    *,
    version_code=2,
    version_name="1.0.1",
    published_at="2026-12-16T10:00:00+00:00",
    **overrides,
):
    row = {
        "version_code": version_code,
        "version_name": version_name,
        "apk_url": APK_URL,
        "apk_sha256": SHA,
        "apk_size_bytes": 72086138,
        "release_notes": "Bug fixes.",
        "published_at": published_at,
    }
    row.update(overrides)
    return row


def _request(**overrides):
    values = {
        "version_code": 2,
        "version_name": "1.0.1",
        "apk_url": APK_URL,
        "apk_sha256": SHA,
        "apk_size_bytes": 72086138,
        "release_notes": "Bug fixes.",
    }
    values.update(overrides)
    return backend.AppReleaseRequest(**values)


class AppUpdateManifestTests(unittest.TestCase):
    def test_empty_registry_returns_null_update(self):
        fake_db = _FakeDB(_FakeConnection(results=[None]))
        with mock.patch.object(backend, "get_db", new=fake_db):
            self.assertEqual(backend.latest_app_release(), {"update": None})
        sql = fake_db.handed_out[0]._log[0][0]
        self.assertIn("FROM public.app_releases", sql)
        self.assertIn("ORDER BY version_code DESC", sql)

    def test_latest_release_manifest_shape(self):
        fake_db = _FakeDB(_FakeConnection(results=[_row()]))
        with mock.patch.object(backend, "get_db", new=fake_db):
            result = backend.latest_app_release()
        self.assertEqual(
            result,
            {
                "update": {
                    "version_code": 2,
                    "version_name": "1.0.1",
                    "apk_url": APK_URL,
                    "sha256": SHA,
                    "size_bytes": 72086138,
                    "release_notes": "Bug fixes.",
                    "published_at": "2026-12-16T10:00:00+00:00",
                }
            },
        )

    def test_datetime_published_at_is_serialized(self):
        when = datetime.datetime(
            2026, 12, 16, 10, 30, tzinfo=datetime.timezone.utc
        )
        fake_db = _FakeDB(_FakeConnection(results=[_row(published_at=when)]))
        with mock.patch.object(backend, "get_db", new=fake_db):
            result = backend.latest_app_release()
        self.assertEqual(result["update"]["published_at"], when.isoformat())

    def test_manifest_is_public_read_only_route(self):
        params = inspect.signature(backend.latest_app_release).parameters
        self.assertEqual(list(params), [])
        backend_text = (ROOT / "online_backend.py").read_text(encoding="utf-8")
        self.assertEqual(
            backend_text.count('@app.get("/api/v1/app/update")'), 1
        )
        self.assertEqual(
            backend_text.count('@app.post("/api/v1/app/releases")'), 1
        )

    def test_publish_route_has_no_user_dependency(self):
        params = inspect.signature(backend.publish_app_release).parameters
        self.assertEqual(
            list(params), ["req", "x_app_release_secret"]
        )


class _SecretMixin:
    def setUp(self):
        self._saved_secret = os.environ.get("APP_RELEASE_SECRET")
        os.environ["APP_RELEASE_SECRET"] = RELEASE_SECRET

    def tearDown(self):
        if self._saved_secret is None:
            os.environ.pop("APP_RELEASE_SECRET", None)
        else:
            os.environ["APP_RELEASE_SECRET"] = self._saved_secret


class AppReleasePublishAuthTests(_SecretMixin, unittest.TestCase):
    def test_unset_secret_is_503_fail_closed(self):
        os.environ.pop("APP_RELEASE_SECRET", None)
        fake_db = _FakeDB(_FakeConnection())
        with mock.patch.object(backend, "get_db", new=fake_db):
            with self.assertRaises(backend.HTTPException) as ctx:
                backend.publish_app_release(
                    _request(), x_app_release_secret=RELEASE_SECRET
                )
        self.assertEqual(ctx.exception.status_code, 503)
        self.assertEqual(fake_db.handed_out, [])

    def test_blank_secret_is_503_fail_closed(self):
        os.environ["APP_RELEASE_SECRET"] = "   "
        with self.assertRaises(backend.HTTPException) as ctx:
            backend.publish_app_release(
                _request(), x_app_release_secret=""
            )
        self.assertEqual(ctx.exception.status_code, 503)

    def test_missing_header_is_403(self):
        with mock.patch.object(backend, "get_db", new=_FakeDB()):
            with self.assertRaises(backend.HTTPException) as ctx:
                backend.publish_app_release(
                    _request(), x_app_release_secret=None
                )
        self.assertEqual(ctx.exception.status_code, 403)

    def test_wrong_secret_is_403(self):
        with mock.patch.object(backend, "get_db", new=_FakeDB()):
            with self.assertRaises(backend.HTTPException) as ctx:
                backend.publish_app_release(
                    _request(), x_app_release_secret="wrong"
                )
        self.assertEqual(ctx.exception.status_code, 403)

    def test_success_with_secret(self):
        conn = _FakeConnection(results=[{"max_version": 1}, _row()])
        fake_db = _FakeDB(conn)
        with mock.patch.object(backend, "get_db", new=fake_db):
            result = backend.publish_app_release(
                _request(), x_app_release_secret=RELEASE_SECRET
            )
        self.assertEqual(result["update"]["version_code"], 2)
        self.assertEqual(result["update"]["sha256"], SHA)
        self.assertEqual(len(conn._log), 2)
        self.assertIn("MAX(version_code)", conn._log[0][0])
        self.assertIn("INSERT INTO public.app_releases", conn._log[1][0])
        self.assertEqual(
            conn._log[1][1],
            (2, "1.0.1", APK_URL, SHA, 72086138, "Bug fixes."),
        )


class AppReleasePublishValidationTests(_SecretMixin, unittest.TestCase):
    def _assert_400(self, **overrides):
        fake_db = _FakeDB(_FakeConnection())
        with mock.patch.object(backend, "get_db", new=fake_db):
            with self.assertRaises(backend.HTTPException) as ctx:
                backend.publish_app_release(
                    _request(**overrides),
                    x_app_release_secret=RELEASE_SECRET,
                )
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertEqual(fake_db.handed_out, [])

    def test_invalid_fields_are_400_before_any_database_access(self):
        cases = {
            "zero version_code": {"version_code": 0},
            "negative version_code": {"version_code": -1},
            "blank version_name": {"version_name": "   "},
            "long version_name": {"version_name": "x" * 33},
            "http apk_url": {
                "apk_url": "http://github.com/Fav-11/x/releases/a.apk"
            },
            "url with spaces": {
                "apk_url": "https://github.com/Fav-11/a b.apk"
            },
            "url with credentials": {
                "apk_url": "https://user:pass@github.com/Fav-11/a.apk"
            },
            "uppercase sha256": {"apk_sha256": "A" * 64},
            "short sha256": {"apk_sha256": "abc"},
            "non-hex sha256": {"apk_sha256": "g" * 64},
            "zero size": {"apk_size_bytes": 0},
            "negative size": {"apk_size_bytes": -5},
            "oversized notes": {"release_notes": "x" * 4001},
        }
        for label, overrides in cases.items():
            with self.subTest(label):
                self._assert_400(**overrides)


class AppReleasePublishMonotonicTests(_SecretMixin, unittest.TestCase):
    def test_version_must_be_strictly_greater_than_current_max(self):
        for current_max, wanted in ((2, 2), (3, 2), (5, 1)):
            with self.subTest(current_max=current_max, wanted=wanted):
                conn = _FakeConnection(results=[{"max_version": current_max}])
                fake_db = _FakeDB(conn)
                with mock.patch.object(backend, "get_db", new=fake_db):
                    with self.assertRaises(backend.HTTPException) as ctx:
                        backend.publish_app_release(
                            _request(version_code=wanted),
                            x_app_release_secret=RELEASE_SECRET,
                        )
                self.assertEqual(ctx.exception.status_code, 409)
                self.assertEqual(len(conn._log), 1)
                self.assertNotIn("INSERT", conn._log[0][0])

    def test_insert_conflict_is_409(self):
        conn = _FakeConnection(results=[{"max_version": 1}, None])
        fake_db = _FakeDB(conn)
        with mock.patch.object(backend, "get_db", new=fake_db):
            with self.assertRaises(backend.HTTPException) as ctx:
                backend.publish_app_release(
                    _request(version_code=2),
                    x_app_release_secret=RELEASE_SECRET,
                )
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertIn("ON CONFLICT (version_code) DO NOTHING", conn._log[1][0])

    def test_first_release_from_empty_table(self):
        conn = _FakeConnection(results=[{"max_version": 0}, _row()])
        fake_db = _FakeDB(conn)
        with mock.patch.object(backend, "get_db", new=fake_db):
            result = backend.publish_app_release(
                _request(), x_app_release_secret=RELEASE_SECRET
            )
        self.assertEqual(result["update"]["version_name"], "1.0.1")


class AppReleaseMigrationContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = MIGRATION.read_text(encoding="utf-8")

    def test_revision_chain(self):
        self.assertIn('revision = "0020"', self.text)
        self.assertIn('down_revision = "0019"', self.text)

    def test_table_and_columns(self):
        self.assertIn("CREATE TABLE public.app_releases", self.text)
        for column in (
            "version_code INTEGER PRIMARY KEY",
            "version_name TEXT NOT NULL",
            "apk_url TEXT NOT NULL",
            "apk_sha256 TEXT NOT NULL",
            "apk_size_bytes BIGINT NOT NULL",
            "release_notes TEXT NOT NULL DEFAULT ''",
            "published_at TIMESTAMPTZ NOT NULL DEFAULT now()",
        ):
            self.assertIn(column, self.text)
        self.assertIn("apk_sha256 ~ '^[0-9a-f]{64}$'", self.text)
        self.assertIn("apk_url ~ '^https://[^[:space:]]+$'", self.text)

    def test_rls_and_grant_lockdown(self):
        self.assertIn("ENABLE ROW LEVEL SECURITY", self.text)
        self.assertIn('REVOKE ALL ON TABLE public." + table + " FROM PUBLIC', self.text)
        self.assertIn("anon", self.text)
        self.assertIn("authenticated", self.text)
        self.assertIn("_secure(TABLE)", self.text)

    def test_guard_and_downgrade_drop_only_this_table(self):
        self.assertIn("public.app_releases already exists", self.text)
        downgrade = self.text.split("def downgrade():", 1)[1]
        self.assertIn("DROP TABLE IF EXISTS public.app_releases", downgrade)
        self.assertNotIn("public.users", downgrade)


if __name__ == "__main__":
    unittest.main()
