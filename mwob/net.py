"""Transport: authenticated TCP sessions plus optional LAN discovery.

One TCP connection per peer, symmetric: either side may send ``enter`` and
start driving the other, so there is no fixed "server" role after startup.
The listening side is just whichever machine accepted the socket.

Handshake (5 lines on the wire, ~1 RTT)::

    C: hello      {v, id, name, nonce, layout}
    S: hello_ack  {v, id, name, nonce, layout}
    C: auth       {proof = HMAC(psk, "client"||nc||ns)}
    S: auth_ok    {proof = HMAC(psk, "server"||ns||nc)}   (or auth_fail)
    => both sides switch to the sealed codec

After that, every frame is encrypted and MAC'd (see crypto.py).
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import socket
import struct
import threading
from dataclasses import dataclass
from typing import Awaitable, Callable

from . import protocol
from .crypto import (
    client_proof,
    derive_session_keys,
    key_fingerprint,
    server_proof,
)
from .layout import MachineLayout
from .outbox import MoveThrottle, Outbox

log = logging.getLogger("mwob.net")


def tune_socket(writer: asyncio.StreamWriter) -> None:
    """Make a dead peer visible in seconds instead of two hours.

    * TCP_NODELAY: Nagle would add up to ~40ms to every small mouse packet.
    * SO_KEEPALIVE: cheap OS level backstop.  Its Windows default (2h) is far
      too slow to matter, so dead links are actually detected by the 2s
      application ping / 8s timeout in the agent - and by the 1.5s controller
      watchdog when the mouse is remote.
    """
    sock = writer.get_extra_info("socket")
    if sock is None:
        return
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    except OSError:
        pass

#: at most one cursor move every 4ms (250 Hz) on the wire
MOVE_INTERVAL = 0.004

DISCOVERY_PORT = 45875
DISCOVERY_MAGIC = "mwob-discover"


@dataclass
class PeerInfo:
    machine_id: str
    name: str
    layout: MachineLayout | None
    address: str = ""


class Link:
    """One authenticated, encrypted, full duplex session with a peer."""

    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        *,
        is_client: bool,
        psk: bytes,
        local_machine: dict,
        on_message: Callable[["Link", dict], Awaitable | None],
        on_close: Callable[["Link", str], None],
        handshake_timeout: float = 8.0,
    ) -> None:
        self.loop = loop
        self._reader = reader
        self._writer = writer
        self._is_client = is_client
        self._psk = psk
        self._local_machine = local_machine
        self._on_message = on_message
        self._on_close = on_close
        self._timeout = handshake_timeout

        self.peer: PeerInfo | None = None
        self._enc: protocol.SecureEncoder | None = None
        self._dec: protocol.SecureDecoder | None = None

        self._outbox = Outbox()
        self._moves = MoveThrottle(MOVE_INTERVAL, self._enqueue, loop)
        self._wake = asyncio.Event()
        self._closed = False
        self._tasks: list[asyncio.Task] = []
        self._close_reason = ""
        self.closed_event = asyncio.Event()

    # ------------------------------------------------------------------ #
    # handshake
    # ------------------------------------------------------------------ #
    async def establish(self) -> PeerInfo:
        if self._is_client:
            await self._client_handshake()
        else:
            await self._server_handshake()
        assert self.peer is not None
        return self.peer

    async def _plain_send(self, obj: dict) -> None:
        self._writer.write(protocol.PlainEncoder().encode(obj))
        await self._writer.drain()

    async def _plain_recv(self) -> dict:
        try:
            head = await asyncio.wait_for(self._reader.readexactly(4), self._timeout)
        except asyncio.IncompleteReadError as exc:
            raise protocol.ProtocolError("connection closed during handshake") from exc
        (n,) = struct.unpack(">I", head)
        if n > protocol.MAX_FRAME:
            raise protocol.ProtocolError(f"oversized handshake frame ({n})")
        body = await asyncio.wait_for(self._reader.readexactly(n), self._timeout)
        return protocol.decode_json(body)

    @staticmethod
    def _machine_info(msg: dict) -> PeerInfo:
        layout = None
        if isinstance(msg.get("layout"), dict):
            layout = MachineLayout.from_dict(msg["layout"])
        return PeerInfo(
            machine_id=str(msg.get("id", "")),
            name=str(msg.get("name", "")),
            layout=layout,
        )

    async def _client_handshake(self) -> None:
        nc = secrets.token_bytes(16)
        await self._plain_send(protocol.hello(self._local_machine, nc))
        ack = await self._plain_recv()
        if ack.get("t") != "hello_ack":
            raise protocol.ProtocolError(f"unexpected handshake message {ack.get('t')!r}")
        if int(ack.get("v", 0)) != protocol.PROTO_VERSION:
            raise protocol.ProtocolError(f"protocol version mismatch {ack.get('v')}")
        ns = bytes.fromhex(str(ack["nonce"]))
        self.peer = self._machine_info(ack)
        self.peer.address = self._peer_address()

        await self._plain_send({"t": "auth", "proof": client_proof(self._psk, nc, ns).hex()})
        res = await self._plain_recv()
        if res.get("t") != "auth_ok":
            raise protocol.ProtocolError("authentication failed - wrong security key?")
        if not secrets.compare_digest(
            str(res.get("proof", "")), server_proof(self._psk, nc, ns).hex()
        ):
            raise protocol.ProtocolError("server failed to prove the key")
        self._activate(derive_session_keys(self._psk, nc, ns, is_client=True))

    async def _server_handshake(self) -> None:
        hello = await self._plain_recv()
        if hello.get("t") != "hello":
            raise protocol.ProtocolError("expected hello")
        if int(hello.get("v", 0)) != protocol.PROTO_VERSION:
            raise protocol.ProtocolError(f"protocol version mismatch {hello.get('v')}")
        nc = bytes.fromhex(str(hello["nonce"]))
        ns = secrets.token_bytes(16)
        await self._plain_send(protocol.hello_ack(self._local_machine, ns))

        auth = await self._plain_recv()
        if auth.get("t") != "auth":
            raise protocol.ProtocolError("expected auth")
        if not secrets.compare_digest(
            str(auth.get("proof", "")), client_proof(self._psk, nc, ns).hex()
        ):
            await self._plain_send({"t": "auth_fail"})
            raise protocol.ProtocolError("authentication failed - wrong security key?")
        self.peer = self._machine_info(hello)
        self.peer.address = self._peer_address()
        await self._plain_send({"t": "auth_ok", "proof": server_proof(self._psk, nc, ns).hex()})
        self._activate(derive_session_keys(self._psk, nc, ns, is_client=False))

    def _activate(self, keys: tuple[bytes, bytes]) -> None:
        send_key, recv_key = keys
        self._enc = protocol.SecureEncoder(send_key)
        self._dec = protocol.SecureDecoder(recv_key)

    def _peer_address(self) -> str:
        try:
            return str(self._writer.get_extra_info("peername")[0])
        except Exception:
            return ""

    # ------------------------------------------------------------------ #
    # runtime
    # ------------------------------------------------------------------ #
    def start(self) -> None:
        assert self._enc is not None and self._dec is not None
        self._tasks = [
            self.loop.create_task(self._reader_loop(), name="mwob-read"),
            self.loop.create_task(self._writer_loop(), name="mwob-write"),
        ]

    def post(self, msg: dict) -> None:
        """Thread safe: enqueue a message (called from the hook thread)."""
        if self._closed:
            return
        kind = msg.get("t")
        if kind == "move":
            self._moves.submit(msg)
        elif kind in ("enter", "leave"):
            # a stale position from the previous session must not overtake
            # the state change
            self._moves.clear()
            self._enqueue(msg)
        else:
            if kind in ("button", "wheel", "key"):
                self._moves.flush()
            self._enqueue(msg)

    def _enqueue(self, msg: dict) -> None:
        # may be called from the hook thread *and* from the loop thread, so the
        # wakeup must go through the thread-safe variant either way
        _accepted, became_non_empty = self._outbox.put(msg)
        if not became_non_empty:
            return
        try:
            self.loop.call_soon_threadsafe(self._wake.set)
        except RuntimeError:
            pass

    async def _writer_loop(self) -> None:
        assert self._enc is not None
        while not self._closed:
            await self._wake.wait()
            if self._closed:
                return
            self._wake.clear()
            batch = self._outbox.take()
            if not batch:
                continue
            try:
                for msg in batch:
                    try:
                        frame = self._enc.encode(msg)
                    except protocol.ProtocolError as exc:
                        log.warning("dropping oversized message: %s", exc)
                        continue
                    self._writer.write(frame)
                # A peer that stops reading must not freeze us forever: the
                # controller watchdog releases the mouse long before this, but
                # the socket has to be torn down too.
                await asyncio.wait_for(self._writer.drain(), timeout=2.0)
            except asyncio.TimeoutError:
                self.close("write stalled for 2s")
                return
            except (ConnectionError, OSError) as exc:
                self.close(f"write error: {exc}")
                return
            if self._outbox.has_clip():
                self._wake.set()  # keep draining clipboard in small bites

    async def _reader_loop(self) -> None:
        assert self._dec is not None
        while not self._closed:
            try:
                data = await self._reader.read(16384)
                if not data:
                    self.close("peer closed connection")
                    return
                messages = self._dec.feed(data)
            except protocol.ProtocolError as exc:
                self.close(f"protocol error: {exc}")
                return
            except (ConnectionError, OSError) as exc:
                self.close(f"read error: {exc}")
                return
            for index, msg in enumerate(messages):
                # Positions are absolute. Within a burst only the last one
                # before a click, key, or other event needs to be injected.
                if (msg.get("t") == "move" and index + 1 < len(messages)
                        and messages[index + 1].get("t") == "move"):
                    continue
                try:
                    result = self._on_message(self, msg)
                    if asyncio.iscoroutine(result):
                        await result
                except Exception:
                    log.exception("message handler failed")

    def close(self, reason: str = "closed by local side") -> None:
        if self._closed:
            return
        self._closed = True
        self._close_reason = reason
        self._moves.clear()
        self._wake.set()
        self.closed_event.set()
        current = asyncio.current_task()
        for task in self._tasks:
            if task is not current:
                task.cancel()
        try:
            self._on_close(self, reason)
        except Exception:
            log.exception("on_close callback failed")
        try:
            self._writer.close()
        except Exception:
            pass

    async def wait_closed(self) -> None:
        try:
            await asyncio.wait_for(self._writer.wait_closed(), timeout=3.0)
        except (asyncio.TimeoutError, ConnectionError, OSError):
            self._writer.transport.abort()

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def is_client(self) -> bool:
        return self._is_client

    def __repr__(self) -> str:
        who = self.peer.name if self.peer else "?"
        return f"<Link {who} {'closed' if self._closed else 'open'}>"


# --------------------------------------------------------------------------- #
# LAN discovery
# --------------------------------------------------------------------------- #
class _DiscoveryProtocol(asyncio.DatagramProtocol):
    def __init__(self, on_seen: Callable[[dict, str], None], fingerprint: str):
        self._on_seen = on_seen
        self._fp = fingerprint
        self.transport: asyncio.DatagramTransport | None = None

    def datagram_received(self, data: bytes, addr) -> None:
        try:
            msg = json.loads(data.decode("utf-8"))
        except Exception:
            return
        if not isinstance(msg, dict) or msg.get("t") != DISCOVERY_MAGIC:
            return
        if msg.get("fp") != self._fp:
            return  # different security key -> different group
        self._on_seen(msg, addr[0])


class Discovery:
    """UDP broadcast beacon so machines find each other without typing IPs."""

    def __init__(self, machine_id: str, name: str, port: int, psk: bytes,
                 on_seen: Callable[[dict, str], None], *, interval: float = 3.0,
                 port_: int = DISCOVERY_PORT) -> None:
        self._machine_id = machine_id
        self._name = name
        self._port = port
        self._fp = key_fingerprint(psk)
        self._on_seen = on_seen
        self._interval = interval
        self._discovery_port = port_
        self._transport: asyncio.DatagramTransport | None = None
        self._task: asyncio.Task | None = None

    async def start(self) -> None:
        loop = asyncio.get_running_loop()
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.bind(("", self._discovery_port))
        sock.setblocking(False)
        self._transport, _ = await loop.create_datagram_endpoint(
            lambda: _DiscoveryProtocol(self._on_seen, self._fp), sock=sock
        )
        self._task = loop.create_task(self._beacon())

    async def _beacon(self) -> None:
        payload = json.dumps({
            "t": DISCOVERY_MAGIC,
            "id": self._machine_id,
            "name": self._name,
            "port": self._port,
            "fp": self._fp,
        }).encode("utf-8")
        while True:
            try:
                assert self._transport is not None
                self._transport.sendto(payload, ("255.255.255.255", self._discovery_port))
            except Exception:
                pass
            await asyncio.sleep(self._interval)

    def stop(self) -> None:
        if self._task:
            self._task.cancel()
        if self._transport:
            self._transport.close()
