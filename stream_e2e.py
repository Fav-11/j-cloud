"""Chunked E2E framing for large file transfers over the phone tunnel.

The v1 tunnel layer (`relay_client.e2e_encrypt`) encrypts a whole message
with AES-256-GCM, which needs the entire plaintext in memory at once. That
is right for the JSON control endpoints but wrong for file bodies: a 2 GB
upload would have to be buffered before the first byte could be sealed,
which is the memory-exhaustion shape `UploadSizeLimitMiddleware`
(`server.py:799`) exists to close.

This module chunks those transfer bodies so both sides hold about two
chunks at any file size, while keeping a receiver able to abort mid-stream
and detect a dropped or reordered transfer. Wire format
(`STREAMING_E2E_DESIGN.md` §2.1):

    u8   version         0x02
    u32  chunk_index     big-endian, starts at 0, strictly +1
    u8   flags           0x00 data, 0x01 metadata, 0x02 final
    u32  plaintext_len   big-endian, <= CHUNK_BYTES
    12B  nonce           random per frame
    ct+tag               AES-256-GCM, 16-byte tag appended

**AAD** is not transmitted; both sides rebuild it:

    b"jcloud-stream-v2" + direction + index_be + flags + len_be + path

The path is the request path with the query stripped, and `direction` is
'u' or 'd'. Binding all five means a frame captured on one endpoint or in one
direction cannot be replayed or spliced into another: the tag simply fails
to verify. The final frame carries no payload; its tag is what makes
"the body stopped early" detectable, since a receiver that reaches EOF
without it refuses the transfer.

The key is the same 32-byte session key the v1 layer uses
(`server.set_tunnel_e2e_key`), so no new secret is distributed and no key
ever crosses the tunnel.
"""

from __future__ import annotations

import json
import secrets
import struct
from typing import Iterable, Iterator, List, Optional, Tuple

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

# ---------------------------------------------------------------- constants

VERSION = 0x02

# 0x01 metadata, 0x02 final, 0x00 data.
FLAG_DATA = 0x00
FLAG_METADATA = 0x01
FLAG_FINAL = 0x02

DIRECTION_UPLOAD = "u"
DIRECTION_DOWNLOAD = "d"

# Public so server.py declares its routes with exactly these strings:
# the AAD binds the path, so a decorator and a FrameWriter that disagreed
# would make every frame fail its integrity check instead of just mislabelling.
UPLOAD_PATH = "/api/v1/files/upload/e2e"
DOWNLOAD_PATH = "/api/v1/files/download/e2e"
PREVIEW_PATH = "/api/v1/files/preview/e2e"

_AAD_DOMAIN = b"jcloud-stream-v2"

_HEADER = struct.Struct(">BIBI")  # version, index, flags, plaintext_len
HEADER_BYTES = _HEADER.size  # 10
NONCE_BYTES = 12
TAG_BYTES = 16

# One 64 KiB read per frame: bounded memory on both sides at any file size.
CHUNK_BYTES = 64 * 1024
FRAME_BYTES = CHUNK_BYTES + HEADER_BYTES + NONCE_BYTES + TAG_BYTES

# The relay spools each phone DATA payload through its own 60 000-byte mux
# limit; a frame comfortably fits either side's write unit.
RELAY_MUX_LIMIT = 60_000


class FramingError(Exception):
    """A framing, integrity or truncation failure. Fails closed."""


# ------------------------------------------------------------- path helper


def request_path(path: str) -> str:
    """Strip the query, exactly as the AAD does on both sides."""
    return path.split("?", 1)[0]


def _aad(direction: str, path: str, index: int, flags: int, length: int) -> bytes:
    # `request_path` is the caller's guarantee, not a normalisation: both
    # sides strip the query before the bytes ever reach here, so a stray
    # query string never becomes part of the binding.
    path = request_path(path)
    return b"".join(
        (
            _AAD_DOMAIN,
            direction.encode("ascii"),
            struct.pack(">IBI", index, flags, length),
            path.encode("utf-8"),
        )
    )


def _header(index: int, flags: int, plaintext_len: int) -> bytes:
    return _HEADER.pack(VERSION, index, flags, plaintext_len)


def frames_to_bytes(frames: Iterable[bytes], tail: bytes = b"") -> bytes:
    """Join complete frames into one wire block.

    `tail` is a partial trailing frame, kept where it would be finished:
    the next chunk appends to it. Senders pass b""; receivers pass the bytes
    they had to hold back.
    """
    parts: List[bytes] = list(frames)
    if tail:
        parts.append(tail)
    return b"".join(parts)


# ------------------------------------------------------------------- sender


class FrameWriter:
    """Frames one direction of a streaming E2E transfer."""

    def __init__(self, key: bytes, *, direction: str, path: str):
        if len(key) != 32:
            raise FramingError("stream e2e: session key must be 32 bytes")
        if direction not in (DIRECTION_UPLOAD, DIRECTION_DOWNLOAD):
            raise FramingError("stream e2e: unknown direction")
        self._key = key
        self._direction = direction
        self._path = path
        self._index = 0

    @property
    def path(self) -> str:
        return self._path

    @property
    def finished(self) -> bool:
        return self._index > 0 and getattr(self, "_closed", False)

    def metadata_bytes(self, filename: str, destination: str, size: int) -> bytes:
        """Frame 0 of an upload: the JSON the server validates before writing."""
        payload = json.dumps(
            {
                "filename": filename,
                "destination_directory": destination,
                "size": size,
            }
        ).encode("utf-8")
        return self._seal(FLAG_METADATA, payload)

    def data_bytes(self, chunk: bytes) -> bytes:
        if not chunk:
            raise FramingError("stream e2e: refusing to frame an empty chunk")
        if len(chunk) > CHUNK_BYTES:
            raise FramingError("stream e2e: chunk exceeds CHUNK_BYTES")
        return self._seal(FLAG_DATA, chunk)

    def finish_bytes(self) -> bytes:
        """Closing frame. Its absence at the receiver means truncation."""
        self._closed = True
        return self._seal(FLAG_FINAL, b"")

    def body_bytes(self, chunks: Iterable[bytes]) -> Iterator[bytes]:
        """Wire bytes for a whole file body, one frame per read.

        The final frame is always a complete frame on its own, so a
        truncated read cannot leave a half frame that looks like an end.
        """
        out: List[bytes] = []
        for chunk in chunks:
            out.append(self.data_bytes(chunk))
            if sum(len(part) for part in out) >= CHUNK_BYTES:
                yield frames_to_bytes(out)
                out = []
        out.append(self.finish_bytes())
        yield frames_to_bytes(out)

    def _seal(self, flags: int, plaintext: bytes) -> bytes:
        index = self._index
        header = _header(index, flags, len(plaintext))
        nonce = secrets.token_bytes(NONCE_BYTES)
        ciphertext = AESGCM(self._key).encrypt(nonce, plaintext, self._aad(index, flags, len(plaintext)))
        self._index += 1
        return header + nonce + ciphertext

    def _aad(self, index: int, flags: int, length: int) -> bytes:
        return _aad(self._direction, self._path, index, flags, length)


# ------------------------------------------------------------------ receiver


class FrameReader:
    """Consumes a framed body and yields decrypted plaintext blocks.

    Feed it the request body in whatever pieces arrive; call close() once
    the body ends. close() raises when the final frame was never seen, so a
    truncated upload is refused rather than committed.
    """

    def __init__(self, key: bytes, *, direction: str, path: str):
        if len(key) != 32:
            raise FramingError("stream e2e: session key must be 32 bytes")
        if direction not in (DIRECTION_UPLOAD, DIRECTION_DOWNLOAD):
            raise FramingError("stream e2e: unknown direction")
        self._key = key
        self._direction = direction
        self._path = path
        self._buffer = b""
        self._expected = 0
        self._complete = False
        self._metadata: Optional[dict] = None
        self._received = 0

    # -- introspection ----------------------------------------------------

    @property
    def complete(self) -> bool:
        return self._complete

    @property
    def metadata(self) -> Optional[dict]:
        return self._metadata

    @property
    def received_bytes(self) -> int:
        return self._received

    # -- feeding ----------------------------------------------------------

    def feed(self, data: bytes) -> List[bytes]:
        """Add body bytes. Returns any plaintext blocks now complete."""
        if not data:
            # An empty body piece carries no byte, so it is not trailing data:
            # ASGI servers may emit one after the body is done.
            return []

        if self._complete:
            raise FramingError("stream e2e: data after the final frame")

        self._buffer += data

        out: List[bytes] = []

        while True:
            if len(self._buffer) < HEADER_BYTES:
                break

            version, index, flags, plaintext_len = _HEADER.unpack_from(self._buffer, 0)

            if version != VERSION:
                raise FramingError("stream e2e: unknown frame version")
            if index != self._expected:
                raise FramingError(
                    "stream e2e: chunk index out of sequence "
                    f"({index} != {self._expected})"
                )
            if plaintext_len > CHUNK_BYTES:
                raise FramingError("stream e2e: plaintext_len exceeds CHUNK_BYTES")

            total = HEADER_BYTES + NONCE_BYTES + plaintext_len + TAG_BYTES
            if len(self._buffer) < total:
                # Bounded: a body can never withhold more than one frame.
                if len(self._buffer) > FRAME_BYTES:
                    raise FramingError("stream e2e: frame longer than CHUNK_BYTES")
                break

            nonce = self._buffer[HEADER_BYTES : HEADER_BYTES + NONCE_BYTES]
            ciphertext = self._buffer[
                HEADER_BYTES + NONCE_BYTES : HEADER_BYTES + NONCE_BYTES + plaintext_len + TAG_BYTES
            ]
            self._buffer = self._buffer[total:]
            self._expected += 1

            try:
                plaintext = AESGCM(self._key).decrypt(
                    nonce, ciphertext, self._aad(index, flags, plaintext_len)
                )
            except InvalidTag:
                raise FramingError("stream e2e: frame failed its integrity check")

            if flags == FLAG_FINAL:
                if plaintext:
                    raise FramingError("stream e2e: final frame carries a payload")
                self._complete = True
                break

            if flags == FLAG_METADATA:
                if plaintext_len == 0:
                    raise FramingError("stream e2e: empty metadata frame")
                if self._metadata is None and index == 0:
                    self._metadata = self._parse_metadata(plaintext)
                    continue
                # Metadata belongs to the first frame of an upload only.
                raise FramingError("stream e2e: unexpected metadata frame")

            if flags != FLAG_DATA or not plaintext:
                raise FramingError("stream e2e: malformed data frame")

            self._received += plaintext_len
            out.append(plaintext)

        return out

    def close(self) -> Optional[dict]:
        """Finish the body. Raises if the stream was truncated."""
        if self._buffer:
            # Bytes that never completed a frame: the body was cut short,
            # so the closing frame was never received.
            raise FramingError("stream e2e: body ended mid-frame")
        if not self._complete:
            raise FramingError("stream e2e: stream ended before the final frame")
        return self._metadata

    def _aad(self, index: int, flags: int, length: int) -> bytes:
        return _aad(self._direction, self._path, index, flags, length)

    # -- internals --------------------------------------------------------

    @staticmethod
    def _parse_metadata(payload: bytes) -> dict:
        try:
            metadata = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise FramingError("stream e2e: metadata is not valid JSON")

        if not isinstance(metadata, dict):
            raise FramingError("stream e2e: metadata is not an object")

        size = metadata.get("size")
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            raise FramingError("stream e2e: metadata has no usable size")

        filename = metadata.get("filename")
        if not isinstance(filename, str) or not filename:
            raise FramingError("stream e2e: metadata has no usable filename")

        destination = metadata.get("destination_directory")
        if destination is not None and not isinstance(destination, str):
            # A number or object here would reach a path join unchecked; the
            # server still runs its own _canonical_path / reserved-name checks.
            raise FramingError("stream e2e: destination_directory is not a string")

        return {"filename": filename, "destination_directory": destination, "size": size}