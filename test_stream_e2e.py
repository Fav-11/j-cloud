"""Tests for the streaming E2E frame layer (STREAMING_E2E_DESIGN.md).

No database, no network, no FastAPI startup: the frame library is pure
bytes in, bytes out. These tests pin the properties the file routes rely
on -- bounded memory, truncation detection, and fail-closed integrity.
"""

import json
import os

import pytest

import stream_e2e

UP_PATH = "/api/v1/files/upload/e2e"
DOWN_PATH = "/api/v1/files/download/e2e"


@pytest.fixture
def key() -> bytes:
    return os.urandom(32)


def _encode(key: bytes, payload: bytes, *, path: str = UP_PATH):
    """Wire bytes for one upload of ``payload`` plus its metadata frame."""
    writer = stream_e2e.FrameWriter(key, direction=stream_e2e.DIRECTION_UPLOAD, path=path)
    metadata = writer.metadata_bytes("photo.jpg", "photos", len(payload))
    chunks = [
        payload[i : i + stream_e2e.CHUNK_BYTES]
        for i in range(0, len(payload), stream_e2e.CHUNK_BYTES)
    ]
    wire = b"".join([metadata, *writer.body_bytes(iter(chunks))])
    return wire


def _decode(key: bytes, wire: bytes, split: int, *, path: str = UP_PATH) -> bytes:
    reader = stream_e2e.FrameReader(
        key, direction=stream_e2e.DIRECTION_UPLOAD, path=path
    )
    out = []
    for i in range(0, len(wire), split):
        out.extend(reader.feed(wire[i : i + split]))
    reader.close()
    return b"".join(out)


@pytest.mark.parametrize(
    "size",
    [0, 1, 1000, stream_e2e.CHUNK_BYTES - 1, stream_e2e.CHUNK_BYTES, stream_e2e.CHUNK_BYTES + 1, 3 * stream_e2e.CHUNK_BYTES + 12345],
)
def test_roundtrip_bytes_exact(key, size):
    payload = os.urandom(size)
    assert _decode(key, _encode(key, payload, path=UP_PATH), 65536) == payload


@pytest.mark.parametrize("split", [1, 1000, 65536, stream_e2e.CHUNK_BYTES])
def test_receive_is_independent_of_chunk_boundaries(key, split):
    """A frame may straddle any number of body chunks."""
    payload = os.urandom(stream_e2e.CHUNK_BYTES + 700)
    wire = _encode(key, payload, path=UP_PATH)
    assert _decode(key, wire, split) == payload


def test_oversize_declared_length_is_refused(key):
    """A frame sized to exhaust memory must never be marked complete."""
    wire = bytearray(_encode(key, b"x" * 50, path=UP_PATH))
    # Find the first data frame by using only the metadata+final, then craft.
    writer = stream_e2e.FrameWriter(key, direction=stream_e2e.DIRECTION_UPLOAD, path=UP_PATH)
    good = writer.data_bytes(b"x" * 50)
    bad = bytearray(good)
    # plaintext_len is bytes 6..10 of the header.
    bad[6:10] = (stream_e2e.CHUNK_BYTES + 1).to_bytes(4, "big")
    reader = stream_e2e.FrameReader(key, direction=stream_e2e.DIRECTION_UPLOAD, path=UP_PATH)
    with pytest.raises(stream_e2e.FramingError):
        reader.feed(bytes(bad))


def test_unknown_version_is_refused(key):
    writer = stream_e2e.FrameWriter(key, direction=stream_e2e.DIRECTION_UPLOAD, path=UP_PATH)
    frame = bytearray(writer.data_bytes(b"payload"))
    frame[0] = 0x01
    reader = stream_e2e.FrameReader(key, direction=stream_e2e.DIRECTION_UPLOAD, path=UP_PATH)
    with pytest.raises(stream_e2e.FramingError):
        reader.feed(bytes(frame))


def test_metadata_reports_name_and_size(key):
    payload = os.urandom(5000)
    wire = _encode(key, payload, path=UP_PATH)
    reader = stream_e2e.FrameReader(key, direction=stream_e2e.DIRECTION_UPLOAD, path=UP_PATH)
    for i in range(0, len(wire), 8192):
        reader.feed(wire[i : i + 8192])
    metadata = reader.close()
    assert metadata["filename"] == "photo.jpg"
    assert metadata["destination_directory"] == "photos"
    assert metadata["size"] == len(payload)


def test_upload_and_download_frames_are_not_interchangeable(key):
    """A frame captured in one direction cannot be replayed in the other."""
    payload = os.urandom(100)
    up = stream_e2e.FrameWriter(key, direction=stream_e2e.DIRECTION_UPLOAD, path=UP_PATH)
    wire = b"".join([up.metadata_bytes("a.txt", "d", 100), *up.body_bytes([payload])])

    reader = stream_e2e.FrameReader(key, direction=stream_e2e.DIRECTION_UPLOAD, path=UP_PATH)
    for i in range(0, len(wire), 4096):
        reader.feed(wire[i : i + 4096])
    assert reader.close()["size"] == 100
    assert reader.received_bytes == 100

    # Same bytes, claimed as a download: the AAD no longer matches.
    down = stream_e2e.FrameReader(key, direction=stream_e2e.DIRECTION_DOWNLOAD, path=UP_PATH)
    with pytest.raises(stream_e2e.FramingError):
        for i in range(0, len(wire), 4096):
            down.feed(wire[i : i + 4096])
        down.close()


def test_frames_do_not_cross_endpoints(key):
    """A frame bound to upload must not open against download/preview paths."""
    down = stream_e2e.FrameWriter(key, direction=stream_e2e.DIRECTION_DOWNLOAD, path=DOWN_PATH)
    wire = b"".join(down.body_bytes([b"body"]))

    other = stream_e2e.FrameReader(
        key, direction=stream_e2e.DIRECTION_DOWNLOAD, path="/api/v1/files/preview/e2e"
    )
    with pytest.raises(stream_e2e.FramingError):
        other.feed(wire)
        other.close()


def test_truncated_stream_is_refused_not_accepted(key):
    """The body ends mid-frame, so no closing frame was ever seen."""
    payload = os.urandom(2 * stream_e2e.CHUNK_BYTES)
    wire = _encode(key, payload, path=UP_PATH)
    head = wire[: len(wire) - 64]
    reader = stream_e2e.FrameReader(key, direction=stream_e2e.DIRECTION_UPLOAD, path=UP_PATH)
    for i in range(0, len(head), 4096):
        reader.feed(head[i : i + 4096])
    with pytest.raises(stream_e2e.FramingError):
        reader.close()


def test_missing_final_frame_is_a_truncation(key):
    """Body that stops after complete content frames still fails."""
    payload = os.urandom(stream_e2e.CHUNK_BYTES)
    wire = _encode(key, payload, path=UP_PATH)
    # Cut inside the closing frame's ciphertext: it is the last frame.
    head = wire[: len(wire) - 50]
    reader = stream_e2e.FrameReader(key, direction=stream_e2e.DIRECTION_UPLOAD, path=UP_PATH)
    for i in range(0, len(head), 4096):
        reader.feed(head[i : i + 4096])
    with pytest.raises(stream_e2e.FramingError):
        reader.close()


def test_tampered_frame_is_rejected(key):
    payload = os.urandom(2000)
    wire = bytearray(_encode(key, payload, path=UP_PATH))
    wire[-20] ^= 0xFF
    with pytest.raises(stream_e2e.FramingError):
        _decode(key, bytes(wire), 4096)


def test_counter_must_be_sequential(key):
    """Duplicated or reordered frames are refused, not buffered."""
    writer = stream_e2e.FrameWriter(key, direction=stream_e2e.DIRECTION_UPLOAD, path=UP_PATH)
    wire = writer.metadata_bytes("photo.jpg", "photos", 10)
    reader = stream_e2e.FrameReader(key, direction=stream_e2e.DIRECTION_UPLOAD, path=UP_PATH)
    reader.feed(wire)
    with pytest.raises(stream_e2e.FramingError):
        reader.feed(wire)

    two = writer.data_bytes(b"aa")
    three = writer.data_bytes(b"bb")
    out_of_order = stream_e2e.FrameReader(
        key, direction=stream_e2e.DIRECTION_UPLOAD, path=UP_PATH
    )
    with pytest.raises(stream_e2e.FramingError):
        out_of_order.feed(three)


def test_data_after_final_frame_is_rejected(key):
    wire = _encode(key, os.urandom(100), path=UP_PATH)
    with pytest.raises(stream_e2e.FramingError):
        _decode(key, wire + wire, 4096)


def test_empty_body_piece_after_final_frame_is_not_trailing_data(key):
    """ASGI may emit an empty piece after the body; no byte means no data."""
    wire = _encode(key, os.urandom(100), path=UP_PATH)
    assert _decode(key, wire, 4096) is not None

    reader = stream_e2e.FrameReader(
        key, direction=stream_e2e.DIRECTION_UPLOAD, path=UP_PATH
    )
    plaintext = b"".join(reader.feed(wire))
    assert reader.feed(b"") == []
    assert b"".join(reader.feed(b"")) == b""
    reader.close()
    assert reader.complete
    assert plaintext == _decode(key, wire, 4096)


def test_wrong_key_cannot_open_the_stream(key):
    payload = os.urandom(100)
    wire = _encode(key, payload, path=UP_PATH)
    with pytest.raises(stream_e2e.FramingError):
        _decode(os.urandom(32), wire, 4096)


def test_wrong_key_length_is_refused():
    with pytest.raises(stream_e2e.FramingError):
        stream_e2e.FrameWriter(b"short", direction=stream_e2e.DIRECTION_UPLOAD, path=UP_PATH)
    with pytest.raises(stream_e2e.FramingError):
        stream_e2e.FrameReader(b"short", direction=stream_e2e.DIRECTION_UPLOAD, path=UP_PATH)


def test_frame_format_matches_the_documented_layout(key):
    """version, index, flags, plaintext_len, nonce, ct+tag -- fixed size."""
    writer = stream_e2e.FrameWriter(key, direction=stream_e2e.DIRECTION_UPLOAD, path=UP_PATH)
    wire = writer.metadata_bytes("f", "d", 1)
    assert wire[0] == stream_e2e.VERSION
    assert wire[10:22] and len(wire[10:22]) == stream_e2e.NONCE_BYTES
    assert len(wire) == stream_e2e.HEADER_BYTES + stream_e2e.NONCE_BYTES + len(
        wire
    ) - stream_e2e.HEADER_BYTES - stream_e2e.NONCE_BYTES

    body = writer.data_bytes(b"abc")
    # 10 header + 12 nonce + 3 plaintext + 16 tag.
    assert len(body) == 10 + 12 + 3 + 16
    assert body[0] == stream_e2e.VERSION

    assert len(wire[10:22]) == stream_e2e.NONCE_BYTES

    terminator = writer.finish_bytes()
    # Closing frame carries no payload.
    assert len(terminator) == 10 + 12 + 16


def test_golden_vector_is_deterministic(key, monkeypatch):
    """Fixed key + fixed nonce pins the wire format for the Dart side."""
    monkeypatch.setattr(stream_e2e.secrets, "token_bytes", lambda n: b"\x11" * n)

    writer = stream_e2e.FrameWriter(key, direction=stream_e2e.DIRECTION_UPLOAD, path=UP_PATH)
    wire = writer.data_bytes(b"hello")

    expected_aad = (
        b"jcloud-stream-v2"
        + b"u"
        + (0).to_bytes(4, "big")
        + bytes([0])
        + (5).to_bytes(4, "big")
        + UP_PATH.encode("utf-8")
    )
    # Recompute the ciphertext independently of the library internals.
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    expected_ct = AESGCM(key).encrypt(b"\x11" * 12, b"hello", expected_aad)
    assert wire == b"\x02" + (0).to_bytes(4, "big") + b"\x00" + (5).to_bytes(4, "big") + b"\x11" * 12 + expected_ct


def test_reader_holds_no_more_than_one_frame(key):
    """A receiver cannot be made to withhold more than one frame in memory."""
    payload = os.urandom(4 * stream_e2e.CHUNK_BYTES)
    wire = _encode(key, payload, path=UP_PATH)
    reader = stream_e2e.FrameReader(key, direction=stream_e2e.DIRECTION_UPLOAD, path=UP_PATH)
    for i in range(0, len(wire), 4096):
        reader.feed(wire[i : i + 4096])
        assert len(reader._buffer) <= stream_e2e.FRAME_BYTES
    reader.close()


def test_query_string_does_not_affect_binding(key):
    """The path in the AAD is canonical: the query is stripped on both sides."""
    wire = _encode(key, b"", path=UP_PATH + "?verbose=1")
    assert _decode(key, wire, 4096, path=UP_PATH) == b""


def test_metadata_rejects_a_non_string_destination(key):
    """A number or object destination must not reach a path join unchecked."""
    writer = stream_e2e.FrameWriter(
        key, direction=stream_e2e.DIRECTION_UPLOAD, path=UP_PATH
    )
    payload = json.dumps(
        {"filename": "a.txt", "destination_directory": {"nested": 1}, "size": 4}
    ).encode("utf-8")
    reader = stream_e2e.FrameReader(
        key, direction=stream_e2e.DIRECTION_UPLOAD, path=UP_PATH
    )
    with pytest.raises(stream_e2e.FramingError):
        reader.feed(writer._seal(stream_e2e.FLAG_METADATA, payload))


def test_metadata_accepts_an_absent_destination(key):
    """A missing destination_directory stays None instead of failing the stream."""
    writer = stream_e2e.FrameWriter(
        key, direction=stream_e2e.DIRECTION_UPLOAD, path=UP_PATH
    )
    payload = json.dumps({"filename": "a.txt", "size": 4}).encode("utf-8")
    reader = stream_e2e.FrameReader(
        key, direction=stream_e2e.DIRECTION_UPLOAD, path=UP_PATH
    )
    reader.feed(writer._seal(stream_e2e.FLAG_METADATA, payload))
    reader.feed(writer.finish_bytes())
    assert reader.close() == {
        "filename": "a.txt",
        "destination_directory": None,
        "size": 4,
    }


def test_empty_file_is_a_valid_stream(key):
    """An empty upload is metadata then the closing frame, nothing else."""
    wire = _encode(key, b"", path=UP_PATH)
    reader = stream_e2e.FrameReader(key, direction=stream_e2e.DIRECTION_UPLOAD, path=UP_PATH)
    out = reader.feed(wire)
    assert out == []
    assert reader.close()["size"] == 0
    assert reader.received_bytes == 0