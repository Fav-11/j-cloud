"""Tests for the one-time J-Cloud startup tray notification.

These tests never touch the real Windows tray: they stub out the tray
icon and exercise the exact notification text the user asked for, plus
the once-only guard that prevents duplicate notifications.
"""

import pytest

import server


class FakeTrayIcon:
    """Stand-in for pystray.Icon that records notify calls."""

    def __init__(self) -> None:
        self.notifications = []

    def notify(self, message: str, title: str = "J-Cloud Server") -> None:
        self.notifications.append((message, title))


@pytest.fixture(autouse=True)
def reset_startup_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reset the guard flag before every test so each starts clean."""
    monkeypatch.setattr(server, "_startup_notified", False)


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
