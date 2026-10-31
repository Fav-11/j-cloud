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
import secrets
import ssl
import struct
import time

import requests
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

logger = logging.getLogger("relay_client")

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
        max_concurrent_sessions: int = 2,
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
        self._max_concurrent = max_concurrent_sessions
        # E2E encrypt can be turned off only for targeted debugging; the
        # default is ON so a misconfigured deployment fails closed.
        self._e2e_enabled = e2e_enabled or os.getenv(
            "RELAY_E2E_DISABLED", "0"
        ) != "1"

        self._active_tasks: set[asyncio.Task] = set()
        # session_id -> monotonic time of last join attempt: a session
        # whose pairing never completed stays 'pending' on the backend
        # until it expires, so rate-limit our retries locally.
        self._join_attempts: dict[str, float] = {}
        self._attempt_cooldown = 120.0

    # ------------------------- lifecycle ---------------------------

    async def run(self) -> None:
        logger.info(
            "Relay client started (backend=%s local_port=%d)",
            self._backend_url,
            self._local_port,
        )

        while True:
            try:
                await self._poll_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning("Relay poll failed: %s", exc)

            await asyncio.sleep(self._poll_interval)

    def _start_session_task(self, session_id: str) -> None:
        task = asyncio.ensure_future(self._join_session(session_id))
        self._active_tasks.add(task)
        task.add_done_callback(self._on_session_done)

    def _on_session_done(self, task: asyncio.Task) -> None:
        self._active_tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.warning("Relay session ended with error: %s", exc)

    # --------------------- backend REST calls ----------------------

    def _backend_request(self, method: str, path: str, json_body=None):
        token = self._get_access_token()

        if not token:
            raise RuntimeError("No online access token available.")

        headers = {"Authorization": f"Bearer {token}", "User-Agent": _HTTP_UA}

        response = requests.request(
            method,
            f"{self._backend_url}{path}",
            json=json_body,
            headers=headers,
            timeout=10,
        )

        if response.status_code == 401:
            # Access token expired: refresh once and retry.
            if self._refresh_access_token():
                token = self._get_access_token()

                if token:
                    headers = {
                        "Authorization": f"Bearer {token}",
                        "User-Agent": _HTTP_UA,
                    }

                    response = requests.request(
                        method,
                        f"{self._backend_url}{path}",
                        json=json_body,
                        headers=headers,
                        timeout=10,
                    )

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
        loop = asyncio.get_event_loop()

        response = await loop.run_in_executor(
            None,
            lambda: self._backend_request(
                "GET",
                "/api/v1/relay/sessions/pending?device_id="
                f"{self._get_device_id()}",
            ),
        )

        if response.status_code != 200:
            logger.debug(
                "Pending-session poll returned %d", response.status_code
            )
            return

        data = response.json()
        sessions = data.get("sessions") or []

        if data.get("relay_host") and data.get("relay_port"):
            self._relay_host = str(data["relay_host"])
            self._relay_port = int(data["relay_port"])

        if not sessions:
            return

        if not self._relay_host or not self._relay_port:
            logger.warning(
                "Pending relay session(s) found but relay address unknown; "
                "set RELAY_PUBLIC_HOST/RELAY_PUBLIC_PORT on the backend."
            )
            return

        now = time.monotonic()

        for session in sessions:
            session_id = str(session.get("relay_session_id") or "")

            if not session_id:
                continue

            last = self._join_attempts.get(session_id)

            if last is not None and (now - last) < self._attempt_cooldown:
                continue

            if len(self._active_tasks) >= self._max_concurrent:
                logger.info(
                    "Skipping session %s: %d already active",
                    session_id,
                    len(self._active_tasks),
                )
                continue

            self._join_attempts[session_id] = now
            logger.info("Joining relay session %s", session_id)
            self._start_session_task(session_id)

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

            await self._bridge_session(reader, writer, session_key)
        finally:
            writer.close()

            try:
                await writer.wait_closed()
            except Exception:  # noqa: BLE001
                pass

            logger.info("Relay session %s ended", session_id)

    def _relay_connect(self):
        if self._tls_insecure:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        else:
            ctx = ssl.create_default_context()

        return asyncio.open_connection(
            self._relay_host, self._relay_port, ssl=ctx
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
    ) -> None:
        """Demux TRANSPORT payloads to local TCP conns; mux replies back."""
        local_conns: dict[int, tuple[asyncio.StreamReader, asyncio.StreamWriter]] = {}
        local_tasks: dict[int, asyncio.Task] = {}
        mux_buf = b""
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
            try:
                while True:
                    chunk = await sock_reader.read(_MAX_MUX_PAYLOAD)

                    if not chunk:
                        # Local response complete → phone ends its read.
                        await send_envelopes(
                            _MUX_HEADER.pack(MUX_HALF_CLOSE, stream_id, 0)
                        )
                        return

                    encrypted = encrypt_data(chunk)

                    await send_envelopes(
                        _MUX_HEADER.pack(
                            MUX_DATA, stream_id, len(encrypted)
                        )
                        + encrypted
                    )
            except (ConnectionError, OSError):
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
                logger.info("Relay closed session (%s)", reason)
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

                elif etype == MUX_HALF_CLOSE:
                    conn = local_conns.get(stream_id)

                    if conn is not None:
                        # Phone finished sending (GETs arrive this way).
                        conn[1].write_eof()

                elif etype == MUX_ABORT:
                    close_stream(stream_id)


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
        tls_insecure=os.getenv("RELAY_TLS_INSECURE", "0") == "1",
        e2e_enabled=os.getenv("RELAY_E2E_DISABLED", "0") != "1",
    )

    return asyncio.ensure_future(client.run())
