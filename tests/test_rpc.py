"""RPC correlation and cleanup under delayed or interrupted replies."""
import asyncio
import struct
import unittest
from unittest.mock import AsyncMock, Mock

from mwob.rpc import Channel, Response


class ChannelTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.reader = asyncio.StreamReader()
        writer = Mock()
        writer.is_closing.return_value = False
        writer.drain = AsyncMock()
        writer.wait_closed = AsyncMock()
        relay = Mock(room="1"*32)
        relay._open = AsyncMock(return_value=(self.reader, writer))
        self.channel = Channel(relay, 1)
        await self.channel.__aenter__()
        self.addAsyncCleanup(self.channel.__aexit__, None, None, None)

    def reply(self, ident, result):
        payload = Response(id=ident, result=result).SerializeToString()
        self.reader.feed_data(struct.pack("!4sH", b"MR04", len(payload)) + payload)

    async def test_out_of_order(self):
        status = asyncio.create_task(self.channel.status())
        ping = asyncio.create_task(self.channel.ping())
        await asyncio.sleep(0)
        self.reply(2, Response.PONG)
        self.reply(1, Response.WAITING)
        self.assertEqual(await status, "waiting")
        self.assertGreaterEqual(await ping, 0)
        self.assertFalse(self.channel.pending)

    async def test_timeout_late_reply_and_cancel(self):
        self.channel.timeout = 0.02
        with self.assertRaises(asyncio.TimeoutError):
            await self.channel.status()
        self.channel.timeout = 1
        task = asyncio.create_task(self.channel.ping())
        await asyncio.sleep(0)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(self.channel.pending)
        self.reply(1, Response.IDLE)
        self.reply(2, Response.PONG)
        task = asyncio.create_task(self.channel.status())
        await asyncio.sleep(0)
        self.reply(3, Response.PAIRED)
        self.assertEqual(await task, "paired")

    async def test_disconnect_wakes_all(self):
        tasks = [asyncio.create_task(self.channel.status()) for _ in range(3)]
        await asyncio.sleep(0)
        self.reader.feed_eof()
        results = await asyncio.gather(*tasks, return_exceptions=True)
        self.assertTrue(all(isinstance(r, ConnectionError) for r in results))
        self.assertFalse(self.channel.pending)
