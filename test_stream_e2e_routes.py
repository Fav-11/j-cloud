"""test_stream_e2e_routes.py — the streaming E2E file routes.

Covers the three routes wired into `server.py`:

  POST /api/v1/files/upload/e2e
  GET  /api/v1/files/download/e2e
  GET  /api/v1/files/preview/e2e   (and HEAD)

The point of these routes is that framed bodies reach the same trust checks
as their plaintext twins before a byte is written: allowed-folder boundary,
canonical target, reserved names, no overwrite, running size limit. These
tests assert both the happy path (bytes survive the round trip) and that each
refusal happens *without* leaving a file behind.

No database server, no network and no FastAPI startup: a throwaway SQLite
file backs the session, the tunnel key is set through the production setter,
and `require_subscription_access` is overridden because entitlement is the
plaintext twins' contract, already covered by their own suites. The daily
usage calls are mocked for the same reason.

Run with:

    python -m unittest test_stream_e2e_routes -v
"""

import base64
import os
import tempfile
import unittest
from unittest import mock

TEST_DATA_DIR = os.environ.get("JCLOUD_TEST_DATA_DIR")

if not TEST_DATA_DIR:
    TEST_DATA_DIR = tempfile.mkdtemp(prefix="jcloud_stream_routes_test_")
    os.environ["JCLOUD_TEST_DATA_DIR"] = TEST_DATA_DIR


def _patch_server_constants():
    os.environ["MY_CLOUD_USER_DATA_DIR"] = TEST_DATA_DIR
    os.environ["USER_DATA_DIR"] = TEST_DATA_DIR
    db_path = os.path.join(TEST_DATA_DIR, "test.db").replace("\\", "/")
    os.environ["DATABASE_URL"] = f"sqlite:///{db_path}"


_patch_server_constants()

import server  # noqa: E402
import stream_e2e  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

CHUNK = stream_e2e.CHUNK_BYTES


def _assert_isolated_test_data():
    allowed = os.path.realpath(TEST_DATA_DIR)
    resolved = os.path.realpath(server.USER_DATA_DIR)

    if os.path.commonpath([resolved, allowed]) != allowed:
        raise AssertionError(f"Refusing to run: {resolved!r} escaped {allowed!r}.")


def setUpModule():
    _assert_isolated_test_data()


class StreamE2ERoutesTest(unittest.TestCase):
    def setUp(self):
        _assert_isolated_test_data()

        db_path = os.path.join(TEST_DATA_DIR, f"test_{id(self)}.db").replace("\\", "/")
        self.engine = create_engine(
            f"sqlite:///{db_path}", connect_args={"check_same_thread": False}
        )
        server.Base.metadata.create_all(self.engine)
        self.SessionLocal = sessionmaker(
            autocommit=False, autoflush=False, bind=self.engine
        )

        self.sessionlocal_patch = mock.patch.object(
            server, "SessionLocal", self.SessionLocal
        )
        self.sessionlocal_patch.start()

        # The sandbox root is a temp dir, never the real home directory.
        self.root = tempfile.mkdtemp(prefix="root_", dir=TEST_DATA_DIR)
        server.SANDBOX_ROOT = self.root

        db = self.SessionLocal()
        try:
            db.add(
                server.AllowedFolderModel(
                    folder_alias="Docs",
                    absolute_path=self.root,
                )
            )
            db.commit()
        finally:
            db.close()

        # Key distribution is the registration flow's job; here it is already
        # stored, through the same setter production uses.
        self.key = os.urandom(32)
        server.set_tunnel_e2e_key(base64.b64encode(self.key).decode())

        server.app.dependency_overrides[server.require_subscription_access] = (
            lambda: mock.Mock(username="stream-e2e-owner")
        )

        self.allowance = mock.patch.object(
            server, "check_online_usage_allowance"
        ).start()
        self.consume = mock.patch.object(server, "consume_online_usage").start()

        self.client = TestClient(server.app)

    def tearDown(self):
        mock.patch.stopall()
        server.app.dependency_overrides.clear()
        server._tunnel_e2e_key = None
        server.SANDBOX_ROOT = None
        self.engine.dispose()

        for base, dirs, files in os.walk(self.root, topdown=False):
            for name in files:
                os.remove(os.path.join(base, name))
            for name in dirs:
                os.rmdir(os.path.join(base, name))
        os.rmdir(self.root)

    # ---------------------------------------------------------------- helpers

    def _path(self, name):
        return os.path.join(self.root, name)

    def _write(self, name, content=b"x"):
        path = self._path(name)
        with open(path, "wb") as handle:
            handle.write(content)
        return path

    def _part_files(self):
        return [n for n in os.listdir(self.root) if n.startswith(".part-")]

    def _upload_body(self, filename, destination, content, declared_size=None):
        writer = stream_e2e.FrameWriter(
            self.key,
            direction=stream_e2e.DIRECTION_UPLOAD,
            path=stream_e2e.UPLOAD_PATH,
        )
        frames = [
            writer.metadata_bytes(
                filename,
                destination,
                len(content) if declared_size is None else declared_size,
            )
        ]
        for start in range(0, len(content), CHUNK):
            frames.append(writer.data_bytes(content[start : start + CHUNK]))
        frames.append(writer.finish_bytes())
        return frames

    def _upload(self, filename, content, destination=None, frames=None):
        body = frames if frames is not None else self._upload_body(
            filename, destination or self.root, content
        )
        return self.client.post(
            stream_e2e.UPLOAD_PATH,
            params={"destination_directory": destination or self.root},
            content=b"".join(body),
            headers={"Content-Type": server._STREAM_E2E_MEDIA_TYPE},
        )

    def _decrypt(self, body, direction, path):
        reader = stream_e2e.FrameReader(self.key, direction=direction, path=path)
        plaintext = b"".join(reader.feed(body))
        reader.close()
        return plaintext

    # ----------------------------------------------------------- upload

    def test_upload_round_trips_multiple_chunks(self):
        content = os.urandom(CHUNK * 2 + 517)

        res = self._upload("report.bin", content)

        self.assertEqual(res.status_code, 200, res.text)
        payload = res.json()
        self.assertEqual(payload["status"], "success")
        self.assertFalse(payload["limit_reached"])
        self.assertTrue(payload["usage_recorded"])
        self.assertEqual(os.path.normcase(payload["path"]), os.path.normcase(self._path("report.bin")))

        with open(self._path("report.bin"), "rb") as handle:
            self.assertEqual(handle.read(), content)

        self.assertEqual(self._part_files(), [])
        self.allowance.assert_called_once_with("upload")
        self.consume.assert_called_once_with("upload")

    def test_upload_accepts_empty_file(self):
        res = self._upload("empty.txt", b"")

        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(os.path.getsize(self._path("empty.txt")), 0)

    def test_truncated_upload_is_refused_and_leaves_nothing(self):
        frames = self._upload_body("cut.bin", self.root, os.urandom(CHUNK + 10))
        body = b"".join(frames[:-1])  # no final frame

        res = self._upload("cut.bin", b"", frames=[body])

        self.assertEqual(res.status_code, 400)
        self.assertFalse(os.path.exists(self._path("cut.bin")))
        self.assertEqual(self._part_files(), [])
        self.consume.assert_not_called()

    def test_tampered_frame_is_refused_and_leaves_nothing(self):
        frames = self._upload_body("tamper.bin", self.root, os.urandom(1024))
        data = bytearray(frames[1])
        data[-1] ^= 0xFF  # the GCM tag no longer verifies

        res = self._upload("tamper.bin", b"", frames=[frames[0], bytes(data), frames[2]])

        self.assertEqual(res.status_code, 400)
        self.assertFalse(os.path.exists(self._path("tamper.bin")))
        self.assertEqual(self._part_files(), [])

    def test_frames_for_another_endpoint_are_refused(self):
        # A body sealed for download can never verify as an upload: the AAD
        # binds the direction and path.
        writer = stream_e2e.FrameWriter(
            self.key,
            direction=stream_e2e.DIRECTION_DOWNLOAD,
            path=stream_e2e.DOWNLOAD_PATH,
        )
        body = (
            writer.metadata_bytes("x.bin", self.root, 1)
            + writer.data_bytes(b"x")
            + writer.finish_bytes()
        )

        res = self._upload("x.bin", b"", frames=[body])

        self.assertEqual(res.status_code, 400)
        self.assertFalse(os.path.exists(self._path("x.bin")))

    def test_reserved_windows_name_is_refused(self):
        res = self._upload("CON.txt", b"payload")

        self.assertEqual(res.status_code, 400)
        self.assertEqual(os.listdir(self.root), [])

    def test_filename_is_basenamed_into_the_destination(self):
        res = self._upload("../../escaped.txt", b"payload")

        self.assertEqual(res.status_code, 200, res.text)
        self.assertTrue(os.path.exists(self._path("escaped.txt")))
        self.assertFalse(
            os.path.exists(os.path.join(os.path.dirname(self.root), "escaped.txt"))
        )

    def test_existing_name_is_not_overwritten(self):
        self._write("keep.bin", b"original")

        res = self._upload("keep.bin", b"replacement")

        self.assertEqual(res.status_code, 409)
        with open(self._path("keep.bin"), "rb") as handle:
            self.assertEqual(handle.read(), b"original")
        self.assertEqual(self._part_files(), [])

    def test_declared_size_over_the_limit_is_refused_before_writing(self):
        with mock.patch.object(server, "MAX_UPLOAD_BYTES", CHUNK * 4):
            res = self._upload(
                "huge.bin",
                b"",
                frames=self._upload_body(
                    "huge.bin", self.root, b"", declared_size=CHUNK * 4 + 1
                ),
            )

        self.assertEqual(res.status_code, 413)
        self.assertEqual(os.listdir(self.root), [])

    def test_declared_size_under_the_limit_still_enforces_the_wire_count(self):
        # The metadata size is the sender's claim; the running counter is the
        # real check. A body one chunk past the limit is refused even though
        # it declared a small size.
        writer = stream_e2e.FrameWriter(
            self.key,
            direction=stream_e2e.DIRECTION_UPLOAD,
            path=stream_e2e.UPLOAD_PATH,
        )
        frames = [writer.metadata_bytes("liar.bin", self.root, 1)]
        remaining = CHUNK * 4 + 1
        while remaining > 0:
            take = min(CHUNK, remaining)
            frames.append(writer.data_bytes(b"a" * take))
            remaining -= take
        frames.append(writer.finish_bytes())

        with mock.patch.object(server, "MAX_UPLOAD_BYTES", CHUNK * 4):
            res = self._upload("liar.bin", b"", frames=frames)

        self.assertEqual(res.status_code, 413)
        self.assertFalse(os.path.exists(self._path("liar.bin")))
        self.assertEqual(self._part_files(), [])

    def test_destination_outside_the_allowed_root_is_refused(self):
        outside = tempfile.mkdtemp(prefix="outside_")

        try:
            res = self._upload("nope.bin", b"payload", destination=outside)
            self.assertEqual(res.status_code, 403)
            self.assertEqual(os.listdir(outside), [])
        finally:
            os.rmdir(outside)

    def test_missing_session_key_fails_closed(self):
        # set_tunnel_e2e_key(None) is defined to keep the stored key, so the
        # unpaired state is the module's initial one: no key at all.
        server._tunnel_e2e_key = None

        res = self._upload("nokey.bin", b"payload")

        self.assertEqual(res.status_code, 503)
        self.assertEqual(os.listdir(self.root), [])

    # --------------------------------------------------------- download

    def test_download_round_trips_the_file(self):
        content = os.urandom(CHUNK + 123)
        path = self._write("down.bin", content)

        res = self.client.get(
            stream_e2e.DOWNLOAD_PATH, params={"file_path": path}
        )

        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.headers["content-type"], server._STREAM_E2E_MEDIA_TYPE)
        self.assertEqual(res.headers["cache-control"], "private, no-store")
        self.assertEqual(
            self._decrypt(res.content, stream_e2e.DIRECTION_DOWNLOAD, stream_e2e.DOWNLOAD_PATH),
            content,
        )

    def test_download_start_chunk_seeks_into_the_file(self):
        content = bytes(range(256)) * (CHUNK // 128)  # two full chunks
        path = self._write("seek.bin", content)

        res = self.client.get(
            stream_e2e.DOWNLOAD_PATH, params={"file_path": path, "start_chunk": 1}
        )

        self.assertEqual(res.status_code, 200)
        self.assertEqual(
            self._decrypt(res.content, stream_e2e.DIRECTION_DOWNLOAD, stream_e2e.DOWNLOAD_PATH),
            content[CHUNK:],
        )

    def test_download_start_chunk_past_the_end_is_416(self):
        path = self._write("short.bin", b"abc")

        res = self.client.get(
            stream_e2e.DOWNLOAD_PATH, params={"file_path": path, "start_chunk": 5}
        )

        self.assertEqual(res.status_code, 416)
        self.assertEqual(res.headers["content-range"], "bytes */3")

    def test_download_outside_the_allowed_root_is_refused(self):
        outside = tempfile.mkdtemp(prefix="outside_")
        path = os.path.join(outside, "secret.bin")

        try:
            with open(path, "wb") as handle:
                handle.write(b"secret")

            res = self.client.get(
                stream_e2e.DOWNLOAD_PATH, params={"file_path": path}
            )

            self.assertEqual(res.status_code, 403)
            self.assertNotIn(b"secret", res.content)
        finally:
            os.remove(path)
            os.rmdir(outside)

    # ---------------------------------------------------------- preview

    def test_preview_round_trips_and_does_not_claim_a_plaintext_length(self):
        content = b"line one\nline two\n"
        path = self._write("notes.txt", content)

        res = self.client.get(stream_e2e.PREVIEW_PATH, params={"file_path": path})

        self.assertEqual(res.status_code, 200)
        # The body is frames: a Content-Length of the plaintext size would
        # truncate the stream.
        self.assertNotIn("content-length", res.headers)
        self.assertEqual(
            self._decrypt(res.content, stream_e2e.DIRECTION_DOWNLOAD, stream_e2e.PREVIEW_PATH),
            content,
        )

    def test_preview_range_selects_exact_plaintext_bytes(self):
        content = bytes(range(256)) * 4
        path = self._write("range.txt", content)

        res = self.client.get(
            stream_e2e.PREVIEW_PATH,
            params={"file_path": path},
            headers={"Range": "bytes=100-199"},
        )

        self.assertEqual(res.status_code, 206)
        self.assertEqual(res.headers["content-range"], f"bytes 100-199/{len(content)}")
        self.assertEqual(
            self._decrypt(res.content, stream_e2e.DIRECTION_DOWNLOAD, stream_e2e.PREVIEW_PATH),
            content[100:200],
        )

    def test_preview_head_returns_headers_and_no_body(self):
        path = self._write("head.txt", b"hello")

        res = self.client.head(stream_e2e.PREVIEW_PATH, params={"file_path": path})

        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.content, b"")
        self.assertEqual(res.headers["accept-ranges"], "bytes")

    def test_preview_refuses_a_type_it_cannot_render(self):
        path = self._write("archive.bin", b"\x00\x01")

        res = self.client.get(stream_e2e.PREVIEW_PATH, params={"file_path": path})

        self.assertEqual(res.status_code, 415)

    def test_preview_of_a_directory_is_not_found(self):
        res = self.client.get(stream_e2e.PREVIEW_PATH, params={"file_path": self.root})

        self.assertEqual(res.status_code, 404)


if __name__ == "__main__":
    unittest.main()
