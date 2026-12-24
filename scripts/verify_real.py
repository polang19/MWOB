"""Real-desktop smoke test: no hooks, no suppression - just the actual
network path and real SendInput injection, on this machine.

Two agents run in one process (A dials B).  A's controller is driven directly
(bypassing the hook) so nothing swallows the user's input; B injects into the
real desktop with Win32Backend.  The pointer is moved and restored.

    python scripts\\verify_real.py
"""

import asyncio
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mwob.agent import Agent
from mwob.config import Config
from mwob.controller import Mode
from mwob.layout import Point
from mwob.platform.win32 import Win32Backend


async def main() -> int:
    backend = Win32Backend()
    original = backend.cursor()
    print(f"real desktop {backend.virtual_rect()}, cursor starts at {original}")
    if backend.virtual_rect().width < 400:
        print("desktop too small for the probe")
        return 2

    b = Agent(Config(machine_id="probe-b", name="B", port=0, key="PROBE", clipboard=False), backend)
    await b.start()
    port = b._server.sockets[0].getsockname()[1]
    a = Agent(Config(machine_id="probe-a", name="A", port=0, key="PROBE",
                     peers=[("127.0.0.1", port)], clipboard=False), backend)
    await a.start()

    try:
        for _ in range(300):
            if "probe-b" in a._links and a.controller.layouts().get("probe-b"):
                break
            await asyncio.sleep(0.01)
        else:
            print("FAILED: peers never linked")
            return 1

        vr = backend.virtual_rect()
        backend.set_cursor(vr.right - 3, 300)
        crossed = a.controller.on_mouse_move(20, 0)
        print(f"crossing at the right edge -> {a.controller.mode} (swallowed={crossed})")
        if a.controller.mode != Mode.REMOTE:
            print("FAILED: did not enter remote mode")
            return 1

        await asyncio.sleep(0.15)
        print(f"peer cursor after enter: {backend.cursor()}")

        a.controller.on_mouse_move(700, 240)
        await asyncio.sleep(0.2)
        got = backend.cursor()
        print(f"after forwarding +700,+240 the real pointer is {got}")
        ok_move = abs(got.x - 700) <= 2 and abs(got.y - 540) <= 2

        a.controller.on_button("left", True)
        a.controller.on_button("left", False)
        a.controller.on_wheel(-120)
        await asyncio.sleep(0.05)

        a.controller.on_mouse_move(-2000, 0)
        await asyncio.sleep(0.1)
        back = a.controller.mode == Mode.LOCAL
        print(f"walking back -> {a.controller.mode}")
        print(f"pointer restored to {backend.cursor()}")
        return 0 if (ok_move and back) else 1
    finally:
        a.stop()
        b.stop()
        await asyncio.sleep(0.05)
        backend.set_cursor(*original)
        print(f"cleanup: pointer back at {backend.cursor()}")


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
