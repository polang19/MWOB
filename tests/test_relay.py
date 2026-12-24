import asyncio
import os
import subprocess
import unittest
from unittest.mock import patch

from mwob.agent import Agent
from mwob.config import Config
from mwob.layout import Point
from mwob.platform.fake import FakeBackend
from mwob.relay import Relay
from tests.test_integration import KEY, wait_until


ROOMS = [f"{i:032x}" for i in range(64)]


class RelayConfigTests(unittest.IsolatedAsyncioTestCase):
    def test_validation(self):
        for addr, room in [("x", ROOMS[0]), ("x:0", ROOMS[0]), ("x:80", "123")]:
            with self.assertRaises(ValueError):
                Relay.parse(addr, room)
        self.assertNotIn(ROOMS[0], repr(Relay.parse("host:443", ROOMS[0])))

    async def test_external_requires_tls(self):
        with patch("asyncio.open_connection", side_effect=OSError) as connect:
            with self.assertRaises(OSError):
                await Relay.parse("relay.example:443", ROOMS[0]).connect(2, lambda _: None)
            self.assertTrue(connect.call_args.kwargs["ssl"].check_hostname)


@unittest.skipUnless(os.getenv("MWOB_RELAY_BIN"), "set MWOB_RELAY_BIN to Linux executable")
class RelayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.proc = subprocess.Popen(
            [os.environ["MWOB_RELAY_BIN"], "0", "3"],
            stdout=subprocess.PIPE, text=True,
            env=dict(os.environ, MWOB_ROOMS=",".join(ROOMS)))
        self.addCleanup(self.stop)
        self.addr = self.proc.stdout.readline().strip().split()[-1]
        self.relay = Relay.parse(self.addr, ROOMS[0])

    def stop(self):
        self.proc.terminate()
        try:
            self.assertEqual(self.proc.wait(3), 0)
        finally:
            if self.proc.poll() is None:
                self.proc.kill()
                self.proc.wait()
            self.proc.stdout.close()

    async def agent(self, name):
        a = Agent(Config(machine_id=name, key=KEY, relay=self.relay, clipboard=False),
                  FakeBackend(1600, 900, name=name))
        self.addAsyncCleanup(a.aclose)
        await a.start()
        self.assertIsNone(a._server)
        return a

    async def test_input_rtt_and_rejoin(self):
        self.assertEqual(await self.relay.room_status(), "idle")
        a = await self.agent("a")
        for _ in range(100):
            if await self.relay.room_status() == "waiting":
                break
            await asyncio.sleep(0.01)
        self.assertEqual(await self.relay.room_status(), "waiting")
        b = await self.agent("b")
        self.assertTrue(await wait_until(lambda: "b" in a._links and "a" in b._links))
        self.assertEqual(await self.relay.room_status(), "paired")
        result = await a.measure_rtt("b", count=8)
        self.assertEqual(result["lost"], 0)
        self.assertIsNotNone(result["p95"])
        a.backend.cursor_pos = Point(1595, 450)
        self.assertTrue(a.controller.on_mouse_move(20, 0))
        self.assertTrue(await wait_until(lambda: b.executor.active))
        a.controller.on_mouse_move(100, 120)
        self.assertTrue(await wait_until(lambda: b.backend.cursor() == Point(100, 570)))
        await b.aclose()
        self.assertTrue(await wait_until(lambda: not a._links))
        b2 = await self.agent("b")
        self.assertTrue(await wait_until(lambda: "b" in a._links and "a" in b2._links, 6))
        self.assertEqual((await a.measure_rtt("b", count=3))["lost"], 0)

    async def test_cancel_waiter_and_reuse_room(self):
        waiter = asyncio.create_task(self.relay.connect(3, lambda _: None))
        try:
            for _ in range(100):
                if await self.relay.room_status() == "waiting":
                    break
                await asyncio.sleep(0.01)
            self.assertEqual(await self.relay.room_status(), "waiting")
        finally:
            waiter.cancel()
            await asyncio.gather(waiter, return_exceptions=True)
        for _ in range(100):
            if await self.relay.room_status() == "idle":
                break
            await asyncio.sleep(0.01)
        self.assertEqual(await self.relay.room_status(), "idle")

    async def test_reject_unknown_and_busy(self):
        with self.assertRaises(ConnectionError):
            await Relay.parse(self.addr, "f"*32).connect(2, lambda _: None)
        pair = await asyncio.gather(*(self.relay.connect(2, lambda _: None) for _ in range(2)))
        try:
            with self.assertRaises(ConnectionError):
                await self.relay.connect(2, lambda _: None)
        finally:
            for _, writer, _ in pair:
                writer.close()
                await writer.wait_closed()

    async def test_rpc_legacy_interop(self):
        from mwob.rpc import Channel
        legacy = self.relay
        a = await self.agent("a")
        self.relay = Relay.parse(self.addr, ROOMS[0], rpc=True)
        b = await self.agent("b")
        self.assertTrue(await wait_until(lambda: "b" in a._links and "a" in b._links))
        self.assertEqual((await b.measure_rtt("a", count=4))["lost"], 0)
        self.assertEqual(await legacy.room_status(), "paired")
        async with Channel(self.relay) as channel:
            results = await asyncio.gather(*(op() for op in [channel.status, channel.ping]*16))
            self.assertEqual(results[::2], ["paired"]*16)
            self.assertTrue(all(t > 0 for t in results[1::2]))
            self.assertFalse(channel.pending)
        with self.assertRaisesRegex(ConnectionError, "busy"):
            await self.relay.connect(2, lambda _: None)

    async def test_rpc_input_and_reconnect(self):
        self.relay = Relay.parse(self.addr, ROOMS[0], rpc=True)
        await self.test_input_rtt_and_rejoin()

    async def test_rpc_framing(self):
        from mwob.rpc import encode, receive, Response
        reader, writer = await self.relay._open(2)
        self.addCleanup(writer.close)
        data = encode(self.relay.room, 777, "status")
        for part in (data[:2], data[2:5], data[5:]):
            writer.write(part)
            await writer.drain()
            await asyncio.sleep(0.01)
        response = await asyncio.wait_for(receive(reader), 2)
        self.assertEqual((response.id, response.result), (777, Response.IDLE))
        writer.write(b"MR04" + bytes([2, 1]))
        self.assertEqual(await asyncio.wait_for(reader.read(1), 2), b"")
        with self.assertRaisesRegex(ConnectionError, "rejected"):
            await Relay.parse(self.addr, "f"*32, rpc=True).room_status()

    async def test_fragmented_status_and_expired_registration(self):
        reader, writer = await asyncio.open_connection(self.relay.host, self.relay.port)
        self.addCleanup(writer.close)
        writer.write(b"MS")
        await writer.drain()
        self.assertEqual(await self.relay.room_status(), "idle")
        writer.write(b"01" + ROOMS[0].encode())
        self.assertEqual(await asyncio.wait_for(reader.readexactly(1), 2), b"I")
        slow, partial = await asyncio.open_connection(self.relay.host, self.relay.port)
        self.addCleanup(partial.close)
        partial.write(b"MW0")
        self.assertEqual(await asyncio.wait_for(slow.read(1), 7), b"")
        self.assertEqual(await self.relay.room_status(), "idle")

    async def test_reuse_after_pair_handoff(self):
        for _ in range(25):
            pair = await asyncio.gather(*(self.relay.connect(3, lambda _: None)
                                          for _ in range(2)))
            (a, x, _), (b, y, _) = pair
            try:
                x.write(b"ready")
                self.assertEqual(await asyncio.wait_for(b.readexactly(5), 2), b"ready")
                self.assertEqual(await self.relay.room_status(), "paired")
            finally:
                x.close()
                y.close()
                await asyncio.gather(x.wait_closed(), y.wait_closed())
            for _ in range(100):
                if await self.relay.room_status() == "idle":
                    break
                await asyncio.sleep(0.01)
            else:
                self.fail("room remained occupied")

    async def test_half_close_drains_and_allows_response(self):
        pair = await asyncio.gather(*(self.relay.connect(3, lambda _: None) for _ in range(2)))
        (a, x, _), (b, y, _) = pair
        try:
            payload = bytes(range(256)) * 256
            x.write(payload)
            x.write_eof()
            self.assertEqual(await asyncio.wait_for(b.read(), 3), payload)
            y.write(payload[::-1])
            y.write_eof()
            self.assertEqual(await asyncio.wait_for(a.read(), 3), payload[::-1])
        finally:
            x.close()
            y.close()
            await asyncio.gather(x.wait_closed(), y.wait_closed())

    async def test_slow_reader_preserves_order_and_reverse_traffic(self):
        pair = await asyncio.gather(*(self.relay.connect(3, lambda _: None) for _ in range(2)))
        (a, x, _), (b, y, _) = pair

        async def flood():
            for i in range(256):
                x.write(i.to_bytes(4, "big") + bytes([i]) * 65532)
                await x.drain()
            x.write_eof()

        sender = asyncio.create_task(flood())
        try:
            await asyncio.sleep(0.15)
            y.write(b"reverse")
            self.assertEqual(await asyncio.wait_for(a.readexactly(7), 3), b"reverse")
            for i in range(256):
                block = await asyncio.wait_for(b.readexactly(65536), 3)
                self.assertEqual(block, i.to_bytes(4, "big") + bytes([i]) * 65532)
            await asyncio.wait_for(sender, 3)
            self.assertEqual(await asyncio.wait_for(b.read(1), 3), b"")
        finally:
            sender.cancel()
            await asyncio.gather(sender, return_exceptions=True)
            x.close()
            y.close()
            await asyncio.gather(x.wait_closed(), y.wait_closed(), return_exceptions=True)

    async def test_concurrent_rooms(self):
        async def exercise(room):
            relay = Relay.parse(self.addr, room)
            pair = await asyncio.gather(*(relay.connect(5, lambda _: None) for _ in range(2)))
            (a, x, u), (b, y, v) = pair
            try:
                self.assertNotEqual(u, v)
                payload = room.encode() * 8192
                x.write(payload)
                y.write(payload[::-1])
                self.assertEqual(await a.readexactly(len(payload)), payload[::-1])
                self.assertEqual(await b.readexactly(len(payload)), payload)
            finally:
                x.close()
                y.close()
                await asyncio.gather(x.wait_closed(), y.wait_closed())

        await asyncio.wait_for(asyncio.gather(*(exercise(room) for room in ROOMS)), 20)
