"""test_tunnel_e2e.py — tunnel E2E key derivation and middleware tests.

Covers the Cloudflare Quick Tunnel end-to-end layer:

  1. `_derive_tunnel_e2e_key` (online_backend.py) — deterministic
     32-byte key, distinct per device and per epoch, base64-encoded.
  2. `TunnelE2EMiddleware` (server.py) — decrypts a marked request
     body, encrypts a JSON response with a correct Content-Length,
     rejects tampered ciphertext, fails closed without a key, never
     touches relay traffic, and enforces the required-path set.

No database, no network and no FastAPI startup: the middleware is
exercised directly with ASGI scope/receive/send stubs. Pure logic only,
following the relay cipher tests' pattern.

Run with:

    venv\\Scripts\\python.exe -m unittest test_tunnel_e2e -v
"""

from __future__ import annotations

import base64
import json
import os
import sys
import tempfile
import types
import unittest
from unittest import mock

# ---------------------------------------------------------------------------
# Import-time configuration only. Nothing here connects to a database.
# ---------------------------------------------------------------------------

TEST_DATA_DIR = os.environ.get("JCLOUD_TEST_DATA_DIR")

if not TEST_DATA_DIR:
    TEST_DATA_DIR = tempfile.mkdtemp(prefix="jcloud_tunnel_e2e_test_")
    os.environ["JCLOUD_TEST_DATA_DIR"] = TEST_DATA_DIR

os.environ.setdefault("MY_CLOUD_USER_DATA_DIR", TEST_DATA_DIR)
os.environ.setdefault("USER_DATA_DIR", TEST_DATA_DIR)
os.environ.setdefault(
    "DATABASE_URL",
    "sqlite:///" + os.path.join(TEST_DATA_DIR, "test.db").replace("\\", "/"),
)
os.environ.setdefault("JWT_SECRET", "test-only-secret")
os.environ.setdefault("PAYSTACK_SECRET_KEY", "test-only-paystack")

import server  # noqa: E402

# online_backend runs open_db_pool() + init_db() at import. Replace only
# ConnectionPool with a no-op so the pure KDF can be imported without a
# live PostgreSQL. No production module is modified.
from relay_client import e2e_decrypt, e2e_encrypt  # noqa: E402


class _NoopCursor:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, *args, **kwargs):
        return None

    def fetchone(self):
        return None

    def fetchall(self):
        return []


class _NoopConnection:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        return _NoopCursor()

    def commit(self):
        pass


class _NoopPool:
    def __init__(self, *args, **kwargs):
        self.closed = False

    def open(self):
        pass

    def close(self):
        pass

    def getconn(self):
        return _NoopConnection()

    def putconn(self, conn):
        pass


_pool_module = types.ModuleType("psycopg_pool")
_pool_module.ConnectionPool = _NoopPool
sys.modules.setdefault("psycopg_pool", _pool_module)

os.environ["DATABASE_URL"] = "postgresql://test:test@127.0.0.1:5432/test"

import online_backend as backend  # noqa: E402

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

SCOPED_PATH = "/api/v1/files/browse"


def _scope(path: str, headers: list[tuple[bytes, bytes]]) -> dict:
    return {
        "type": "http",
        "http_version": "1.1",
        "method": "POST",
        "scheme": "https",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": headers,
        "client": ("127.0.0.1", 12345),
        "server": ("127.0.0.1", 8443),
    }


def _receive_factory(body: bytes):
    delivered = False

    async def receive():
        nonlocal delivered

        if delivered:
            return {"type": "http.disconnect"}

        delivered = True
        return {"type": "http.request", "body": body, "more_body": False}

    return receive


def _recording_app(responses: list[bytes]) -> tuple[object, dict]:
    """Downstream app that records the request body and emits JSON."""
    state: dict = {"body": b""}

    async def app(scope, receive, send):
        body = b""
        more = True

        while more:
            message = await receive()

            if message["type"] != "http.request":
                break

            body += message.get("body", b"")
            more = message.get("more_body", False)

        state["body"] = body

        payload = responses.pop(0)
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(payload)).encode()),
                ],
            }
        )
        await send(
            {"type": "http.response.body", "body": payload, "more_body": False}
        )

    return app, state


def _headers_dict(messages: list[dict]) -> dict[bytes, bytes]:
    start = next(m for m in messages if m["type"] == "http.response.start")
    return {name.lower(): value for name, value in start["headers"]}


async def _middleware_roundtrip(
    plaintext: bytes, payload: bytes, extra_headers: list[tuple[bytes, bytes]]
):
    inner, state = _recording_app([payload])
    app = server.TunnelE2EMiddleware(inner)

    ciphertext = e2e_encrypt(_KEY, plaintext)

    messages: list[dict] = []

    async def send(message):
        messages.append(message)

    await app(
        _scope(SCOPED_PATH, [(b"x-jcloud-e2e", b"v1")] + extra_headers),
        _receive_factory(ciphertext),
        send,
    )

    return state, messages


_KEY = base64.b64decode(backend._derive_tunnel_e2e_key("laptop-abc", 1))


# ---------------------------------------------------------------------------
# Key derivation
# ---------------------------------------------------------------------------


class TunnelKeyDerivationTests(unittest.TestCase):

    def test_key_is_32_bytes_base64(self) -> None:
        encoded = backend._derive_tunnel_e2e_key("laptop-abc", 1)

        self.assertIsInstance(encoded, str)
        self.assertEqual(len(base64.b64decode(encoded)), 32)

    def test_key_is_deterministic(self) -> None:
        first = backend._derive_tunnel_e2e_key("laptop-abc", 3)
        second = backend._derive_tunnel_e2e_key("laptop-abc", 3)

        self.assertEqual(first, second)

    def test_epoch_changes_key(self) -> None:
        epoch_one = backend._derive_tunnel_e2e_key("laptop-abc", 1)
        epoch_two = backend._derive_tunnel_e2e_key("laptop-abc", 2)

        self.assertNotEqual(epoch_one, epoch_two)

    def test_device_changes_key(self) -> None:
        laptop = backend._derive_tunnel_e2e_key("laptop-abc", 1)
        other = backend._derive_tunnel_e2e_key("laptop-xyz", 1)

        self.assertNotEqual(laptop, other)

    def test_derived_key_drives_the_relay_wire_format(self) -> None:
        key = base64.b64decode(backend._derive_tunnel_e2e_key("laptop-abc", 7))
        plaintext = b'{"path":"C:\\\\Users"}'

        ciphertext = e2e_encrypt(key, plaintext)

        self.assertEqual(ciphertext[0], 0x01)
        self.assertEqual(e2e_decrypt(key, ciphertext), plaintext)


# ---------------------------------------------------------------------------
# Middleware
# ---------------------------------------------------------------------------


class TunnelE2EMiddlewareTests(unittest.IsolatedAsyncioTestCase):

    def setUp(self) -> None:
        self._saved_key = server._tunnel_e2e_key
        self._saved_epoch = server._tunnel_e2e_epoch
        self._saved_required = set(server._TUNNEL_E2E_REQUIRED)

        base64_key = base64.b64encode(_KEY).decode("ascii")
        self.assertTrue(server.set_tunnel_e2e_key(base64_key, 1))

    def tearDown(self) -> None:
        server._tunnel_e2e_key = self._saved_key
        server._tunnel_e2e_epoch = self._saved_epoch
        server._TUNNEL_E2E_REQUIRED.clear()
        server._TUNNEL_E2E_REQUIRED.update(self._saved_required)

    async def test_request_body_is_decrypted_for_the_app(self) -> None:
        plaintext = b'{"directory_path":"C:\\\\data"}'
        payload = json.dumps({"items": []}).encode()

        seen, messages = await _middleware_roundtrip(plaintext, payload, [])

        self.assertEqual(seen["body"], plaintext)

        headers = _headers_dict(messages)
        self.assertEqual(headers[b"x-jcloud-e2e"], b"v1")

        start = next(m for m in messages if m["type"] == "http.response.start")
        body = next(m for m in messages if m["type"] == "http.response.body")

        self.assertEqual(
            int(headers[b"content-length"]), len(body["body"])
        )
        self.assertEqual(e2e_decrypt(_KEY, body["body"]), payload)
        self.assertEqual(start["status"], 200)

    async def test_tampered_ciphertext_is_400(self) -> None:
        good = e2e_encrypt(_KEY, b'{"a":1}')
        tampered = bytearray(good)
        tampered[-1] ^= 0x80

        inner, state = _recording_app([b'{"unused":true}'])
        app = server.TunnelE2EMiddleware(inner)

        messages: list[dict] = []

        async def send(message):
            messages.append(message)

        await app(
            _scope(SCOPED_PATH, [(b"x-jcloud-e2e", b"v1")]),
            _receive_factory(bytes(tampered)),
            send,
        )

        self.assertEqual(state["body"], b"")
        headers = _headers_dict(messages)
        self.assertEqual(headers[b"x-jcloud-error"], b"tunnel_e2e_decrypt_failed")

        start = next(m for m in messages if m["type"] == "http.response.start")
        self.assertEqual(start["status"], 400)

    async def test_missing_key_is_503(self) -> None:
        server._tunnel_e2e_key = None

        inner, state = _recording_app([b'{"unused":true}'])
        app = server.TunnelE2EMiddleware(inner)

        messages: list[dict] = []

        async def send(message):
            messages.append(message)

        await app(
            _scope(SCOPED_PATH, [(b"x-jcloud-e2e", b"v1")]),
            _receive_factory(e2e_encrypt(_KEY, b"{}")),
            send,
        )

        self.assertEqual(state["body"], b"")
        headers = _headers_dict(messages)
        self.assertEqual(headers[b"x-jcloud-error"], b"tunnel_e2e_not_ready")

        start = next(m for m in messages if m["type"] == "http.response.start")
        self.assertEqual(start["status"], 503)

    async def test_relay_traffic_is_not_decrypted(self) -> None:
        plaintext = b'{"relay":true}'
        payload = json.dumps({"ok": True}).encode()

        inner, state = _recording_app([payload])
        app = server.TunnelE2EMiddleware(inner)

        messages: list[dict] = []

        async def send(message):
            messages.append(message)

        ciphertext = e2e_encrypt(_KEY, plaintext)

        await app(
            _scope(
                SCOPED_PATH,
                [(b"x-jcloud-e2e", b"v1"), (b"x-jcloud-relay", b"1")],
            ),
            _receive_factory(ciphertext),
            send,
        )

        # The relay already encrypts at the mux layer: body untouched,
        # response plaintext, no extra marker.
        self.assertEqual(state["body"], ciphertext)

        headers = _headers_dict(messages)
        self.assertNotIn(b"x-jcloud-e2e", headers)

        body = next(m for m in messages if m["type"] == "http.response.body")
        self.assertEqual(body["body"], payload)

    async def test_required_path_rejects_plaintext(self) -> None:
        server._TUNNEL_E2E_REQUIRED.add(SCOPED_PATH)

        inner, state = _recording_app([b'{"unused":true}'])
        app = server.TunnelE2EMiddleware(inner)

        messages: list[dict] = []

        async def send(message):
            messages.append(message)

        await app(
            _scope(SCOPED_PATH, []),
            _receive_factory(b'{"plaintext":true}'),
            send,
        )

        self.assertEqual(state["body"], b"")
        headers = _headers_dict(messages)
        self.assertEqual(headers[b"x-jcloud-error"], b"tunnel_e2e_required")

        start = next(m for m in messages if m["type"] == "http.response.start")
        self.assertEqual(start["status"], 403)

    async def test_unscoped_path_is_untouched(self) -> None:
        plaintext = b'{"unscoped":true}'
        payload = json.dumps({"ok": True}).encode()

        inner, state = _recording_app([payload])
        app = server.TunnelE2EMiddleware(inner)

        messages: list[dict] = []

        async def send(message):
            messages.append(message)

        await app(
            _scope("/api/v1/auth/local-renewal", [(b"x-jcloud-e2e", b"v1")]),
            _receive_factory(plaintext),
            send,
        )

        self.assertEqual(state["body"], plaintext)

        headers = _headers_dict(messages)
        self.assertNotIn(b"x-jcloud-e2e", headers)

        body = next(m for m in messages if m["type"] == "http.response.body")
        self.assertEqual(body["body"], payload)

    async def test_upload_path_is_not_decrypted(self) -> None:
        """Upload is multipart and deliberately out of the E2E scope."""
        plaintext = b"--boundary\r\nnot json"
        payload = json.dumps({"ok": True}).encode()

        inner, state = _recording_app([payload])
        app = server.TunnelE2EMiddleware(inner)

        async def send(message):
            pass

        await app(
            _scope("/api/v1/files/upload", [(b"x-jcloud-e2e", b"v1")]),
            _receive_factory(plaintext),
            send,
        )

        self.assertEqual(state["body"], plaintext)


if __name__ == "__main__":
    unittest.main()
