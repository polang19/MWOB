"""Geometry tests: placement, edge detection, proportional mapping."""

import unittest

from mwob.layout import (
    Arrangement,
    Direction,
    MachineLayout,
    Monitor,
    Point,
    Rect,
)


def one_screen(mid: str, w: int, h: int, name: str = "") -> MachineLayout:
    return MachineLayout(mid, name or mid, (Monitor(0, 0, w, h, name or mid, True),))


class RectTests(unittest.TestCase):
    def test_contains_is_half_open(self):
        r = Rect(0, 0, 1920, 1080)
        self.assertTrue(r.contains(0, 0))
        self.assertTrue(r.contains(1919, 1079))
        self.assertFalse(r.contains(1920, 500))
        self.assertFalse(r.contains(500, 1080))

    def test_clamp(self):
        r = Rect(-100, -50, 100, 50)
        self.assertEqual(r.clamp(-999, 999), (-100, 49))
        self.assertEqual(r.clamp(0, 0), (0, 0))


class ArrangementTests(unittest.TestCase):
    def setUp(self):
        self.a = one_screen("a", 1920, 1080)
        self.b = one_screen("b", 1920, 1080)
        self.arr = Arrangement()

    def test_auto_row_is_sorted(self):
        layouts = {"b": self.b, "a": self.a}
        pos = self.arr.positions_for(layouts)
        self.assertEqual(pos, {"a": (0, 0), "b": (1, 0)})
        rects = self.arr.resolve(layouts)
        self.assertEqual(rects["a"], Rect(0, 0, 1920, 1080))
        self.assertEqual(rects["b"], Rect(1920, 0, 3840, 1080))

    def test_explicit_positions_win(self):
        arr = Arrangement({"a": (1, 0), "b": (0, 0)})
        rects = arr.resolve({"a": self.a, "b": self.b})
        self.assertEqual(rects["b"].left, 0)
        self.assertEqual(rects["a"].left, 1920)

    def test_neighbours(self):
        layouts = {"a": self.a, "b": self.b}
        self.assertEqual(self.arr.neighbours(layouts, "a"), {Direction.RIGHT: "b"})
        self.assertEqual(self.arr.neighbours(layouts, "b"), {Direction.LEFT: "a"})

    def test_cross_right(self):
        layouts = {"a": self.a, "b": self.b}
        c = self.arr.cross(layouts, "a", Direction.RIGHT, 1919, 540)
        self.assertIsNotNone(c)
        self.assertEqual(c.peer_id, "b")
        self.assertEqual(c.entry, Point(0, 540))
        self.assertIs(c.return_dir, Direction.LEFT)
        self.assertAlmostEqual(c.rel, 0.5)

    def test_no_crossing_when_edges_do_not_overlap(self):
        tall = one_screen("a", 1920, 1080)
        short = one_screen("b", 1920, 400)
        layouts = {"a": tall, "b": short}
        # b occupies y 0..400 next to a; at y=900 there is nothing to the right
        self.assertIsNone(self.arr.cross(layouts, "a", Direction.RIGHT, 1919, 900))
        self.assertIsNotNone(self.arr.cross(layouts, "a", Direction.RIGHT, 1919, 300))

    def test_proportional_mapping_on_mixed_heights(self):
        small = one_screen("a", 1920, 1080)
        big = one_screen("b", 1920, 1440)
        layouts = {"a": small, "b": big}
        c = self.arr.cross(layouts, "a", Direction.RIGHT, 1919, 1080 - 1)
        self.assertIsNotNone(c)
        # bottom of the shared edge maps to the bottom of the taller screen
        self.assertGreater(c.entry.y, 1400)
        top = self.arr.cross(layouts, "a", Direction.RIGHT, 1919, 0)
        self.assertEqual(top.entry.y, 0)

    def test_warp_is_the_inverse_of_cross(self):
        layouts = {"a": self.a, "b": one_screen("b", 1600, 900)}
        for y in (0, 100, 450, 899):
            c = self.arr.cross(layouts, "a", Direction.RIGHT, 1919, y)
            self.assertIsNotNone(c, y)
            rel = (c.entry.y - 0) / 900
            back = self.arr.warp(layouts, "b", "a", Direction.LEFT, rel)
            self.assertEqual(back.x, 1919)
            self.assertLessEqual(abs(back.y - y), 1)

    def test_direction_to(self):
        layouts = {"a": self.a, "b": self.b}
        self.assertIs(self.arr.direction_to(layouts, "a", "b"), Direction.RIGHT)
        self.assertIs(self.arr.direction_to(layouts, "b", "a"), Direction.LEFT)

    def test_stacked_rows_do_not_touch_sideways(self):
        arr = Arrangement({"a": (0, 0), "b": (0, 1)})
        layouts = {"a": self.a, "b": self.b}
        self.assertEqual(arr.neighbours(layouts, "a"), {Direction.DOWN: "b"})
        c = arr.cross(layouts, "a", Direction.DOWN, 400, 1079)
        self.assertIsNotNone(c)
        self.assertEqual(c.entry.y, 0)
        self.assertEqual(c.entry.x, 400)

    def test_multi_monitor_virtual_desktop(self):
        dual = MachineLayout("a", "A", (
            Monitor(-1920, 0, 1920, 1080, r"\\.\DISPLAY2", False),
            Monitor(0, 0, 1920, 1080, r"\\.\DISPLAY1", True),
        ))
        self.assertEqual(dual.virtual_rect, Rect(-1920, 0, 1920, 1080))
        layouts = {"a": dual, "b": one_screen("b", 1920, 1080)}
        c = Arrangement().cross(layouts, "a", Direction.RIGHT, 1919, 500)
        self.assertIsNotNone(c)
        self.assertEqual(c.entry, Point(0, 500))

    def test_negative_origin_monitors_cross_left(self):
        left = MachineLayout("b", "B", (Monitor(0, 0, 1920, 1080, "b", True),))
        right = MachineLayout("a", "A", (Monitor(-1920, 0, 1920, 1080, "a", True),))
        # a's virtual desktop starts at -1920, so its left edge is -1920
        layouts = {"a": right, "b": left}
        arr = Arrangement({"b": (0, 0), "a": (1, 0)})
        c = arr.cross(layouts, "a", Direction.LEFT, -1920, 300)
        self.assertIsNotNone(c)
        self.assertEqual(c.peer_id, "b")
        self.assertEqual(c.entry.x, 1919)


if __name__ == "__main__":
    unittest.main()
