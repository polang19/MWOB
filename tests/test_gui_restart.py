import sys
import unittest
from unittest.mock import Mock


@unittest.skipUnless(sys.platform == "win32", "Windows GUI")
class RestartTests(unittest.TestCase):
    def test_previous_worker_cannot_stop_new_worker(self):
        from mwob.gui import App
        app = Mock(running=True)
        previous = Mock()
        App._request_stop(app, previous)
        App._stop_watchdog(app, previous)
        app.loop.call_soon_threadsafe.assert_not_called()
        app.root.after.assert_not_called()
        app._finalize_stopped.assert_not_called()
