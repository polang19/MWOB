"""Command line entry point: ``python -m mwob ...``"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import platform
import secrets
import sys
import time

from . import __version__
from .relay import Relay
from .config import DEFAULT_PORT, Config, default_machine_id
from .crypto import key_fingerprint, psk_from_security_key


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _status_printer(prefix: str = "") -> "callable":
    def status(text: str) -> None:
        stamp = time.strftime("%H:%M:%S")
        print(f"[{stamp}] {prefix}{text}", flush=True)
    return status


def _make_backend(kind: str):
    if kind == "fake":
        from .platform.fake import FakeBackend
        return FakeBackend(), None
    try:
        from .platform.win32 import HookSource, Win32Backend
    except Exception as exc:  # pragma: no cover - non Windows
        raise SystemExit(f"win32 backend unavailable: {exc}")
    return Win32Backend(), HookSource


def _parse_peers(values: list[str]) -> list[tuple[str, int]]:
    out = []
    for raw in values:
        host, _, port = raw.partition(":")
        out.append((host.strip(), int(port) if port else DEFAULT_PORT))
    return out


def _parse_positions(values: list[str]) -> dict[str, tuple[int, int]]:
    out: dict[str, tuple[int, int]] = {}
    for raw in values:
        name, _, pos = raw.partition("=")
        col, _, row = pos.partition(",")
        out[name.strip()] = (int(col), int(row or 0))
    return out


def new_security_key() -> str:
    """Human friendly key, like the ones Mouse Without Borders generates."""
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    groups = ["".join(secrets.choice(alphabet) for _ in range(4)) for _ in range(4)]
    return "-".join(groups)


# --------------------------------------------------------------------------- #
# commands
# --------------------------------------------------------------------------- #
def cmd_keygen(args: argparse.Namespace) -> int:
    print(new_security_key())
    return 0


def cmd_selftest(args: argparse.Namespace) -> int:
    print(f"mwob {__version__}  python {platform.python_version()}  {platform.platform()}")
    if platform.system() != "Windows":
        print("not Windows: only the fake backend is available here")
        return 1

    import ctypes
    from .platform.win32 import HookSource, Win32Backend, enable_dpi_awareness

    enable_dpi_awareness()
    backend = Win32Backend()
    vr = backend.virtual_rect()
    print(f"\nvirtual desktop: {vr.width}x{vr.height} at ({vr.left},{vr.top})")
    for m in backend.monitors():
        print(f"  monitor {m.name:<24} {m.w}x{m.h} at ({m.x},{m.y})"
              f"{'  [primary]' if m.primary else ''}")

    cur = backend.cursor()
    print(f"cursor: ({cur.x},{cur.y})")
    print(f"elevated: {bool(ctypes.windll.shell32.IsUserAnAdmin())}")

    seq = backend.clipboard_seq()
    text = backend.clipboard_text() or ""
    print(f"clipboard: seq={seq} chars={len(text)}")

    # --- hooks ------------------------------------------------------- #
    seen: list[str] = []

    def on_move(dx, dy):
        seen.append(f"move {dx},{dy}")
        return False

    def on_button(b, down):
        seen.append(f"button {b} {down}")
        return False

    def on_wheel(d, h):
        seen.append(f"wheel {d} {h}")
        return False

    def on_key(vk, scan, down, ext):
        seen.append(f"key {vk} {scan} {down} {ext}")
        return False

    source = HookSource()
    print("\ninstalling low level hooks (0.6s) ...", end=" ", flush=True)
    try:
        source.start(on_move=on_move, on_button=on_button, on_wheel=on_wheel, on_key=on_key)
    except Exception as exc:
        print(f"FAILED: {exc}")
        return 1
    print("ok")
    time.sleep(0.6)
    source.stop()
    print(f"hooks removed. events captured during the test: {len(seen)}")

    # --- injection: move to where we already are (visually a no-op) --- #
    before = backend.cursor()
    backend.set_cursor(before.x, before.y)
    after = backend.cursor()
    drift = max(abs(after.x - before.x), abs(after.y - before.y))
    print(f"injection round trip: ({before.x},{before.y}) -> ({after.x},{after.y})"
          f"  drift={drift}px  {'ok' if drift <= 1 else 'SUSPICIOUS'}")

    if args.exercise:
        print("\n--exercise: checking that the hook can swallow input "
              "(the pointer will jump twice and be restored)")
        if not _exercise_suppression(backend):
            return 1

    print("\nnote: elevated windows need an elevated mwob; the secure desktop")
    print("      (UAC / lock screen) needs a SYSTEM service - see docs/PRINCIPLES.md")
    return 0


def _exercise_suppression(backend) -> bool:
    """Block an injected move with the hook, then let an identical move through.

    This is the one property the whole program rests on: returning 1 from a
    WH_MOUSE_LL callback really does keep the event from reaching the desktop.
    """
    from .platform.win32 import HookSource

    original = backend.cursor()
    probe_from = (60, 60)
    probe_to = (360, 260)
    backend.set_cursor(*probe_from)
    time.sleep(0.05)

    blocked = []

    def on_move(dx, dy):
        blocked.append((dx, dy))
        return True

    src = HookSource(filter_injected=False)  # we want to see our own probe move
    src.start(on_move=on_move, on_button=lambda *a: False,
              on_wheel=lambda *a: False, on_key=lambda *a: False)
    try:
        time.sleep(0.05)
        backend.set_cursor(*probe_to)
        held = backend.cursor()
        ok_block = blocked and abs(held.x - probe_from[0]) <= 1 and abs(held.y - probe_from[1]) <= 1
        print(f"   swallowed {len(blocked)} move(s); pointer held at {held}"
              f"  {'ok' if ok_block else 'FAILED'}")
    finally:
        src.stop()
    time.sleep(0.05)
    backend.set_cursor(*probe_to)
    time.sleep(0.05)
    passed = backend.cursor()
    ok_pass = abs(passed.x - probe_to[0]) <= 2 and abs(passed.y - probe_to[1]) <= 2
    print(f"   without the hook the same move reaches {passed}"
          f"  {'ok' if ok_pass else 'FAILED'}")
    backend.set_cursor(*original)
    return bool(ok_block and ok_pass)


def cmd_relay_status(args: argparse.Namespace) -> int:
    try:
        relay = Relay.parse(args.address, os.getenv("MWOB_ROOM", ""), args.rpc)
        if args.rpc:
            from .rpc import Channel

            async def probe():
                async with Channel(relay) as channel:
                    state, ms = await asyncio.gather(channel.status(), channel.ping())
                    print(f"{state}  relay RTT {ms:.2f} ms")

            asyncio.run(probe())
        else:
            print(asyncio.run(relay.room_status()))
    except (ValueError, OSError, EOFError, asyncio.TimeoutError) as exc:
        print(f"relay status failed: {exc or type(exc).__name__}")
        return 2
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    if args.config:
        try:
            cfg = Config.from_file(args.config)
        except (OSError, ValueError) as exc:
            print(f"invalid config: {exc}")
            return 2
    else:
        cfg = Config()

    if args.id:
        cfg.machine_id = args.id
    if args.name:
        cfg.name = args.name
    if args.port:
        cfg.port = args.port
    if args.bind:
        cfg.bind = args.bind
    if args.key:
        cfg.key = args.key
    elif not cfg.key:
        cfg.key = new_security_key()
        print(f"no --key given, generated one for this run: {cfg.key}")
        print("(every machine in the group must use the same key)")
    if args.relay:
        try:
            cfg.relay = Relay.parse(args.relay, os.getenv("MWOB_ROOM", ""), args.rpc)
        except ValueError as exc:
            print(exc)
            return 2
    if args.rpc and not args.relay:
        print("--rpc requires --relay HOST:PORT (or set rpc in the config file)")
        return 2
    if args.peer:
        cfg.peers = _parse_peers(args.peer)
    if args.pos:
        cfg.positions.update(_parse_positions(args.pos))
    if args.policy:
        cfg.local_policy = args.policy
    if args.speed:
        cfg.speed = args.speed
    if args.no_clipboard:
        cfg.clipboard = False
    if args.discover:
        cfg.discover = True
    if cfg.relay and (cfg.peers or cfg.discover):
        print("Relay mode cannot use direct peers or discovery")
        return 2
    cfg.verbose = bool(args.verbose)

    logging.basicConfig(
        level=logging.DEBUG if cfg.verbose else logging.WARNING,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )

    try:
        backend, hook_cls = _make_backend(args.backend)
    except SystemExit as exc:
        print(exc)
        return 2

    source = hook_cls() if hook_cls else None
    status = _status_printer()
    status(f"mwob {__version__}  id={cfg.machine_id}  key={key_fingerprint(psk_from_security_key(cfg.key))}")

    from .agent import Agent

    agent = Agent(cfg, backend, source, on_status=status)

    async def _main() -> None:
        await agent.serve()

    rc = 0
    try:
        asyncio.run(_main())
    except KeyboardInterrupt:
        print()
    except OSError as exc:
        print(f"cannot start: {exc}  (port already in use?)")
        rc = 1
    finally:
        agent.stop()
    return rc


# --------------------------------------------------------------------------- #
# parser
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="mwob",
        description="Mouse Without Borders replica: one keyboard/mouse, many PCs.",
    )
    p.add_argument("--version", action="version", version=f"mwob {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    probe = sub.add_parser("relay-status", help="query a relay room without joining")
    probe.add_argument("address", metavar="HOST:PORT")
    probe.add_argument("--rpc", action="store_true", help="R4 status and relay RTT")
    probe.set_defaults(func=cmd_relay_status)

    run = sub.add_parser("run", help="start sharing this machine's input")
    run.add_argument("--id", help=f"machine id (default: {default_machine_id()})")
    run.add_argument("--name", help="display name shown on the other machines")
    run.add_argument("--port", type=int, help=f"TCP port to listen on (default {DEFAULT_PORT})")
    run.add_argument("--bind", help="address to bind (default 0.0.0.0)")
    run.add_argument("--key", help="shared security key (same on every machine)")
    run.add_argument("--rpc", action="store_true", help="R4 Protobuf pairing")
    run.add_argument("--relay", metavar="HOST:PORT",
                     help="outbound-only relay, set MWOB_ROOM in environment")
    run.add_argument("--peer", action="append", metavar="HOST[:PORT]",
                     help="peer to dial; repeat for more machines")
    run.add_argument("--pos", action="append", metavar="ID=COL,ROW",
                     help="grid position of a machine (default: sorted ids in one row)")
    run.add_argument("--policy", choices=["reclaim", "block", "ignore"],
                     help="what local input does while a peer drives us")
    run.add_argument("--speed", type=float, help="cursor speed multiplier (default 1.0)")
    run.add_argument("--no-clipboard", action="store_true", help="disable clipboard sync")
    run.add_argument("--discover", action="store_true", help="find peers over UDP broadcast")
    run.add_argument("--backend", choices=["win32", "fake"], default="win32")
    run.add_argument("--config", help="JSON config file")
    run.add_argument("-v", "--verbose", action="store_true")
    run.set_defaults(func=cmd_run)

    st = sub.add_parser("selftest", help="check monitors, hooks, injection and clipboard")
    st.add_argument("--exercise", action="store_true",
                    help="also verify that the hook really swallows input (moves the pointer briefly)")
    st.set_defaults(func=cmd_selftest)

    kg = sub.add_parser("keygen", help="print a fresh security key")
    kg.set_defaults(func=cmd_keygen)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args) or 0)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
