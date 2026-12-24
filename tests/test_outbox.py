"""Outgoing queue behaviour: coalescing, priority, caps."""

import unittest

from mwob.outbox import Outbox


def move(x, y=0):
    return {"t": "move", "x": x, "y": y}


def button(down=True):
    return {"t": "button", "b": "left", "down": down}


class OutboxTests(unittest.TestCase):
    def test_moves_coalesce_to_latest(self):
        ob = Outbox()
        for i in range(50):
            ob.put(move(i))
        batch = ob.take()
        self.assertEqual(batch, [move(49)])
        self.assertEqual(ob.pending(), 0)

    def test_coalescing_stops_at_other_messages(self):
        ob = Outbox()
        ob.put(move(1))
        ob.put(button(True))
        ob.put(move(2))
        ob.put(move(3))
        self.assertEqual(ob.take(), [move(1), button(True), move(3)])

    def test_clipboard_goes_after_control_and_one_per_batch(self):
        ob = Outbox()
        ob.put({"t": "clip", "k": "text", "d": "a" * 1000})
        ob.put(move(7))
        batch = ob.take()
        self.assertEqual(batch[0], move(7))
        self.assertEqual(batch[-1]["t"], "clip")
        self.assertEqual(len(batch), 2)

    def test_clipboard_queue_is_capped(self):
        ob = Outbox(max_clip=2)
        for i in range(5):
            ob.put({"t": "clip", "k": "text", "d": str(i)})
        seen = []
        while ob.has_clip():
            seen += [m for m in ob.take() if m["t"] == "clip"]
        self.assertEqual([m["d"] for m in seen], ["3", "4"])

    def test_control_queue_is_bounded_and_drops_moves_first(self):
        ob = Outbox(max_control=10)
        for i in range(20):
            ob.put(button(i % 2 == 0))
        # buttons are never dropped until there is no move left
        self.assertEqual(len(ob.take()), 10)
        self.assertGreater(ob.dropped, 0)

    def test_became_non_empty_only_on_first(self):
        ob = Outbox()
        self.assertTrue(ob.put(move(1))[1])
        self.assertFalse(ob.put(move(2))[1])
        ob.take()
        self.assertTrue(ob.put(move(3))[1])

    def test_clear(self):
        ob = Outbox()
        ob.put(move(1))
        ob.put({"t": "clip", "k": "text", "d": "x"})
        ob.clear()
        self.assertEqual(ob.pending(), 0)
        self.assertEqual(ob.take(), [])


if __name__ == "__main__":
    unittest.main()
