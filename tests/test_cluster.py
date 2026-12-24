"""Linux-only local cluster regression tests. Never connect to a shared Redis."""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import socket
import tempfile
import unittest

from mwob.relay import Relay
from tools.session_stats import Stats

ROOMS = [f"{n:032x}" for n in range(1, 6)]
BIN = Path(os.environ.get("MWOB_CLUSTER_BIN", ".")).absolute()


@unittest.skipUnless(os.getenv("MWOB_CLUSTER_BIN"), "set MWOB_CLUSTER_BIN for R5/R6")
class ClusterTests(unittest.IsolatedAsyncioTestCase):
    async def process(self, *cmd, **opts):
        env = {k: v for k, v in os.environ.items() if not k.startswith("MWOB_")}
        env.update(self.env, **opts)
        proc = await asyncio.create_subprocess_exec(*cmd, env=env,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        self.addAsyncCleanup(self.stop, proc)
        return proc

    async def stop(self, proc):
        if proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), 4)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()

    async def line(self, proc):
        line = await asyncio.wait_for(proc.stdout.readline(), 8)
        self.assertTrue(line, "process exited unexpectedly")
        return line.decode().strip()

    async def start_port(self, *cmd, **env):
        proc = await self.process(*cmd, **env)
        return proc, int((await self.line(proc)).split(":")[-1])

    async def redis(self, *cmd):
        proc = await asyncio.create_subprocess_exec(
            "redis-cli", "-p", self.env["MWOB_REDIS_PORT"], "--raw", *cmd,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        data, _ = await proc.communicate()
        return data.decode().strip()

    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = str(s.getsockname()[1])
        self.env = dict(MWOB_ROOMS=",".join(ROOMS), MWOB_REDIS_PORT=port)
        self.db = await self.process("redis-server", "--port", port, "--save", "",
            "--appendonly", "no", "--bind", "127.0.0.1", "--dir", tmp.name)
        for _ in range(60):
            if await self.redis("ping") == "PONG":
                break
            await asyncio.sleep(0.05)
        else:
            self.fail("Redis startup failed")
        self.broker = await self.process(BIN / "mwob-kafka-test")
        self.env["MWOB_KAFKA"] = await self.line(self.broker)
        self.nodes = {}
        for name in ("a", "b"):
            self.nodes[name] = await self.start_port(BIN / "mwob-relay", "0", MWOB_NODE=name)
        self.env["MWOB_NODES"] = ",".join(f"{k}={v[1]}" for k,v in self.nodes.items())
        for _ in range(60):
            if len((await self.redis("keys", "mwob:node:*")).splitlines()) == 2:
                break
            await asyncio.sleep(.05)
        else:
            self.fail("node registration failed")
        self.gates = [(await self.start_port(BIN / "mwob-gateway", "0"))[1] for _ in range(2)]

    async def pair(self, room):
        async def join(i):
            relay = Relay("127.0.0.1", self.gates[i], room, rpc=bool(i))
            reader, writer, role = await relay.connect(3, lambda _: None)
            self.addCleanup(writer.close)
            return reader, writer, role
        pair = await asyncio.wait_for(asyncio.gather(join(0), join(1)), 6)
        self.assertNotEqual(pair[0][2], pair[1][2])
        return pair

    async def transfer(self, pair):
        data = b"test-only-content"
        pair[0][1].write(data)
        self.assertEqual(await asyncio.wait_for(pair[1][0].readexactly(len(data)), 3), data)
        return len(data)

    async def owner(self, room):
        key = "mwob:route:" + hashlib.sha256(room.encode()).hexdigest()
        return (await self.redis("get", key)).split(":")[0]

    async def test_balance_failover_and_outage(self):
        first = await self.pair(ROOMS[0])
        second = await self.pair(ROOMS[1])
        await self.transfer(first)
        await self.transfer(second)
        a, b = [await self.owner(r) for r in ROOMS[:2]]
        self.assertEqual({a,b}, {"a","b"})
        self.assertNotIn(ROOMS[0], await self.redis("keys", "*"))
        node = self.nodes[a][0]
        node.kill()
        await node.wait()
        for _ in range(65):
            if not await self.redis("get", "mwob:node:"+a):
                break
            await asyncio.sleep(.1)
        replacement = await self.pair(ROOMS[0])
        self.assertEqual(await self.owner(ROOMS[0]), b)
        await self.stop(self.broker)
        await self.stop(self.db)
        await self.transfer(replacement)
        await self.transfer(second)
        with self.assertRaises((ConnectionError, EOFError, OSError)):
            await Relay("127.0.0.1", self.gates[0], ROOMS[2]).room_status()

    async def test_renewal_and_fencing(self):
        pair = await self.pair(ROOMS[3])
        owner = await self.owner(ROOMS[3])
        key = "mwob:route:" + hashlib.sha256(ROOMS[3].encode()).hexdigest()
        await self.redis("expire", key, "4")
        await asyncio.sleep(1.6)
        self.assertGreater(int(await self.redis("ttl", key)), 60)
        token = owner + ":replacement"
        await self.redis("set", "mwob:node:"+owner, token, "EX", "30")
        await self.redis("set", key, token, "EX", "30")
        # An explicit conflicting generation fences the old transport.
        self.assertEqual(await asyncio.wait_for(pair[0][0].read(1), 5), b"")
        await self.stop(self.nodes[owner][0])
        self.assertEqual(await self.redis("get", key), token)
        self.assertEqual(await self.redis("get", "mwob:node:"+owner), token)

    async def test_route_owner_change_fences_old_session(self):
        pair = await self.pair(ROOMS[4])
        await self.transfer(pair)
        owner = await self.owner(ROOMS[4])
        other = "a" if owner == "b" else "b"
        token = await self.redis("get", "mwob:node:"+other)
        key = "mwob:route:" + hashlib.sha256(ROOMS[4].encode()).hexdigest()
        await self.redis("set", key, token, "EX", "30")
        self.assertEqual(await asyncio.wait_for(pair[0][0].read(1), 5), b"")
        replacement = await self.pair(ROOMS[4])
        self.assertEqual(await self.owner(ROOMS[4]), other)
        await self.transfer(replacement)

    async def test_event_delivery(self):
        pair = await self.pair(ROOMS[2])
        n = await self.transfer(pair)
        for _, writer, _ in pair:
            writer.close()
        rows = [await self.line(self.broker) for _ in range(2)]
        for row in rows:
            self.assertNotIn(ROOMS[2], row)
            self.assertNotIn("test-only-content", row)
        stats = Stats()
        for row in rows + rows:
            stats.record(row)
        self.assertEqual(stats.report()["bytes"], n)
        self.assertEqual(stats.report()["duplicates"], 2)
        opened, closed = map(json.loads, rows)
        self.assertEqual([opened["event"], closed["event"]], ["opened", "closed"])
        self.assertEqual(opened["session"], closed["session"])
        self.assertEqual(closed["bytes"], n)
        self.assertEqual(closed["reason"], "eof")
        self.assertGreaterEqual(closed["duration_ms"], 0)
