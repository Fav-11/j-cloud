"""Tests for Windows auto-start registration and the single-instance lock.

The installed (PyInstaller) app is its own server, so its scheduled task
must launch JCloudServer.exe directly. Only a source checkout may use
run_server_background.ps1, which needs a venv Python that an installed
app does not have.

Every process launch is mocked: these tests never create, start or stop
a real scheduled task or J-Cloud server.

Run with:
    python -m unittest test_auto_start -v
"""

import contextlib
import ctypes
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

TEST_DATA_DIR = os.environ.get("JCLOUD_TEST_DATA_DIR")

if not TEST_DATA_DIR:
    TEST_DATA_DIR = tempfile.mkdtemp(prefix="jcloud_autostart_test_")
    os.environ["JCLOUD_TEST_DATA_DIR"] = TEST_DATA_DIR

os.environ["MY_CLOUD_USER_DATA_DIR"] = TEST_DATA_DIR
os.environ["USER_DATA_DIR"] = TEST_DATA_DIR
os.environ["DATABASE_URL"] = (
    "sqlite:///" + os.path.join(TEST_DATA_DIR, "test.db").replace("\\", "/")
)

import server  # noqa: E402


def _assert_isolated_test_data():
    allowed = os.path.realpath(TEST_DATA_DIR)
    resolved = os.path.realpath(server.USER_DATA_DIR)

    if os.path.commonpath([resolved, allowed]) != allowed:
        raise AssertionError("Credentials escaped the test temp dir.")


def setUpModule():
    _assert_isolated_test_data()


def completed(returncode=0, stderr=""):
    return mock.Mock(returncode=returncode, stderr=stderr)


@contextlib.contextmanager
def frozen_install(directory, create_exe=True):
    """Pretend sys.executable is an installed JCloudServer.exe."""

    executable = pathlib.Path(directory) / "JCloudServer.exe"

    if create_exe:
        executable.write_bytes(b"MZ")

    with (
        mock.patch.object(server.sys, "frozen", True, create=True),
        mock.patch.object(server.sys, "executable", str(executable)),
        mock.patch.object(server, "APP_DIR", str(directory)),
    ):
        yield executable


class AutoStartActionTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="J-Cloud Programs ")
        self.addCleanup(self._tmp.cleanup)
        self.directory = self._tmp.name

    def test_frozen_install_runs_the_installed_executable(self):
        with frozen_install(self.directory) as executable:
            action = server._auto_start_task_action()

        self.assertEqual(action["execute"], str(executable))
        self.assertEqual(action["arguments"], "")
        self.assertEqual(action["working_directory"], self.directory)
        self.assertTrue(action["restart_on_failure"])

    def test_frozen_install_needs_no_powershell_runner(self):
        # The temp install directory contains only JCloudServer.exe.
        with frozen_install(self.directory):
            action = server._auto_start_task_action()

        self.assertIsNotNone(action)
        self.assertNotIn(".ps1", action["execute"] + action["arguments"])

    def test_frozen_install_reports_a_missing_executable(self):
        with frozen_install(self.directory, create_exe=False):
            with self.assertLogs(server.logger, level="WARNING") as logs:
                action = server._auto_start_task_action()

        self.assertIsNone(action)
        self.assertTrue(
            any("Auto-start executable not found" in line for line in logs.output)
        )

    def test_source_checkout_still_uses_the_existing_runner(self):
        runner = pathlib.Path(self.directory) / "run_server_background.ps1"
        runner.write_text("# runner", encoding="utf-8")

        with (
            mock.patch.object(server.sys, "frozen", False, create=True),
            mock.patch.object(server, "APP_DIR", self.directory),
        ):
            action = server._auto_start_task_action()

        self.assertEqual(action["execute"], "powershell.exe")
        self.assertEqual(action["arguments"], f'-NoProfile -File "{runner}"')
        self.assertEqual(action["working_directory"], self.directory)
        self.assertFalse(action["restart_on_failure"])

    def test_missing_source_runner_is_reported_and_not_registered(self):
        with (
            mock.patch.object(server.sys, "frozen", False, create=True),
            mock.patch.object(server, "APP_DIR", self.directory),
            mock.patch("subprocess.run") as run,
            self.assertLogs(server.logger, level="WARNING") as logs,
        ):
            ok = server._manage_auto_start_task(True)

        self.assertFalse(ok)
        run.assert_not_called()
        self.assertTrue(
            any("Runner script not found" in line for line in logs.output)
        )

    def test_powershell_literal_keeps_spaces_and_escapes_apostrophes(self):
        value = r"C:\Users\O'Brien\AppData\Local\Programs\J-Cloud"

        literal = server._powershell_literal(value)

        self.assertEqual(
            literal,
            r"'C:\Users\O''Brien\AppData\Local\Programs\J-Cloud'",
        )


class AutoStartRegistrationTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="J-Cloud Programs ")
        self.addCleanup(self._tmp.cleanup)
        self.directory = self._tmp.name

    def test_frozen_task_launches_the_exe_and_never_the_runner(self):
        with (
            frozen_install(self.directory) as executable,
            mock.patch("subprocess.run", return_value=completed()) as run,
        ):
            ok = server._manage_auto_start_task(True)

        self.assertTrue(ok)

        cmd = run.call_args.args[0]
        command = cmd[-1]

        self.assertEqual(cmd[0], "powershell.exe")
        self.assertIn(f"-Execute '{executable}'", command)
        self.assertIn(f"-WorkingDirectory '{self.directory}'", command)
        self.assertNotIn("-Argument", command)
        self.assertNotIn("run_server_background.ps1", command)
        self.assertIn("-RunLevel Limited", command)
        self.assertIn("-MultipleInstances IgnoreNew", command)
        self.assertIn("-RestartCount 3", command)
        self.assertIn(server.AUTO_START_TASK_NAME, command)

    def test_frozen_registration_hides_the_powershell_console(self):
        with (
            frozen_install(self.directory),
            mock.patch("subprocess.run", return_value=completed()) as run,
        ):
            server._manage_auto_start_task(True)

        self.assertEqual(
            run.call_args.kwargs["creationflags"],
            getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

    def test_source_registration_passes_the_runner_as_one_argument(self):
        runner = pathlib.Path(self.directory) / "run_server_background.ps1"
        runner.write_text("# runner", encoding="utf-8")

        with (
            mock.patch.object(server.sys, "frozen", False, create=True),
            mock.patch.object(server, "APP_DIR", self.directory),
            mock.patch("subprocess.run", return_value=completed()) as run,
        ):
            ok = server._manage_auto_start_task(True)

        self.assertTrue(ok)

        command = run.call_args.args[0][-1]

        self.assertIn(
            f"-Argument '-NoProfile -File \"{runner}\"'",
            command,
        )
        self.assertNotIn("-RestartCount", command)

    def test_registration_failure_is_reported(self):
        with (
            frozen_install(self.directory),
            mock.patch(
                "subprocess.run",
                return_value=completed(returncode=1, stderr="Access is denied."),
            ),
            self.assertLogs(server.logger, level="WARNING") as logs,
        ):
            ok = server._manage_auto_start_task(True)

        self.assertFalse(ok)
        self.assertTrue(
            any("Access is denied." in line for line in logs.output)
        )

    def test_tray_enable_reverts_the_preference_when_registration_fails(self):
        with (
            mock.patch.object(server, "save_auto_start", return_value=True) as save,
            mock.patch.object(
                server, "_manage_auto_start_task", return_value=False
            ),
            mock.patch.object(server, "_notify_tray") as notify,
            mock.patch.object(server, "_refresh_tray_menu") as refresh,
        ):
            server._on_tray_enable_auto_start(None, None)

        self.assertEqual(
            save.call_args_list, [mock.call(True), mock.call(False)]
        )
        notify.assert_called_once()
        refresh.assert_called_once()

    def test_disable_unregisters_the_task_without_a_helper(self):
        with mock.patch("subprocess.run", return_value=completed()) as run:
            ok = server._manage_auto_start_task(False)

        self.assertTrue(ok)

        command = run.call_args.args[0][-1]
        self.assertIn("Unregister-ScheduledTask", command)
        self.assertIn(server.AUTO_START_TASK_NAME, command)

    def test_installer_ships_the_frozen_build(self):
        nsi = pathlib.Path("installer.nsi").read_text(encoding="utf-8")
        # The checked-in .nsi escapes backslashes; compare the intent.
        normalized = nsi.replace("\\\\", "\\")

        self.assertIn('File /r "dist\\JCloudServer\\*.*"', normalized)


class FakeKernel32:
    def __init__(self, handle=101, last_error=0):
        self.CreateMutexW = mock.Mock(return_value=handle)
        self.GetLastError = mock.Mock(return_value=last_error)
        self.CloseHandle = mock.Mock()


@unittest.skipUnless(os.name == "nt", "Windows named mutex")
class SingleInstanceTest(unittest.TestCase):
    def setUp(self):
        self._saved = server._single_instance_mutex
        server._single_instance_mutex = None
        self.addCleanup(self._restore)

    def _restore(self):
        server._single_instance_mutex = self._saved

    def test_first_launch_acquires_the_lock(self):
        kernel32 = FakeKernel32(handle=101)

        with mock.patch.object(ctypes, "windll", mock.Mock(kernel32=kernel32)):
            self.assertTrue(server._acquire_single_instance_lock())

        self.assertEqual(server._single_instance_mutex, 101)
        kernel32.CloseHandle.assert_not_called()

    def test_second_launch_is_refused(self):
        kernel32 = FakeKernel32(
            handle=202, last_error=server._ERROR_ALREADY_EXISTS
        )

        with mock.patch.object(ctypes, "windll", mock.Mock(kernel32=kernel32)):
            self.assertFalse(server._acquire_single_instance_lock())

        kernel32.CloseHandle.assert_called_once_with(202)
        self.assertIsNone(server._single_instance_mutex)

    def test_lock_failure_does_not_block_startup(self):
        kernel32 = FakeKernel32(handle=0, last_error=5)

        with mock.patch.object(ctypes, "windll", mock.Mock(kernel32=kernel32)):
            self.assertTrue(server._acquire_single_instance_lock())

    def test_lock_name_is_session_local(self):
        self.assertTrue(
            server._SINGLE_INSTANCE_MUTEX_NAME.startswith("Local\\")
        )

    def test_main_acquires_the_lock_before_starting_the_server(self):
        source = pathlib.Path("server.py").read_text(encoding="utf-8")
        main = source[source.index('if __name__ == "__main__":'):]

        self.assertIn("_acquire_single_instance_lock()", main)
        self.assertLess(
            main.index("_acquire_single_instance_lock()"),
            main.index("init_lan_certificate()"),
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
