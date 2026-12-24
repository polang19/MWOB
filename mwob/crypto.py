"""Pre-shared-key authentication and a small authenticated cipher.

This mirrors the trust model of Mouse Without Borders: every machine in the
group shares one *security key*, that key is never sent on the wire, and all
traffic after the handshake is encrypted and integrity protected.

The construction is deliberately simple (and documented in docs/PROTOCOL.md):

    PSK        = SHA-256("mwob-psk:" + security_key)
    handshake  = mutual HMAC proofs over a client nonce + a server nonce
    master     = HMAC-SHA256(PSK, "mwob-session" || nonce_c || nonce_s)
    k_c2s/k_s2c= HMAC-SHA256(master, "c2s" / "s2c")

    frame      =      u32 len | u32 seq | ciphertext | tag[16]
    keystream  =      SHAKE-128( k_enc || u32be(seq) )
    ciphertext =      plaintext XOR keystream          (encrypt-then-MAC)
    tag        = HMAC-SHA256( k_mac, "mwob1" || u32be(seq) || ciphertext )[:16]

`seq` is a per-direction, strictly increasing counter, which makes replays and
reordered/duplicated frames fail the check instead of being executed twice.

NOTE: this is a hand-rolled protocol intended for a LAN replica / study
project.  It is *not* audited.  For anything that matters use Noise or TLS.
"""

from __future__ import annotations

import hashlib
import hmac

TAG_SIZE = 16
_CTX = b"mwob-v1"


def hmac_sha256(key: bytes, msg: bytes) -> bytes:
    return hmac.new(key, msg, hashlib.sha256).digest()


def psk_from_security_key(security_key: str) -> bytes:
    """Turn the human readable security key into a 32 byte PSK."""
    return hashlib.sha256(b"mwob-psk:" + security_key.encode("utf-8")).digest()


def key_fingerprint(psk: bytes) -> str:
    """Short, non-reversible id of a key, for display in the UI/log."""
    return hashlib.sha256(b"mwob-fp" + psk).hexdigest()[:12]


def client_proof(psk: bytes, nonce_c: bytes, nonce_s: bytes) -> bytes:
    return hmac_sha256(psk, _CTX + b"client-auth" + nonce_c + nonce_s)


def server_proof(psk: bytes, nonce_c: bytes, nonce_s: bytes) -> bytes:
    return hmac_sha256(psk, _CTX + b"server-auth" + nonce_c + nonce_s)


def derive_session_keys(
    psk: bytes, nonce_c: bytes, nonce_s: bytes, *, is_client: bool
) -> tuple[bytes, bytes]:
    """Return (send_key, recv_key) for this side of the connection."""
    master = hmac_sha256(psk, _CTX + b"session" + nonce_c + nonce_s)
    c2s = hmac_sha256(master, b"c2s")
    s2c = hmac_sha256(master, b"s2c")
    return (c2s, s2c) if is_client else (s2c, c2s)


def split_key(key: bytes) -> tuple[bytes, bytes]:
    """Domain-separate one direction key into (encryption key, MAC key)."""
    return hmac_sha256(key, b"enc"), hmac_sha256(key, b"mac")


def keystream(key: bytes, seq: int, length: int) -> bytes:
    """Counter-mode keystream from SHAKE-128 (C speed, no extra deps)."""
    if length <= 0:
        return b""
    return hashlib.shake_128(key + seq.to_bytes(4, "big")).digest(length)


def xor_bytes(data: bytes, stream: bytes) -> bytes:
    n = len(data)
    return (int.from_bytes(data, "big") ^ int.from_bytes(stream[:n], "big")).to_bytes(n, "big")
