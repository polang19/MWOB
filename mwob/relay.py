"""Pair two outbound streams without disclosing the MWOB key to the relay."""
from __future__ import annotations

import asyncio
import re
import ssl
from dataclasses import dataclass, field


@dataclass(frozen=True)
class Relay:
    host: str
    port: int
    room: str = field(repr=False)
    rpc: bool = False

    @classmethod
    def parse(cls, address: str, room: str, rpc: bool = False) -> Relay:
        host, _, port = address.strip().rpartition(":")
        if host.startswith("[") and host.endswith("]"):
            host = host[1:-1]
        if (not re.fullmatch(r"[a-zA-Z0-9_.:-]+", host)
                or not port.isdecimal() or not 1 <= int(port) <= 65535):
            raise ValueError("中继地址应为 host:port")
        if not re.fullmatch("[0-9a-f]{32}", room):
            raise ValueError("房间码应为 32 位小写十六进制字符")
        if rpc:
            try:
                from . import rpc as _rpc
            except ImportError as exc:
                raise ValueError("R4 requires Python protobuf >= 3.20") from exc
        return cls(host, int(port), room, rpc)

    async def _open(self, timeout: float):
        # The daemon binds only this literal loopback address. All other
        # destinations require a trusted TLS certificate for the given host.
        ctx = None if self.host == "127.0.0.1" else await asyncio.to_thread(
            ssl.create_default_context)
        return await asyncio.wait_for(
            asyncio.open_connection(self.host, self.port, ssl=ctx), timeout)

    async def room_status(self, timeout: float = 5.0) -> str:
        """Read-only control RPC. The probe never occupies a peer slot."""
        if self.rpc:
            from .rpc import Channel
            async with Channel(self, timeout) as channel:
                return await channel.status()
        reader, writer = await self._open(timeout)
        try:
            writer.write(b"MS01" + self.room.encode("ascii"))
            await asyncio.wait_for(writer.drain(), timeout)
            code = await asyncio.wait_for(reader.readexactly(1), timeout)
            states = {b"I": "idle", b"W": "waiting", b"A": "paired"}
            if code not in states:
                raise ConnectionError("room rejected")
            return states[code]
        finally:
            writer.close()

    async def connect(self, timeout: float, status):
        if self.rpc:
            from .rpc import join
            return await join(self, timeout, status)
        reader, writer = await self._open(timeout)
        try:
            writer.write(b"MW01" + self.room.encode("ascii"))
            await asyncio.wait_for(writer.drain(), timeout)
            status("中继已连接，等待另一台机器配对")
            role = await asyncio.wait_for(reader.readexactly(1), 65)
            if role not in (b"0", b"1"):
                raise ConnectionError("中继拒绝配对，请检查房间码或已有会话")
            return reader, writer, role == b"1"
        except BaseException:
            writer.close()
            raise
