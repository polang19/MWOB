"""Executor must never block its caller on SendInput.

The executor is driven from the asyncio loop thread (via the reader).  If a
backend injection stalls (a slow hook, a driver, a second instance - all seen in
the wild), the loop must keep running so "停止" still works and the listening
port is released.  Injection therefore runs on a dedicated worker thread; the
public methods only enqueue and return.
"""

import threading
import time
import unittest

from mwob.executor import Executor
from mwob.layout import Point, Rect


class GatedBackend:
    """set_cursor blocks until the test releases the gate."""

    def __init__(self) -> None:
        self.gate = threading.Event()
        self.started = threading.Event()
        self.moves = 0
        self.buttons: list[tuple[str, bool]] = []

    def set_cursor(self, x, y):
        self.moves += 1
        self.started.set()
        self.gate.wait(2.0)

    def inject_button(self, name, down):
        self.buttons.append((name, down))

    def inject_wheel(self, delta, horizontal=False):
        pass

    def inject_key(self, vk, scan, down, extended):
        pass

    def cursor(self):
        return Point(0, 0)

    def virtual_rect(self):
        return Rect(0, 0, 1920, 1080)


class ExecutorNonBlockingTests(unittest.TestCase):
    def test_move_returns_immediately_while_injection_is_stuck(self):
        backend = GatedBackend()
        ex = Executor(backend, send=lambda pid, msg: None)
        try:
            ex.enter("b", 0, 0)            # worker now blocks inside set_cursor
            self.assertTrue(backend.started.wait(1.0))

            t0 = time.perf_counter()
            for i in range(100):
                ex.move(i, i)              # must only enqueue
                ex.button("left", True)
            elapsed = time.perf_counter() - t0

            # 100 moves + 100 buttons in well under the 2s the worker is stuck
            self.assertLess(elapsed, 0.5)
            # and the loop thread was never the one blocked
            self.assertEqual(backend.buttons, [])  # worker is stuck, hasn't run them
        finally:
            backend.gate.set()             # release the worker so it can drain
            ex.close()

    def test_injection_still_happens_and_preserves_order(self):
        backend = GatedBackend()
        backend.gate.set()                 # never blocks
        ex = Executor(backend, send=lambda pid, msg: None)
        try:
            ex.enter("b", 0, 0)
            for i in range(10):
                ex.button("left", True)
            deadline = time.monotonic() + 2.0
            while len(backend.buttons) < 10 and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(backend.buttons, [("left", True)] * 10)
            self.assertGreaterEqual(backend.moves, 1)  # the enter() cursor move ran
        finally:
            ex.close()


if __name__ == "__main__":
    unittest.main()
