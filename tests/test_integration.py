"""End to end test: two agents, real TCP on loopback, fake screens.

This drives the exact production path - controller -> link -> handshake ->
sealed frames -> executor -> injection backend - and only replaces the OS.
"""

import asyncio
import logging
import time
import threading
import unittest

from mwob import protocol
from mwob.agent import Agent
from mwob.config import Config
from mwob.controller import Mode
from mwob.crypto import psk_from_security_key
from mwob.layout import Point
from mwob.net import Link
from mwob.platform.fake import FakeBackend

KEY = "TEST-KEY-1234"

# the "wrong key rejected" test produces an expected warning; keep test output clean
logging.getLogger("mwob").setLevel(logging.CRITICAL)


async def wait_until(predicate, timeout=3.0, interval=0.01):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(interval)
    return False


class LoopbackTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.b_screen = FakeBackend(1600, 900, name="B")
        self.b = Agent(Config(machine_id="b", name="B", port=0, key=KEY), self.b_screen)
        await self.b.start()
        self.port = self.b._server.sockets[0].getsockname()[1]

        self.a_screen = FakeBackend(1920, 1080, name="A")
        self.a = Agent(
            Config(machine_id="a", name="A", port=0, key=KEY,
                   peers=[("127.0.0.1", self.port)]),
            self.a_screen,
        )
        await self.a.start()
        ok = await wait_until(lambda: "b" in self.a._links and "a" in self.b._links)
        self.assertTrue(ok, "handshake did not complete")

    async def asyncTearDown(self):
        self.a.stop()
        self.b.stop()
        await asyncio.sleep(0)

    # ------------------------------------------------------------------ #
    async def test_disconnect_aborts_rtt_and_forgets_old_sample(self):
        await self.a.measure_rtt("b", 1)
        self.assertIsNotNone(self.a.rtt_ms("b"))
        link = self.a._links["b"]
        link.post = lambda msg: None
        probe = asyncio.create_task(self.a.measure_rtt("b"))
        await asyncio.sleep(0)
        self.assertTrue(self.a._pong_waiters)
        link.close("test disconnect")
        self.assertIsNone(await asyncio.wait_for(probe, 0.5))
        self.assertIsNone(self.a.rtt_ms("b"))
        self.assertFalse(self.a._pong_waiters)

    async def test_cancel_probe_releases_waiter(self):
        self.a._links["b"].post = lambda msg: None
        probe = asyncio.create_task(self.a.measure_rtt("b"))
        await asyncio.sleep(0)
        probe.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await probe
        self.assertFalse(self.a._pong_waiters)

    async def test_layouts_are_exchanged(self):
        self.assertEqual(self.a.controller.layouts()["b"].virtual_rect.width, 1600)
        self.assertEqual(self.b.controller.layouts()["a"].virtual_rect.height, 1080)
        await wait_until(lambda: self.a.controller.neighbours())
        self.assertEqual(self.a.controller.neighbours(), {"right": "b"})

    async def test_cross_forward_return(self):
        self.a_screen.cursor_pos = Point(1910, 540)
        self.assertTrue(self.a.controller.on_mouse_move(20, 0))
        self.assertEqual(self.a.controller.mode, Mode.REMOTE)
        self.assertTrue(await wait_until(lambda: self.b_screen.cursor() == Point(0, 540)))
        self.assertTrue(self.b.executor.active)

        # pointer movement lands on the peer's screen 1:1
        self.a.controller.on_mouse_move(100, 120)
        self.assertTrue(await wait_until(lambda: self.b_screen.cursor() == Point(100, 660)))

        # buttons, wheel and keys are replayed through the executor
        self.a.controller.on_button("left", True)
        self.a.controller.on_button("left", False)
        self.a.controller.on_wheel(-120)
        self.a.controller.on_key(0x41, 30, True, False)
        self.a.controller.on_key(0x41, 30, False, False)
        self.assertTrue(await wait_until(
            lambda: self.b_screen.buttons == [("left", True), ("left", False)]))
        self.assertEqual(self.b_screen.wheels, [(-120, False)])
        self.assertTrue(await wait_until(
            lambda: self.b_screen.keys == [(0x41, 30, True, False), (0x41, 30, False, False)]))

        # walking back across the shared edge returns control
        self.a.controller.on_mouse_move(-400, 0)
        self.assertEqual(self.a.controller.mode, Mode.LOCAL)
        self.assertEqual(self.a_screen.cursor(), Point(1919, 660))
        self.assertTrue(await wait_until(lambda: not self.b.executor.active))

    async def test_control_works_in_both_directions(self):
        # a (id "a") is left of b (id "b"); first a drives b ...
        self.a_screen.cursor_pos = Point(1910, 400)
        self.assertTrue(self.a.controller.on_mouse_move(20, 0))
        self.assertEqual(self.a.controller.mode, Mode.REMOTE)
        self.assertEqual(self.a.controller.peer, "b")
        self.assertTrue(await wait_until(lambda: self.b.executor.active))

        # ... release, then the *reverse* direction must work too: b drives a
        self.a.controller.force_local("test")
        self.assertTrue(await wait_until(lambda: not self.b.executor.active))

        self.b_screen.cursor_pos = Point(10, 300)
        self.assertTrue(self.b.controller.on_mouse_move(-20, 0))
        self.assertEqual(self.b.controller.mode, Mode.REMOTE)
        self.assertEqual(self.b.controller.peer, "a")
        self.assertTrue(await wait_until(lambda: self.a.executor.active))
        self.assertEqual(await wait_until(lambda: self.a_screen.cursor() == Point(1919, 360)), True)

    async def test_peer_takes_its_mouse_back(self):
        self.a_screen.cursor_pos = Point(1910, 100)
        self.a.controller.on_mouse_move(20, 0)
        self.assertTrue(await wait_until(lambda: self.b.executor.active))

        # physical input on B (the hook would deliver this; fake it directly)
        swallowed = self.b.executor.on_local_input()
        self.assertFalse(swallowed)  # reclaim policy: local user wins
        self.assertTrue(await wait_until(lambda: self.a.controller.mode == Mode.LOCAL))

    async def test_clipboard_syncs_once_without_echo(self):
        self.a_screen.set_clipboard_text("hello from A")
        self.assertTrue(await wait_until(lambda: self.b_screen.clipboard == "hello from A"))
        await asyncio.sleep(0.8)
        self.assertEqual(self.b_screen.clipboard, "hello from A")
        self.assertEqual(self.a_screen.clipboard, "hello from A")

        self.b_screen.set_clipboard_text("reply from B")
        self.assertTrue(await wait_until(lambda: self.a_screen.clipboard == "reply from B"))

    async def test_wrong_key_is_rejected(self):
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        link = Link(
            asyncio.get_running_loop(), reader, writer,
            is_client=True, psk=psk_from_security_key("WRONG-KEY"),
            local_machine={"id": "x", "name": "X", "layout": None},
            on_message=lambda _l, _m: None, on_close=lambda _l, _r: None,
        )
        with self.assertRaises(protocol.ProtocolError):
            await link.establish()
        writer.close()

    async def test_keepalive_keeps_a_remote_session_alive(self):
        self.a_screen.cursor_pos = Point(1910, 200)
        self.a.controller.on_mouse_move(20, 0)
        self.assertEqual(self.a.controller.mode, Mode.REMOTE)
        await asyncio.sleep(1.2)
        # the executor sends an "alive" cursor update twice a second
        self.assertLess(self.a.controller.stall_seconds(), 1.0)
        self.assertEqual(self.a.controller.mode, Mode.REMOTE)

    async def test_frozen_network_releases_the_mouse(self):
        self.a_screen.cursor_pos = Point(1910, 500)
        self.a.controller.on_mouse_move(20, 0)
        self.assertEqual(self.a.controller.mode, Mode.REMOTE)
        self.assertTrue(await wait_until(lambda: self.b.executor.active))

        # simulate a cable pulled / wifi gone: the socket stays open but no
        # frame is processed any more.  TCP would take minutes to notice.
        for task in list(self.a._links["b"]._tasks):
            task.cancel()

        self.assertTrue(await wait_until(
            lambda: self.a.controller.mode == Mode.LOCAL, timeout=4.0))
        # and the user is left with a usable local cursor, not a hidden one
        self.assertFalse(self.a_screen.hidden)

    async def test_move_rate_is_capped_on_the_wire(self):
        calls = 0
        original = self.b.executor.move

        def counting(x, y):
            nonlocal calls
            calls += 1
            original(x, y)

        self.b.executor.move = counting
        self.a.controller.switch_to("b")
        self.assertTrue(await wait_until(lambda: self.b_screen.cursor().x == 800))
        start_x = self.b_screen.cursor().x

        t0 = time.perf_counter()
        for _ in range(200):
            self.a.controller.on_mouse_move(1, 0)
            await asyncio.sleep(0.001)
        elapsed = time.perf_counter() - t0
        await asyncio.sleep(0.1)

        # without the throttle this would be ~200 packets
        self.assertLessEqual(calls, 250 * elapsed + 6)
        self.assertGreater(calls, 5)
        # and the final position still arrives
        self.assertEqual(self.b_screen.cursor().x, start_x + 200)

    async def test_click_follows_pending_move(self):
        link = self.a._links["b"]
        link._moves._interval = 1.0
        clicked_at = []
        self.b_screen.inject_button = lambda *_: clicked_at.append(self.b_screen.cursor())
        link.post(protocol.enter(0, 0))
        link.post(protocol.move(10, 10))
        link.post(protocol.move(20, 20))
        link.post(protocol.button("left", True))
        link.post(protocol.move(30, 30))
        self.assertTrue(await wait_until(lambda: bool(clicked_at)))
        self.assertEqual(clicked_at, [Point(20, 20)])
        self.assertTrue(await wait_until(lambda: self.b_screen.cursor() == Point(30, 30)))

    async def test_shutdown_cancels_incomplete_handshake_and_releases_port(self):
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        await asyncio.sleep(0.05)
        await asyncio.wait_for(self.b.aclose(), 4)
        self.assertFalse(self.b._incoming)
        self.assertEqual(await asyncio.wait_for(reader.read(), 1), b"")
        writer.close()
        await writer.wait_closed()
        replacement = await asyncio.start_server(lambda r, w: w.close(),
                                                 "127.0.0.1", self.port)
        replacement.close()
        await replacement.wait_closed()

    async def test_hook_does_not_wait_for_network_input_lock(self):
        entered = threading.Event()
        release = threading.Event()
        def hold_lock():
            with self.a.controller._lock:
                entered.set()
                release.wait(2)
        thread = threading.Thread(target=hold_lock)
        thread.start()
        self.assertTrue(entered.wait(1))
        try:
            started = time.perf_counter()
            self.assertFalse(self.a._on_local_move(1, 0))
            self.assertLess(time.perf_counter() - started, 0.1)
        finally:
            release.set()
            thread.join(1)

    async def test_latency_probe(self):
        stats = await self.a.measure_rtt("b", count=5, interval=0.01)
        self.assertIsNotNone(stats)
        self.assertEqual(stats["count"], 5)
        self.assertLess(stats["avg"], 50.0)

    async def test_link_drop_returns_control(self):
        self.a_screen.cursor_pos = Point(1910, 300)
        self.a.controller.on_mouse_move(20, 0)
        self.assertEqual(self.a.controller.mode, Mode.REMOTE)
        self.b._links["a"].close("test drop")
        self.assertTrue(await wait_until(lambda: self.a.controller.mode == Mode.LOCAL))


class MutualDialTests(unittest.IsolatedAsyncioTestCase):
    """Both machines dial each other (typical with discovery): the two ends
    must agree on exactly one surviving TCP connection."""

    async def test_both_sides_dialing_ends_with_one_link(self):
        a_screen = FakeBackend(1920, 1080, name="A")
        a = Agent(Config(machine_id="a", name="A", port=0, key=KEY), a_screen)
        await a.start()
        port_a = a._server.sockets[0].getsockname()[1]

        b_screen = FakeBackend(1920, 1080, name="B")
        b = Agent(Config(machine_id="b", name="B", port=0, key=KEY,
                         peers=[("127.0.0.1", port_a)]), b_screen)
        await b.start()
        port_b = b._server.sockets[0].getsockname()[1]

        loop = asyncio.get_running_loop()
        a._tasks.append(loop.create_task(a._dial_forever("127.0.0.1", port_b)))
        try:
            self.assertTrue(await wait_until(
                lambda: "b" in a._links and "a" in b._links, timeout=6.0))
            await asyncio.sleep(1.5)
            self.assertEqual(len(a._links), 1)
            self.assertEqual(len(b._links), 1)
            self.assertFalse(a._links["b"].closed)
            self.assertFalse(b._links["a"].closed)

            # the surviving socket still carries input
            a_screen.cursor_pos = Point(1910, 400)
            a.controller.on_mouse_move(20, 0)
            self.assertTrue(await wait_until(
                lambda: b_screen.cursor() == Point(0, 400)))
        finally:
            a.stop()
            b.stop()
            await asyncio.sleep(0)


if __name__ == "__main__":
    unittest.main()
