"""Compare Linux relay builds on loopback. All processes use temporary ports."""
import argparse
import contextlib
import math
import os
import socket
import statistics
import subprocess
import time


def measure(binary, idle, samples):
    rooms = [f"{i:032x}" for i in range(idle + 1)]
    with contextlib.ExitStack() as stack:
        proc = stack.enter_context(subprocess.Popen(
            [binary, "0", "2"], stdout=subprocess.PIPE, text=True,
            env=dict(os.environ, MWOB_ROOMS=",".join(rooms))))
        stack.callback(proc.terminate)
        port = int(proc.stdout.readline().strip().split(":")[-1])

        def connect(room, method=b"MW01"):
            s = socket.create_connection(("127.0.0.1", port), timeout=3)
            s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            s.sendall(method + room.encode())
            return s

        def status(room, expected):
            with connect(room, b"MS01") as s:
                if s.recv(1) != expected:
                    raise RuntimeError("unexpected room state")

        def timed(fn):
            result = []
            for i in range(samples + 25):
                start = time.perf_counter_ns()
                fn()
                if i >= 25:
                    result.append((time.perf_counter_ns() - start) / 1000)
            return sorted(result)

        for room in rooms[1:]:
            stack.enter_context(connect(room))
            # Synchronize registration before measuring.
            for _ in range(30):
                with connect(room, b"MS01") as s:
                    if s.recv(1) == b"W":
                        break
            else:
                raise RuntimeError("waiting room setup failed")

        a, b = [stack.enter_context(connect(rooms[0])) for _ in range(2)]
        if {a.recv(1), b.recv(1)} != {b"0", b"1"}:
            raise RuntimeError("pairing failed")
        block = bytes(range(32))

        def echo():
            for src, dst in ((a, b), (b, a)):
                src.sendall(block)
                if dst.recv(len(block), socket.MSG_WAITALL) != block:
                    raise RuntimeError("relay data mismatch")

        return timed(lambda: status(rooms[0], b"A")), timed(echo)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binaries", nargs="+")
    parser.add_argument("--idle", type=int, default=384)
    parser.add_argument("--samples", type=int, default=500)
    parser.add_argument("--rounds", type=int, default=3)
    args = parser.parse_args()
    if not 0 <= args.idle <= 2048 or min(args.samples, args.rounds) < 1:
        parser.error("idle must be 0..2048, samples and rounds positive")
    for idle in sorted({0, args.idle}):
        results = {binary: [] for binary in args.binaries}
        for i in range(args.rounds):
            for binary in (args.binaries if i % 2 == 0 else reversed(args.binaries)):
                results[binary].append(measure(binary, idle, args.samples))
        for binary, runs in results.items():
            for name, series in zip(("status", "echo"), zip(*runs)):
                times = [statistics.median(row[math.ceil(p*len(row))-1] for row in series)
                         for p in (0.5, 0.95, 0.99)]
                print(binary, idle, name, "p50/p95/p99 us", *(round(t, 1) for t in times),
                      flush=True)
