"""State machine tests: crossing, forwarding, returning, stuck keys."""

import time
import unittest

from mwob.controller import Controller, Mode
from mwob.layout import Arrangement, MachineLayout, Monitor, Point
from mwob.platform.fake import FakeBackend


def layout(mid, w, h):
    return MachineLayout(mid, mid.upper(), (Monitor(0, 0, w, h, mid, True),))


class ControllerTests(unittest.TestCase):
    def setUp(self):
        self.backend = FakeBackend(1920, 1080)
        self.sent: list[tuple[str, dict]] = []
        self.modes: list[tuple[str, str | None]] = []
        self.ctl = Controller(
            "a", self.backend, Arrangement(),
            send=lambda pid, msg: self.sent.append((pid, msg)),
            on_mode_change=lambda m, p: self.modes.append((m, p)),
        )
        self.ctl.set_peer_layout(layout("b", 1600, 900))

    # -- helpers -------------------------------------------------------- #
    def _enter(self, x=1910, y=540):
        self.backend.cursor_pos = Point(x, y)
        swallowed = self.ctl.on_mouse_move(20, 0)
        self.assertTrue(swallowed)
        self.assertEqual(self.ctl.mode, Mode.REMOTE)
        self.sent.clear()
        return self.sent

    # -- tests ---------------------------------------------------------- #
    def test_screen_speed_compensates_resolution(self):
        self.ctl._speed_mode = "screen"
        self.ctl._speed = 1.2
        self._enter()
        before = self.ctl.cursor
        self.ctl.on_mouse_move(120, 60)
        after = self.ctl.cursor
        self.assertAlmostEqual(after[0] - before[0], 120)
        self.assertAlmostEqual(after[1] - before[1], 60)

    def test_plain_move_is_not_swallowed(self):
        self.backend.cursor_pos = Point(100, 100)
        self.assertFalse(self.ctl.on_mouse_move(5, 5))
        self.assertEqual(self.ctl.mode, Mode.LOCAL)

    def test_edge_without_peer_is_not_swallowed(self):
        backend = FakeBackend(1920, 1080)
        solo = Controller("solo", backend, Arrangement(), send=lambda *a: None)
        backend.cursor_pos = Point(1910, 540)
        self.assertFalse(solo.on_mouse_move(100, 0))
        self.assertEqual(solo.mode, Mode.LOCAL)

    def test_crossing_enters_remote(self):
        self.backend.cursor_pos = Point(1910, 540)
        self.assertTrue(self.ctl.on_mouse_move(20, 0))
        self.assertEqual(self.ctl.mode, Mode.REMOTE)
        self.assertEqual(self.ctl.peer, "b")
        self.assertEqual(self.sent[0], ("b", {"t": "enter", "x": 0, "y": 540}))
        # local cursor parked exactly on the edge, cursor hidden
        self.assertEqual(self.backend.cursor(), Point(1919, 540))
        self.assertTrue(self.backend.hidden)
        self.assertEqual(self.modes[-1], (Mode.REMOTE, "b"))

    def test_remote_move_is_forwarded_and_swallowed(self):
        self._enter()
        self.assertTrue(self.ctl.on_mouse_move(100, 0))
        self.assertEqual(self.sent[-1], ("b", {"t": "move", "x": 100, "y": 540}))
        self.assertTrue(self.ctl.on_mouse_move(0, 50))
        self.assertEqual(self.sent[-1], ("b", {"t": "move", "x": 100, "y": 590}))

    def test_remote_move_is_clamped_to_peer_desktop(self):
        self._enter()
        self.ctl.on_mouse_move(5000, -5000)
        self.assertEqual(self.sent[-1], ("b", {"t": "move", "x": 1599, "y": 0}))

    def test_moving_back_returns_control(self):
        self._enter(y=540)
        self.ctl.on_mouse_move(100, 0)
        self.sent.clear()
        self.assertTrue(self.ctl.on_mouse_move(-200, 0))
        self.assertEqual(self.ctl.mode, Mode.LOCAL)
        self.assertIsNone(self.ctl.peer)
        kinds = [m["t"] for _, m in self.sent]
        self.assertEqual(kinds, ["leave"])
        self.assertEqual(self.backend.cursor(), Point(1919, 540))
        self.assertFalse(self.backend.hidden)

    def test_return_has_no_vertical_drift(self):
        self._enter(y=449)
        self.ctl.on_mouse_move(10, 0)   # remote (10, 449)
        self.ctl.on_mouse_move(-100, 0)
        self.assertEqual(self.backend.cursor(), Point(1919, 449))

    def test_entry_maps_proportionally_on_taller_peer(self):
        backend = FakeBackend(1920, 1080)
        sent: list[tuple[str, dict]] = []
        ctl = Controller("a", backend, Arrangement(),
                         send=lambda pid, msg: sent.append((pid, msg)))
        ctl.set_peer_layout(layout("c", 1920, 1440))
        backend.cursor_pos = Point(1910, 540)  # middle of the shared edge
        self.assertTrue(ctl.on_mouse_move(20, 0))
        enter = [m for _, m in sent if m["t"] == "enter"][0]
        self.assertEqual(enter["y"], 720)  # half way up a 1440 tall screen

    def test_buttons_and_wheel_forwarded(self):
        self._enter()
        self.assertTrue(self.ctl.on_button("left", True))
        self.assertTrue(self.ctl.on_wheel(-120))
        self.assertEqual(self.sent[-2], ("b", {"t": "button", "b": "left", "down": True}))
        self.assertEqual(self.sent[-1], ("b", {"t": "wheel", "d": -120, "h": False}))

    def test_buttons_pass_through_when_local(self):
        self.assertFalse(self.ctl.on_button("left", True))
        self.assertFalse(self.ctl.on_wheel(120))

    def test_keys_forwarded_only_when_remote(self):
        self.assertFalse(self.ctl.on_key(0x41, 30, True, False))
        self._enter()
        self.assertTrue(self.ctl.on_key(0x41, 30, True, False))
        self.assertEqual(self.sent[-1], ("b", {"t": "key", "vk": 0x41, "scan": 30,
                                               "down": True, "ext": False}))

    def test_hotkey_f12_releases_held_keys(self):
        self._enter()
        self.ctl.on_key(0x11, 0x1D, True, False)  # ctrl down
        self.ctl.on_key(0x12, 0x38, True, False)  # alt down
        self.sent.clear()
        self.assertTrue(self.ctl.on_key(0x7B, 0x58, True, False))  # F12
        self.assertEqual(self.ctl.mode, Mode.LOCAL)
        ups = [m for _, m in self.sent if m["t"] == "key" and not m["down"]]
        self.assertEqual({m["vk"] for m in ups}, {0x11, 0x12})
        self.assertIn(("b", {"t": "leave", "why": "hotkey"}), self.sent)

    def test_force_local_parks_cursor_at_exit_point(self):
        self._enter()
        self.ctl.on_mouse_move(300, 0)
        self.ctl.force_local("test")
        self.assertEqual(self.ctl.mode, Mode.LOCAL)
        self.assertEqual(self.backend.cursor(), Point(1919, 540))

    def test_peer_cursor_correction_only_when_clamped(self):
        self._enter()
        self.ctl.on_mouse_move(100, 100)
        self.ctl.on_peer_cursor(1400, 400, clamped=False)
        self.assertEqual(self.ctl.cursor, (100.0, 640.0))
        self.ctl.on_peer_cursor(1599, 400, clamped=True)
        self.assertEqual(self.ctl.cursor, (1599.0, 400.0))

    def test_peer_reclaim_returns_control(self):
        self._enter()
        self.ctl.on_peer_reclaimed()
        self.assertEqual(self.ctl.mode, Mode.LOCAL)

    def test_switch_to_centers_on_target(self):
        self.assertTrue(self.ctl.switch_to("b"))
        self.assertEqual(self.ctl.mode, Mode.REMOTE)
        entry = [m for _, m in self.sent if m["t"] == "enter"][0]
        self.assertEqual(entry["x"], 800)
        self.assertEqual(entry["y"], 450)

    def test_peer_removal_forces_local(self):
        self._enter()
        self.ctl.remove_peer("b")
        self.assertEqual(self.ctl.mode, Mode.LOCAL)

    def test_stall_releases_control(self):
        self._enter()
        self.ctl.note_peer_alive("b")
        now = time.monotonic()
        self.assertFalse(self.ctl.check_stall(now, 1.5))
        self.assertTrue(self.ctl.check_stall(now + 2.0, 1.5))
        self.assertEqual(self.ctl.mode, Mode.LOCAL)

    def test_stall_is_ignored_when_local(self):
        self.assertFalse(self.ctl.check_stall(time.monotonic() + 100, 1.5))
        self.assertEqual(self.ctl.stall_seconds(), 0.0)

    def test_other_peers_do_not_refresh_the_watchdog(self):
        self._enter()
        self.ctl._peer_alive = time.monotonic() - 5.0
        self.ctl.note_peer_alive("someone-else")
        self.assertTrue(self.ctl.check_stall(time.monotonic(), 1.5))

    def test_stall_releases_pressed_keys(self):
        self._enter()
        self.ctl.on_key(0x11, 0x1D, True, False)
        self.ctl.note_peer_alive("b")
        self.sent.clear()
        self.ctl.check_stall(time.monotonic() + 5, 1.5)
        ups = [m for _, m in self.sent if m.get("t") == "key" and not m["down"]]
        self.assertEqual([m["vk"] for m in ups], [0x11])

    def test_diagonal_corner_picks_dominant_axis(self):
        self.backend.cursor_pos = Point(1910, 500)
        self.ctl.on_mouse_move(50, 8)   # more x than y -> RIGHT
        self.assertEqual(self.ctl.peer, "b")
        self.ctl.force_local("test")
        self.backend.cursor_pos = Point(1910, 1070)
        self.ctl.on_mouse_move(2, 50)   # more y -> DOWN, no peer below
        self.assertEqual(self.ctl.mode, Mode.LOCAL)


if __name__ == "__main__":
    unittest.main()
