"""Tests for the one-time J-Cloud startup notification.

The startup notification is a modern Windows toast, with the tray balloon
kept as the fallback for machines where the toast transport is unavailable.
The unit tests never touch the real Windows tray in the unit tests: they stub
the transports and exercise the exact notification text, the once-only
guard, the toast-first ordering and the fallback ordering.

One integration test does use a real Windows tray icon (and the real
``shell32.Shell_NotifyIconW`` behind it) to prove the balloon fallback is really
issued against the shell. It only runs on Windows.
"""

import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import time
from unittest import mock

import pytest

# Isolate credentials before importing server, exactly like the other test
# modules: without this, server.USER_DATA_DIR resolves to the real user data
# dir and any later module asserting isolation fails on a combined run.
TEST_DATA_DIR = os.environ.get("JCLOUD_TEST_DATA_DIR")
if not TEST_DATA_DIR:
    TEST_DATA_DIR = tempfile.mkdtemp(prefix="jcloud_startup_notif_test_")
    os.environ["JCLOUD_TEST_DATA_DIR"] = TEST_DATA_DIR

os.environ["MY_CLOUD_USER_DATA_DIR"] = TEST_DATA_DIR
os.environ["USER_DATA_DIR"] = TEST_DATA_DIR
os.environ["DATABASE_URL"] = (
    "sqlite:///" + os.path.join(TEST_DATA_DIR, "test.db").replace("\\", "/")
)

import server  # noqa: E402


def _assert_isolated_test_data():
    """Fail loudly if any credential path escapes TEST_DATA_DIR."""

    allowed = os.path.realpath(TEST_DATA_DIR)
    resolved = os.path.realpath(server.USER_DATA_DIR)

    if os.path.commonpath([resolved, allowed]) != allowed:
        raise AssertionError("Credentials escaped the test temp dir.")


def setUpModule():
    _assert_isolated_test_data()


class FakeTrayIcon:
    """Stand-in for pystray.Icon that records notify calls."""

    def __init__(self) -> None:
        self.notifications = []
        self.title = "J-Cloud Server"

    def notify(self, message: str, title: str = "J-Cloud Server") -> None:
        self.notifications.append((message, title))

    def update_menu(self) -> None:
        pass


class HealthyRestart:
    """Stands in for RestartController: every restart verifies."""

    def verify(self) -> bool:
        return True


MESSAGE = "J-Cloud has started running, right click the icon for more settings"
TITLE = "J-Cloud"


@pytest.fixture(autouse=True)
def toast_transport_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stop the unit tests posting real toasts or polling the shell."""

    monkeypatch.setattr(server, "_show_toast_windows", False)


@pytest.fixture
def toast_preference(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch):
    """Point the persisted preference at a temp file, starting absent."""

    path = tmp_path / ".toast_enabled"
    monkeypatch.setattr(server, "TOAST_PREFERENCE_FILE", str(path))
    return path


@pytest.fixture(autouse=True)
def reset_startup_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reset the guard flag before every test so each starts clean."""
    monkeypatch.setattr(server, "_startup_notified", False)


def _completed(returncode=0, stderr=b""):
    return subprocess.CompletedProcess([], returncode, stdout=b"", stderr=stderr)


def _stub_powershell(monkeypatch: pytest.MonkeyPatch, returncode=0, stderr=b""):
    """Replace the PowerShell transport and record what it was asked to run."""

    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)
        return _completed(returncode, stderr)

    monkeypatch.setattr(server.subprocess, "run", fake_run)
    return calls


def test_startup_notification_shows_exact_text_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The startup notification carries the exact requested title/message."""
    icon = FakeTrayIcon()
    monkeypatch.setattr(server, "_tray_icon", icon)

    server._notify_startup_once()
    server._notify_startup_once()  # repeated call must not duplicate

    assert icon.notifications == [
        (
            "J-Cloud has started running, right click the icon for more settings",
            "J-Cloud",
        )
    ]


def test_startup_notification_is_skipped_when_tray_icon_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No crash and no notification when the tray icon has not been created."""
    monkeypatch.setattr(server, "_tray_icon", None)

    # Should not raise even though the icon is None.
    server._notify_startup_once()


def test_startup_notification_respects_previous_guard_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Once the flag is already set, no notification is shown."""
    icon = FakeTrayIcon()
    monkeypatch.setattr(server, "_tray_icon", icon)
    monkeypatch.setattr(server, "_startup_notified", True)

    server._notify_startup_once()

    assert icon.notifications == []


def test_startup_notification_prefers_the_toast_over_the_balloon(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A toast that posts wins: the balloon must not fire as well."""
    icon = FakeTrayIcon()
    monkeypatch.setattr(server, "_tray_icon", icon)
    monkeypatch.setattr(server, "_show_toast_windows", True)
    calls = _stub_powershell(monkeypatch, returncode=0)

    server._notify_startup_once()

    assert icon.notifications == []

    command = calls[0]
    assert command[0] == "powershell.exe"
    script = command[command.index("-Command") + 1]
    # A real WinRT toast (ToastText02: bold title line above the body), not
    # a balloon.
    assert "ToastText02" in script
    assert TITLE in script
    assert MESSAGE in script


def test_startup_notification_falls_back_to_the_balloon(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A toast that could not post falls back to the tray balloon."""
    icon = FakeTrayIcon()
    monkeypatch.setattr(server, "_tray_icon", icon)
    monkeypatch.setattr(server, "_show_toast_windows", True)
    _stub_powershell(monkeypatch, returncode=1, stderr=b"blocked by policy")

    server._notify_startup_once()

    assert icon.notifications == [(MESSAGE, TITLE)]


def test_startup_notification_skips_the_toast_when_it_is_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With the toast transport off, no PowerShell process is started."""
    icon = FakeTrayIcon()
    monkeypatch.setattr(server, "_tray_icon", icon)
    calls = _stub_powershell(monkeypatch, returncode=0)

    server._notify_startup_once()

    assert calls == []
    assert icon.notifications == [(MESSAGE, TITLE)]


def test_startup_notification_reopens_after_a_healthy_tray_restart(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    """A healthy tray restart re-announces the startup text.

    A tray restart never re-runs the FastAPI startup event, so the once-only
    guard has to be cleared by the restart itself.
    """
    icon = FakeTrayIcon()
    monkeypatch.setattr(server, "_tray_icon", icon)
    monkeypatch.setattr(server, "_restart_controller", HealthyRestart())
    monkeypatch.setattr(server, "_report_server_restarted", lambda: None)
    monkeypatch.setattr(server, "_write_restart_log", lambda message: None)
    monkeypatch.setattr(
        server, "_RESTART_FLAG", str(tmp_path / "restart_requested.flag")
    )

    server._notify_startup_once()
    assert icon.notifications == [(MESSAGE, TITLE)]

    # Repeated menu refreshes stay silent: only a restart clears the guard.
    server._notify_startup_once()
    assert icon.notifications == [(MESSAGE, TITLE)]

    server._verify_restart()
    assert icon.notifications == [(MESSAGE, TITLE), (MESSAGE, TITLE)]


def test_toast_toggle_disables_the_transport_and_persists_it(
    monkeypatch: pytest.MonkeyPatch,
    toast_preference: pathlib.Path,
) -> None:
    """Turning toasts off writes the preference and stops this process toasting."""
    monkeypatch.setattr(server, "_show_toast_windows", True)
    monkeypatch.setattr(server, "_refresh_tray_menu", lambda: None)

    server._on_tray_disable_toasts(None, None)

    assert toast_preference.read_text(encoding="utf-8") == "disabled"
    assert server._show_toast_windows is False
    assert server.load_toast_enabled() is False


def test_toast_toggle_enables_the_transport_and_persists_it(
    monkeypatch: pytest.MonkeyPatch,
    toast_preference: pathlib.Path,
) -> None:
    """Turning toasts back on writes the preference and takes effect at once."""
    monkeypatch.setattr(server, "_refresh_tray_menu", lambda: None)

    server._on_tray_enable_toasts(None, None)

    assert toast_preference.read_text(encoding="utf-8") == "enabled"
    assert server._show_toast_windows is True
    assert server.load_toast_enabled() is True


def test_toast_preference_defaults_to_enabled_without_a_file(
    toast_preference: pathlib.Path,
) -> None:
    """An upgraded installation keeps the modern toast."""

    assert server.load_toast_enabled() is True
    assert server.get_toast_enabled() is True


def test_toast_toggle_leaves_the_transport_alone_when_the_save_fails(
    monkeypatch: pytest.MonkeyPatch,
    toast_preference: pathlib.Path,
) -> None:
    """A failed write must not silently change what this process does."""
    monkeypatch.setattr(server, "_show_toast_windows", True)
    monkeypatch.setattr(server, "save_toast_enabled", lambda *a, **k: False)
    refresh = mock.Mock()
    monkeypatch.setattr(server, "_refresh_tray_menu", refresh)

    server._on_tray_disable_toasts(None, None)

    assert not toast_preference.exists()
    assert server._show_toast_windows is True
    refresh.assert_not_called()


def _menu_texts(menu) -> list[str]:
    texts = []

    for item in menu.items:
        if isinstance(item, type(menu)):  # a submenu
            texts.extend(_menu_texts(item))
            continue
        texts.append(item.text if callable(item.text) else item.text)

    return texts


def test_tray_menu_offers_the_opposite_toast_choice(
    monkeypatch: pytest.MonkeyPatch,
    toast_preference: pathlib.Path,
) -> None:
    """The tray names the transport in use and the one action it offers."""
    monkeypatch.setattr(server, "_refresh_tray_menu", lambda: None)

    server._on_tray_disable_toasts(None, None)
    texts = _menu_texts(server._build_tray_menu())
    assert "Notifications: tray balloon only" in texts
    assert "Use modern Windows toasts" in texts

    server._on_tray_enable_toasts(None, None)
    texts = _menu_texts(server._build_tray_menu())
    assert "Notifications: Windows toast" in texts
    assert "Use the tray balloon only (no modern toast)" in texts


@pytest.mark.skipif(
    not sys.platform.startswith("win"),
    reason="Shell_NotifyIcon and a real tray icon only exist on Windows.",
)
def test_startup_balloon_is_issued_against_a_real_windows_shell_icon() -> None:
    """The balloon fallback must be issued against a real Windows shell icon.

    A genuine ``pystray.Icon`` is created and run on a real background thread,
    so the notification travels through the actual ``shell32.Shell_NotifyIconW``
    call that owns shell balloons. Only that one call is wrapped: it still
    delegates to the real shell, and the recording proves the balloon carried
    the startup text against the icon's real window handle.
    """

    import pystray
    from pystray._util import win32 as win32_bindings

    icon = pystray.Icon("j_cloud", server._make_tray_image(), "J-Cloud Server", None)
    calls: list[tuple] = []
    real_shell_call = win32_bindings.Shell_NotifyIcon

    def recording_shell_call(code, data):
        calls.append((code, data))
        return real_shell_call(code, data)

    # The real ctypes binding is swapped for one that delegates to it, so the
    # balloon is still issued against the shell: only the recording is added.
    win32_bindings.Shell_NotifyIcon = recording_shell_call

    # The setup callback is a no-op so that visibility (and therefore the
    # NIM_ADD registration of the real shell icon) is driven here.
    thread = threading.Thread(
        target=icon.run,
        args=(lambda icon: None,),
        name="jcloud-test-tray",
        daemon=True,
    )
    thread.start()

    try:
        deadline = time.monotonic() + 20.0
        while icon._hwnd is None and time.monotonic() < deadline:
            time.sleep(0.05)

        assert icon._hwnd is not None, "the real tray icon never created a window"

        icon.visible = True

        server._tray_icon = icon
        server._notify_startup_once()

        icon.visible = False
    finally:
        server._tray_icon = None
        win32_bindings.Shell_NotifyIcon = real_shell_call
        try:
            icon.stop()
        except Exception:  # noqa: BLE001 - teardown must never fail the test
            pass
        thread.join(timeout=10)

    registered = [data for code, data in calls if code == win32_bindings.NIM_ADD]
    assert registered, "no real shell icon was registered (NIM_ADD is missing)"
    assert all(data.hWnd == icon._hwnd for data in registered)

    balloons = [
        data
        for code, data in calls
        if code == win32_bindings.NIM_MODIFY and (data.uFlags & win32_bindings.NIF_INFO)
    ]

    # Exactly one balloon, carrying the startup text, for the icon's own window.
    assert [(data.szInfo, data.szInfoTitle) for data in balloons] == [
        (MESSAGE, TITLE)
    ]
    assert all(data.hWnd == icon._hwnd for data in balloons)