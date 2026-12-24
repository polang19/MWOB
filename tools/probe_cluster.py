"""Isolated recovery, idle latency and churn checks for tools.stress_cluster."""
import asyncio
import json
import os
from pathlib import Path
import signal
from tools.stress_cluster import Lab, Relay, HOST, room, percentiles, clock


async def join(lab, i):
    async def connect(port):
        return await Relay(HOST,port,room(i),True).connect(3, lambda _:None)
    return await asyncio.wait_for(asyncio.gather(*(connect(g) for g in lab.gates)), 8)


async def echo(pair, data):
    (a,x,_),(b,y,_) = pair
    async with asyncio.timeout(4):
        start = clock()
        x.write(data)
        if await b.readexactly(len(data)) != data:
            raise ValueError("bad forward")
        y.write(data)
        if await a.readexactly(len(data)) != data:
            raise ValueError("bad reverse")
        return clock()-start


async def close(pairs):
    streams = [w for pair in pairs for _,w,_ in pair]
    for w in streams:
        w.close()
    await asyncio.gather(*(w.wait_closed() for w in streams),return_exceptions=True)


async def partition(lab):
    first = await join(lab,0)
    await echo(first,b"first")
    keys = await lab.redis("keys","mwob:route:*")
    owner = (await lab.redis("get",keys)).split(":")[0]
    proc = lab.services[owner]
    proc.send_signal(signal.SIGSTOP)
    try:
        await asyncio.sleep(6)
        second = await join(lab,0)
        await echo(second,b"second")
        new_owner = (await lab.redis("get",keys)).split(":")[0]
    finally:
        proc.send_signal(signal.SIGCONT)
    await asyncio.sleep(2)
    await echo(second,b"second")
    if await asyncio.wait_for(first[0][0].read(1), 4) != b"":
        raise RuntimeError("old session still active")
    print(json.dumps(dict(old=owner,new=new_owner,both_usable=False)),flush=True)
    await close([first,second])


async def cycles(lab):
    for cycle in range(3):
        pairs = []
        for i in range(0,lab.n,64):
            pairs.extend(await asyncio.gather(*(join(lab,j) for j in range(i,i+64))))
        samples = []
        for _ in range(250):
            samples.append(await echo(pairs[0],bytes(32)))
            await asyncio.sleep(.002)
        for i in range(0,lab.n,64):
            await asyncio.gather(*(echo(pair,bytes(16384)) for pair in pairs[i:i+64]))
        active = lab.snapshot()
        await close(pairs)
        await asyncio.sleep(1.0)
        print(json.dumps(dict(cycle=cycle+1,rooms=lab.n,probe_ms=percentiles(samples),
                              active=active,after=lab.snapshot(),events=dict(lab.events))),flush=True)


async def main():
    for fn,n in [(partition,2),(cycles,3072)]:
        lab = Lab(Path(os.getenv("MWOB_CLUSTER_BIN","build/r7")),n)
        async with lab.stack:
            await lab.setup()
            await fn(lab)
        await lab.consumer


if __name__ == "__main__":
    asyncio.run(main())
