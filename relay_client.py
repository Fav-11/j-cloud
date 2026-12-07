"""
relay_client.py — R-15: laptop-side J-Cloud Relay client.

The PHONE creates the relay session on the online backend and waits at
the relay. This client runs inside the laptop server process and:

  1. Polls  GET  /api/v1/relay/sessions/pending?device_id=<ours>
     (online user JWT) to discover sessions waiting for this laptop.
  2. Mints a single-use laptop token:
     POST /api/v1/relay/sessions/<id>/token  {role: laptop, device_id}
  3. Connects TLS to the relay and sends MSG_AUTH {"relay_token": ...}
     (spec §9 JCR1 framing), waiting for the phone to pair.
  4. Bridges the session: MSG_TRANSPORT payloads carry a tiny
     multiplexing envelope so many HTTP requests share the one
     authenticated relay connection (the relay pairs exactly one
     phone + one laptop connection per session):

         u8  type      0=DATA  1=HALF_CLOSE  2=ABORT
         u32 stream_id (big-endian, chosen by the phone)
         u16 length    (big-endian)
         data          <length> bytes (empty for HALF_CLOSE/ABORT)

     Each stream is bridged to 127.0.0.1:<LOCAL_PORT> — the laptop's
     own HTTP server, the same loopback target cloudflared uses.
     The first DATA chunk of a stream gets an `X-JCloud-Relay: 1`
     header injected after the request line so
     is_remote_cloudflare_request() classifies it as REMOTE access.

No secrets are logged. Tokens live only in memory.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import random
import secrets
import socket
import ssl
import struct
import time
from datetime import datetime, timezone

import requests
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

# Logging.
#
# This MUST be a child of the "j_cloud" logger that server.py configures.
# server.py attaches its console + rotating-file handlers to "j_cloud"
# and sets propagate = False there, so a sibling "relay_client" logger
# inherited NONE of them: every INFO record ("Joining relay session",
# "Relay session ... ended") was dropped, and only WARNING+ survived via
# logging's lastResort stderr handler. Child loggers do propagate to
# "j_cloud", so "j_cloud.relay" logs to the real log file while leaving
# server.py's handler setup untouched.
logger = logging.getLogger("j_cloud.relay")

# ---------------------------------------------------------------------
# Retry helper for transient network errors
# ---------------------------------------------------------------------

_TRANSIENT_NETWORK_ERRORS = (
    ConnectionResetError,
    ConnectionAbortedError,
    ssl.SSLEOFError,
    ssl.SSLError,
    TimeoutError,
    asyncio.TimeoutError,
)


def _parse_backend_utc(value) -> float | None:
    """Backend timestamps are NAIVE ISO-8601 UTC strings.

    datetime.fromisoformat() on a zone-less string yields a naive
    datetime, which arithmetic against time.time() would silently
    misinterpret as LOCAL time (most laptops are not UTC). This pins
    naive stamps to UTC and returns a POSIX timestamp, or None when
    unparseable (the caller must then fail open, not fail stuck).
    """

    if not value:
        return None

    stamp = str(value).strip()

    if not stamp:
        return None

    if stamp.endswith("Z"):
        stamp = stamp[:-1] + "+00:00"

    try:
        parsed = datetime.fromisoformat(stamp)
    except ValueError:
        return None

    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)

    return parsed.timestamp()


def _pair_from_time(session: dict) -> float | None:
    """Latest time the pending session was still plausibly fresh.

    pair_from = max(created_at, last_token_at): a phone that re-auths an
    already-created session refreshes last_token_at on every single-use
    token mint, so a late laptop keeps being allowed to pair a LIVE
    session even though its created_at is old.
    """

    created = _parse_backend_utc(session.get("created_at"))
    last_token = _parse_backend_utc(session.get("last_token_at"))

    if created is None and last_token is None:
        return None

    return max(t for t in (created, last_token) if t is not None)


def _float_env(name: str, default: float) -> float:
    """Read a tuning knob from the environment; garbage falls back."""

    raw = (os.getenv(name) or "").strip()

    if not raw:
        return default

    try:
        value = float(raw)
    except ValueError:
        logger.warning("Ignoring invalid %s=%r", name, raw)
        return default

    return value


async def _retry_with_backoff(
    coro_factory,
    *,
    max_attempts: int = 3,
    base_delay: float = 1.0,
    max_delay: float = 10.0,
    operation_name: str = "operation",
    retry_if=None,
):
    """Run a coroutine factory with bounded exponential backoff.

    Only transient network errors are retried. `retry_if` can veto a
    retry for a specific transient error that is really permanent (a
    certificate verification failure is retried by TLS as an SSLError
    but will fail identically every time).
    """

    last_exc = None

    for attempt in range(max_attempts):
        try:
            return await coro_factory()
        except _TRANSIENT_NETWORK_ERRORS as exc:
            last_exc = exc

            if retry_if is not None and not retry_if(exc):
                raise

            if attempt == max_attempts - 1:
                logger.warning(
                    "%s failed after %d attempts: %s",
                    operation_name,
                    max_attempts,
                    exc,
                )
                raise

            delay = min(
                base_delay * (2 ** attempt) + random.uniform(0, 0.5),
                max_delay,
            )

            logger.warning(
                "%s transient error (%s), retrying in %.1fs (attempt %d/%d)",
                operation_name,
                type(exc).__name__,
                delay,
                attempt + 1,
                max_attempts,
            )

            await asyncio.sleep(delay)

    # Unreachable when max_attempts >= 1; keeps type checkers happy.
    raise last_exc if last_exc is not None else RuntimeError(operation_name)


def _enable_tcp_keepalive(sock) -> None:
    """Best-effort TCP keep-alive on an accepted outbound socket.

    Mobile carriers and CGNAT drop idle TCP mappings (often after
    30-120 s), which is what kills a paired relay session while the
    phone is sitting on a hotspot. Keep-alive probes keep the mapping
    warm without application heartbeat traffic.

    Platform differences are expected: Windows uses SIO_KEEPALIVE_VALS,
    Linux TCP_KEEPIDLE/TCP_KEEPINTVL/TCP_KEEPCNT and macOS only has
    TCP_KEEPALIVE. Every option is attempted independently and failure
    is non-fatal - the connection is still usable without them.
    """

    if sock is None:
        return

    # NOTE: asyncio hands back its own TransportSocket proxy, which has
    # setsockopt() but NOT ioctl(). Every step here must be best-effort:
    # a keep-alive tweak may never break an otherwise good session.
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    except Exception:  # noqa: BLE001
        return

    idle_s = max(1, int(_float_env("RELAY_TCP_KEEPALIVE_IDLE", 30)))
    interval_s = max(1, int(_float_env("RELAY_TCP_KEEPALIVE_INTERVAL", 10)))
    probes = max(1, int(_float_env("RELAY_TCP_KEEPALIVE_PROBES", 3)))

    sio_keepalive = getattr(socket, "SIO_KEEPALIVE_VALS", None)
    ioctl = getattr(sock, "ioctl", None)

    if sio_keepalive is not None and callable(ioctl):
        # Windows: (enable, idle_ms, interval_ms); probe count is fixed.
        try:
            ioctl(sio_keepalive, (1, idle_s * 1000, interval_s * 1000))
            return
        except Exception:  # noqa: BLE001
            pass

    # POSIX (and modern Windows): Linux has all three, macOS only has
    # TCP_KEEPALIVE, older stacks have none of them.
    idle_opt = getattr(socket, "TCP_KEEPIDLE", None)

    if idle_opt is None:
        idle_opt = getattr(socket, "TCP_KEEPALIVE", None)

    for opt, value in (
        (idle_opt, idle_s),
        (getattr(socket, "TCP_KEEPINTVL", None), interval_s),
        (getattr(socket, "TCP_KEEPCNT", None), probes),
    ):
        if opt is None:
            continue

        try:
            sock.setsockopt(socket.IPPROTO_TCP, opt, value)
        except Exception:  # noqa: BLE001
            pass

# ---------------------------------------------------------------------
# Mux envelope constants (shared contract with the phone app)
# ---------------------------------------------------------------------

MUX_DATA = 0x00
MUX_HALF_CLOSE = 0x01
MUX_ABORT = 0x02

_MUX_HEADER = struct.Struct(">BIH")          # type, stream_id, length
_MAX_MUX_PAYLOAD = 60000                     # fits inside MSG_TRANSPORT

# JCR1 frame constants (spec §9) — kept in sync with relay/frame.py
_JCR_MAGIC = b"JCR1"
_JCR_VERSION = 0x01
_MSG_AUTH = 0x03
_MSG_TRANSPORT = 0x02
_MSG_CLOSE = 0x04
_MSG_REJECT = 0x05
_JCR_HEADER = struct.Struct(">4sBBHI")
_MAX_TRANSPORT_PAYLOAD = 65535                # spec §9.4 MSG_TRANSPORT max

# E2E tunnel encryption (relay security fix #1).
#
# The relay terminates TLS on both legs, so MSG_TRANSPORT payloads are
# otherwise readable (and writable) by the relay operator. The phone
# and the laptop instead share a per-session traffic key from the
# online backend (see online_backend._derive_relay_session_key) and
# every mux DATA payload is AES-256-GCM encrypted between them:
#
#     u8  version   _E2E_VERSION (currently 1)
#     12B nonce     random per message (secrets module)
#     ct+tag        AES-256-GCM ciphertext, 16-byte tag appended
#
# HALF_CLOSE / ABORT carry no payload and are sent unencrypted. A
# payload that fails to decrypt (wrong version, truncated, tampered,
# key mismatch) aborts only that stream, never the whole session.
_E2E_VERSION = 0x01
_E2E_NONCE_BYTES = 12
_E2E_TAG_BYTES = 16
_E2E_HEADER_BYTES = 1 + _E2E_NONCE_BYTES  # version + nonce
_E2E_OVERHEAD = _E2E_HEADER_BYTES + _E2E_TAG_BYTES


def e2e_encrypt(session_key: bytes, plaintext: bytes) -> bytes:
    """Encrypt one mux DATA payload. Shared wire format with the app."""

    nonce = secrets.token_bytes(_E2E_NONCE_BYTES)
    # AESGCM.encrypt appends the 16-byte tag to the ciphertext.
    ciphertext = AESGCM(session_key).encrypt(nonce, plaintext, None)

    return (
        bytes([_E2E_VERSION]) + nonce + ciphertext
    )


def e2e_decrypt(session_key: bytes, payload: bytes) -> bytes:
    """Decrypt one mux DATA payload. Raises on any integrity failure."""

    if len(payload) < _E2E_OVERHEAD:
        raise InvalidTag()  # too short to be a valid ciphertext

    if payload[0] != _E2E_VERSION:
        raise InvalidTag()  # unknown format version: fail closed

    nonce = payload[1:_E2E_HEADER_BYTES]

    return AESGCM(session_key).decrypt(nonce, payload[_E2E_HEADER_BYTES:], None)


# Custom User-Agent: default Python client signatures are blocked by
# Cloudflare in front of the online backend (error 1010, see relay fix).
_HTTP_UA = "jcloud-laptop-relay/1.0"


class RelayClient:

    def __init__(
        self,
        *,
        backend_url: str,
        get_access_token,        # () -> str | None  (online user JWT)
        refresh_access_token,    # () -> bool        (force refresh)
        get_device_id,           # () -> str         (this laptop's id)
        local_port: int,
        poll_interval: float = 5.0,
        relay_host: str = "",
        relay_port: int = 0,
        tls_insecure: bool = False,
        max_concurrent_sessions: int = 3,
        e2e_enabled: bool = True,
    ) -> None:
        self._backend_url = backend_url.rstrip("/")
        self._get_access_token = get_access_token
        self._refresh_access_token = refresh_access_token
        self._get_device_id = get_device_id
        self._local_port = local_port
        self._poll_interval = poll_interval
        self._relay_host = relay_host
        self._relay_port = relay_port
        self._tls_insecure = tls_insecure
        # P1 #7: a pending-session COUNT cap of 2 used to park BOTH
        # slots on zombie sessions whose phones had already timed out
        # their pairing window, blocking any fresher session. Three
        # slots + the freshness gate below keep the healthy sessions
        # joinable; the count applies to LIVE relay tasks in
        # _active_tasks (each join runs as its own task).
        self._max_concurrent = max(1, max_concurrent_sessions)
        # E2E encrypt can be turned off only for targeted debugging; the
        # default is ON so a misconfigured deployment fails closed.
        self._e2e_enabled = e2e_enabled or os.getenv(
            "RELAY_E2E_DISABLED", "0"
        ) != "1"

        self._active_tasks: set[asyncio.Task] = set()
        # Handles stopped here are never restarted: revocation is final.
        # session_id -> task, so a poll can never start a SECOND join
        # for a session that is already being joined.
        self._session_tasks: dict[str, asyncio.Task] = {}
        # Sessions currently in the mint -> connect -> AUTH handshake.
        # This is what _max_concurrent limits: a session that is already
        # ESTABLISHED and bridging a phone must not consume a join slot,
        # otherwise three long-lived sessions would permanently block
        # every new pairing.
        self._join_in_flight: set[str] = set()
        # session_id -> monotonic time of last join attempt: a session
        # whose pairing never completed stays 'pending' on the backend
        # until it expires, so rate-limit our retries locally.
        self._join_attempts: dict[str, float] = {}
        self._attempt_cooldown = 120.0
        # session_id -> wall-clock time this laptop first saw the
        # session in a pending list. Used ONLY to stop a first sighting
        # of an already-old session from being deleted before we have
        # actually observed it (and to absorb clock skew safely).
        self._session_first_seen: dict[str, float] = {}
        # Bound the per-poll stale-session cleanup so a backend having
        # a bad day cannot stall the poll (and pairing) behind many
        # sequential HTTP DELETEs.
        self._max_stale_deletes_per_poll = 2

        # P1 #7: freshness gate. A pending session whose phone has been
        # silent longer than this has almost certainly timed out its
        # ~30 s relay pairing window already - joining it parks a slot
        # on a zombie. Default 30 s; RELAY_JOIN_MAX_AGE_SECONDS tunes it.
        self._join_max_age = max(1.0, _float_env(
            "RELAY_JOIN_MAX_AGE_SECONDS", 30.0
        ))
        # P1 #7: a pending session older than this is actively DELETED
        # (owner-only backend cleanup; 404-safe on older backends and
        # refused with 409 by the backend itself if it just became
        # established). Default 180 s, RELAY_DELETE_STALE_AFTER_SECONDS.
        self._delete_stale_after = max(
            self._join_max_age, _float_env(
                "RELAY_DELETE_STALE_AFTER_SECONDS", 180.0
            )
        )

        # P1 #9: bounded jittered exponential backoff for the pending
        # poll. Starts at poll_interval, doubles on poll failures up to
        # the cap, and resets on every successful poll so genuinely
        # pending sessions are still discovered promptly.
        self._poll_max_interval = max(
            self._poll_interval, _float_env("RELAY_POLL_MAX_INTERVAL", 30.0)
        )
        self._poll_delay = self._poll_interval

        # S4-1: set when this laptop is told it is no longer entitled
        # (revocation, account deletion, or a refresh refusal that can
        # never succeed). Ends the poll loop so no new session is joined.
        # The loop the client runs on is retained alongside it, so a
        # plain thread (the presence/revocation check) can stop it.
        self._stop_event = asyncio.Event()
        self._loop: asyncio.AbstractEventLoop | None = None

    # ------------------------- lifecycle ---------------------------

    async def run(self) -> None:
        logger.info(
            "Relay client started (backend=%s local_port=%d)",
            self._backend_url,
            self._local_port,
        )

        self._loop = asyncio.get_running_loop()

        while not self._stop_event.is_set():
            try:
                await self._poll_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning("Relay poll failed: %s", exc)
                # A poll that NEVER RAN (transport error before an HTTP
                # status) is a failed poll for backoff purposes.
                self._note_poll_failure()

            # P1 #9: bounded exponential backoff with jitter. Successful
            # polls reset to the base interval; failures grow the delay
            # towards _poll_max_interval, and the jitter stops every
            # laptop on the account from polling in synchronized bursts
            # after a backend hiccup.
            #
            # Waiting on the stop event keeps the same interval, but a
            # revocation now ends the wait immediately instead of
            # leaving the laptop relay-capable for the rest of the poll
            # delay.
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(), timeout=self._current_poll_delay()
                )
            except asyncio.TimeoutError:
                pass

        logger.info("Relay client stopped.")

    def request_stop(self) -> None:
        """Stop this client and drop its relay sockets from another thread.

        The laptop calls this when it learns it is no longer entitled
        (S4-1). Safe to call from a plain thread and more than once. It
        does two things, both on the client's own loop:

          1. set the stop event, which ends the poll loop so no session
             is joined or polled again; and
          2. cancel every live session task, whose finally block closes
             the relay socket - that is what ends this laptop's relay
             access now, rather than when the relay next re-checks it.

        If the client never started, the event is set directly: run()
        checks it before its first poll and there are no tasks to
        cancel.
        """

        loop = self._loop

        if loop is None or loop.is_closed():
            self._stop_event.set()
            return

        try:
            loop.call_soon_threadsafe(self._apply_stop)
        except RuntimeError:
            # The loop shut down between the check and the hand-off.
            self._stop_event.set()

    def _apply_stop(self) -> None:
        """Set the stop event on the client's loop; never called directly."""

        self._stop_event.set()

        for task in [t for t in self._active_tasks if not t.done()]:
            task.cancel()

    def _note_poll_success(self) -> None:
        self._poll_delay = self._poll_interval

    def _note_poll_failure(self) -> None:
        self._poll_delay = min(
            self._poll_delay * 2.0, self._poll_max_interval
        )

    def _current_poll_delay(self) -> float:
        return max(1.0, self._poll_delay * random.uniform(0.85, 1.15))

    def _prune_join_attempts(self, now: float) -> None:
        """P1 #8: cap the join-attempt tracker's growth.

        Entries younger than the active-retry window (several cooldown
        rounds, minimum 15 min) are NEVER removed - pruning must not
        resurrect a session the client is deliberately cooling down,
        otherwise a permanently unpairable session would be rejoined in
        a tight loop. A hard size cap bounds pathological churn too.
        """

        cutoff = now - max(self._attempt_cooldown * 7.5, 900.0)

        stale = [
            session_id
            for session_id, last in self._join_attempts.items()
            if last < cutoff
        ]

        for session_id in stale:
            self._join_attempts.pop(session_id, None)

        if len(self._join_attempts) > 256:
            by_age = sorted(
                self._join_attempts.items(), key=lambda kv: kv[1]
            )
            for session_id, _ in by_age[: len(self._join_attempts) - 256]:
                self._join_attempts.pop(session_id, None)

        # First-seen markers use WALL clock (they are compared with
        # backend timestamps), so prune them against wall time, then
        # bound the structure by size like the join tracker.
        wall_cutoff = time.time() - max(self._attempt_cooldown * 7.5, 900.0)

        for session_id, first_seen in list(self._session_first_seen.items()):
            if first_seen < wall_cutoff:
                self._session_first_seen.pop(session_id, None)

        if len(self._session_first_seen) > 256:
            by_age = sorted(
                self._session_first_seen.items(), key=lambda kv: kv[1]
            )
            for session_id, _ in by_age[: len(self._session_first_seen) - 256]:
                self._session_first_seen.pop(session_id, None)

        if stale:
            logger.debug("Pruned %d join attempt entries", len(stale))

    def _delete_pending_session(self, session_id: str) -> None:
        """P1 #7: best-effort backend cleanup of a stale PENDING session.

        The DELETE endpoint is owner-only and pending-only, so this can
        never delete an established session (409) or another account's
        session (404: indistinguishable from nonexistent). An old
        backend without the endpoint also answers 404 - which is fine:
        the phone's own shutdown cleanup will eventually get it. This
        MUST NOT raise: the poll loop continues regardless.
        """

        try:
            response = self._backend_request(
                "DELETE",
                f"/api/v1/relay/sessions/{session_id}",
                # Cleanup is opportunistic: one short attempt. The poll
                # loop must never wait behind a slow backend here.
                timeout=8,
                attempts=1,
            )

            if response.status_code == 200:
                logger.info(
                    "Deleted stale pending session %s", session_id
                )
            elif response.status_code in (404, 409):
                # Gone (or raced to established/revoked): leave it be.
                logger.debug(
                    "Stale pending session %s not deletable (HTTP %d)",
                    session_id,
                    response.status_code,
                )
            else:
                logger.debug(
                    "Stale pending session %s delete returned %d",
                    session_id,
                    response.status_code,
                )
        except Exception as exc:  # noqa: BLE001
            logger.debug("Stale session delete failed: %s", exc)

        # Do not rejoin right after a delete: the backend may still hold
        # the row in cache consistency for a poll or two.
        self._join_attempts[session_id] = time.monotonic()

    def _start_session_task(self, session_id: str) -> None:
        existing = self._session_tasks.get(session_id)

        if existing is not None and not existing.done():
            # Two polls can see the same session before the first join
            # has finished its handshake; never start a duplicate.
            logger.debug(
                "Join already in progress for session %s; skipping",
                session_id,
            )
            return

        task = asyncio.ensure_future(self._join_session(session_id))
        self._session_tasks[session_id] = task
        self._join_in_flight.add(session_id)
        self._active_tasks.add(task)
        task.add_done_callback(
            lambda done, sid=session_id: self._on_session_done(done, sid)
        )

    def _mark_join_established(self, session_id: str) -> None:
        """Free a join slot once the AUTH frame is on the wire.

        After this point the task is a bridged session, not a join.
        Counting bridged sessions against _max_concurrent would let
        three long-lived sessions permanently block every new pairing.
        """

        self._join_in_flight.discard(session_id)

    def _on_session_done(self, task: asyncio.Task, session_id: str) -> None:
        self._active_tasks.discard(task)
        self._join_in_flight.discard(session_id)

        if self._session_tasks.get(session_id) is task:
            self._session_tasks.pop(session_id, None)

        if task.cancelled():
            return

        exc = task.exception()
        if exc is not None:
            category = self._classify_relay_error(exc)
            logger.warning(
                "Relay session ended with error: relay=%s:%s category=%s error=%s",
                self._relay_host,
                self._relay_port,
                category,
                exc,
            )

    def _classify_relay_error(self, exc: BaseException) -> str:
        """Classify relay connection errors for structured logging.

        Never logs tokens, keys, or sensitive data.
        """

        # Unwrap asyncio cancellation wrappers.
        while isinstance(exc, (asyncio.CancelledError,)):
            if exc.__cause__ is not None:
                exc = exc.__cause__
            else:
                break

        # DNS resolution failures.
        if isinstance(exc, socket.gaierror):
            return "dns_resolution"

        # Connection timeouts.
        if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
            return "connection_timeout"

        # Connection refused / unreachable.
        if isinstance(exc, ConnectionRefusedError):
            return "connection_refused"

        # TLS / certificate errors.
        if isinstance(exc, ssl.SSLError):
            return "tls_error"

        # Connection aborted / reset.
        if isinstance(exc, (ConnectionResetError, ConnectionAbortedError)):
            return "connection_aborted"

        # OS-level errors with errno hints.
        if isinstance(exc, OSError):
            # ECONNREFUSED = 111 (Linux) / 10061 (Windows)
            # ETIMEDOUT = 110 / 10060
            # EHOSTUNREACH = 113 / 10065
            # ENETUNREACH = 101 / 10051
            errno = getattr(exc, "errno", None) or getattr(exc, "winerror", None)
            if errno in (111, 10061):
                return "connection_refused"
            if errno in (110, 10060):
                return "connection_timeout"
            if errno in (113, 10065, 101, 10051):
                return "host_unreachable"
            return "os_error"

        # RuntimeError from our own code often wraps auth/token issues.
        if isinstance(exc, RuntimeError):
            msg = str(exc).lower()
            if "token" in msg or "auth" in msg:
                return "relay_auth"
            if "session key" in msg or "e2e" in msg:
                return "session_key"
            return "runtime_error"

        return "unknown"

    # --------------------- backend REST calls ----------------------

    def _backend_request(
        self,
        method: str,
        path: str,
        json_body=None,
        *,
        timeout: float = 30,
        attempts: int = 3,
    ):
        """Call the online backend with bounded transport retries.

        The timeout is deliberately generous for the poll/mint path
        (backend cold starts were measured around 3-4 s, and a failed
        mint was one of the causes of needless phone-side session
        recreation). Cleanup callers pass a short timeout and one
        attempt instead.
        """

        def send(headers: dict):
            last_exc = None

            for attempt in range(max(1, attempts)):
                try:
                    return requests.request(
                        method,
                        f"{self._backend_url}{path}",
                        json=json_body,
                        headers=headers,
                        timeout=timeout,
                    )
                except (requests.exceptions.ConnectionError,
                        requests.exceptions.Timeout,
                        requests.exceptions.SSLError) as exc:
                    last_exc = exc

                    if attempt >= attempts - 1:
                        raise

                    delay = (2 ** attempt) + random.uniform(0, 0.5)

                    logger.warning(
                        "Backend %s %s transient error (%s), retrying "
                        "in %.1fs (attempt %d/%d)",
                        method,
                        path,
                        type(exc).__name__,
                        delay,
                        attempt + 1,
                        attempts,
                    )

                    time.sleep(delay)

            raise last_exc if last_exc is not None else RuntimeError(path)

        token = self._get_access_token()

        if not token:
            raise RuntimeError("No online access token available.")

        headers = {"Authorization": f"Bearer {token}", "User-Agent": _HTTP_UA}

        response = send(headers)

        if response.status_code == 401:
            # Access token expired: refresh once and retry.
            if self._refresh_access_token():
                token = self._get_access_token()

                if token:
                    headers = {
                        "Authorization": f"Bearer {token}",
                        "User-Agent": _HTTP_UA,
                    }

                    response = send(headers)

        return response

    def _mint_token(self, session_id: str) -> tuple[str, bytes]:
        """Mint the laptop token; also fetch the E2E traffic key."""

        response = self._backend_request(
            "POST",
            f"/api/v1/relay/sessions/{session_id}/token",
            json_body={
                "role": "laptop",
                "device_id": self._get_device_id(),
            },
            # The phone waits ~45-60 s for pairing. A mint that retried
            # for 90 s would outlast that budget and force the phone to
            # create another session, so bound the whole mint.
            timeout=20,
            attempts=2,
        )

        if response.status_code != 200:
            raise RuntimeError(
                f"Relay token mint failed ({response.status_code})"
            )

        data = response.json()
        relay_token = data.get("relay_token")

        if not relay_token:
            raise RuntimeError("Relay token mint returned no token.")

        session_key_b64 = data.get("session_key")

        if not session_key_b64:
            # Fail closed: without the traffic key the tunnel would be
            # plaintext, which is what fix #1 removes.
            raise RuntimeError(
                "Relay token mint returned no E2E session key"
            )

        try:
            session_key = base64.b64decode(session_key_b64, validate=True)
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError("Bad E2E session key from backend") from exc

        if len(session_key) != 32:
            raise RuntimeError("E2E session key has the wrong length")

        return relay_token, session_key

    # ------------------------ poll loop ----------------------------

    async def _poll_once(self) -> None:
        loop = asyncio.get_running_loop()

        response = await loop.run_in_executor(
            None,
            lambda: self._backend_request(
                "GET",
                "/api/v1/relay/sessions/pending?device_id="
                f"{self._get_device_id()}",
                # A hanging poll must not stall discovery for minutes;
                # two 15 s attempts keep a bad backend cycle bounded.
                timeout=15,
                attempts=2,
            ),
        )

        if response.status_code != 200:
            logger.debug(
                "Pending-session poll returned %d", response.status_code
            )
            # 4xx/5xx from the backend (or a 503 during a deploy): the
            # session LIST is unknown - count it as a failed poll for
            # backoff, but the loop itself never stops.
            self._note_poll_failure()
            return

        data = response.json()
        sessions = data.get("sessions") or []

        if data.get("relay_host") and data.get("relay_port"):
            self._relay_host = str(data["relay_host"])
            self._relay_port = int(data["relay_port"])

        self._note_poll_success()

        self._prune_join_attempts(time.monotonic())

        if not sessions:
            return

        if not self._relay_host or not self._relay_port:
            logger.warning(
                "Pending relay session(s) found but relay address unknown; "
                "set RELAY_PUBLIC_HOST/RELAY_PUBLIC_PORT on the backend."
            )
            return

        wall_now = time.time()
        mono_now = time.monotonic()

        # P1 #7: NEWEST first. The freshest pending session is the one
        # whose phone is most likely still inside its pairing window at
        # the relay; oldest-first joining was what parked both slots on
        # zombies. None (unknown age, old backend) sorts LAST.
        candidates: list[tuple[float, str]] = []
        stale: list[str] = []

        for session in sessions:

            session_id = str(session.get("relay_session_id") or "")

            if not session_id:
                continue

            # Never queue a second join for a session we are already
            # handshaking or bridging.
            if session_id in self._join_in_flight:
                continue

            existing = self._session_tasks.get(session_id)

            if existing is not None and not existing.done():
                continue

            last = self._join_attempts.get(session_id)

            if last is not None and (mono_now - last) < self._attempt_cooldown:
                continue

            pair_from = _pair_from_time(session)

            if pair_from is None:
                # No timestamps (backend predates created_at in the
                # pending list): fail OPEN - join as before, never get
                # stuck on a list we cannot age.
                candidates.append((float("-inf"), session_id))
                continue

            seen_before = session_id in self._session_first_seen

            if seen_before:
                observed_for = wall_now - self._session_first_seen[
                    session_id
                ]
            else:
                self._session_first_seen[session_id] = wall_now
                observed_for = 0.0

            age = wall_now - pair_from

            if age > self._delete_stale_after:
                # Only delete what we have actually watched age: a
                # wildly skewed laptop clock must never delete a
                # session the instant it is first seen.
                if observed_for >= self._join_max_age:
                    stale.append(session_id)
                continue

            # The session TTL is ~600 s, but the phone only waits
            # 45-60 s for pairing. A poll that backed off can therefore
            # first see a BRAND-NEW session when it is already older
            # than the 30 s gate. Give the first sighting one bounded
            # allowance (gate + worst-case poll gap) so a healthy
            # session is not discarded; repeat sightings are held to
            # the strict gate.
            gate = self._join_max_age

            if not seen_before:
                gate += self._poll_max_interval

            if age > gate:
                logger.debug(
                    "Skipping stale pending session %s (age %.0fs, %s)",
                    session_id,
                    age,
                    "first seen" if not seen_before else "repeated",
                )
                continue

            candidates.append((pair_from, session_id))

        candidates.sort(key=lambda item: item[0], reverse=True)

        joined = 0
        deferred = 0

        for _, session_id in candidates:
            # The cap applies to joins in flight, not to sessions that
            # are already established and bridging a phone.
            if len(self._join_in_flight) >= self._max_concurrent:
                deferred = len(candidates) - joined
                break

            self._join_attempts[session_id] = mono_now
            joined += 1
            logger.info("Joining relay session %s", session_id)
            self._start_session_task(session_id)

        if deferred:
            logger.info(
                "At the concurrent-join limit (%d); %d pending "
                "session(s) deferred to the next poll",
                self._max_concurrent,
                deferred,
            )

        # Stale cleanup runs AFTER joins are underway: a healthy pairing
        # must never wait behind an HTTP DELETE, and the batch is capped
        # so a degraded backend cannot stall polling for long.
        for session_id in stale[: self._max_stale_deletes_per_poll]:
            await loop.run_in_executor(
                None,
                lambda sid=session_id: self._delete_pending_session(sid),
            )

    # ---------------------- session join ---------------------------

    async def _join_session(self, session_id: str) -> None:
        loop = asyncio.get_event_loop()

        relay_token, session_key = await loop.run_in_executor(
            None, lambda: self._mint_token(session_id)
        )

        reader, writer = await self._relay_connect()

        try:
            # MSG_AUTH (spec §9): {"relay_token": "<43-char token>"}
            auth_payload = json.dumps(
                {"relay_token": relay_token}, separators=(",", ":")
            ).encode("utf-8")

            writer.write(self._jcr_frame(_MSG_AUTH, auth_payload))
            await writer.drain()

            # Handshake done: release the join slot before bridging so
            # a long-lived paired session cannot starve new pairings.
            self._mark_join_established(session_id)

            await self._bridge_session(reader, writer, session_key, session_id)
        finally:
            writer.close()

            try:
                await writer.wait_closed()
            except Exception:  # noqa: BLE001
                pass

            logger.info("Relay session %s ended", session_id)

    async def _relay_connect(self):
        """Connect to the relay, retrying transient failures.

        A failed connect is retried up to three times with backoff, but
        a certificate-verification failure is permanent and fails fast.
        TCP keep-alive is enabled on the accepted socket so idle NAT
        mappings survive mobile carriers.
        """

        async def _connect_once():
            ctx = ssl.create_default_context()

            if self._tls_insecure:
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE

            reader, writer = await asyncio.open_connection(
                self._relay_host, self._relay_port, ssl=ctx
            )

            _enable_tcp_keepalive(writer.get_extra_info("socket"))

            return reader, writer

        def _retryable(exc: BaseException) -> bool:
            return not isinstance(exc, ssl.SSLCertVerificationError)

        return await _retry_with_backoff(
            _connect_once,
            max_attempts=3,
            base_delay=1.0,
            max_delay=10.0,
            operation_name=(
                f"Relay connect {self._relay_host}:{self._relay_port}"
            ),
            retry_if=_retryable,
        )

    @staticmethod
    def _jcr_frame(msg_type: int, payload: bytes) -> bytes:
        return (
            _JCR_HEADER.pack(
                _JCR_MAGIC, _JCR_VERSION, msg_type, 0, len(payload)
            )
            + payload
        )

    # ------------------- transport bridging ------------------------

    async def _bridge_session(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        session_key: bytes,
        session_id: str,
    ) -> None:
        """Demux TRANSPORT payloads to local TCP conns; mux replies back."""
        local_conns: dict[int, tuple[asyncio.StreamReader, asyncio.StreamWriter]] = {}
        local_tasks: dict[int, asyncio.Task] = {}
        mux_buf = b""
        session_started = time.monotonic()
        bytes_to_phone = 0
        send_lock = asyncio.Lock()

        async def send_envelopes(payload: bytes) -> None:
            """Wrap raw envelopes in MSG_TRANSPORT frames, chunked."""
            if not payload:
                return

            async with send_lock:
                for i in range(0, len(payload), _MAX_TRANSPORT_PAYLOAD):
                    writer.write(
                        self._jcr_frame(
                            _MSG_TRANSPORT, payload[i:i + _MAX_TRANSPORT_PAYLOAD]
                        )
                    )
                await writer.drain()

        def close_stream(stream_id: int) -> None:
            task = local_tasks.pop(stream_id, None)

            if task is not None:
                task.cancel()

            conn = local_conns.pop(stream_id, None)

            if conn is not None:
                conn[1].close()

        def encrypt_data(chunk: bytes) -> bytes:
            """Wrap one DATA payload for the phone (no-op if disabled)."""

            if not self._e2e_enabled:
                return chunk

            return e2e_encrypt(session_key, chunk)

        def decrypt_data(payload: bytes) -> bytes:
            """Unwrap one DATA payload from the phone (raises on tamper)."""

            if not self._e2e_enabled:
                return payload

            return e2e_decrypt(session_key, payload)

        async def pump_local_to_phone(stream_id: int, sock_reader, sock_writer):
            nonlocal bytes_to_phone

            try:
                total_sent = 0
                while True:
                    chunk = await sock_reader.read(_MAX_MUX_PAYLOAD)

                    if not chunk:
                        # Local response complete → phone ends its read.
                        logger.info("pump_local_to_phone stream %d: EOF, sent %d bytes, sending HALF_CLOSE", stream_id, total_sent)
                        await send_envelopes(
                            _MUX_HEADER.pack(MUX_HALF_CLOSE, stream_id, 0)
                        )
                        return

                    encrypted = encrypt_data(chunk)
                    total_sent += len(chunk)

                    await send_envelopes(
                        _MUX_HEADER.pack(
                            MUX_DATA, stream_id, len(encrypted)
                        )
                        + encrypted
                    )
                    bytes_to_phone += len(chunk)
                    logger.debug("pump_local_to_phone stream %d: sent chunk %d bytes (total %d)", stream_id, len(chunk), total_sent)
            except (ConnectionError, OSError) as e:
                logger.warning("pump_local_to_phone stream %d: connection error: %s", stream_id, e)
                try:
                    await send_envelopes(
                        _MUX_HEADER.pack(MUX_ABORT, stream_id, 0)
                    )
                except Exception:  # noqa: BLE001
                    pass
            finally:
                sock_writer.close()
                close_stream(stream_id)

        while True:
            header = await reader.readexactly(12)

            magic, version, msg_type, _reserved, length = _JCR_HEADER.unpack(
                header
            )

            if magic != _JCR_MAGIC or version != _JCR_VERSION:
                raise RuntimeError("Malformed relay frame header.")

            payload = (
                await reader.readexactly(length) if length else b""
            )

            if msg_type in (_MSG_CLOSE, _MSG_REJECT):
                # Session closed/revoked/expired at the relay.
                try:
                    reason = json.loads(payload.decode("utf-8")).get("reason")
                except Exception:  # noqa: BLE001
                    reason = "?"
                logger.info(
                    "Relay closed session %s after %.1f s (%s); "
                    "bridged %d bytes to phone",
                    session_id,
                    time.monotonic() - session_started,
                    reason,
                    bytes_to_phone,
                )
                return

            if msg_type != _MSG_TRANSPORT:
                continue

            mux_buf += payload

            while len(mux_buf) >= 7:
                etype, stream_id, elen = _MUX_HEADER.unpack_from(mux_buf, 0)

                if len(mux_buf) < 7 + elen:
                    break

                data = mux_buf[7:7 + elen]
                mux_buf = mux_buf[7 + elen:]

                if etype == MUX_DATA:
                    # Unwrap the phone's E2E payload first: everything
                    # below (marker injection, local conn) sees only
                    # plaintext. A bad payload aborts just this stream.
                    try:
                        decrypted = decrypt_data(data)
                    except Exception:  # noqa: BLE001  (incl. InvalidTag)
                        logger.warning(
                            "Relay stream %d: E2E decrypt failed; aborting "
                            "stream", stream_id
                        )
                        close_stream(stream_id)
                        await send_envelopes(
                            _MUX_HEADER.pack(MUX_ABORT, stream_id, 0)
                        )
                        continue

                    logger.debug("Relay stream %d: received DATA %d bytes (decrypted %d)", stream_id, len(data), len(decrypted))

                    conn = local_conns.get(stream_id)

                    if conn is None:
                        try:
                            conn = await asyncio.open_connection(
                                "127.0.0.1", self._local_port
                            )
                        except OSError:
                            await send_envelopes(
                                _MUX_HEADER.pack(MUX_ABORT, stream_id, 0)
                            )
                            continue

                        local_conns[stream_id] = conn
                        local_tasks[stream_id] = asyncio.ensure_future(
                            pump_local_to_phone(stream_id, conn[0], conn[1])
                        )
                        logger.info("Relay stream %d: new local connection to 127.0.0.1:%d", stream_id, self._local_port)

                        # Tag the bridged request as remote access
                        # (same classification as cloudflared traffic).
                        # Unconditional per stream (relay fix #3): a long
                        # request line must still get the marker, otherwise
                        # the loopback API misclassifies it as local and
                        # bypasses Premium/export gates.
                        if decrypted[:1]:
                            head, rest = decrypted.split(b"\r\n", 1)
                            decrypted = (
                                head
                                + b"\r\nX-JCloud-Relay: 1\r\n"
                                + rest
                            )

                    conn[1].write(decrypted)
                    await conn[1].drain()

                elif etype == MUX_HALF_CLOSE:
                    # Phone finished sending request. Do NOT close the local
                    # connection yet - let pump_local_to_phone read the full
                    # response from the server first. It will send HALF_CLOSE
                    # to the phone when the server closes its end.
                    pass

                elif etype == MUX_ABORT:
                    close_stream(stream_id)


_ACTIVE_CLIENT: RelayClient | None = None


def stop_relay_client() -> None:
    """Stop the running relay client, if any. Idempotent.

    The laptop calls this when it learns it is no longer entitled
    (S4-1). It is safe from a plain thread and from a loop that was
    never started: request_stop() handles both.
    """

    client = _ACTIVE_CLIENT

    if client is not None:
        client.request_stop()


def start_relay_client(
    *,
    backend_url: str,
    get_access_token,
    refresh_access_token,
    get_device_id,
    local_port: int,
) -> asyncio.Task | None:
    """Build and start the relay client from env vars; None if disabled."""

    if (os.getenv("RELAY_CLIENT_ENABLED", "1").strip().lower()
            in ("0", "false", "no", "off")):
        logger.info("Relay client disabled by RELAY_CLIENT_ENABLED.")
        return None

    client = RelayClient(
        backend_url=backend_url,
        get_access_token=get_access_token,
        refresh_access_token=refresh_access_token,
        get_device_id=get_device_id,
        local_port=local_port,
        poll_interval=float(os.getenv("RELAY_POLL_INTERVAL", "5")),
        relay_host=os.getenv("RELAY_PUBLIC_HOST", ""),
        relay_port=int(os.getenv("RELAY_PUBLIC_PORT", "0") or 0),
        max_concurrent_sessions=int(
            os.getenv("RELAY_MAX_CONCURRENT_SESSIONS", "3") or 3
        ),
        tls_insecure=os.getenv("RELAY_TLS_INSECURE", "0") == "1",
        e2e_enabled=os.getenv("RELAY_E2E_DISABLED", "0") != "1",
    )

    global _ACTIVE_CLIENT

    _ACTIVE_CLIENT = client

    return asyncio.ensure_future(client.run())
