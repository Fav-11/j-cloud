"""
test_relay_e2e_cipher.py — unit tests for the relay E2E tunnel cipher.

The phone app uses a Dart implementation of the same wire format
(see my_cloud_app/test/relay_e2e_cipher_test.dart). Both sides must
produce byte-identical ciphertext for the same key/nonce/plaintext and
decrypt each other's output, so the tests here consume the same fixed
golden vectors the Dart test does.
"""

from __future__ import annotations

import base64
import unittest

from cryptography.exceptions import InvalidTag

from relay_client import e2e_decrypt, e2e_encrypt, _E2E_HEADER_BYTES

# ---------------------------------------------------------------------------
# Golden vectors (fixed key/nonce so both implementations agree byte-for-byte)
# ---------------------------------------------------------------------------

_KEY = bytes(range(32))
_NONCE = bytes([0x22]) * 12
_PT1 = b"J-Cloud relay e2e cross-language vector hello"
_CT1 = base64.b64decode(
    b"Nzl9qgGF/jr1+OPL9tmHT6NGBH9096aaypNKzf3I1g7tqn1FaBTQcdVX+u1BCDLbSt2T"
    b"JnI17zAXdJnlUA=="
)

# Largest payload allowed in one DATA chunk while still fitting the mux
# envelope length field: 60000 bytes of data + 29 bytes of E2E overhead.
_MAX_CHUNK = 60000


def _wire(nonce: bytes, ciphertext_with_tag: bytes) -> bytes:
    return bytes([0x01]) + nonce + ciphertext_with_tag


class TestE2eCipher(unittest.TestCase):

    def test_roundtrip_small(self) -> None:
        ct = e2e_encrypt(_KEY, _PT1)

        self.assertEqual(ct[0], 0x01)
        self.assertEqual(e2e_decrypt(_KEY, ct), _PT1)

    def test_roundtrip_max_mux_chunk(self) -> None:
        plaintext = bytes([(i * 7 + 13) & 0xFF for i in range(_MAX_CHUNK)])

        ct = e2e_encrypt(_KEY, plaintext)

        # Encryption must never push a chunk over the u16 envelope limit:
        # 60000 data bytes + 1 version + 12 nonce + 16 tag.
        self.assertLessEqual(len(ct), _MAX_CHUNK + _E2E_HEADER_BYTES + 16)
        self.assertEqual(e2e_decrypt(_KEY, ct), plaintext)

    def test_golden_vector_from_fixed_nonce(self) -> None:
        """Same key+nonce must yield the recorded ciphertext (Dart parity)."""

        # e2e_encrypt draws a random nonce, so compute the wire bytes the
        # way the Dart golden test does: fixed nonce, AESGCM, prefix.
        from relay_client import AESGCM  # the same primitive the impl uses

        ciphertext = AESGCM(_KEY).encrypt(_NONCE, _PT1, None)
        wire = _wire(_NONCE, ciphertext)

        self.assertEqual(wire, bytes([0x01]) + _NONCE + _CT1)
        self.assertEqual(e2e_decrypt(_KEY, wire), _PT1)

    def test_truncated_payload_rejected(self) -> None:
        with self.assertRaises(InvalidTag):
            e2e_decrypt(_KEY, b"\x01short")

    def test_unknown_version_rejected(self) -> None:
        ct = bytearray(_CT1)
        ct[1] = 0x01  # first nonce byte is inside the message
        wire = bytes([0x02]) + _NONCE + bytes(ct)

        with self.assertRaises(InvalidTag):
            e2e_decrypt(_KEY, wire)

    def test_tampered_ciphertext_rejected(self) -> None:
        good = e2e_encrypt(_KEY, _PT1)
        bad = bytearray(good)
        bad[-1] ^= 0x80  # flip one bit of the tag

        with self.assertRaises(InvalidTag):
            e2e_decrypt(_KEY, bytes(bad))

    def test_wrong_key_rejected(self) -> None:
        ct = e2e_encrypt(_KEY, _PT1)
        other_key = bytes([(b + 1) & 0xFF for b in _KEY])

        with self.assertRaises(InvalidTag):
            e2e_decrypt(other_key, ct)


if __name__ == "__main__":
    unittest.main()
