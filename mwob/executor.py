"""The receiving half: remote messages -> local input injection.

When a peer "enters" us we take over the cursor: every move/button/wheel/key
from the controller is replayed with SendInput.  We also watch our own cursor
so we can tell the controller when it hit a wall (multi monitor desktops are
not rectangles, so only this side really knows where the edges are).

While a peer is driving, a *physical* input event on this machine takes control
back (``local_policy='reclaim'``) - otherwise the local user would be locked
out of their own machine.  Set ``block`` to ignore local input entirely (the
Mouse Without Borders behaviour) or ``ignore`` to let both fight for the
cursor.
"""

from __future__ import annotations

import logging
import queue
import threading

from . import protocol

log = logging.getLogger("mwob.executor")


class Executor:
    def __init__(self, backend, send, *, local_policy: str = "reclaim") -> None:
        self._backend = backend
        self._send = send
        self._policy = local_policy
        self._lock = threading.RLock()
        self._peer: str | None = None
        self._keys_down: set[tuple[int, int]] = set()
        # Injection (SendInput) runs on its own thread so a slow/stuck call can
        # never freeze the asyncio loop that received the message.  This is the
        # same failure we fixed on the controller side: SendInput under the
        # loop thread makes "停止" hang and keeps the listening port bound.
        self._inj: "queue.Queue" = queue.Queue()
        self._inj_closed = False
        self._inj_thread = threading.Thread(
            target=self._inject_loop, name="mwob-inject", daemon=True)
        self._inj_thread.start()

    # -- injection worker ---------------------------------------------- #
    def _inject_loop(self) -> None:
        while True:
            fn = self._inj.get()
            if fn is None:
                return
            try:
                fn()
            except Exception:  # pragma: no cover - backend failure
                log.exception("input injection failed")

    def _post(self, fn) -> None:
        self._inj.put(fn)

    def close(self) -> None:
        with self._lock:
            if self._inj_closed:
                return
            self._inj_closed = True
        self._inj.put(None)
        self._inj_thread.join(timeout=1.0)

    @property
    def active(self) -> bool:
        return self._peer is not None

    @property
    def peer(self) -> str | None:
        return self._peer

    def enter(self, peer_id: str, x: int, y: int) -> None:
        with self._lock:
            if self._peer is not None and self._peer != peer_id:
                self._release_keys()
            self._peer = peer_id
        backend = self._backend
        self._post(lambda: backend.set_cursor(x, y))

    def move(self, x: int, y: int) -> None:
        with self._lock:
            if self._peer is None:
                return
            peer = self._peer
        vr = self._backend.virtual_rect()
        cx, cy = vr.clamp(x, y)
        clamped = (cx, cy) != (int(x), int(y))
        backend = self._backend
        self._post(lambda: backend.set_cursor(cx, cy))
        if clamped:
            # we hit an edge the controller did not know about
            self._send(peer, protocol.cursor(cx, cy, clamped=True))

    def button(self, name: str, down: bool) -> None:
        with self._lock:
            if self._peer is None:
                return
        backend = self._backend
        self._post(lambda: backend.inject_button(name, down))

    def wheel(self, delta: int, horizontal: bool = False) -> None:
        with self._lock:
            if self._peer is None:
                return
        backend = self._backend
        self._post(lambda: backend.inject_wheel(delta, horizontal))

    def key(self, vk: int, scan: int, down: bool, extended: bool) -> None:
        with self._lock:
            if self._peer is None:
                return
            if down:
                self._keys_down.add((vk, scan))
            else:
                self._keys_down.discard((vk, scan))
        backend = self._backend
        self._post(lambda: backend.inject_key(vk, scan, down, extended))

    def leave(self, peer_id: str | None = None, reason: str = "") -> None:
        with self._lock:
            if self._peer is None:
                return
            if peer_id is not None and peer_id != self._peer:
                return
            self._release_keys()
            self._peer = None

    def _release_keys(self) -> None:
        backend = self._backend
        for vk, scan in list(self._keys_down):
            self._post(lambda vk=vk, scan=scan: backend.inject_key(vk, scan, False, False))
        self._keys_down.clear()

    def send_alive(self) -> None:
        """Tell the controller we are still here (and where the cursor is).

        Sent a few times per second while we are being driven; the controller
        uses it as an application level heartbeat, so a silent link is noticed
        in ~1.5s instead of whenever TCP gives up.
        """
        with self._lock:
            if self._peer is None:
                return
            p = self._backend.cursor()
            self._send(self._peer, protocol.cursor(p.x, p.y))

    def on_local_input(self) -> bool:
        """A *physical* event arrived here.  Return True to swallow it."""
        with self._lock:
            if self._peer is None:
                return False
            if self._policy == "block":
                return True
            if self._policy == "ignore":
                return False
            peer = self._peer
            self._release_keys()
            self._peer = None
            self._send(peer, {"t": "reclaim"})
            return False

    def reset(self) -> None:
        with self._lock:
            self._release_keys()
            self._peer = None
