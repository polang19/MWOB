"""Latency benchmark: where do the milliseconds actually go?

1. software floor: two agents, loopback TCP, fake screens - measures the whole
   Python pipeline (hook arithmetic -> outbox -> crypto -> TCP -> decode ->
   executor), with no OS input layer at all.
2. real injection: one agent pair on this desktop, measures the time from
   "controller decides to move" to "the real pointer arrived".

    python -m tools.bench
"""

from __future__ import annotations

import asyncio
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mwob.agent import Agent
from mwob.config import Config
from mwob.layout import Point
from mwob.platform.fake import FakeBackend

KEY = "BENCH"


def report(name: str, samples: list[float]) -> None:
    samples = sorted(samples)
    n = len(samples)
    p = lambda q: samples[min(n - 1, int(n * q))] * 1000
    print(f"{name:<28} n={n:<5} min={samples[0]*1000:6.2f}ms  "
          f"p50={p(.50):6.2f}ms  p95={p(.95):6.2f}ms  p99={p(.99):6.2f}ms  "
          f"max={samples[-1]*1000:6.2f}ms")


async def twin_agents() -> tuple[Agent, Agent, FakeBackend, FakeBackend]:
    b_screen = FakeBackend(1600, 900, name="B")
    b = Agent(Config(machine_id="bench-b", name="B", port=0, key=KEY), b_screen)
    await b.start()
    port = b._server.sockets[0].getsockname()[1]
    a_screen = FakeBackend(1920, 1080, name="A")
    a = Agent(Config(machine_id="bench-a", name="A", port=0, key=KEY,
                     peers=[("127.0.0.1", port)]), a_screen)
    await a.start()
    for _ in range(500):
        if "bench-b" in a._links and "bench-a" in b._links:
            return a, b, a_screen, b_screen
        await asyncio.sleep(0.01)
    raise RuntimeError("peers never linked")


async def bench_one_way() -> None:
    a, b, a_screen, b_screen = await twin_agents()
    try:
        # enter remote mode through the real controller path
        a_screen.cursor_pos = Point(1910, 300)
        assert a.controller.on_mouse_move(20, 0)
        for _ in range(500):
            if b_screen.cursor() == Point(0, 300):
                break
            await asyncio.sleep(0.005)

        samples: list[float] = []
        for i in range(300):
            if b_screen.cursor().x >= 1400:
                a.controller.on_mouse_move(-1200, 0)
                await asyncio.sleep(0.02)
            before = b_screen.cursor()
            a.controller.on_mouse_move(10, 0)
            t0 = time.perf_counter()
            while b_screen.cursor() == before:
                await asyncio.sleep(0)
            samples.append(time.perf_counter() - t0)
        print("\n--- loopback: hook decision -> pixel applied on peer ---")
        report("one-way (software only)", samples)
    finally:
        a.stop()
        b.stop()
        await asyncio.sleep(0.05)


def bench_real_injection() -> None:
    from mwob.platform.win32 import Win32Backend

    backend = Win32Backend()
    original = backend.cursor()
    vr = backend.virtual_rect()
    print(f"\n--- real desktop {vr.width}x{vr.height} ---")

    # pure SendInput cost: place the pointer, then move it by 1px 200 times
    backend.set_cursor(600, 400)
    time.sleep(0.05)
    samples = []
    for i in range(200):
        before = backend.cursor().x
        t0 = time.perf_counter()
        backend.set_cursor(before + 1, 400)
        while backend.cursor().x == before:
            pass
        samples.append(time.perf_counter() - t0)
        if i % 40 == 39:
            backend.set_cursor(600, 400)
            time.sleep(0.02)
    print("--- SendInput absolute move -> GetCursorPos sees it ---")
    report("real injection (no network)", samples)
    backend.set_cursor(*original)


async def bench_rate() -> None:
    """How many packets does a 1 kHz input stream actually produce?"""
    a, b, a_screen, b_screen = await twin_agents()
    try:
        calls = 0
        original = b.executor.move

        def counting(x, y):
            nonlocal calls
            calls += 1
            original(x, y)

        b.executor.move = counting
        a.controller.switch_to("bench-b")
        await asyncio.sleep(0.2)
        calls = 0
        t0 = time.perf_counter()
        for i in range(1000):
            a.controller.on_mouse_move(1 if i % 2 == 0 else -1, 0)
            await asyncio.sleep(0.001)
        elapsed = time.perf_counter() - t0
        await asyncio.sleep(0.1)
        print("\n--- wire rate (input loop paced at ~1 kHz) ---")
        print(f"1000 events in {elapsed:.2f}s -> {calls} packets "
              f"({calls / max(elapsed, 1e-9):.0f} packets/s)")
    finally:
        a.stop()
        b.stop()
        await asyncio.sleep(0.05)


def main() -> int:
    asyncio.run(bench_one_way())
    asyncio.run(bench_rate())
    if sys.platform == "win32":
        bench_real_injection()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
