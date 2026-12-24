"""Local R5/R6 load lab, isolated Redis and mock Kafka. Run as python -m tools.stress_cluster."""
import argparse
import asyncio
import contextlib
from collections import Counter
import json
import math
import os
from pathlib import Path
import resource
import socket
import tempfile
import time

from mwob.relay import Relay

clock = time.perf_counter
HOST = "127.0.0.1"


def percentiles(samples):
    values = sorted(samples)
    return [round(values[math.ceil(p*len(values))-1]*1000, 3)
            for p in (.5, .95, .99)] if values else []


def sample(proc):
    root = Path(f"/proc/{proc.pid}")
    ticks = (root/"stat").read_text().split()
    rss = int((root/"statm").read_text().split()[1])*os.sysconf("SC_PAGE_SIZE")
    return dict(fd=len(list((root/"fd").iterdir())), rss_mib=round(rss/2**20, 2),
                cpu=(int(ticks[13])+int(ticks[14]))/os.sysconf("SC_CLK_TCK"))


def room(i):
    return f"{i+1:032x}"


class Lab:
    def __init__(self, binary, n):
        self.bin = binary.absolute()
        self.n = n
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("MWOB_")}
        self.services = {}
        self.events = Counter()
        self.sessions = set()
        self.stack = contextlib.AsyncExitStack()

    async def start(self, name, *cmd, low_fd=False, **extra):
        def restrict():
            resource.setrlimit(resource.RLIMIT_NOFILE, (64,64))
        proc = await asyncio.create_subprocess_exec(*cmd, env={**self.env, **extra},
            stdout=asyncio.subprocess.PIPE, preexec_fn=restrict if low_fd else None)
        async def cleanup():
            if proc.returncode is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), 6)
                except asyncio.TimeoutError:
                    proc.kill()
                    await proc.wait()
        self.stack.push_async_callback(cleanup)
        self.services[name] = proc
        return proc

    async def port(self, name, binary, **kwargs):
        proc = await self.start(name, self.bin/binary, "0", **kwargs)
        line = await asyncio.wait_for(proc.stdout.readline(), 8)
        return int(line.split(b":")[-1])

    async def redis(self, *cmd):
        proc = await asyncio.create_subprocess_exec("redis-cli", "-p", self.env["MWOB_REDIS_PORT"],
            "--raw", *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        out, _ = await proc.communicate()
        return out.decode().strip()

    async def consume(self, broker):
        while line := await broker.stdout.readline():
            item = json.loads(line)
            self.events[item["event"]] += 1
            self.sessions.add(item["session"])
            self.events["bytes"] += item["bytes"]
            self.events[item["node"]] += int(item["event"] == "opened")

    async def setup(self):
        tmp = self.stack.enter_context(tempfile.TemporaryDirectory())
        with socket.socket() as s:
            s.bind((HOST, 0))
            port = str(s.getsockname()[1])
        self.env.update(MWOB_REDIS_PORT=port)
        db = await self.start("redis", "redis-server", "--bind", HOST, "--dir", tmp,
                              "--port", port, "--save", "", "--appendonly", "no")
        for _ in range(60):
            if db.returncode is not None:
                raise RuntimeError("isolated Redis failed")
            if await self.redis("ping") == "PONG":
                break
            await asyncio.sleep(.05)
        else:
            raise RuntimeError("Redis not ready")
        broker = await self.start("broker", self.bin/"mwob-kafka-test")
        address = (await asyncio.wait_for(broker.stdout.readline(), 5)).decode().strip()
        if not address:
            raise RuntimeError("mock broker startup failed")
        self.consumer = asyncio.create_task(self.consume(broker))
        self.env.update(MWOB_KAFKA=address, MWOB_ROOMS=",".join(room(i) for i in range(self.n)))
        ports = [await self.port(k, "mwob-relay", MWOB_NODE=k) for k in ("a","b")]
        self.env["MWOB_NODES"] = f"a={ports[0]},b={ports[1]}"
        for _ in range(80):
            if len((await self.redis("keys", "mwob:node:*")).splitlines()) == 2:
                break
            await asyncio.sleep(.05)
        else:
            raise RuntimeError("node registration failed")
        self.gates = [await self.port(k,"mwob-gateway") for k in ("g1","g2")]

    def snapshot(self):
        return {k:sample(proc) for k,proc in self.services.items() if k != "broker"}

    async def low_limit(self):
        port = await self.port("limited","mwob-gateway",low_fd=True)
        proc = self.services["limited"]
        pairs = []
        for i in range(45):
            try:
                pair = await asyncio.open_connection(HOST,port)
                pairs.append(pair)
                pair[1].write(b"MW01"+room(i).encode())
                await asyncio.sleep(.01)
            except OSError:
                break
        await asyncio.sleep(.3)
        for _, writer in pairs:
            writer.close()
        return dict(opened=len(pairs), exit_code=proc.returncode)

    async def run(self, iterations, bulk):
        before = self.snapshot()
        failures = Counter()
        pairs, join_times = [], []
        sem = asyncio.Semaphore(64)
        async def join(i):
            async with sem:
                t = clock()
                ends = []
                async def connect(g):
                    result = await Relay(HOST,g,room(i),True).connect(4,lambda _:None)
                    ends.append(result)
                try:
                    async with asyncio.timeout(10):
                        async with asyncio.TaskGroup() as group:
                            for g in self.gates:
                                group.create_task(connect(g))
                    if len({x[2] for x in ends}) != 2:
                        raise ValueError("roles")
                except Exception as e:
                    failures["join_"+type(e).__name__] += 1
                    for _,w,_ in ends:
                        w.close()
                    return
                pairs.append((i,ends))
                join_times.append(clock()-t)

        start = clock()
        await asyncio.gather(*(join(i) for i in range(self.n)))
        setup_sec = clock()-start
        active = self.snapshot()
        async def phase(size, count):
            times = []
            async def drive(index, pair):
                (a,x,_),(b,y,_) = pair
                pad = bytes(size-8)
                try:
                    async with asyncio.timeout(60):
                        for j in range(count):
                            data = index.to_bytes(4,"big")+j.to_bytes(4,"big")+pad
                            t = clock()
                            x.write(data)
                            await x.drain()
                            msg = await b.readexactly(size)
                            if msg != data:
                                raise ValueError("forward mismatch")
                            y.write(msg)
                            await y.drain()
                            if await a.readexactly(size) != data:
                                raise ValueError("reverse mismatch")
                            times.append(clock()-t)
                except Exception as e:
                    failures[f"{size}_"+type(e).__name__] += 1
            t = clock()
            await asyncio.gather(*(drive(i,pair) for i,pair in pairs))
            dt = clock()-t
            return dict(bytes=size, trips=len(times), sec=round(dt,3), rtt_ms=percentiles(times),
                        trips_s=round(len(times)/dt), mib_s=round(2*size*len(times)/dt/2**20,2))
        small = await phase(32,iterations)
        large = await phase(16384,bulk)
        peak = self.snapshot()
        for _,pair in pairs:
            for _,w,_ in pair:
                w.close()
        await asyncio.gather(*(w.wait_closed() for _,pair in pairs for _,w,_ in pair),
                             return_exceptions=True)
        await asyncio.sleep(2)
        after = self.snapshot()
        return dict(rooms=self.n, paired=len(pairs), setup_sec=round(setup_sec,3),
                    join_ms=percentiles(join_times), errors=dict(failures), small=small, large=large,
                    before=before, active=active, end_load=peak, after=after,
                    kafka=dict(self.events), unique_sessions=len(self.sessions),
                    broker_exit=self.services["broker"].returncode)


async def main(args):
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    need = 2*max(args.rooms)+512
    if soft < need:
        resource.setrlimit(resource.RLIMIT_NOFILE, (need,hard))
    for n in args.rooms:
        lab = Lab(args.bin,n)
        async with lab.stack:
            await lab.setup()
            result = await lab.run(args.iterations,args.bulk)
            if args.low_fd and n == args.rooms[-1]:
                result["low_fd"] = await lab.low_limit()
            print(json.dumps(result), flush=True)
        await lab.consumer


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin",type=Path,default=Path("build/r6"))
    parser.add_argument("--rooms",nargs="+",type=int,default=[64,512,1024,2048])
    parser.add_argument("--iterations",type=int,default=60)
    parser.add_argument("--bulk",type=int,default=4)
    parser.add_argument("--low-fd",action="store_true")
    options = parser.parse_args()
    if not all(1 <= n <= 3900 for n in options.rooms) or min(options.iterations,options.bulk)<1:
        parser.error("use 1..3900 rooms and positive iteration counts")
    asyncio.run(main(options))
