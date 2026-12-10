"""
test_relay_client_e2e.py — R-15 end-to-end test for the laptop relay client.

Full loop, three real processes, no relaying logic faked:

  1. Dummy HTTP server on 127.0.0.1:<local>   (the "laptop app server")
  2. Custom mock backend on 127.0.0.1:<be>    (pending list, token mint,
     validate-session, session-established, revocation)
  3. The real relay (relay_r5) in test env    (self-signed TLS)
  4. laptop's RelayClient                     (the code under test)
  5. A fake phone speaker driving the mux envelope through the real relay

Passes when the phone receives the dummy server's HTTP response bytes
through the whole chain: phone → relay → relay_client → local server →
back.
"""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import sys
import threading
import time
import unittest
import uuid

RELAY_R5 = pathlib.Path(__file__).resolve().parent.parent / "relay_r5"
sys.path.insert(0, str(RELAY_R5))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from relay_client import RelayClient, e2e_decrypt, e2e_encrypt  # noqa: E402

# The relay is started as a subprocess (its main()) like phase3 does.

_LAPTOP_DEVICE_ID = "laptop-e2e-1"
_PHONE_DEVICE_ID = "phone-e2e-1"

# Test stand-in for the backend's derived session key (relay fix #1):
# both the laptop client and the fake phone mint against this mock, so
# they share the key the way production tokens are minted.
import base64  # noqa: E402


class _E2ESessionKey:
    b64 = base64.b64encode(bytes(range(32))).decode("ascii")
    raw = base64.b64decode(b64)

_STATE_LOCK = threading.Lock()
_STATE = {
    "sessions": {},     # session_id -> {"expires_at": iso}
    "tokens": {},       # relay_token -> {"session": sid, "role": role,
                        #                "device": device_id, "used": False}
}


# ---------------------------------------------------------------------------
# Mock backend (threaded, stdlib only)
# ---------------------------------------------------------------------------

def _run_backend(port: int) -> None:
    import http.server

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):  # silence
            pass

        def _serve(self, status: int, obj: dict) -> None:
            body = json.dumps(obj).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path.startswith("/api/v1/relay/sessions/pending"):
                self._serve_pending()
            else:
                self._serve(404, {"detail": "not found"})

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length)

            if self.path.startswith("/api/v1/relay/sessions/") and \
                    self.path.endswith("/token"):
                self._serve_token(raw)
            elif self.path == "/api/v1/relay/validate-session":
                self._serve_validate(raw)
            elif self.path == "/api/v1/relay/session-established":
                with _STATE_LOCK:
                    for session in _STATE["sessions"].values():
                        if not session.get("established"):
                            session["established"] = True
                self._serve(200, {"status": "established"})
            else:
                self._serve(404, {"detail": "not found"})

        def _serve_pending(self):
            with _STATE_LOCK:
                sessions = [
                    {"relay_session_id": sid, "expires_at": s["expires_at"]}
                    for sid, s in _STATE["sessions"].items()
                    if not s.get("established")
                ]
                self._serve(
                    200,
                    {
                        "sessions": sessions,
                        "relay_host": "127.0.0.1",
                        "relay_port": _RELAY_PORT,
                    },
                )

        def _serve_token(self, raw):
            body = json.loads(raw)
            token = "t" + uuid.uuid4().hex
            token = token + "a" * (43 - len(token))
            relay_session = self.path.split("/")[5]
            with _STATE_LOCK:
                _STATE["tokens"][token] = {
                    "session": relay_session,
                    "role": body["role"],
                    "device": body["device_id"],
                    "used": False,
                }
            self._serve(
                200,
                {
                    "relay_token": token,
                    "expires_in": 120,
                    # Same deterministic derivation the real backend
                    # performs (relay fix #1): scalar-free stand-in so
                    # both roles get the identical traffic key.
                    "session_key": _E2ESessionKey.b64,
                },
            )

        def _serve_validate(self, raw):
            in_body = json.loads(raw)
            presented = in_body["relay_token"]
            with _STATE_LOCK:
                token = _STATE["tokens"].get(presented)

            if token is None:
                self._serve(403, {"detail": "Invalid relay token."})
                return

            with _STATE_LOCK:
                token["used"] = True

            self._serve(
                200,
                {
                    "valid": True,
                    "relay_session_id": token["session"],
                    "role": token["role"],
                    "device_id": token["device"],
                    "pseudo_user_id": "aaaaaaaaaaaa",
                    "pseudo_device_id": "bbbbbbbbbbbb",
                },
            )

    server = http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.serve_forever()


def start_backend() -> int:
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    threading.Thread(target=_run_backend, args=(port,), daemon=True).start()
    return port


# ---------------------------------------------------------------------------
# Dummy "laptop app" HTTP server (threaded, stdlib only)
# ---------------------------------------------------------------------------

def _run_local_server(port: int) -> None:
    import http.server

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_GET(self):
            marker = self.headers.get("X-JCloud-Relay", "MISSING")

            # A multi-frame body: 4 MiB is ~70 mux DATA envelopes, so it
            # exercises the relay's frame pump far beyond one frame.
            if self.path == "/api/v1/files/large":
                body = b"Z" * (4 * 1024 * 1024)
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            body = json.dumps(
                {
                    "ok": True,
                    "relay_marker": marker,
                    "path": self.path,
                }
            ).encode()

            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            payload = self.rfile.read(length)
            body = json.dumps(
                {"echo": payload.decode("utf-8", "replace"), "path": self.path}
            ).encode()

            self.send_response(201)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.serve_forever()


def start_local_server() -> int:
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    threading.Thread(target=_run_local_server, args=(port,), daemon=True).start()
    return port


# ---------------------------------------------------------------------------
# Fake phone (asyncio, drives relay frames + mux like relay_service.dart)
# ---------------------------------------------------------------------------

def _jcr_frame(msg_type: int, payload: bytes) -> bytes:
    header = b"JCR1" + bytes([1, msg_type]) + b"\x00\x00"
    header += len(payload).to_bytes(4, "big")
    return header + payload


def _mux(type_: int, stream_id: int, data: bytes) -> bytes:
    header = bytes([type_]) + stream_id.to_bytes(4, "big")
    header += len(data).to_bytes(2, "big")
    return header + data


async def fake_phone(relay_port: int, backend_port: int) -> dict:
    import ssl

    # Create a session on the mock backend (phone role) and mint a token.
    import urllib.request

    def rest(method: str, path: str, obj=None) -> dict:
        req = urllib.request.Request(
            f"http://127.0.0.1:{backend_port}{path}",
            data=json.dumps(obj).encode() if obj is not None else None,
            headers={"Content-Type": "application/json"},
            method=method,
        )
        with urllib.request.urlopen(req) as res:
            return json.loads(res.read())

    session_id = str(uuid.uuid4())
    with _STATE_LOCK:
        _STATE["sessions"][session_id] = {
            "expires_at": "2030-01-01T00:00:00",
            "established": False,
        }

    minted = rest(
        "POST",
        f"/api/v1/relay/sessions/{session_id}/token",
        {"role": "phone", "device_id": _PHONE_DEVICE_ID},
    )
    relay_token = minted["relay_token"]
    e2e_key = _E2ESessionKey.raw

    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE

    reader, writer = await asyncio.open_connection(
        "127.0.0.1", relay_port, ssl=ctx
    )

    writer.write(_jcr_frame(0x03, json.dumps({"relay_token": relay_token}).encode()))
    await writer.drain()

    # Give the laptop client a moment to poll → join → pair.
    await asyncio.sleep(2.0)

    results = {}

    # ---- GET over the tunnel -----------------------------------------
    request = (
        b"GET /api/v1/system/info HTTP/1.1\r\n"
        b"Host: laptop\r\n"
        b"Connection: close\r\n"
        b"\r\n"
    )

    writer.write(
        _jcr_frame(
            0x02,
            _mux(0x00, 1, e2e_encrypt(e2e_key, request))
            + _mux(0x01, 1, b""),
        )
    )
    await writer.drain()

    results["get"] = await _collect_stream(reader, 1, e2e_key)

    # ---- POST with a body over a second stream ------------------------
    post_request = (
        b"POST /api/v1/files/upload HTTP/1.1\r\n"
        b"Host: laptop\r\n"
        b"Content-Type: text/plain\r\n"
        b"Connection: close\r\n"
        b"Content-Length: 5\r\n"
        b"\r\n"
        b"hello"
    )

    writer.write(
        _jcr_frame(0x02, _mux(0x00, 2, e2e_encrypt(e2e_key, post_request)))
    )
    await writer.drain()

    results["post"] = await _collect_stream(reader, 2, e2e_key)

    # ---- multi-frame download over a third stream ---------------------
    large_request = (
        b"GET /api/v1/files/large HTTP/1.1\r\n"
        b"Host: laptop\r\n"
        b"Connection: close\r\n"
        b"\r\n"
    )

    writer.write(
        _jcr_frame(0x02, _mux(0x00, 3, e2e_encrypt(e2e_key, large_request)))
    )
    await writer.drain()

    results["large"] = await _collect_stream(reader, 3, e2e_key)

    writer.close()
    try:
        await writer.wait_closed()
    except Exception:
        pass

    return results


async def _collect_stream(reader, stream_id: int, e2e_key: bytes) -> bytes:
    buf = b""
    loop = asyncio.get_event_loop()

    deadline = loop.time() + 10.0

    while True:
        remaining = deadline - loop.time()

        if remaining <= 0:
            break

        try:
            header = await asyncio.wait_for(reader.readexactly(12), remaining)
        except (asyncio.TimeoutError, asyncio.IncompleteReadError):
            break

        assert header[:4] == b"JCR1", header
        msg_type = header[5]
        length = int.from_bytes(header[8:12], "big")
        payload = await reader.readexactly(length) if length else b""

        if msg_type in (0x04, 0x05):
            break

        if msg_type != 0x02:
            continue

        # Demux envelopes in this payload.
        off = 0
        while off + 7 <= len(payload):
            etype = payload[off]
            eid = int.from_bytes(payload[off + 1:off + 5], "big")
            elen = int.from_bytes(payload[off + 5:off + 7], "big")
            data = payload[off + 7:off + 7 + elen]
            off += 7 + elen

            if eid != stream_id:
                continue

            if etype == 0x00:
                # Laptop DATA payloads are E2E-encrypted (relay fix #1).
                buf += e2e_decrypt(e2e_key, data)
            elif etype == 0x01:
                return buf
            elif etype == 0x02:
                raise AssertionError("stream aborted: " + buf.decode("utf-8", "replace"))

    return buf


# ---------------------------------------------------------------------------
# Relay process
# ---------------------------------------------------------------------------

_RELAY_PORT = 0
_RELAY_PROC = None


def start_relay(backend_port: int) -> int:
    global _RELAY_PORT, _RELAY_PROC

    import socket
    import subprocess

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    env = dict(os.environ)
    env.update(
        {
            "RELAY_SERVER_SECRET": "e2e-secret",
            "RELAY_INTERNAL_SECRET": "e2e-internal",
            "ONLINE_BACKEND_URL": f"http://127.0.0.1:{backend_port}",
            "RELAY_ENV": "test",
            "RELAY_BIND_PORT": str(port),
            "RELAY_HEALTH_PORT": str(port + 1),
            "PAIRING_TIMEOUT": "20",
        }
    )

    _RELAY_PROC = subprocess.Popen(
        [sys.executable, "-m", "relay.server"],
        cwd=str(RELAY_R5),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    _RELAY_PORT = port

    # Wait for the TLS listener.
    for _ in range(50):
        with socket.socket() as s:
            try:
                s.settimeout(0.3)
                s.connect(("127.0.0.1", port))
                return port
            except OSError:
                time.sleep(0.2)

    raise RuntimeError("relay did not start")


def stop_relay() -> None:
    if _RELAY_PROC is not None:
        _RELAY_PROC.terminate()
        try:
            _RELAY_PROC.wait(timeout=5)
        except Exception:
            _RELAY_PROC.kill()


# ---------------------------------------------------------------------------
# The test
# ---------------------------------------------------------------------------

class TestRelayClientE2E(unittest.IsolatedAsyncioTestCase):

    async def test_phone_reaches_local_server_through_relay(self):
        backend_port = start_backend()
        relay_port = start_relay(backend_port)
        local_port = start_local_server()

        try:
            # Laptop relay client (the code under test).
            client = RelayClient(
                backend_url=f"http://127.0.0.1:{backend_port}",
                get_access_token=lambda: "fake-online-jwt",
                refresh_access_token=lambda: True,
                get_device_id=lambda: _LAPTOP_DEVICE_ID,
                local_port=local_port,
                poll_interval=0.5,
                relay_host="127.0.0.1",
                relay_port=relay_port,
                tls_insecure=True,  # relay runs a self-signed cert in test env
            )
            client_task = asyncio.ensure_future(client.run())

            try:
                results = await fake_phone(relay_port, backend_port)
            finally:
                client_task.cancel()

            # ---- GET assertions ---------------------------------------
            get_raw = results["get"]
            self.assertIn(b"200 OK", get_raw)
            self.assertIn(b'"relay_marker": "1"', get_raw)
            self.assertIn(b"/api/v1/system/info", get_raw)

            # ---- POST assertions --------------------------------------
            post_raw = results["post"]
            self.assertIn(b"201 Created", get_raw if False else post_raw)
            self.assertIn(b'"echo": "hello"', post_raw)

            # ---- multi-frame body assertions --------------------------
            large_head, _, large_body = results["large"].partition(
                b"\r\n\r\n"
            )
            self.assertIn(b"200 OK", large_head)
            self.assertEqual(len(large_body), 4 * 1024 * 1024)
            self.assertEqual(large_body, b"Z" * (4 * 1024 * 1024))

        finally:
            stop_relay()


if __name__ == "__main__":
    unittest.main()
