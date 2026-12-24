"""Agent: wires hooks -> controller -> link -> executor -> injection.

One process = one machine.  It listens, optionally dials the configured peers,
and from then on either side can walk into the other.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Callable

from . import protocol
from .clipboard import ClipboardSync
from .config import Config, DEFAULT_PORT
from .controller import Controller, Mode
from .crypto import key_fingerprint, psk_from_security_key
from .executor import Executor
from .layout import Arrangement, MachineLayout
from .net import Discovery, Link, tune_socket

log = logging.getLogger("mwob.agent")

HEARTBEAT_TICK = 0.5
PING_EVERY_TICKS = 4          # 2s
PEER_TIMEOUT = 8.0            # 3 missed pings -> drop the link
LAYOUT_POLL = 6.0
STALL_LIMIT = 1.5             # no message from the active peer -> release


class Agent:
    def __init__(self, cfg: Config, backend, source=None,
                 on_status: Callable[[str], None] | None = None) -> None:
        self.cfg = cfg
        self.backend = backend
        self.source = source
        self._on_status = on_status or (lambda _s: None)
        self._psk = psk_from_security_key(cfg.key)
        self.fingerprint = key_fingerprint(self._psk)

        self.layout = MachineLayout(
            cfg.machine_id, cfg.name, tuple(backend.monitors())
        )
        self.arrangement = Arrangement(cfg.positions)
        self._links: dict[str, Link] = {}
        self._connecting: set[str] = set()
        self._incoming: set[asyncio.Task] = set()
        self._stop_event = asyncio.Event()
        self._server: asyncio.AbstractServer | None = None
        self._clip: ClipboardSync | None = None
        self._discovery: Discovery | None = None
        self._tasks: list[asyncio.Task] = []
        self._peer_rx: dict[str, float] = {}
        self._rtt: dict[str, float] = {}
        self._pong_waiters: dict[tuple[Link, int], asyncio.Future] = {}
        self._layout_sig: tuple | None = None
        self._closing = False
        self._loop: asyncio.AbstractEventLoop | None = None

        self.controller = Controller(
            cfg.machine_id,
            backend,
            self.arrangement,
            self._send,
            speed=cfg.speed,
            speed_mode=cfg.speed_mode,
            on_mode_change=self._on_mode_change,
        )
        self.executor = Executor(backend, self._send, local_policy=cfg.local_policy)
        # the controller needs our own desktop too, to know where our edges are
        self.controller.set_peer_layout(self.layout)

    # ------------------------------------------------------------------ #
    # lifecycle
    # ------------------------------------------------------------------ #
    @property
    def _machine_info(self) -> dict:
        return {"id": self.layout.machine_id, "name": self.layout.name,
                "layout": self.layout.to_dict()}

    async def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        if self.cfg.relay:
            if self.cfg.peers or self.cfg.discover:
                raise ValueError("relay mode cannot use peers or discovery")
            relay = self.cfg.relay
            self._status(f"relay {relay.host}:{relay.port} (outbound only)")
            self._tasks.append(self._loop.create_task(
                self._dial_forever(relay.host, relay.port), name="mwob-relay"))
        else:
            self._server = await asyncio.start_server(
                self._on_connection, host=self.cfg.bind, port=self.cfg.port
            )
            self._status(f"listening on {self.cfg.bind}:{self.cfg.port}")
        self._status(f"machine id {self.cfg.machine_id!r}  key fingerprint {self.fingerprint}")
        self._status(f"desktop {self.layout.virtual_rect.width}x{self.layout.virtual_rect.height}"
                     f" @ ({self.layout.virtual_rect.left},{self.layout.virtual_rect.top})")

        for host, port in self.cfg.peers:
            self._tasks.append(asyncio.get_running_loop().create_task(
                self._dial_forever(host, port), name=f"mwob-dial-{host}:{port}"))

        if self.cfg.clipboard:
            self._clip = ClipboardSync(self.backend, self._broadcast)
            self._clip.start()

        if self.cfg.discover:
            self._discovery = Discovery(
                self.cfg.machine_id, self.cfg.name, self.cfg.port, self._psk,
                self._on_discovered,
            )
            await self._discovery.start()
            self._status("discovery beacon on (udp/%d)" % 45875)

        if self.source is not None:
            self.source.start(
                on_move=self._on_local_move,
                on_button=self._on_local_button,
                on_wheel=self._on_local_wheel,
                on_key=self._on_local_key,
            )
            self._status("input hook installed")

        self._layout_sig = self._monitor_signature()
        self._tasks.append(asyncio.get_running_loop().create_task(
            self._heartbeat(), name="mwob-heartbeat"))
        self._tasks.append(asyncio.get_running_loop().create_task(
            self._watch_layout(), name="mwob-layout"))

    async def run(self) -> None:
        await self.start()
        await self._stop_event.wait()

    def request_stop(self) -> None:
        """Ask the agent to shut down; call from the loop thread."""
        self._stop_event.set()

    async def serve(self) -> None:
        """start, wait, and always release the hooks on the way out."""
        try:
            await self.run()
        finally:
            await self.aclose()

    async def aclose(self) -> None:
        tasks = list(self._tasks) + list(self._incoming)
        links = list(self._links.values())
        server = self._server
        if self._clip is not None and self._clip._task is not None:
            tasks.append(self._clip._task)
        if self._discovery is not None and self._discovery._task is not None:
            tasks.append(self._discovery._task)
        for link in links:
            tasks.extend(link._tasks)
        self.stop()
        # Server.close() only *schedules* the socket close via call_soon; give
        # the loop one turn so the listening port is really released before we
        # wait on anything that might stall.  This is what kept the port bound
        # when a shutdown step hung.
        await asyncio.sleep(0)
        current = asyncio.current_task()
        pending = [task for task in tasks if task is not current and not task.done()]
        if pending:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*pending, return_exceptions=True), timeout=5.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                log.warning("shutdown: %d task(s) did not finish in time", len(pending))
        if server is not None:
            try:
                await asyncio.wait_for(server.wait_closed(), timeout=3.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                pass
        for link in links:
            try:
                await asyncio.wait_for(link.wait_closed(), timeout=3.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                pass
        self._status("stopped")

    def stop(self) -> None:
        if self._closing:
            return
        self._closing = True
        self._stop_event.set()
        if self._discovery is not None:
            self._discovery.stop()
        if self._clip is not None:
            self._clip.stop()
        for task in self._tasks:
            try:
                task.cancel()
            except Exception:
                pass
        for task in self._incoming:
            task.cancel()
        self._tasks.clear()
        for link in list(self._links.values()):
            link.close("shutting down")
        self._links.clear()
        if self._server is not None:
            try:
                self._server.close()
            except Exception:
                pass
            self._server = None
        if self.source is not None:
            try:
                self.source.stop()
            except Exception:
                log.exception("failed to stop input hook")
        try:
            self.executor.close()
        except Exception:
            log.exception("failed to stop injection worker")

    # ------------------------------------------------------------------ #
    # outbound plumbing
    # ------------------------------------------------------------------ #
    def _status(self, text: str) -> None:
        log.info("%s", text)
        try:
            self._on_status(text)
        except Exception:
            pass

    def _send(self, peer_id: str, msg: dict) -> None:
        """Called from the hook thread - must never block."""
        link = self._links.get(peer_id)
        if link is not None and not link.closed:
            link.post(msg)

    def _broadcast(self, msg: dict) -> None:
        for link in list(self._links.values()):
            if not link.closed:
                link.post(msg)

    def _on_mode_change(self, mode: str, peer: str | None) -> None:
        if mode == Mode.REMOTE:
            name = self.controller.layouts().get(peer or "")
            label = name.name if name else (peer or "?")
            self._status(f">>> controlling {label}")
        else:
            self._status("<<< local control")

    # ------------------------------------------------------------------ #
    # connections
    # ------------------------------------------------------------------ #
    async def _on_connection(self, reader: asyncio.StreamReader,
                             writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        self._incoming.add(task)
        try:
            if self._closing:
                return
            await self._accept_connection(reader, writer)
        finally:
            self._incoming.discard(task)
            if not any(link._writer is writer for link in self._links.values()):
                writer.close()
                try:
                    await writer.wait_closed()
                except (ConnectionError, OSError):
                    pass

    async def _accept_connection(self, reader, writer) -> None:
        peer_addr = writer.get_extra_info("peername")
        tune_socket(writer)
        try:
            link = Link(
                asyncio.get_running_loop(), reader, writer,
                is_client=False, psk=self._psk, local_machine=self._machine_info,
                on_message=self._on_message, on_close=self._on_link_closed,
            )
            await link.establish()
        except Exception as exc:
            log.warning("incoming connection from %s rejected: %s", peer_addr, exc)
            try:
                writer.close()
            except Exception:
                pass
            return
        link.start()
        self._register(link)

    async def _dial_forever(self, host: str, port: int) -> None:
        delay = 1.0
        while not self._closing:
            writer = None
            try:
                if self.cfg.relay:
                    reader, writer, initiator = await self.cfg.relay.connect(
                        self.cfg.connect_timeout, self._status)
                else:
                    reader, writer = await asyncio.wait_for(
                        asyncio.open_connection(host, port), self.cfg.connect_timeout)
                    initiator = True
                tune_socket(writer)
                link = Link(
                    asyncio.get_running_loop(), reader, writer,
                    is_client=initiator, psk=self._psk, local_machine=self._machine_info,
                    on_message=self._on_message, on_close=self._on_link_closed,
                )
                await link.establish()
            except asyncio.CancelledError:
                if writer is not None:
                    writer.close()
                raise
            except Exception as exc:
                if writer is not None:
                    writer.close()
                if self.cfg.relay:
                    reason = str(exc) or type(exc).__name__
                    self._status(f"relay {host}:{port}: {reason}; retry in {delay:.1f}s")
                else:
                    report = log.warning if writer is not None else log.debug
                    report("connect to %s:%s failed: %s", host, port, exc)
                await asyncio.sleep(delay)
                delay = min(delay * 1.7, 15.0)
                continue
            link.start()
            self._register(link)
            delay = 1.0
            if link.closed:
                # someone (discovery) already owns this peer; do not fight it,
                # just wait until that connection goes away before redialing
                peer_id = link.peer.machine_id if link.peer else None
                while not self._closing and peer_id in self._links:
                    await asyncio.sleep(1.0)
                continue
            await link.closed_event.wait()
            await asyncio.sleep(1.0)

    def _register(self, link: Link) -> None:
        peer = link.peer
        assert peer is not None
        if peer.machine_id == self.cfg.machine_id:
            log.error("refusing to link to myself (%s)", peer.machine_id)
            link.close("self connection")
            return
        old = self._links.get(peer.machine_id)
        if old is not None and old is not link:
            if self._keep_link(link, peer.machine_id) and not self._keep_link(old, peer.machine_id):
                old.close("replaced by preferred link")
            else:
                # Both machines dial each other (typical with discovery).  If
                # each side simply kept "the newest", each would close the
                # socket the other one kept and the pair would end up with no
                # connection at all.  Both agree on: the connection dialed by
                # the lexicographically smaller machine id survives.
                log.debug("dropping duplicate link to %s", peer.machine_id)
                link.close("duplicate link")
                return
        self._links[peer.machine_id] = link
        self._peer_rx[peer.machine_id] = time.monotonic()
        if peer.layout is not None:
            self.controller.set_peer_layout(peer.layout)
        link.post({"t": "layout", "layout": self._machine_info["layout"]})
        self._status(f"peer up: {peer.name} ({peer.machine_id}) at {peer.address}")
        self._dump_topology()

    def _keep_link(self, link: Link, peer_id: str) -> bool:
        return link.is_client == (self.cfg.machine_id < peer_id)

    def _on_link_closed(self, link: Link, reason: str) -> None:
        peer = link.peer
        if peer is None:
            return
        if self._links.get(peer.machine_id) is link:
            del self._links[peer.machine_id]
            self._peer_rx.pop(peer.machine_id, None)
            self._rtt.pop(peer.machine_id, None)
            for key in list(self._pong_waiters):
                if key[0] is link:
                    waiter = self._pong_waiters.pop(key)
                    if not waiter.done():
                        waiter.set_result(None)
            self.controller.remove_peer(peer.machine_id)
            self.executor.leave(peer.machine_id, "link closed")
            self._status(f"peer down: {peer.name} ({reason})")

    def _dump_topology(self) -> None:
        layouts = self.controller.layouts()
        if not layouts:
            return
        neighbours = self.controller.neighbours()
        parts = [f"{d.value}:{layouts[p].name}" for d, p in neighbours.items()]
        self._status("topology: " + (", ".join(parts) if parts else "no neighbours"))

    # ------------------------------------------------------------------ #
    # latency probe (GUI "测延迟" / diagnostics)
    # ------------------------------------------------------------------ #
    def rtt_ms(self, peer_id: str) -> float | None:
        value = self._rtt.get(peer_id)
        return None if value is None else value * 1000.0

    async def measure_rtt(self, peer_id: str, count: int = 40,
                          interval: float = 0.03) -> dict | None:
        link = self._links.get(peer_id)
        if link is None or link.closed:
            return None
        loop = asyncio.get_running_loop()
        samples: list[float] = []
        lost = 0
        deadline = loop.time() + 6.0
        for i in range(count):
            if link.closed or self._links.get(peer_id) is not link:
                return None
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            n = time.perf_counter_ns()
            fut = loop.create_future()
            key = (link, n)
            self._pong_waiters[key] = fut
            try:
                link.post(protocol.ping(n))
                sample = await asyncio.wait_for(fut, min(1.0, remaining))
                if sample is None:
                    return None
                samples.append(sample)
            except asyncio.TimeoutError:
                lost += 1
            finally:
                self._pong_waiters.pop(key, None)
            if i + 1 < count:
                try:
                    await asyncio.wait_for(link.closed_event.wait(),
                                           min(interval, deadline - loop.time()))
                    return None
                except asyncio.TimeoutError:
                    pass
        if link.closed or self._links.get(peer_id) is not link:
            return None
        if not samples:
            return {"count": 0, "lost": lost, "min": None, "avg": None,
                    "p95": None, "max": None}
        ordered = sorted(samples)
        return {
            "count": len(samples),
            "lost": lost,
            "min": ordered[0] * 1000,
            "avg": sum(ordered) / len(ordered) * 1000,
            "p95": ordered[(len(ordered) * 95 + 99) // 100 - 1] * 1000,
            "max": ordered[-1] * 1000,
        }

    async def _heartbeat(self) -> None:
        """Two jobs: keep the links warm, and never stay in remote mode on a
        link that stopped answering."""
        tick = 0
        while not self._closing:
            await asyncio.sleep(HEARTBEAT_TICK)
            tick += 1
            now = time.monotonic()

            for mid, link in list(self._links.items()):
                last = self._peer_rx.get(mid, now)
                if now - last > PEER_TIMEOUT:
                    self._status(f"peer {mid} timed out")
                    link.close("heartbeat timeout")
                    continue
                if tick % PING_EVERY_TICKS == 0:
                    link.post(protocol.ping(time.perf_counter_ns()))

            if tick % 20 == 0:  # every 10s
                for mid_i, link_i in list(self._links.items()):
                    rtt = self._rtt.get(mid_i)
                    name = link_i.peer.name if link_i.peer else mid_i
                    if rtt is not None:
                        self._status(f"RTT {name}: {rtt * 1000:.0f} ms")
                        if rtt > 0.05:
                            self._status(f"网络延迟偏高：{name} RTT {rtt * 1000:.0f} ms"
                                        "（局域网应在 1-5ms）")

            # the machine being driven tells the controller it is alive
            if self.executor.active:
                self.executor.send_alive()

            # and the controller gives the mouse back if that stops
            if self.controller.check_stall(now, STALL_LIMIT):
                self._status("对端无响应，已收回鼠标控制权")

    # ------------------------------------------------------------------ #
    # displays can change (dock, resolution, projector) - keep peers in sync
    # ------------------------------------------------------------------ #
    def _monitor_signature(self) -> tuple:
        try:
            return tuple((m.x, m.y, m.w, m.h, m.primary, m.name)
                         for m in self.backend.monitors())
        except Exception:
            return ()

    async def _watch_layout(self) -> None:
        while not self._closing:
            await asyncio.sleep(LAYOUT_POLL)
            sig = self._monitor_signature()
            if not sig or sig == self._layout_sig:
                continue
            self._layout_sig = sig
            try:
                self.layout = MachineLayout(
                    self.cfg.machine_id, self.cfg.name, tuple(self.backend.monitors()))
            except Exception:
                continue
            self.controller.set_peer_layout(self.layout)
            self._broadcast({"t": "layout", "layout": self.layout.to_dict()})
            self._status("显示器布局变化，已同步给对端")

    # ------------------------------------------------------------------ #
    # inbound messages
    # ------------------------------------------------------------------ #
    async def _on_message(self, link: Link, msg: dict) -> None:
        peer = link.peer
        if peer is None:
            return
        mid = peer.machine_id
        self._peer_rx[mid] = time.monotonic()
        self.controller.note_peer_alive(mid)
        kind = msg.get("t")

        if kind == "move":
            self.executor.move(int(msg["x"]), int(msg["y"]))
        elif kind == "enter":
            if self.controller.mode == Mode.REMOTE:
                # we are driving someone; two controllers at once = feedback loop
                link.post(protocol.leave("busy"))
                return
            self.executor.enter(mid, int(msg["x"]), int(msg["y"]))
            self._status(f"remote control from {peer.name}")
        elif kind == "leave":
            self.executor.leave(mid, str(msg.get("why", "")))
            if self.controller.mode == Mode.REMOTE and self.controller.peer == mid:
                # the peer refused our takeover (it is driving someone already)
                self.controller.force_local("peer refused")
            self._status(f"remote control released ({msg.get('why', '')})")
        elif kind == "button":
            self.executor.button(str(msg["b"]), bool(msg["down"]))
        elif kind == "wheel":
            self.executor.wheel(int(msg["d"]), bool(msg.get("h", False)))
        elif kind == "key":
            self.executor.key(int(msg["vk"]), int(msg["scan"]),
                              bool(msg["down"]), bool(msg.get("ext", False)))
        elif kind == "cursor":
            self.controller.on_peer_cursor(int(msg["x"]), int(msg["y"]),
                                           bool(msg.get("clamped", False)))
        elif kind == "reclaim":
            self.controller.on_peer_reclaimed()
            self._status("peer took its mouse back")
        elif kind == "layout":
            layout = MachineLayout.from_dict(msg["layout"])
            self.controller.set_peer_layout(layout)
        elif kind == "clip":
            if self._clip is not None:
                self._clip.on_remote(str(msg.get("k", "")), str(msg.get("d", "")))
        elif kind == "ping":
            link.post(protocol.pong(int(msg.get("n", 0))))
        elif kind == "pong":
            n = int(msg.get("n", 0))
            rtt = (time.perf_counter_ns() - n) / 1_000_000_000
            if 0.0 <= rtt < 5.0:
                self._rtt[mid] = rtt
            fut = self._pong_waiters.pop((link, n), None)
            if fut is not None and not fut.done():
                fut.set_result(rtt)
        else:
            log.debug("unknown message %r from %s", kind, mid)

    # ------------------------------------------------------------------ #
    # local input (called from the hook thread)
    # ------------------------------------------------------------------ #
    def _on_local_input(self, callback, *args) -> bool:
        # SendInput on the network thread can wait for this hook to return.
        # Waiting for its state locks here would create a circular wait.
        if self._closing:
            return False
        swallow = self.controller.mode == Mode.REMOTE or self.executor.active
        if not self.executor._lock.acquire(blocking=False):
            self._defer_input(callback, args, swallow)
            return swallow
        try:
            if not self.controller._lock.acquire(blocking=False):
                self._defer_input(callback, args, swallow)
                return swallow
            try:
                if self._closing:
                    return False
                if self.executor.active and self.executor.on_local_input():
                    return True
                return callback(*args)
            finally:
                self.controller._lock.release()
        finally:
            self.executor._lock.release()

    def _defer_input(self, callback, args, swallow: bool) -> None:
        # Retain swallowed releases/clicks as well as moves during contention.
        if swallow and self._loop is not None and not self._loop.is_closed():
            try:
                self._loop.call_soon_threadsafe(self._on_local_input, callback, *args)
            except RuntimeError:
                # loop closed between the check and the call - drop the event
                pass

    def _on_local_move(self, dx: int, dy: int) -> bool:
        return self._on_local_input(self.controller.on_mouse_move, dx, dy)

    def _on_local_button(self, button: str, down: bool) -> bool:
        return self._on_local_input(self.controller.on_button, button, down)

    def _on_local_wheel(self, delta: int, horizontal: bool) -> bool:
        return self._on_local_input(self.controller.on_wheel, delta, horizontal)

    def _on_local_key(self, vk: int, scan: int, down: bool, extended: bool) -> bool:
        return self._on_local_input(self.controller.on_key, vk, scan, down, extended)

    # ------------------------------------------------------------------ #
    # discovery
    # ------------------------------------------------------------------ #
    def _on_discovered(self, msg: dict, addr: str) -> None:
        mid = str(msg.get("id", ""))
        if self._closing or not mid or mid == self.cfg.machine_id or mid in self._links or mid in self._connecting:
            return
        port = int(msg.get("port", DEFAULT_PORT))
        self._connecting.add(mid)
        self._status(f"discovered {msg.get('name')} at {addr}:{port}, connecting")
        task = asyncio.get_running_loop().create_task(self._dial_once(mid, addr, port))
        self._tasks.append(task)
        task.add_done_callback(lambda done: self._tasks.remove(done) if done in self._tasks else None)

    async def _dial_once(self, mid: str, host: str, port: int) -> None:
        writer = None
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(host, port), self.cfg.connect_timeout)
            tune_socket(writer)
            link = Link(
                asyncio.get_running_loop(), reader, writer,
                is_client=True, psk=self._psk, local_machine=self._machine_info,
                on_message=self._on_message, on_close=self._on_link_closed,
            )
            await link.establish()
            link.start()
            self._register(link)
        except asyncio.CancelledError:
            if writer is not None:
                writer.close()
                await writer.wait_closed()
            raise
        except Exception as exc:
            log.debug("discovery dial failed: %s", exc)
            try:
                if writer is not None:
                    writer.close()
            except Exception:
                pass
        finally:
            self._connecting.discard(mid)
