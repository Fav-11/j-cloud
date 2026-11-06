"""Tests for the tray-driven server restart state machine.

These tests never start, stop or touch a real J-Cloud server: they use
fake uvicorn servers and a throwaway local HTTP server for the health
probe.
"""

import ast
import http.server
import pathlib
import threading

import pytest

from jcloud_notification_contracts import EVENT_KINDS
from jcloud_restart import (
    IDLE,
    RESTARTING,
    RestartController,
    probe_health,
    run_server_loop,
)


class FakeServer:
    """Stands in for a uvicorn.Server."""

    def __init__(self):
        self.should_exit = False


def make_controller(servers, healthy=True):
    notifications = []
    logs = []
    controller = RestartController(
        servers_provider=lambda: list(servers),
        probe=lambda: healthy,
        notify=lambda message, title: notifications.append((message, title)),
        log=logs.append,
    )
    return controller, notifications, logs


class HealthHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler API
        if self.path != "/api/v1/health":
            self.send_error(404)
            return

        body = b'{"status":"ok"}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):  # noqa: A003 - stdlib signature
        pass


@pytest.fixture
def health_url():
    server = http.server.HTTPServer(("127.0.0.1", 0), HealthHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/api/v1/health"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_request_is_refused_when_the_server_is_not_running():
    controller, notifications, _ = make_controller([])

    accepted, reason = controller.request()

    assert accepted is False
    assert "not running" in reason
    assert controller.state == IDLE
    assert notifications == []


def test_request_asks_every_running_server_to_stop():
    servers = [FakeServer(), FakeServer()]
    controller, _, _ = make_controller(servers)

    accepted, reason = controller.request()

    assert accepted is True
    assert reason == ""
    assert all(server.should_exit for server in servers)
    assert controller.state == RESTARTING


def test_repeated_requests_are_refused_while_restarting():
    servers = [FakeServer()]
    controller, _, _ = make_controller(servers)

    assert controller.request()[0] is True

    accepted, reason = controller.request()

    assert accepted is False
    assert "already in progress" in reason
    assert controller.state == RESTARTING
    assert sum(1 for server in servers if server.should_exit) == 1


def test_verify_reports_success_only_after_a_healthy_probe():
    controller, notifications, logs = make_controller([FakeServer()], healthy=True)
    controller.request()

    assert controller.verify() is True
    assert controller.state == IDLE
    assert notifications == [
        ("J-Cloud server restarted successfully.", "J-Cloud Server")
    ]
    assert any("healthy" in line for line in logs)


def test_verify_reports_failure_when_the_server_never_comes_back():
    controller, notifications, _ = make_controller([FakeServer()], healthy=False)
    controller.request()

    assert controller.verify() is False
    assert controller.state == IDLE
    assert len(notifications) == 1
    assert "did not come back" in notifications[0][0]


def test_verify_without_a_request_does_nothing():
    controller, notifications, _ = make_controller([FakeServer()])

    assert controller.verify() is False
    assert controller.state == IDLE
    assert notifications == []


def test_a_finished_restart_allows_another_request():
    servers = [FakeServer()]
    controller, _, _ = make_controller(servers)

    assert controller.request()[0] is True
    servers[0].should_exit = False
    assert controller.verify() is True

    assert controller.request()[0] is True
    assert servers[0].should_exit is True


def test_the_loop_stops_the_old_server_before_starting_the_new_one():
    events = []
    builds = []
    serves = []
    restart_pending = threading.Event()

    def build_servers(run_startup):
        builds.append(run_startup)
        return [FakeServer()]

    def serve(servers):
        serves.append(servers)
        events.append("serve")
        if len(serves) == 1:
            # The tray accepted a restart: the servers have been asked
            # to stop, so the blocking serve call returns.
            restart_pending.set()

    def run_now(target):
        events.append("background")
        target()

    run_server_loop(
        build_servers=build_servers,
        serve=serve,
        publish_servers=lambda servers: events.append("publish"),
        clear_servers=lambda: events.append("clear"),
        restart_pending=restart_pending,
        start_tunnel=lambda: events.append("start-tunnel"),
        stop_tunnel=lambda: events.append("stop-tunnel"),
        verify_restart=lambda: events.append("verify"),
        run_in_background=run_now,
        log=lambda message: None,
    )

    assert builds == [True, False]
    assert len(serves) == 2
    # Old server stopped and cleared, tunnel stopped, only then was the
    # replacement published/served and its health check started.
    assert events.index("clear") < events.index("stop-tunnel")
    second_publish = len(events) - 1 - events[::-1].index("publish")
    assert events.index("stop-tunnel") < second_publish
    assert events.index("start-tunnel") > second_publish
    assert events.count("background") == 1
    assert events.count("verify") == 1


def test_the_loop_does_not_restart_without_a_request():
    events = []

    run_server_loop(
        build_servers=lambda run_startup: [FakeServer()],
        serve=lambda servers: events.append("serve"),
        publish_servers=lambda servers: events.append("publish"),
        clear_servers=lambda: events.append("clear"),
        restart_pending=threading.Event(),
        start_tunnel=lambda: events.append("start-tunnel"),
        stop_tunnel=lambda: events.append("stop-tunnel"),
        verify_restart=lambda: events.append("verify"),
        run_in_background=lambda target: events.append("background"),
    )

    assert events == ["publish", "serve", "clear"]


def test_restart_event_kind_is_part_of_the_notification_contract():
    assert "server_restarted" in EVENT_KINDS


def _function_source(filename, name):
    tree = ast.parse(pathlib.Path(filename).read_text(encoding="utf-8"))

    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return ast.unparse(node)

    raise AssertionError(f"{name} not found in {filename}")


def test_restart_event_is_announced_only_after_a_healthy_check():
    verify = _function_source("server.py", "_verify_restart")

    assert "if healthy:" in verify
    assert "_report_server_restarted()" in verify
    # The announcement sits in the healthy branch, not the failure path.
    assert verify.index("if healthy:") < verify.index("_report_server_restarted()")


def test_restart_event_pipeline_is_wired_end_to_end():
    events = pathlib.Path("jcloud_notification_events.py").read_text(encoding="utf-8")
    assert "class LaptopRestart" in events
    assert "/api/v1/notifications/b2/laptop-restart" in events
    assert "enqueue_server_restarted" in events

    reporter = _function_source("server.py", "_report_server_restarted")
    assert "/api/v1/notifications/b2/laptop-restart" in reporter
    assert "device_id" in reporter and "restart_id" in reporter

    migration = pathlib.Path(
        "migrations/versions/0012_server_restart_notifications.py"
    ).read_text(encoding="utf-8")
    assert "server_restarted" in migration
    assert "outbox_kind_check" in migration


def test_probe_health_accepts_a_live_health_endpoint(health_url):
    assert probe_health(health_url, timeout=2.0, interval=0.05) is True


def test_probe_health_rejects_a_closed_port():
    # Port 1 is never an HTTP server on a developer machine; the probe
    # must give up quickly instead of hanging the restart.
    assert (
        probe_health(
            "http://127.0.0.1:1/api/v1/health",
            timeout=0.3,
            request_timeout=0.2,
            interval=0.05,
        )
        is False
    )
