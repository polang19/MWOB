"""R4 control channel. Only join() upgrades a dedicated TCP stream to Link."""
from __future__ import annotations

import asyncio
import contextlib
import itertools
import struct

from google.protobuf.message import DecodeError
from .mwob_rpc_pb2 import Request, Response

_HEADER = struct.Struct("!4sH")
_LIMIT = 512
_STATES = {Response.IDLE: "idle", Response.WAITING: "waiting", Response.PAIRED: "paired"}


def encode(room, ident, method):
    request = Request(id=ident, room=room.encode("ascii"))
    getattr(request, method).SetInParent()
    body = request.SerializeToString()
    return _HEADER.pack(b"MR04", len(body)) + body


async def receive(reader):
    tag, size = _HEADER.unpack(await reader.readexactly(_HEADER.size))
    if tag != b"MR04" or not 0 < size <= _LIMIT:
        raise ConnectionError("invalid RPC header")
    try:
        reply = Response.FromString(await reader.readexactly(size))
    except DecodeError as exc:
        raise ConnectionError("invalid RPC response") from exc
    if not reply.id:
        raise ConnectionError("missing RPC id")
    return reply


def check(result):
    errors = {Response.DENIED: "room rejected", Response.BUSY: "room busy",
              Response.UNKNOWN_METHOD: "unsupported RPC method"}
    if result in errors:
        raise ConnectionError(errors[result])
    return result


class Channel:
    """Multiple concurrent callers share a single reader and bounded pending map."""

    def __init__(self, relay, timeout=5.0):
        self.relay = relay
        self.timeout = timeout
        self.pending = {}
        self.ids = itertools.count(1)
        self.task = None

    async def __aenter__(self):
        self.reader, self.writer = await self.relay._open(self.timeout)
        self.task = asyncio.create_task(self._read(), name="mwob-rpc")
        return self

    async def __aexit__(self, *args):
        self.task.cancel()
        self.writer.close()
        await asyncio.gather(self.task, return_exceptions=True)
        with contextlib.suppress(OSError, asyncio.TimeoutError):
            await asyncio.wait_for(self.writer.wait_closed(), 1)

    async def _read(self):
        reason = "RPC channel closed"
        try:
            while True:
                response = await receive(self.reader)
                future = self.pending.get(response.id)
                if future is not None and not future.done():
                    future.set_result(response.result)
        except (EOFError, OSError) as exc:
            reason = str(exc) or reason
        finally:
            self.writer.close()
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(ConnectionError(reason))

    async def _call(self, method):
        if not self.task or self.task.done() or self.writer.is_closing():
            raise ConnectionError("RPC channel closed")
        if len(self.pending) >= 64:
            raise ConnectionError("RPC channel full")
        ident = next(self.ids)
        future = asyncio.get_running_loop().create_future()
        self.pending[ident] = future

        async def exchange():
            self.writer.write(encode(self.relay.room, ident, method))
            await self.writer.drain()
            return check(await future)

        try:
            return await asyncio.wait_for(exchange(), self.timeout)
        finally:
            self.pending.pop(ident, None)
            if not future.done():
                future.cancel()
            elif not future.cancelled():
                future.exception()

    async def ping(self):
        start = asyncio.get_running_loop().time()
        if await self._call("ping") != Response.PONG:
            raise ConnectionError("invalid ping result")
        return (asyncio.get_running_loop().time() - start) * 1000

    async def status(self):
        result = await self._call("status")
        if result not in _STATES:
            raise ConnectionError("invalid status result")
        return _STATES[result]


async def join(relay, timeout, status):
    reader, writer = await relay._open(timeout)
    try:
        writer.write(encode(relay.room, 1, "join"))
        await asyncio.wait_for(writer.drain(), timeout)
        status("R4 中继已连接，等待另一台机器配对")
        response = await asyncio.wait_for(receive(reader), 65)
        if response.id != 1 or check(response.result) not in (Response.RESPONDER, Response.INITIATOR):
            raise ConnectionError("invalid join response")
        return reader, writer, response.result == Response.INITIATOR
    except BaseException:
        writer.close()
        raise
