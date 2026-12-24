"""Config file parsing (JSON) and CLI argument mapping."""

import json
import os
import tempfile
import unittest

from mwob.config import Config


class ConfigTests(unittest.TestCase):
    def write(self, data: dict) -> str:
        fd, path = tempfile.mkstemp(suffix=".json")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        self.addCleanup(os.unlink, path)
        return path

    def test_full_file(self):
        path = self.write({
            "machine_id": "pc-a", "name": "A", "port": 45900, "key": "K",
            "peers": ["10.0.0.5:45900", {"host": "10.0.0.6", "port": 46000}],
            "positions": {"pc-a": [0, 0], "pc-b": [1, 0]},
            "local_policy": "block", "speed": 1.25,
            "clipboard": False, "discover": True,
        })
        cfg = Config.from_file(path)
        self.assertEqual(cfg.machine_id, "pc-a")
        self.assertEqual(cfg.peers, [("10.0.0.5", 45900), ("10.0.0.6", 46000)])
        self.assertEqual(cfg.positions, {"pc-a": (0, 0), "pc-b": (1, 0)})
        self.assertEqual(cfg.local_policy, "block")
        self.assertAlmostEqual(cfg.speed, 1.25)
        self.assertFalse(cfg.clipboard)
        self.assertTrue(cfg.discover)

    def test_defaults(self):
        path = self.write({"key": "K"})
        cfg = Config.from_file(path)
        self.assertEqual(cfg.port, 45870)
        self.assertEqual(cfg.name, cfg.machine_id)
        self.assertEqual(cfg.peers, [])

    def test_overrides(self):
        path = self.write({"key": "K", "port": 1000})
        cfg = Config.from_file(path, port=2000, name="X")
        self.assertEqual(cfg.port, 2000)
        self.assertEqual(cfg.name, "X")


if __name__ == "__main__":
    unittest.main()
