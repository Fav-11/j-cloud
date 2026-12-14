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
from collections import deque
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
# Largest plaintext the PHONE accepts in one DATA envelope. The laptop
# now sends _MUX_BULK_FRAME-sized frames (16 KB) so a control response
# never waits behind a 60 KB chunk; the phone parses by length.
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


# ---------------------------------------------------------------------
# Fair multi-stream sender (RELAY_MUX_FAIRNESS_DESIGN.md)
#
# One writer task owns the relay socket. Streams queue their envelopes and
# a small control class (poll responses, request heads, ABORT) is served
# ahead of bulk DATA, so a 50 MB download cannot turn a 260-byte response
# into a 1.7 s wait. This replaces the previous design, which held one
# session-wide lock across writer.drain() and took it once per 60 KB
# chunk: every small response then queued behind the bulk stream.
# ---------------------------------------------------------------------

_MUX_CONTROL_MAX = 4096          # envelope bytes treated as latency-sensitive
_MUX_BULK_FRAME = 16384          # plaintext bytes per bulk DATA envelope
_SESSION_WRITE_HIGH_WATER = 64 * 1024
_SESSION_MAX_QUEUED = 1024 * 1024
_STREAM_MAX_QUEUED = 256 * 1024
_STREAM_INGEST_MAX = 1024 * 1024
_CONTROL_BURST_FRAMES = 4
_WRITER_YIELD_EVERY = 32
# F2 (RELAY_CONTROL_STARVATION_RESIDUAL_FINDINGS.md): a bulk-induced
# drain() is bounded, so the writer (and every control frame behind it) can
# never park indefinitely.
#
# FIXED 2026-12-12 (RELAY_LARGE_TRANSFER_DISCONNECT_DIAGNOSIS.md §3.1):
# bounding the drain is right; closing the session on a *count* of timeouts
# was not. The old rule was "3 consecutive drain timeouts of 2.0 s close the
# session", which quietly requires 48 KiB to be acknowledged in 2 s - i.e.
# 24.5 KiB/s. The owner's mobile path measured 22 KiB/s on 2026-12-12, so
# the guard fired on a working transfer: sessions e9d25ff6, 9ee03315,
# 4d5cda50 and f5f4872f were all closed by the laptop mid-download, each
# restarting from byte 0 / 131,072, and the phone reported "laptop offline".
#
# A drain timeout is therefore now BACKPRESSURE ONLY: it is counted and
# logged, and the writer carries on. The scheduler never tears a session
# down, because it cannot tell "slow" from "dead" without guessing, and
# guessing wrong is what broke 54 MB transfers. A link that is actually gone
# is detected by the read side (TCP keep-alive: 30 s idle / 10 s interval /
# 3 probes, _enable_tcp_keepalive) and by the phone, which re-pairs on its
# own recovery path. F1 already ensures a parked drain can never hold a
# control frame hostage, which was the real harm F2 was guarding against.
_SESSION_MIN_ACCEPT_BPS = 32 * 1024      # slowest link we still call alive
_SESSION_DRAIN_TIMEOUT_MIN = 2.0         # seconds; also the floor for the
                                         # derived default below
_SESSION_CONTROL_HEADROOM = 4           # bulk may run past high_water this
                                         # many times before it drains anyway


class _QueuedEnvelope:
    __slots__ = ("data", "stream_id", "control", "enqueued_at", "written_before")

    def __init__(self, data: bytes, stream_id: int, control: bool,
                 written_before: int) -> None:
        self.data = data
        self.stream_id = stream_id
        self.control = control
        self.enqueued_at = time.monotonic()
        self.written_before = written_before


class MuxSendMetrics:
    """Bounded observability for one session's send side.

    ``control_samples`` holds (wait_seconds, bytes_written_before_it)
    for the most recent control frames. ``bytes ahead`` is the number of
    envelope bytes the writer put on the wire between the control frame
    being queued and being sent - the link-speed-independent measure of
    head-of-line blocking.
    """

    __slots__ = (
        "control_frames", "bulk_frames", "control_wait_max",
        "control_bytes_ahead_max", "max_queued_bytes",
        "max_stream_queued_bytes", "drain_calls",
        "drain_timeouts", "drain_stalls_max", "_control_samples",
    )

    def __init__(self, sample_limit: int = 512) -> None:
        self.control_frames = 0
        self.bulk_frames = 0
        self.control_wait_max = 0.0
        self.control_bytes_ahead_max = 0
        self.max_queued_bytes = 0
        self.max_stream_queued_bytes = 0
        self.drain_calls = 0
        self.drain_timeouts = 0
        self.drain_stalls_max = 0
        self._control_samples: deque = deque(maxlen=sample_limit)

    def record(self, item: _QueuedEnvelope, written_now: int) -> None:
        if not item.control:
            self.bulk_frames += 1
            return

        wait = time.monotonic() - item.enqueued_at
        ahead = written_now - item.written_before

        self.control_frames += 1
        self.control_wait_max = max(self.control_wait_max, wait)
        self.control_bytes_ahead_max = max(self.control_bytes_ahead_max, ahead)
        self._control_samples.append((wait, ahead))

    @property
    def control_samples(self) -> list[tuple[float, int]]:
        return list(self._control_samples)

    def control_p95(self) -> float:
        if not self._control_samples:
            return 0.0

        waits = sorted(wait for wait, _ in self._control_samples)
        index = min(len(waits) - 1, int(round(0.95 * (len(waits) - 1))))

        return waits[index]


class MuxSendScheduler:
    """Serialise one relay session's writes with a control fast lane.

    Contract:
      * exactly one task calls ``write``/``drain``;
      * a control envelope (<= ``control_max`` bytes) is written before
        the next bulk frame, so at most one bulk frame plus the write
        buffer sits ahead of it;
      * per-stream FIFO order is preserved, including HALF_CLOSE;
      * queued bytes are bounded per stream and per session, and a full
        queue blocks the caller (which stops the local socket read and
        propagates backpressure).
    """

    def __init__(
        self,
        *,
        write,
        drain,
        buffered=None,
        frame=None,
        high_water: int = _SESSION_WRITE_HIGH_WATER,
        max_session_bytes: int = _SESSION_MAX_QUEUED,
        max_stream_bytes: int = _STREAM_MAX_QUEUED,
        bulk_frame_bytes: int = _MUX_BULK_FRAME,
        control_max: int = _MUX_CONTROL_MAX,
        control_burst: int = _CONTROL_BURST_FRAMES,
        drain_timeout: float | None = None,
    ) -> None:
        self.high_water = high_water
        self.bulk_frame_bytes = bulk_frame_bytes
        self.max_session_bytes = max_session_bytes
        self.max_stream_bytes = max_stream_bytes
        self.control_max = control_max

        # F2: how long one bulk-induced drain may block the single writer.
        # ``None`` derives a default from high_water and the slowest link
        # we still treat as alive, so a 64 KiB buffer at 32 KB/s (2 s) is
        # the floor. F1 means a control frame is never behind this wait;
        # only bulk yields to it.
        if drain_timeout is None:
            drain_timeout = max(
                _SESSION_DRAIN_TIMEOUT_MIN,
                self.high_water / _SESSION_MIN_ACCEPT_BPS,
            )

        self.drain_timeout = drain_timeout
        # F1 safety: while control traffic keeps the fast lane busy, a
        # bulk frame never waits for a drain - so the transport buffer
        # needs its own hard ceiling. Beyond it we drain regardless,
        # which is still bounded by ``drain_timeout`` (F2).
        self.no_drain_limit = self.high_water * _SESSION_CONTROL_HEADROOM

        self._write = write
        self._drain = drain
        self._buffered = buffered if buffered is not None else (lambda: 0)
        # Wraps one mux envelope in its JCR1 frame. Injected so this
        # class stays transport-framing agnostic (and testable without
        # the JCR1 contract).
        self._frame = frame

        self._control: deque[_QueuedEnvelope] = deque()
        self._streams: dict[int, deque[_QueuedEnvelope]] = {}
        # A stream that has ever carried a bulk frame stays bulk. Without
        # this, a small tail chunk would take the control lane and could
        # overtake earlier DATA of the SAME stream - a wire-order bug.
        self._bulk_streams: set[int] = set()
        self._queued_total = 0
        self._queued_by_stream: dict[int, int] = {}

        self._written = 0
        self._control_streak = 0
        self._frames_since_yield = 0
        self._closed = False
        self._drain_stalls = 0

        self._wake = asyncio.Event()
        self._space = asyncio.Event()
        self._space.set()

        self._writer: asyncio.Task | None = None
        self.metrics = MuxSendMetrics()

    # ------------------------- lifecycle ---------------------------

    @property
    def closed(self) -> bool:
        """True once the writer has stopped (stop() or a stalled link)."""

        return self._closed

    @property
    def pending_control(self) -> int:
        """Control envelopes still queued (observability seam for F1)."""

        return len(self._control)

    async def start(self) -> "MuxSendScheduler":
        if self._writer is None or self._writer.done():
            self._writer = asyncio.ensure_future(self._writer_loop())

        return self

    async def stop(self) -> None:
        self._closed = True
        self._wake.set()
        self._space.set()

        task = self._writer
        self._writer = None

        if task is not None and not task.done():
            task.cancel()

            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass

    # --------------------------- send ------------------------------

    def _has_room(self, stream_id: int, size: int) -> bool:
        # ``size`` is included so the cap is a hard bound, not a
        # pre-check that the next envelope can overshoot.
        return (
            self._queued_by_stream.get(stream_id, 0) + size
            <= self.max_stream_bytes
            and self._queued_total + size <= self.max_session_bytes
        )

    async def _wait_for_room(self, stream_id: int, size: int) -> None:
        # Clear before re-checking: a set() that lands between the check
        # and the wait must not be lost (that would deadlock the sender).
        while not self._has_room(stream_id, size):
            if self._closed:
                raise ConnectionError("Relay send scheduler is closed")

            self._space.clear()

            if self._has_room(stream_id, size):
                break

            await self._space.wait()

        if self._closed:
            raise ConnectionError("Relay send scheduler is closed")

    def _enqueue(self, stream_id: int, envelope: bytes, *, control: bool) -> None:
        data = self._frame(envelope) if self._frame is not None else envelope
        item = _QueuedEnvelope(data, stream_id, control, self._written)

        if control:
            self._control.append(item)
        else:
            queue = self._streams.get(stream_id)

            if queue is None:
                queue = self._streams[stream_id] = deque()

            queue.append(item)

        length = len(data)

        self._queued_total += length
        self._queued_by_stream[stream_id] = (
            self._queued_by_stream.get(stream_id, 0) + length
        )

        self.metrics.max_queued_bytes = max(
            self.metrics.max_queued_bytes, self._queued_total
        )
        self.metrics.max_stream_queued_bytes = max(
            self.metrics.max_stream_queued_bytes,
            self._queued_by_stream[stream_id],
        )

        self._wake.set()

    async def send_data(self, stream_id: int, plaintext: bytes,
                        encrypt=None) -> None:
        """Queue one DATA payload, split into bulk-sized frames."""

        if not plaintext:
            return

        step = self.bulk_frame_bytes

        for offset in range(0, len(plaintext), step):
            piece = plaintext[offset:offset + step]
            payload = encrypt(piece) if encrypt is not None else piece
            envelope = _MUX_HEADER.pack(MUX_DATA, stream_id, len(payload)) + payload

            if len(envelope) > self.control_max:
                self._bulk_streams.add(stream_id)

            control = stream_id not in self._bulk_streams

            await self._wait_for_room(stream_id, len(envelope))

            self._enqueue(stream_id, envelope, control=control)

    async def send_half_close(self, stream_id: int) -> None:
        """Queue HALF_CLOSE in the stream's FIFO, after its DATA."""

        envelope = _MUX_HEADER.pack(MUX_HALF_CLOSE, stream_id, 0)

        await self._wait_for_room(stream_id, len(envelope))

        self._enqueue(stream_id, envelope, control=False)

    def send_abort(self, stream_id: int) -> None:
        """Drop a stream's backlog and send ABORT ahead of bulk DATA."""

        if self._closed:
            return

        self._drop_stream_backlog(stream_id)
        self._enqueue(
            stream_id,
            _MUX_HEADER.pack(MUX_ABORT, stream_id, 0),
            control=True,
        )

    def _drop_stream_backlog(self, stream_id: int) -> None:
        queue = self._streams.pop(stream_id, None)

        if not queue:
            return

        dropped = sum(len(item.data) for item in queue)

        self._queued_total = max(0, self._queued_total - dropped)
        self._queued_by_stream[stream_id] = 0
        self._space.set()

    # --------------------------- writer ----------------------------

    def _pop(self) -> _QueuedEnvelope | None:
        # Control first, but bounded: sustained control traffic must not
        # starve a bulk stream completely.
        if self._control and (
            self._control_streak < _CONTROL_BURST_FRAMES or not self._streams
        ):
            self._control_streak += 1
            return self._control.popleft()

        if self._streams:
            stream_id = next(iter(self._streams))
            item = self._streams[stream_id].popleft()

            if self._streams[stream_id]:
                # Rotate to the back: the next pop starts with another
                # stream, so equal shares are approximated without a
                # scheduler data structure.
                self._streams[stream_id] = self._streams.pop(stream_id)
            else:
                del self._streams[stream_id]

            self._control_streak = 0
            return item

        if self._control:
            self._control_streak += 1
            return self._control.popleft()

        return None

    async def _bounded_drain(self) -> None:
        """Drain, but never let a stalled socket park the writer.

        ``writer.drain()`` only returns once the kernel/SSL write buffer
        falls below the transport low-water mark, so on a path that stops
        accepting bytes it blocks for as long as the path is down (measured:
        35.7 s). A timeout is not fatal - asyncio keeps the bytes and keeps
        trying - and it is NOT evidence that the session is dead: a slow link
        misses every deadline while still delivering data. So a timeout is
        counted and logged, and the writer carries on. Ending the session is
        left to the read side's TCP keep-alive and to the phone's reconnect
        path, both of which can tell "gone" from "slow".
        """

        self.metrics.drain_calls += 1

        try:
            await asyncio.wait_for(self._drain(), timeout=self.drain_timeout)
        except asyncio.TimeoutError:
            self.metrics.drain_timeouts += 1
            self._drain_stalls += 1
            self.metrics.drain_stalls_max = max(
                self.metrics.drain_stalls_max, self._drain_stalls
            )

            # No teardown. Counting and saying so is the whole response to
            # backpressure now: at 22 KiB/s every drain misses this
            # deadline, and the transfer is still working.
            return

        self._drain_stalls = 0

    async def _writer_loop(self) -> None:
        try:
            while not self._closed:
                item = self._pop()

                if item is None:
                    # Nothing queued but the transport is over its high-water
                    # mark: keep pushing it out. Without this, the tail of a
                    # response could sit in the buffer with no writer turn
                    # ever draining it.
                    #
                    # Gated on high_water, never on ``> 0``: asyncio's
                    # drain() returns without suspending while the buffer is
                    # below the limit, so an unconditional call here would
                    # spin the event loop instead of waiting for work.
                    if self._buffered() >= self.high_water:
                        await self._bounded_drain()
                        continue

                    self._wake.clear()

                    try:
                        await asyncio.wait_for(self._wake.wait(), timeout=1.0)
                    except asyncio.TimeoutError:
                        pass

                    continue

                self._write(item.data)
                self._written += len(item.data)
                self.metrics.record(item, written_now=self._written)

                self._queued_total = max(
                    0, self._queued_total - len(item.data)
                )
                self._queued_by_stream[item.stream_id] = max(
                    0,
                    self._queued_by_stream.get(item.stream_id, 0)
                    - len(item.data),
                )
                self._space.set()

                self._frames_since_yield += 1

                if self._frames_since_yield >= _WRITER_YIELD_EVERY:
                    self._frames_since_yield = 0
                    await asyncio.sleep(0)

                if (
                    self._buffered() >= self.high_water
                    and self._buffered() < self.no_drain_limit
                    and self._control
                ):
                    # F1: never enter a drain a waiting control envelope
                    # would have to sit behind. Go around the loop and
                    # write the control frame first. Beyond
                    # ``no_drain_limit`` the buffer, not fairness, is the
                    # problem - and that drain is bounded anyway (F2).
                    continue

                if self._buffered() >= self.high_water:
                    await self._bounded_drain()
        except asyncio.CancelledError:
            raise
        except (ConnectionError, OSError) as exc:
            logger.warning("Relay send scheduler write failed: %s", exc)
            self._closed = True
            self._wake.set()
            self._space.set()
        except Exception as exc:  # noqa: BLE001
            logger.exception("Relay send scheduler failed: %s", exc)
            self._closed = True
            self._wake.set()
            self._space.set()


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

        ingest_queues: dict[int, asyncio.Queue] = {}
        ingest_tasks: dict[int, asyncio.Task] = {}
        ingest_pending: dict[int, int] = {}

        def write_buffer_size() -> int:
            transport = getattr(writer, "transport", None)

            if transport is None:
                return 0

            try:
                return transport.get_write_buffer_size()
            except Exception:  # noqa: BLE001
                return 0

        # One writer owns the socket from here on (RELAY_MUX_FAIRNESS_DESIGN.md).

        # A send-side stall is reported by the scheduler's own metrics and
        # warning line; it no longer closes this session. See the note above
        # _SESSION_MIN_ACCEPT_BPS for why a drain timeout cannot be used to
        # decide that a link is dead (RELAY_LARGE_TRANSFER_DISCONNECT_DIAGNOSIS
        # .md §3.1). Recovery belongs to the read side's TCP keep-alive and
        # to the phone's own reconnect path.
        scheduler = MuxSendScheduler(
            write=writer.write,
            drain=writer.drain,
            buffered=write_buffer_size,
            frame=lambda envelope: self._jcr_frame(_MSG_TRANSPORT, envelope),
        )

        transport = getattr(writer, "transport", None)

        if transport is not None and hasattr(transport, "set_write_buffer_limits"):
            try:
                # Bound how many unsent bytes can sit in front of a
                # control frame; 64 KiB at the measured 287 KB/s is the
                # difference between a 1.7 s wait and a ~0.2 s one.
                transport.set_write_buffer_limits(
                    high=_SESSION_WRITE_HIGH_WATER,
                    low=_SESSION_WRITE_HIGH_WATER // 4,
                )
            except Exception:  # noqa: BLE001
                pass

        await scheduler.start()

        async def metrics_loop() -> None:
            while True:
                await asyncio.sleep(60.0)

                metrics = scheduler.metrics
                logger.info(
                    "Relay session %s send metrics: control=%d p95=%.0f ms "
                    "max=%.0f ms bytes_ahead_max=%d bulk=%d max_queued=%d "
                    "drains=%d stalls=%d",
                    session_id,
                    metrics.control_frames,
                    metrics.control_p95() * 1000.0,
                    metrics.control_wait_max * 1000.0,
                    metrics.control_bytes_ahead_max,
                    metrics.bulk_frames,
                    metrics.max_queued_bytes,
                    metrics.drain_calls,
                    metrics.drain_timeouts,
                )

        metrics_task = asyncio.ensure_future(metrics_loop())

        def close_stream(stream_id: int) -> None:
            current = asyncio.current_task()

            for tasks in (local_tasks, ingest_tasks):
                task = tasks.pop(stream_id, None)

                if task is not None and task is not current:
                    task.cancel()

            ingest_pending.pop(stream_id, None)
            ingest_queues.pop(stream_id, None)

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
                    chunk = await sock_reader.read(_MUX_BULK_FRAME)

                    if not chunk:
                        # Local response complete → phone ends its read.
                        logger.info("pump_local_to_phone stream %d: EOF, sent %d bytes, sending HALF_CLOSE", stream_id, total_sent)
                        await scheduler.send_half_close(stream_id)
                        return

                    await scheduler.send_data(stream_id, chunk, encrypt_data)
                    total_sent += len(chunk)
                    bytes_to_phone += len(chunk)
                    logger.debug("pump_local_to_phone stream %d: sent chunk %d bytes (total %d)", stream_id, len(chunk), total_sent)
            except asyncio.CancelledError:
                raise
            except (ConnectionError, OSError) as e:
                logger.warning("pump_local_to_phone stream %d: connection error: %s", stream_id, e)
                scheduler.send_abort(stream_id)
            finally:
                sock_writer.close()
                close_stream(stream_id)

        async def ingest_local(stream_id: int, queue: asyncio.Queue,
                               sock_writer) -> None:
            """Write the phone's request bytes to its local connection.

            Runs separately from the relay reader so one slow local
            endpoint cannot stop the laptop reading the other streams.
            """

            try:
                while True:
                    data = await queue.get()

                    try:
                        sock_writer.write(data)
                        await sock_writer.drain()
                    finally:
                        # close_stream() may already have dropped the
                        # counter; never resurrect a zero entry.
                        if stream_id in ingest_pending:
                            ingest_pending[stream_id] = max(
                                0, ingest_pending[stream_id] - len(data)
                            )
            except asyncio.CancelledError:
                raise
            except (ConnectionError, OSError) as exc:
                logger.warning(
                    "Relay stream %d: local write failed: %s", stream_id, exc
                )
                scheduler.send_abort(stream_id)
                close_stream(stream_id)

        try:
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
                            scheduler.send_abort(stream_id)
                            close_stream(stream_id)
                            continue

                        logger.debug("Relay stream %d: received DATA %d bytes (decrypted %d)", stream_id, len(data), len(decrypted))

                        conn = local_conns.get(stream_id)

                        if conn is None:
                            try:
                                conn = await asyncio.open_connection(
                                    "127.0.0.1", self._local_port
                                )
                            except OSError:
                                scheduler.send_abort(stream_id)
                                continue

                            local_conns[stream_id] = conn
                            local_tasks[stream_id] = asyncio.ensure_future(
                                pump_local_to_phone(stream_id, conn[0], conn[1])
                            )
                            queue: asyncio.Queue = asyncio.Queue()
                            ingest_queues[stream_id] = queue
                            ingest_tasks[stream_id] = asyncio.ensure_future(
                                ingest_local(stream_id, queue, conn[1])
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

                        pending = ingest_pending.get(stream_id, 0)

                        if pending + len(decrypted) > _STREAM_INGEST_MAX:
                            # A consumer that far behind is not going to
                            # catch up; abort this stream rather than let
                            # its backlog stall every other stream.
                            logger.warning(
                                "Relay stream %d: request backlog exceeded "
                                "%d bytes; aborting stream",
                                stream_id,
                                _STREAM_INGEST_MAX,
                            )
                            scheduler.send_abort(stream_id)
                            close_stream(stream_id)
                            continue

                        ingest_pending[stream_id] = pending + len(decrypted)
                        await ingest_queues[stream_id].put(decrypted)

                    elif etype == MUX_HALF_CLOSE:
                        # Phone finished sending request. Do NOT close the local
                        # connection yet - let pump_local_to_phone read the full
                        # response from the server first. It will send HALF_CLOSE
                        # to the phone when the server closes its end.
                        pass

                    elif etype == MUX_ABORT:
                        close_stream(stream_id)
        finally:
            for task in list(local_tasks.values()) + list(ingest_tasks.values()):
                if not task.done() and task is not asyncio.current_task():
                    task.cancel()

            local_tasks.clear()
            ingest_tasks.clear()

            for conn in local_conns.values():
                conn[1].close()

            local_conns.clear()

            if not metrics_task.done():
                metrics_task.cancel()

            await scheduler.stop()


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
