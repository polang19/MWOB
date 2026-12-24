"""Outgoing queue with the two properties that keep input responsive.

1. **Move coalescing** - a mouse delta is worthless as soon as a newer one
   exists.  While the link is congested we replace the last queued move instead
   of appending, so the peer always jumps to the newest position instead of
   replaying a backlog (which feels like the cursor is on a rubber band).

2. **Priority** - control messages (moves/buttons/keys) go before clipboard
   payloads, and at most one clipboard frame is drained per batch.  A 1 MB
   clipboard blob can no longer sit in front of a mouse packet.

The queue is used from the input-hook thread and drained from the asyncio
thread, so every public method takes the lock.
"""

from __future__ import annotations

import threading
import time
from collections import deque

#: control messages queued behind a stalled socket before we start dropping
MAX_CONTROL = 4096
#: clipboard payloads kept while the link is busy (oldest dropped)
MAX_CLIP = 4


class Outbox:
    def __init__(self, max_control: int = MAX_CONTROL, max_clip: int = MAX_CLIP) -> None:
        self._lock = threading.Lock()
        self._control: deque[dict] = deque()
        self._clip: deque[dict] = deque(maxlen=max_clip)
        self._max_control = max_control
        self.dropped = 0

    # ------------------------------------------------------------------ #
    def put(self, msg: dict) -> tuple[bool, bool]:
        """Queue a message.

        Returns ``(accepted, became_non_empty)``; the caller only has to wake
        the writer when the queue was empty before this call.
        """
        with self._lock:
            was_empty = not self._control and not self._clip
            if msg.get("t") == "clip":
                self._clip.append(msg)
                return True, was_empty
            if msg.get("t") == "move" and self._control and self._control[-1].get("t") == "move":
                self._control[-1] = msg  # coalesce: newest position wins
                return True, was_empty
            self._control.append(msg)
            if len(self._control) > self._max_control:
                # only reachable if the peer stops reading for a long time;
                # drop the oldest *move* first so key/button events survive
                for i, queued in enumerate(self._control):
                    if queued.get("t") == "move":
                        del self._control[i]
                        self.dropped += 1
                        break
                else:
                    self._control.popleft()
                    self.dropped += 1
            return True, was_empty

    def take(self) -> list[dict]:
        """Drain all control messages plus at most one clipboard payload."""
        with self._lock:
            batch = list(self._control)
            self._control.clear()
            if self._clip:
                batch.append(self._clip.popleft())
            return batch

    def has_clip(self) -> bool:
        with self._lock:
            return bool(self._clip)

    def pending(self) -> int:
        with self._lock:
            return len(self._control) + len(self._clip)

    def clear(self) -> None:
        with self._lock:
            self._control.clear()
            self._clip.clear()


class MoveThrottle:
    """Rate limit *and* coalesce cursor moves before they reach the socket.

    A 1000 Hz gaming mouse produces 1000 events per second.  Turning each one
    into its own TCP segment is bad in three different ways:

    * 1000 tiny packets/s is a lot of airtime on Wi-Fi (and power-save turns
      that into 50-100 ms bursts),
    * the peer then does 1000 SendInput calls/s, which floods the target
      window's message queue,
    * none of those updates are visible anyway: a 60/144 Hz display can only
      show a few dozen positions per second.

    So we keep only the newest position and emit one move per ``interval``.

    Implementation note (this is the bit that is easy to get wrong): the
    decision uses ``time.perf_counter`` - *not* an asyncio timer.  On Windows
    ``time.monotonic()`` comes from ``GetTickCount64`` with a 15.6 ms
    resolution, and asyncio fires any timer that falls inside one clock tick
    as soon as the loop is busy.  ``call_later(0.004)`` therefore fires after
    ~0.1 ms under load, which turns a 250 Hz cap into a 3000 Hz flood.  The
    hook thread checks the real clock and sends; asyncio timers are only used
    as a coarse wakeup for the *trailing* position (when the user stops).
    """

    def __init__(self, interval: float, send, loop) -> None:
        self._interval = interval
        self._send = send
        self._loop = loop
        self._lock = threading.Lock()
        self._pending: dict | None = None
        self._last = 0.0
        self._scheduled = False

    def submit(self, msg: dict) -> None:
        """Thread safe; called from the input hook thread."""
        now = time.perf_counter()
        with self._lock:
            self._pending = msg
            if now - self._last >= self._interval:
                self._last = now
                msg, self._pending = self._pending, None
                self._send(msg)
                return
        self._schedule()

    def flush(self) -> None:
        with self._lock:
            if self._pending is not None:
                self._send(self._pending)
                self._pending = None
                self._last = time.perf_counter()

    def clear(self) -> None:
        with self._lock:
            self._pending = None

    def _schedule(self) -> None:
        with self._lock:
            if self._scheduled:
                return
            self._scheduled = True
        try:
            self._loop.call_soon_threadsafe(self._poll)
        except RuntimeError:
            with self._lock:
                self._scheduled = False

    def _poll(self) -> None:
        with self._lock:
            if self._pending is None:
                self._scheduled = False
                return
            now = time.perf_counter()
            remaining = self._interval - (now - self._last)
            if remaining > 0:
                self._loop.call_later(remaining, self._poll)
                return
            self._last = now
            msg, self._pending = self._pending, None
            self._scheduled = False
            self._send(msg)
