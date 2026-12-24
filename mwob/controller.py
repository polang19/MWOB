"""The sending half: local input -> movement/crossing -> remote messages.

This is the piece that makes the cursor "walk off" the edge of the screen.
It is driven synchronously from the low level input hook, because the hook has
to decide *in the same call* whether to swallow the event (return 1) or let
Windows apply it.  Everything here is therefore cheap and non-blocking; the
actual network write happens on the asyncio side.

Threading: methods are called from the hook thread *and* from the asyncio
thread (peer notifications), so state is guarded by an RLock.
"""

from __future__ import annotations

import collections
import contextlib
import threading
import time
from typing import Callable, Mapping

from . import protocol
from .layout import Arrangement, Crossing, Direction, MachineLayout, Point, Rect

# Virtual key codes we care about for the built-in hotkeys.
VK_CONTROL = 0x11
VK_MENU = 0x12
VK_SHIFT = 0x10
VK_F12 = 0x7B
VK_F1 = 0x70

_LOG_SIZE = 200


class Mode:
    LOCAL = "local"
    REMOTE = "remote"


SendFn = Callable[[str, dict], None]
ModeCallback = Callable[[str, str | None], None]


def _overflow(nx: float, ny: float, vr: Rect) -> tuple[Direction, int, int]:
    """Which edge did we leave through, and where is the clamped edge point?"""
    left = nx < vr.left
    right = nx >= vr.right
    up = ny < vr.top
    down = ny >= vr.bottom
    cx = min(max(round(nx), vr.left), vr.right - 1)
    cy = min(max(round(ny), vr.top), vr.bottom - 1)
    if (left or right) and (up or down):
        # corner: pick the axis that was overshot the most
        over_x = (vr.left - nx) if left else (nx - (vr.right - 1))
        over_y = (vr.top - ny) if up else (ny - (vr.bottom - 1))
        if over_x >= over_y:
            return (Direction.LEFT if left else Direction.RIGHT), cx, cy
        return (Direction.UP if up else Direction.DOWN), cx, cy
    if left:
        return Direction.LEFT, cx, cy
    if right:
        return Direction.RIGHT, cx, cy
    if up:
        return Direction.UP, cx, cy
    return Direction.DOWN, cx, cy


class Controller:
    def __init__(
        self,
        machine_id: str,
        backend,
        arrangement: Arrangement,
        send: SendFn,
        *,
        speed: float = 1.0,
        speed_mode: str = "pixels",
        on_mode_change: ModeCallback | None = None,
    ) -> None:
        self._machine_id = machine_id
        self._backend = backend
        self._arrangement = arrangement
        self._send = send
        self._speed = max(0.1, float(speed))
        self._speed_mode = speed_mode
        self._on_mode_change = on_mode_change
        self._lock = threading.RLock()

        self._layouts: dict[str, MachineLayout] = {
            machine_id: MachineLayout(machine_id, machine_id, tuple(backend.monitors()))
        }
        self._names: dict[str, str] = {}

        self._mode = Mode.LOCAL
        self._peer: str | None = None
        self._remote = (0.0, 0.0)
        self._return_dir: Direction | None = None
        self._parked = (0, 0)
        self._keys_down: set[int] = set()
        self._peer_alive = 0.0
        self._ctrl = self._alt = self._shift = False
        self.log: collections.deque[str] = collections.deque(maxlen=_LOG_SIZE)

    # ------------------------------------------------------------------ #
    # state
    # ------------------------------------------------------------------ #
    @property
    def mode(self) -> str:
        return self._mode

    @property
    def peer(self) -> str | None:
        return self._peer

    @property
    def cursor(self) -> tuple[float, float]:
        if self._mode == Mode.REMOTE:
            return self._remote
        p = self._backend.cursor()
        return float(p.x), float(p.y)

    def layouts(self) -> Mapping[str, MachineLayout]:
        with self._lock:
            return dict(self._layouts)

    def set_peer_layout(self, layout: MachineLayout) -> None:
        with self._lock:
            self._layouts[layout.machine_id] = layout
            self._names[layout.machine_id] = layout.name

    def remove_peer(self, machine_id: str) -> None:
        # called from the asyncio thread when a link drops; never block it
        with self._guarded(0.5) as got:
            if not got:
                return
            self._layouts.pop(machine_id, None)
            self._names.pop(machine_id, None)
            if self._mode == Mode.REMOTE and self._peer == machine_id:
                self._force_local("peer disconnected")

    def peers(self) -> list[str]:
        with self._lock:
            return [m for m in self._layouts if m != self._machine_id]

    def neighbours(self) -> dict[Direction, str]:
        with self._lock:
            layouts = dict(self._layouts)
        return self._arrangement.neighbours(layouts, self._machine_id)

    @contextlib.contextmanager
    def _guarded(self, timeout: float = 0.05):
        """Acquire the state lock with a bound.

        Methods reachable from the asyncio thread use this so a slow hook
        thread (or a backend call made while it holds the lock) can never
        freeze the event loop forever - the very failure that made "停止" hang
        and kept the listening socket bound.  Yields True when the lock was
        acquired; callers must do nothing when it is False (the next tick
        retries).
        """
        got = self._lock.acquire(timeout=timeout)
        try:
            yield got
        finally:
            if got:
                self._lock.release()

    def _note(self, text: str) -> None:
        self.log.append(f"{time.strftime('%H:%M:%S')} {text}")

    def _emit_mode(self) -> None:
        if self._on_mode_change:
            try:
                self._on_mode_change(self._mode, self._peer)
            except Exception:  # never let UI callbacks break input handling
                pass

    # ------------------------------------------------------------------ #
    # local -> remote
    # ------------------------------------------------------------------ #
    def on_mouse_move(self, dx: int, dy: int) -> bool:
        """Hook callback: return True to swallow the event."""
        with self._lock:
            if self._mode == Mode.REMOTE:
                return self._remote_move(dx, dy)
            return self._local_move(dx, dy)

    def _local_move(self, dx: int, dy: int) -> bool:
        cur = self._backend.cursor()
        vr = self._backend.virtual_rect()
        nx, ny = cur.x + dx, cur.y + dy
        if vr.contains(nx, ny):
            return False
        direction, cx, cy = _overflow(nx, ny, vr)
        crossing = self._arrangement.cross(self._layouts, self._machine_id, direction, cx, cy)
        if crossing is None:
            return False
        # Park the (about to be hidden) local pointer.  Must be a non-injecting
        # move: this runs on the low-level hook thread, and calling SendInput
        # from inside a hook can deadlock the hook thread.
        self._backend.move_cursor(cx, cy)
        self._parked = (cx, cy)
        self._enter_remote(crossing)
        return True

    def _enter_remote(self, crossing: Crossing) -> None:
        self._mode = Mode.REMOTE
        self._peer = crossing.peer_id
        self._peer_alive = time.monotonic()
        self._remote = (float(crossing.entry.x), float(crossing.entry.y))
        self._return_dir = crossing.return_dir
        self._keys_down.clear()
        self._backend.hide_cursor(True)
        self._send(crossing.peer_id, protocol.enter(crossing.entry.x, crossing.entry.y))
        self._note(f"-> remote {self._names.get(crossing.peer_id, crossing.peer_id)}")
        self._emit_mode()

    def _remote_move(self, dx: int, dy: int) -> bool:
        peer = self._peer
        layout = self._layouts.get(peer) if peer else None
        if layout is None or peer is None:
            self._force_local("peer layout lost")
            return False
        vr = layout.virtual_rect
        scale_x = scale_y = self._speed
        if self._speed_mode == "screen":
            local = self._layouts[self._machine_id].virtual_rect
            scale_x *= vr.width / max(1, local.width)
            scale_y *= vr.height / max(1, local.height)
        nx = self._remote[0] + dx * scale_x
        ny = self._remote[1] + dy * scale_y

        if self._return_dir is not None and self._left_through(nx, ny, vr, self._return_dir):
            self._return_local(nx, ny, layout)
            return True

        nx = min(max(nx, vr.left), vr.right - 1)
        ny = min(max(ny, vr.top), vr.bottom - 1)
        self._remote = (nx, ny)
        self._send(peer, protocol.move(round(nx), round(ny)))
        return True

    def _left_through(self, nx: float, ny: float, vr: Rect, d: Direction) -> bool:
        if d is Direction.LEFT:
            return nx < vr.left
        if d is Direction.RIGHT:
            return nx >= vr.right
        if d is Direction.UP:
            return ny < vr.top
        return ny >= vr.bottom

    def _return_local(self, nx: float, ny: float, layout: MachineLayout) -> None:
        vr = layout.virtual_rect
        y = min(max(ny, vr.top), vr.bottom - 1)
        x = min(max(nx, vr.left), vr.right - 1)
        rel = ((y - vr.top) / vr.height) if vr.height else 0.0
        if self._return_dir in (Direction.UP, Direction.DOWN):
            rel = ((x - vr.left) / vr.width) if vr.width else 0.0

        peer = self._peer
        target = None
        if peer is not None and self._return_dir is not None:
            target = self._arrangement.warp(
                self._layouts, peer, self._machine_id, self._return_dir, rel
            )
        self._release_remote_keys()
        if peer is not None:
            self._send(peer, protocol.leave("edge"))
        self._mode = Mode.LOCAL
        self._peer = None
        self._return_dir = None
        self._backend.hide_cursor(False)
        if target is not None:
            self._backend.move_cursor(target.x, target.y)
            self._parked = (target.x, target.y)
        self._note("<- local (edge)")
        self._emit_mode()

    # ------------------------------------------------------------------ #
    # buttons / wheel / keys
    # ------------------------------------------------------------------ #
    def on_button(self, button: str, down: bool) -> bool:
        with self._lock:
            if self._mode != Mode.REMOTE or self._peer is None:
                return False
            self._send(self._peer, protocol.button(button, down))
            return True

    def on_wheel(self, delta: int, horizontal: bool = False) -> bool:
        with self._lock:
            if self._mode != Mode.REMOTE or self._peer is None:
                return False
            self._send(self._peer, protocol.wheel(delta, horizontal))
            return True

    def on_key(self, vk: int, scan: int, down: bool, extended: bool) -> bool:
        with self._lock:
            self._track_modifiers(vk, down)

            if down and self._ctrl and self._alt and vk == VK_F12:
                if self._mode == Mode.REMOTE:
                    self._force_local("hotkey")
                return True
            if down and self._ctrl and self._alt and VK_F1 <= vk <= VK_F1 + 3:
                self._switch_hotkey(vk - VK_F1)
                return True
            if self._mode != Mode.REMOTE or self._peer is None:
                return False
            if down:
                self._keys_down.add(vk)
            else:
                self._keys_down.discard(vk)
            self._send(self._peer, protocol.key(vk, scan, down, extended))
            return True

    def _track_modifiers(self, vk: int, down: bool) -> None:
        if vk == VK_CONTROL:
            self._ctrl = down
        elif vk == VK_MENU:
            self._alt = down
        elif vk == VK_SHIFT:
            self._shift = down

    def _switch_hotkey(self, index: int) -> None:
        peers = sorted(self._layouts)
        peers = [p for p in peers if p != self._machine_id]
        if 0 <= index < len(peers):
            self._note(f"hotkey switch -> {peers[index]}")
            self.switch_to(peers[index])

    def _release_remote_keys(self) -> None:
        peer = self._peer
        if peer is None:
            return
        for vk in list(self._keys_down):
            self._send(peer, protocol.key(vk, 0, False, False))
        self._keys_down.clear()

    # ------------------------------------------------------------------ #
    # explicit transitions
    # ------------------------------------------------------------------ #
    def switch_to(self, peer_id: str) -> bool:
        """Jump to a machine without walking to the edge (Ctrl+Alt+F1..F4)."""
        with self._lock:
            layout = self._layouts.get(peer_id)
            if layout is None or peer_id == self._machine_id:
                return False
            if self._mode == Mode.REMOTE:
                if self._peer == peer_id:
                    return True
                self._force_local("switch")
            vr = layout.virtual_rect
            direction = self._arrangement.direction_to(
                self._layouts, self._machine_id, peer_id
            )
            crossing = Crossing(
                peer_id=peer_id,
                entry=Point((vr.left + vr.right) // 2, (vr.top + vr.bottom) // 2),
                return_dir=direction.opposite if direction else Direction.LEFT,
                rel=0.5,
            )
            my_vr = self._backend.virtual_rect()
            park = (my_vr.left + my_vr.width // 2, my_vr.top + my_vr.height // 2)
            if direction is not None:
                if direction is Direction.LEFT:
                    park = (my_vr.left, (my_vr.top + my_vr.bottom) // 2)
                elif direction is Direction.RIGHT:
                    park = (my_vr.right - 1, (my_vr.top + my_vr.bottom) // 2)
                elif direction is Direction.UP:
                    park = ((my_vr.left + my_vr.right) // 2, my_vr.top)
                else:
                    park = ((my_vr.left + my_vr.right) // 2, my_vr.bottom - 1)
            self._backend.move_cursor(*park)
            self._parked = park
            self._enter_remote(crossing)
            return True

    def force_local(self, reason: str = "") -> None:
        with self._lock:
            self._force_local(reason)

    def _force_local(self, reason: str) -> None:
        if self._mode != Mode.REMOTE:
            return
        peer = self._peer
        self._release_remote_keys()
        if peer is not None:
            self._send(peer, protocol.leave(reason or "local"))
        self._mode = Mode.LOCAL
        self._peer = None
        self._return_dir = None
        self._backend.hide_cursor(False)
        self._backend.move_cursor(*self._parked)
        self._note(f"<- local ({reason})")
        self._emit_mode()

    # ------------------------------------------------------------------ #
    # liveness: a remote session must never survive a dead network
    # ------------------------------------------------------------------ #
    def note_peer_alive(self, machine_id: str | None = None) -> None:
        """Any message from the peer that is currently driving us."""
        with self._guarded() as got:
            if not got or self._mode != Mode.REMOTE:
                return
            if machine_id is not None and machine_id != self._peer:
                return
            self._peer_alive = time.monotonic()

    def stall_seconds(self, now: float | None = None) -> float:
        with self._guarded() as got:
            if not got or self._mode != Mode.REMOTE:
                return 0.0
            return (now if now is not None else time.monotonic()) - self._peer_alive

    def check_stall(self, now: float | None = None, limit: float = 1.5) -> bool:
        """Called periodically: give control back if the peer went silent.

        Without this a pulled cable leaves the local machine with a hidden
        cursor and swallowed input until TCP eventually gives up - which can
        take minutes.
        """
        with self._guarded() as got:
            if not got or self._mode != Mode.REMOTE:
                return False
            if (now if now is not None else time.monotonic()) - self._peer_alive <= limit:
                return False
            self._force_local("network stall")
            return True

    def on_peer_cursor(self, x: int, y: int, clamped: bool = False) -> None:
        """Drift correction from the machine that is executing our input."""
        with self._guarded() as got:
            if not got or self._mode != Mode.REMOTE:
                return
            if clamped:
                layout = self._layouts.get(self._peer or "")
                if layout is not None:
                    cx, cy = layout.virtual_rect.clamp(x, y)
                    self._remote = (float(cx), float(cy))
            # non-clamped reports are stale by the time they arrive: ignore.

    def on_peer_reclaimed(self) -> None:
        # Decisive one-shot message: it MUST apply.  Injection (SendInput) runs
        # on its own thread now, so the loop thread holding this lock can only
        # ever wait for a hook-thread call that is already fast - blocking
        # briefly here is safe.  Dropping it would leave us stuck in REMOTE and
        # we would then refuse the peer's next "enter" (busy), which looks like
        # one-way control.
        if not self._lock.acquire(timeout=1.0):
            return
        try:
            if self._mode == Mode.REMOTE:
                self._force_local("peer reclaimed")
        finally:
            self._lock.release()
