"""Tests for sandbox root changes (Option B).

Covers:
- default_sandbox_root() returns the Windows home directory dynamically
- ensure_sandbox_root() uses the home directory as the sandbox boundary
- startup_db_seed() seeds root/MyCloud as allowed folder, never home itself
- is_inside_sandbox() enforces home as the hard boundary
- is_path_allowed() blocks home itself, allows only explicit subfolders
- allow_folder() works correctly under the new root
- Existing sandbox_root.txt is preserved (not overwritten)
- Existing allowed-folder records remain unchanged
- system_status returns home_directory

Run with:
    python -m unittest test_sandbox_root -v
"""

import os
import tempfile
import unittest
from unittest import mock

TEST_DATA_DIR = os.environ.get("JCLOUD_TEST_DATA_DIR")

if not TEST_DATA_DIR:
    TEST_DATA_DIR = tempfile.mkdtemp(prefix="jcloud_sandbox_test_")
    os.environ["JCLOUD_TEST_DATA_DIR"] = TEST_DATA_DIR


def _patch_server_constants():
    os.environ["MY_CLOUD_USER_DATA_DIR"] = TEST_DATA_DIR
    os.environ["USER_DATA_DIR"] = TEST_DATA_DIR
    db_path = os.path.join(TEST_DATA_DIR, "test.db").replace("\\", "/")
    os.environ["DATABASE_URL"] = f"sqlite:///{db_path}"


_patch_server_constants()

import server  # noqa: E402
from server import (  # noqa: E402
    app,
    SANDBOX_ROOT_FILENAME,
    DEFAULT_ROOT_FOLDER_NAME,
    ensure_sandbox_root,
    default_sandbox_root,
    startup_db_seed,
    is_inside_sandbox,
    is_path_allowed,
    _canonical_path,
    _normalise_root,
)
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


def setUpModule():
    _assert_isolated_test_data()


class SandboxRootTest(unittest.TestCase):
    """Phase: sandbox root changes (Option B)."""

    def setUp(self):
        _assert_isolated_test_data()

        db_path = os.path.join(
            TEST_DATA_DIR, f"test_{id(self)}.db"
        ).replace("\\", "/")
        self.engine = create_engine(
            f"sqlite:///{db_path}", connect_args={"check_same_thread": False}
        )
        server.Base.metadata.create_all(self.engine)
        self.SessionLocal = sessionmaker(
            autocommit=False, autoflush=False, bind=self.engine
        )

        self.engine_patch = mock.patch.object(server, "engine", self.engine)
        self.sessionlocal_patch = mock.patch.object(
            server, "SessionLocal", self.SessionLocal
        )
        self.engine_patch.start()
        self.sessionlocal_patch.start()

        self.discovery_patch = mock.patch.object(
            server, "start_discovery_listener", lambda: None
        )
        self.discovery_patch.start()

        server._reactivation_required = False
        server._lan_cert_sha256 = None

        # Reset the global SANDBOX_ROOT so each test starts clean.
        server.SANDBOX_ROOT = None

        # Clean the sandbox root file for this test's data dir.
        stored = os.path.join(server.USER_DATA_DIR, SANDBOX_ROOT_FILENAME)
        if os.path.exists(stored):
            os.remove(stored)

        self.client = TestClient(app)

    def tearDown(self):
        self.discovery_patch.stop()
        self.sessionlocal_patch.stop()
        self.engine_patch.stop()
        self.engine.dispose()

        # Clean up the sandbox root file so tests don't leak state.
        stored = os.path.join(server.USER_DATA_DIR, SANDBOX_ROOT_FILENAME)
        if os.path.exists(stored):
            os.remove(stored)

    # ----------------------------------------------------------
    # default_sandbox_root()
    # ----------------------------------------------------------

    def test_default_sandbox_root_returns_home_directory(self):
        """default_sandbox_root() returns the Windows home directory,
        obtained dynamically via os.path.expanduser("~")."""
        root = default_sandbox_root()
        self.assertEqual(root, os.path.expanduser("~"))
        self.assertNotEqual(root, os.path.join(os.path.expanduser("~"), DEFAULT_ROOT_FOLDER_NAME))

    def test_default_sandbox_root_is_not_home_MyCloud(self):
        """The default root is the home directory itself, never home\\MyCloud."""
        root = default_sandbox_root()
        expected_home = os.path.expanduser("~")
        self.assertEqual(root, expected_home)
        self.assertFalse(root.endswith(os.sep + DEFAULT_ROOT_FOLDER_NAME))

    # ----------------------------------------------------------
    # ensure_sandbox_root()
    # ----------------------------------------------------------

    def test_ensure_sandbox_root_returns_home_directory(self):
        """ensure_sandbox_root() returns the home directory as the root."""
        root = ensure_sandbox_root()
        self.assertEqual(root, os.path.normcase(os.path.realpath(os.path.abspath(os.path.expanduser("~")))))

    def test_ensure_sandbox_root_persists_root_file(self):
        """ensure_sandbox_root() writes sandbox_root.txt with the home directory."""
        root = ensure_sandbox_root()
        stored = os.path.join(server.USER_DATA_DIR, SANDBOX_ROOT_FILENAME)
        self.assertTrue(os.path.exists(stored))
        with open(stored, "r", encoding="utf-8") as f:
            content = f.read().strip()
        self.assertEqual(content, root)

    def test_ensure_sandbox_root_does_not_create_MyCloud_folder(self):
        """ensure_sandbox_root() does NOT create home\\MyCloud - it only
        ensures the home directory exists (which it always does).

        We verify this by confirming os.makedirs is never called for
        the MyCloud subdirectory during ensure_sandbox_root().
        """
        import unittest.mock as um

        root = ensure_sandbox_root()
        mycloud = os.path.join(root, DEFAULT_ROOT_FOLDER_NAME)

        made = []

        def tracking_makedirs(path, exist_ok=False):
            made.append(os.path.normpath(path))
            return None

        # Call again in a fresh context - SANDBOX_ROOT is already set, so
        # ensure_sandbox_root returns immediately without creating anything.
        # To truly exercise creation logic, we reset SANDBOX_ROOT temporarily.
        saved_root = server.SANDBOX_ROOT
        server.SANDBOX_ROOT = None
        # Remove the persisted root so the function thinks it needs setup.
        stored = os.path.join(server.USER_DATA_DIR, SANDBOX_ROOT_FILENAME)
        had_file = os.path.exists(stored)
        if had_file:
            os.remove(stored)

        with um.patch.object(server.os, "makedirs", side_effect=tracking_makedirs):
            try:
                ensure_sandbox_root()
            finally:
                server.SANDBOX_ROOT = saved_root
                if had_file:
                    with open(stored, "w", encoding="utf-8") as f:
                        f.write(server.SANDBOX_ROOT or "")

        self.assertNotIn(mycloud, made)

    # ----------------------------------------------------------
    # startup_db_seed()
    # ----------------------------------------------------------

    def test_startup_db_seed_creates_MyCloud_subdir_not_home(self):
        """startup_db_seed() creates <home>\\MyCloud as the allowed folder,
        never authorising the home directory itself."""
        root = ensure_sandbox_root()
        startup_db_seed()

        db = self.SessionLocal()
        try:
            folders = (
                db.query(server.AllowedFolderModel)
                .filter(server.AllowedFolderModel.is_active == True)
                .all()
            )
        finally:
            db.close()

        self.assertEqual(len(folders), 1)
        self.assertEqual(folders[0].folder_alias, "My Cloud")
        expected_path = os.path.normpath(os.path.join(root, DEFAULT_ROOT_FOLDER_NAME))
        self.assertEqual(folders[0].absolute_path, expected_path)
        self.assertTrue(os.path.isdir(expected_path))

    def test_startup_db_seed_does_not_authorise_home_directory(self):
        """startup_db_seed() never creates an allowed-folder entry for
        the entire Windows home directory."""
        root = ensure_sandbox_root()
        startup_db_seed()

        db = self.SessionLocal()
        try:
            folders = (
                db.query(server.AllowedFolderModel)
                .filter(server.AllowedFolderModel.is_active == True)
                .all()
            )
        finally:
            db.close()

        # None of the allowed folders may equal the home directory itself.
        for f in folders:
            self.assertNotEqual(
                f.absolute_path,
                os.path.normpath(root),
                f"Allowed folder must not be the home directory itself: {f.absolute_path}",
            )

    def test_startup_db_seed_preserves_existing_allowed_folders(self):
        """startup_db_seed() does not add or modify allowed folders when
        entries already exist (existing installation)."""
        root = ensure_sandbox_root()

        # Pre-seed an allowed folder manually.
        db = self.SessionLocal()
        try:
            existing = server.AllowedFolderModel(
                folder_alias="Documents",
                absolute_path=os.path.normpath(os.path.join(root, "Documents")),
            )
            db.add(existing)
            db.commit()
        finally:
            db.close()

        startup_db_seed()

        db = self.SessionLocal()
        try:
            folders = (
                db.query(server.AllowedFolderModel)
                .filter(server.AllowedFolderModel.is_active == True)
                .all()
            )
        finally:
            db.close()

        self.assertEqual(len(folders), 1)
        self.assertEqual(folders[0].folder_alias, "Documents")

    # ----------------------------------------------------------
    # is_inside_sandbox()
    # ----------------------------------------------------------

    def test_is_inside_sandbox_home_is_inside(self):
        """The home directory itself is inside the sandbox (boundary)."""
        root = ensure_sandbox_root()
        self.assertTrue(is_inside_sandbox(root))

    def test_is_inside_sandbox_subdir_is_inside(self):
        """A subdirectory of home is inside the sandbox."""
        root = ensure_sandbox_root()
        sub = os.path.join(root, "Documents")
        self.assertTrue(is_inside_sandbox(sub))

    def test_is_inside_sandbox_outside_is_blocked(self):
        """A path outside home is blocked by is_inside_sandbox."""
        root = ensure_sandbox_root()
        # Build a path clearly outside home.
        drive = os.path.splitdrive(root)[0]
        outside = os.path.join(drive, os.sep, "Windows", "System32")
        self.assertFalse(is_inside_sandbox(outside))

    # ----------------------------------------------------------
    # is_path_allowed()
    # ----------------------------------------------------------

    def test_is_path_allowed_blocks_home_directory_itself(self):
        """is_path_allowed() returns False for the home directory itself
        when only MyCloud subfolder is allowed."""
        root = ensure_sandbox_root()
        startup_db_seed()

        db = self.SessionLocal()
        try:
            # Home directory itself should NOT be allowed.
            self.assertFalse(is_path_allowed(root, db))
        finally:
            db.close()

    def test_is_path_allowed_allows_MyCloud_subfolder(self):
        """is_path_allowed() returns True for <home>\\MyCloud when seeded."""
        root = ensure_sandbox_root()
        startup_db_seed()

        mycloud = os.path.join(root, DEFAULT_ROOT_FOLDER_NAME)

        db = self.SessionLocal()
        try:
            self.assertTrue(is_path_allowed(mycloud, db))
        finally:
            db.close()

    def test_is_path_allowed_blocks_AppData_unless_approved(self):
        """is_path_allowed() blocks <home>\\AppData unless it is explicitly
        added as an allowed folder."""
        root = ensure_sandbox_root()
        startup_db_seed()

        appdata = os.path.join(root, "AppData")

        db = self.SessionLocal()
        try:
            self.assertFalse(is_path_allowed(appdata, db))
        finally:
            db.close()

    def test_is_path_allowed_allows_AppData_when_explicitly_added(self):
        """is_path_allowed() allows <home>\\AppData when explicitly added."""
        root = ensure_sandbox_root()
        startup_db_seed()

        appdata = os.path.join(root, "AppData")
        os.makedirs(appdata, exist_ok=True)

        # Add AppData as an allowed folder via the model directly.
        db = self.SessionLocal()
        try:
            folder = server.AllowedFolderModel(
                folder_alias="AppData",
                absolute_path=os.path.normpath(appdata),
            )
            db.add(folder)
            db.commit()
        finally:
            db.close()

        db = self.SessionLocal()
        try:
            self.assertTrue(is_path_allowed(appdata, db))
        finally:
            db.close()

    def test_is_path_allowed_blocks_path_traversal(self):
        """is_path_allowed() blocks path traversal attempts like ..\\..\\Windows."""
        root = ensure_sandbox_root()
        startup_db_seed()

        mycloud = os.path.join(root, DEFAULT_ROOT_FOLDER_NAME)
        traversal = os.path.join(mycloud, "..", "..", "Windows", "System32")

        db = self.SessionLocal()
        try:
            self.assertFalse(is_path_allowed(traversal, db))
        finally:
            db.close()

    # ----------------------------------------------------------
    # allow_folder endpoint
    # ----------------------------------------------------------

    def test_allow_folder_adds_Documents_and_Pictures(self):
        """The allow_folder endpoint accepts Documents and Pictures as
        separate allowed folders under the home root."""
        root = ensure_sandbox_root()
        startup_db_seed()

        documents = os.path.join(root, "Documents")
        pictures = os.path.join(root, "Pictures")
        os.makedirs(documents, exist_ok=True)
        os.makedirs(pictures, exist_ok=True)

        # Simulate the allow_folder endpoint logic directly.
        db = self.SessionLocal()
        try:
            from server import allow_folder, FolderAdd

            class FakeUser:
                pass

            res1 = allow_folder(
                folder=FolderAdd(folder_alias="Documents", absolute_path=documents),
                current_user=FakeUser(),
                db=db,
            )
            res2 = allow_folder(
                folder=FolderAdd(folder_alias="Pictures", absolute_path=pictures),
                current_user=FakeUser(),
                db=db,
            )
        finally:
            db.close()

        self.assertEqual(res1["message"], "Folder added to allowed list.")
        self.assertEqual(res2["message"], "Folder added to allowed list.")

    def test_allow_folder_rejects_outside_home(self):
        """The allow_folder endpoint rejects a path outside the home root."""
        root = ensure_sandbox_root()
        startup_db_seed()

        drive = os.path.splitdrive(root)[0]
        outside = os.path.join(drive, os.sep, "Windows")

        db = self.SessionLocal()
        try:
            from server import allow_folder, FolderAdd
            from fastapi import HTTPException

            class FakeUser:
                pass

            with self.assertRaises(HTTPException) as ctx:
                allow_folder(
                    folder=FolderAdd(
                        folder_alias="Windows", absolute_path=outside
                    ),
                    current_user=FakeUser(),
                    db=db,
                )
            self.assertEqual(ctx.exception.status_code, 403)
        finally:
            db.close()

    # ----------------------------------------------------------
    # system_status returns home_directory
    # ----------------------------------------------------------

    def test_system_status_returns_home_directory(self):
        """GET /api/v1/system/status returns home_directory."""
        res = self.client.get("/api/v1/system/status")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertIn("home_directory", data)
        self.assertEqual(data["home_directory"], os.path.expanduser("~"))

    # ----------------------------------------------------------
    # Existing sandbox_root.txt preservation
    # ----------------------------------------------------------

    def test_existing_sandbox_root_is_preserved(self):
        """An existing sandbox_root.txt is NOT overwritten on startup."""
        stored = os.path.join(server.USER_DATA_DIR, SANDBOX_ROOT_FILENAME)
        persisted_value = r"C:\Users\fav-11"
        with open(stored, "w", encoding="utf-8") as f:
            f.write(persisted_value)

        # _load_sandbox_root should read the existing value.
        loaded = server._load_sandbox_root()
        self.assertEqual(loaded, _normalise_root(persisted_value))

        # ensure_sandbox_root should not overwrite an existing root.
        root = ensure_sandbox_root()
        self.assertEqual(root, _normalise_root(persisted_value))

        # The file should still contain the original value.
        with open(stored, "r", encoding="utf-8") as f:
            content = f.read().strip()
        self.assertEqual(content, _normalise_root(persisted_value))


if __name__ == "__main__":
    unittest.main()
