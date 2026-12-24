"""Frame format, sealing and replay protection."""

import struct
import unittest

from mwob import protocol
from mwob.crypto import client_proof, derive_session_keys, psk_from_security_key

KEY = psk_from_security_key("demo-key")
KEY2 = psk_from_security_key("other-key")


class PlainCodecTests(unittest.TestCase):
    def test_roundtrip(self):
        enc = protocol.PlainEncoder()
        dec = protocol.PlainDecoder()
        blob = enc.encode({"t": "hello", "v": 1, "name": "办公-PC"})
        self.assertEqual(dec.feed(blob), [{"t": "hello", "v": 1, "name": "办公-PC"}])

    def test_partial_feed(self):
        enc = protocol.PlainEncoder()
        dec = protocol.PlainDecoder()
        blob = enc.encode({"t": "x", "v": 1})
        out = []
        for i in range(len(blob)):
            out += dec.feed(blob[i:i + 1])
        self.assertEqual(out, [{"t": "x", "v": 1}])

    def test_oversize_rejected(self):
        dec = protocol.PlainDecoder()
        with self.assertRaises(protocol.ProtocolError):
            dec.feed(struct.pack(">I", protocol.MAX_FRAME + 1))


class SecureCodecTests(unittest.TestCase):
    def make_pair(self):
        enc = protocol.SecureEncoder(KEY)
        dec = protocol.SecureDecoder(KEY)
        return enc, dec

    def test_roundtrip_many(self):
        enc, dec = self.make_pair()
        msgs = [{"t": "move", "x": i, "y": -i} for i in range(200)]
        blob = b"".join(enc.encode(m) for m in msgs)
        self.assertEqual(dec.feed(blob), msgs)

    def test_up_to_4k_body(self):
        enc, dec = self.make_pair()
        msg = {"t": "clip", "k": "text", "d": "x" * 4000}
        self.assertEqual(dec.feed(enc.encode(msg)), [msg])

    def test_tag_detects_tampering(self):
        enc, dec = self.make_pair()
        blob = bytearray(enc.encode({"t": "move", "x": 1, "y": 2}))
        blob[10] ^= 0xFF
        with self.assertRaises(protocol.ProtocolError):
            dec.feed(bytes(blob))

    def test_replay_rejected(self):
        enc, dec = self.make_pair()
        frame = enc.encode({"t": "button", "b": "left", "down": True})
        self.assertEqual(len(dec.feed(frame)), 1)
        with self.assertRaises(protocol.ProtocolError) as ctx:
            dec.feed(frame)
        self.assertIn("sequence", str(ctx.exception))

    def test_wrong_key_rejected(self):
        enc = protocol.SecureEncoder(KEY)
        dec = protocol.SecureDecoder(KEY2)
        with self.assertRaises(protocol.ProtocolError):
            dec.feed(enc.encode({"t": "x"}))

    def test_split_buffer(self):
        enc, dec = self.make_pair()
        blob = enc.encode({"t": "move", "x": 10, "y": 20}) + enc.encode({"t": "move", "x": 11, "y": 21})
        self.assertEqual(dec.feed(blob[:9]), [])
        out = dec.feed(blob[9:])
        self.assertEqual(len(out), 2)
        self.assertEqual(out[1]["x"], 11)

    def test_frames_are_byte_wise_encrypted(self):
        enc, dec = self.make_pair()
        plain = b'{"t":"move","x":123,"y":456}'
        a = enc.encode({"t": "move", "x": 123, "y": 456})
        b = enc.encode({"t": "move", "x": 123, "y": 456})
        self.assertNotIn(b'"x":123', a)
        self.assertNotEqual(a[8:-16], b[8:-16])  # different nonce per frame
        self.assertNotIn(plain, a + b)


class HandshakeTests(unittest.TestCase):
    def test_proofs_differ(self):
        nc, ns = b"c" * 16, b"s" * 16
        self.assertNotEqual(client_proof(KEY, nc, ns), client_proof(KEY, ns, nc))
        self.assertNotEqual(client_proof(KEY, nc, ns), client_proof(KEY2, nc, ns))

    def test_session_keys_are_complementary(self):
        nc, ns = b"1" * 16, b"2" * 16
        c_send, c_recv = derive_session_keys(KEY, nc, ns, is_client=True)
        s_send, s_recv = derive_session_keys(KEY, nc, ns, is_client=False)
        self.assertEqual(c_send, s_recv)
        self.assertEqual(c_recv, s_send)
        self.assertNotEqual(c_send, c_recv)

    def test_directional_channel(self):
        nc, ns = b"a" * 16, b"b" * 16
        c_send, c_recv = derive_session_keys(KEY, nc, ns, is_client=True)
        s_send, s_recv = derive_session_keys(KEY, nc, ns, is_client=False)
        c2s = protocol.SecureEncoder(c_send)
        s2c_dec = protocol.SecureDecoder(s_recv)
        self.assertEqual(s2c_dec.feed(c2s.encode({"t": "move", "x": 7})), [{"t": "move", "x": 7}])


if __name__ == "__main__":
    unittest.main()
