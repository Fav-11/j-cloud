"""Controlled restart of the J-Cloud laptop server.

The Windows system-tray icon is created inside the server process itself,
so a restart has to keep that process (and therefore the icon) alive. This
module owns the small state machine behind the tray's "Restart Server"
item:

    idle -> restarting -> (the serve loop stops the old servers)
         -> verifying  -> idle

* :meth:`RestartController.request` asks every running uvicorn server to
  stop gracefully (``should_exit = True``) and refuses a second request
  while one is still in progress.
* The server's serve loop notices the request, stops the tunnel, builds a
  fresh pair of uvicorn servers with the same configuration and calls
  :meth:`RestartController.verify` once they are serving.
* ``verify`` polls the public health endpoint. Only a healthy response
  ends the restart with a success notification; anything else is reported
  as a failure.

The Windows runner (``run_server_background.ps1``) still owns the process
itself. It is never asked to start a second copy; it only uses the restart
flag file as a fallback if the process dies during a requested restart.
"""

from __future__ import annotations

import threading
import time
import urllib.request
from typing import Callable, Optional

IDLE = "idle"
RESTARTING = "restarting"
VERIFYING = "verifying"


def probe_health(
    url: str,
    timeout: float = 25.0,
    request_timeout: float = 2.0,
    interval: float = 0.5,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    opener: Optional[Callable[..., object]] = None,
) -> bool:
    """Return True once *url* answers HTTP 200 before *timeout* seconds."""

    open_url = opener or urllib.request.urlopen
    deadline = clock() + timeout

    while True:
        try:
            with open_url(url, timeout=request_timeout) as response:
                status = getattr(response, "status", None)
                if status is None:
                    status = response.getcode()

                if status == 200:
                    return True
        except Exception:  # noqa: BLE001 - any failure means "not healthy yet"
            pass

        if clock() >= deadline:
            return False

        sleep(interval)


def run_server_loop(
    *,
    build_servers: Callable[[bool], list],
    serve: Callable[[list], None],
    publish_servers: Callable[[list], None],
    clear_servers: Callable[[], None],
    restart_pending: threading.Event,
    start_tunnel: Callable[[], None],
    stop_tunnel: Callable[[], None],
    verify_restart: Callable[[], None],
    run_in_background: Callable[[Callable[[], None]], None],
    log: Optional[Callable[[str], None]] = None,
) -> None:
    """Serve until no restart is pending.

    ``serve`` blocks until every server it was given has stopped. The
    loop only builds and serves the replacement after that, so two server
    instances can never run at the same time.

    The tunnel is stopped while no server is listening and started again
    for the replacement. ``verify_restart`` runs in the background so it
    can poll the health endpoint while the new servers finish binding.
    """

    log = log or (lambda message: None)
    first_run = True

    while True:
        servers = build_servers(first_run)
        publish_servers(servers)

        if not first_run:
            start_tunnel()
            run_in_background(verify_restart)

        first_run = False

        try:
            serve(servers)
        finally:
            clear_servers()

        if not restart_pending.is_set():
            return

        restart_pending.clear()
        log("Restart requested: old servers stopped, starting a new instance.")
        stop_tunnel()


class RestartController:
    """Owns the idle/restarting/verifying state for one server process."""

    def __init__(
        self,
        servers_provider: Callable[[], list],
        probe: Callable[[], bool],
        notify: Optional[Callable[[str, str], None]] = None,
        log: Optional[Callable[[str], None]] = None,
    ) -> None:
        self._servers_provider = servers_provider
        self._probe = probe
        self._notify = notify or (lambda message, title: None)
        self._log = log or (lambda message: None)
        self._lock = threading.Lock()
        self._state = IDLE

    @property
    def state(self) -> str:
        with self._lock:
            return self._state

    @property
    def busy(self) -> bool:
        with self._lock:
            return self._state != IDLE

    def request(self) -> tuple[bool, str]:
        """Ask the running servers to stop for a restart.

        Returns ``(accepted, reason)``. A refused request leaves the
        current server running untouched.
        """

        with self._lock:
            if self._state != IDLE:
                return False, "A restart is already in progress."

            servers = list(self._servers_provider() or ())

            if not servers:
                return False, "The server is not running yet."

            self._state = RESTARTING

        for server in servers:
            server.should_exit = True

        self._log("Restart requested; stopping the running servers.")
        return True, ""

    def verify(self) -> bool:
        """Health-check the restarted server and finish the restart."""

        with self._lock:
            if self._state == IDLE:
                return False
            self._state = VERIFYING

        healthy = bool(self._probe())

        with self._lock:
            self._state = IDLE

        if healthy:
            self._log("Restart finished; the server is healthy.")
            self._notify("J-Cloud server restarted successfully.", "J-Cloud Server")
        else:
            self._log("Restart failed: the restarted server never became healthy.")
            self._notify(
                "J-Cloud server did not come back after the restart. "
                "Check the log in the tray's log folder.",
                "J-Cloud Server",
            )

        return healthy
