"""Wire format and message schema.

Handshake frames (clear text, before the key is proven)::

    frame := u32 length | utf-8 JSON
    hello      C -> S  {t, v, id, name, nonce, layout}
    hello_ack  S -> C  {t, v, id, name, nonce, layout}
    auth       C -> S  {t, proof}
    auth_ok    S -> C  {t, proof}          (or auth_fail)

After that every frame is sealed (see crypto.py)::

    frame := u32 ct_len | u32 seq | ciphertext | tag[16]

Bodies stay JSON: mouse moves are ~40 bytes and a LAN link carries thousands
per second without breaking a sweat.  Keeping them human readable is worth
far more than the few saved bytes while studying/debugging the protocol.
"""

from __future__ import annotations

import json
import hmac
import struct

from .crypto import TAG_SIZE, hmac_sha256, keystream, split_key, xor_bytes

PROTO_VERSION = 1
MAX_FRAME = 4 * 1024 * 1024
_HEADER = struct.Struct(">II")  # ciphertext length, sequence number
_TAG_CTX = b"mwob1"


class ProtocolError(Exception):
    """Malformed frame, bad MAC, replay, version mismatch, ..."""


def encode_json(obj: dict) -> bytes:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def decode_json(body: bytes) -> dict:
    try:
        obj = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProtocolError(f"bad json body: {exc}") from exc
    if not isinstance(obj, dict):
        raise ProtocolError("message body is not an object")
    return obj


class PlainEncoder:
    """Handshake framing: length prefixed JSON, no crypto."""

    def encode(self, obj: dict) -> bytes:
        body = encode_json(obj)
        if len(body) > MAX_FRAME:
            raise ProtocolError("frame too large")
        return struct.pack(">I", len(body)) + body


class PlainDecoder:
    def __init__(self) -> None:
        self._buf = bytearray()

    def feed(self, data: bytes) -> list[dict]:
        self._buf += data
        out: list[dict] = []
        while len(self._buf) >= 4:
            (n,) = struct.unpack_from(">I", self._buf, 0)
            if n > MAX_FRAME:
                raise ProtocolError(f"frame too large ({n})")
            if len(self._buf) < 4 + n:
                break
            body = bytes(self._buf[4:4 + n])
            del self._buf[:4 + n]
            out.append(decode_json(body))
        return out


class SecureEncoder:
    """Seals outgoing messages; owns the send-side sequence counter."""

    def __init__(self, send_key: bytes) -> None:
        self._enc, self._mac = split_key(send_key)
        self._seq = 0

    @property
    def seq(self) -> int:
        return self._seq

    def encode(self, obj: dict) -> bytes:
        body = encode_json(obj)
        if len(body) > MAX_FRAME:
            raise ProtocolError("frame too large")
        seq = self._seq
        self._seq = (seq + 1) & 0xFFFFFFFF
        ct = xor_bytes(body, keystream(self._enc, seq, len(body)))
        tag = hmac_sha256(self._mac, _TAG_CTX + seq.to_bytes(4, "big") + ct)[:TAG_SIZE]
        return _HEADER.pack(len(ct), seq) + ct + tag


class SecureDecoder:
    """Opens incoming messages and enforces a strict, monotonically
    increasing sequence number (replay / reorder protection)."""

    def __init__(self, recv_key: bytes) -> None:
        self._enc, self._mac = split_key(recv_key)
        self._expected = 0
        self._buf = bytearray()

    @property
    def expected_seq(self) -> int:
        return self._expected

    def decode_frame(self, seq: int, ct: bytes, tag: bytes) -> dict:
        if seq != self._expected:
            raise ProtocolError(
                f"sequence mismatch: got {seq}, expected {self._expected} (replay or desync)"
            )
        expect = hmac_sha256(self._mac, _TAG_CTX + seq.to_bytes(4, "big") + ct)[:TAG_SIZE]
        if not hmac.compare_digest(tag, expect):
            raise ProtocolError("bad authentication tag")
        body = xor_bytes(ct, keystream(self._enc, seq, len(ct)))
        obj = decode_json(body)
        self._expected = (seq + 1) & 0xFFFFFFFF
        return obj

    def feed(self, data: bytes) -> list[dict]:
        self._buf += data
        out: list[dict] = []
        while len(self._buf) >= 8:
            n, seq = _HEADER.unpack_from(self._buf, 0)
            if n > MAX_FRAME:
                raise ProtocolError(f"frame too large ({n})")
            if len(self._buf) < 8 + n + TAG_SIZE:
                break
            ct = bytes(self._buf[8:8 + n])
            tag = bytes(self._buf[8 + n:8 + n + TAG_SIZE])
            del self._buf[:8 + n + TAG_SIZE]
            out.append(self.decode_frame(seq, ct, tag))
        return out


# --------------------------------------------------------------------------- #
# message helpers (thin constructors so call sites read well)
# --------------------------------------------------------------------------- #
def hello(machine: dict, nonce: bytes) -> dict:
    return {"t": "hello", "v": PROTO_VERSION, "nonce": nonce.hex(), **machine}


def hello_ack(machine: dict, nonce: bytes) -> dict:
    return {"t": "hello_ack", "v": PROTO_VERSION, "nonce": nonce.hex(), **machine}


def enter(x: int, y: int) -> dict:
    return {"t": "enter", "x": int(x), "y": int(y)}


def move(x: int, y: int) -> dict:
    return {"t": "move", "x": int(x), "y": int(y)}


def button(name: str, down: bool) -> dict:
    return {"t": "button", "b": name, "down": bool(down)}


def wheel(delta: int, horizontal: bool = False) -> dict:
    return {"t": "wheel", "d": int(delta), "h": bool(horizontal)}


def key(vk: int, scan: int, down: bool, extended: bool) -> dict:
    return {"t": "key", "vk": int(vk), "scan": int(scan), "down": bool(down), "ext": bool(extended)}


def leave(reason: str = "edge") -> dict:
    return {"t": "leave", "why": reason}


def cursor(x: int, y: int, clamped: bool = False) -> dict:
    return {"t": "cursor", "x": int(x), "y": int(y), "clamped": bool(clamped)}


def clip(kind: str, data: str) -> dict:
    return {"t": "clip", "k": kind, "d": data}


def ping(seq: int) -> dict:
    return {"t": "ping", "n": int(seq)}


def pong(seq: int) -> dict:
    return {"t": "pong", "n": int(seq)}
