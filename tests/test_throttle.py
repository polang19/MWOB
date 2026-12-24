"""MoveThrottle: immediate when idle, capped under load, never loses the end."""

import asyncio
import time
import unittest

from mwob.outbox import MoveThrottle


def mv(x, y=0):
    return {"t": "move", "x": x, "y": y}


class MoveThrottleTests(unittest.IsolatedAsyncioTestCase):
    async def test_idle_move_goes_out_immediately(self):
        got = []
        th = MoveThrottle(0.004, got.append, asyncio.get_running_loop())
        th.submit(mv(1))
        # sent synchronously from the caller - no event-loop hop at all
        self.assertEqual(got, [mv(1)])

    async def test_burst_collapses_to_the_latest_position(self):
        got = []
        th = MoveThrottle(0.05, got.append, asyncio.get_running_loop())
        for i in range(200):
            th.submit(mv(i))
        await asyncio.sleep(0.01)
        self.assertLessEqual(len(got), 2)
        await asyncio.sleep(0.08)
        self.assertEqual(got[-1]["x"], 199)   # trailing flush keeps the end

    async def test_rate_is_capped(self):
        got = []
        th = MoveThrottle(0.01, got.append, asyncio.get_running_loop())
        t0 = time.perf_counter()
        while time.perf_counter() - t0 < 0.2:
            th.submit(mv(1))
            await asyncio.sleep(0.001)
        elapsed = time.perf_counter() - t0
        self.assertLessEqual(len(got), 100 * elapsed + 4)   # 100 Hz cap
        self.assertGreaterEqual(len(got), 6)

    async def test_clear_drops_pending(self):
        got = []
        th = MoveThrottle(0.05, got.append, asyncio.get_running_loop())
        th.submit(mv(1))   # due immediately
        th.submit(mv(2))   # held back by the rate limit
        th.clear()
        await asyncio.sleep(0.1)
        self.assertEqual(got, [mv(1)])


if __name__ == "__main__":
    unittest.main()
