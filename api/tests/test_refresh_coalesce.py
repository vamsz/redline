"""Bursts of limit edits: one refresh per run at a time, the last edit always covered, parallel copies never run."""

import asyncio

from app import worker


class _Redis:  # the four Redis calls coalesced() makes, in memory
    def __init__(self):
        self.d = {}

    async def set(self, k, v, nx=False, ex=None):
        if nx and k in self.d:
            return None
        self.d[k] = v
        return True

    async def get(self, k):
        return self.d.get(k)

    async def delete(self, k):
        self.d.pop(k, None)

    async def incr(self, k):
        self.d[k] = str(int(self.d.get(k, 0)) + 1)


def test_burst_of_requests_runs_serially_and_covers_the_last_one():
    r, active, seen = _Redis(), [], []
    started = None

    async def request():  # what enqueue + the job do: bump generation, then the job starts
        await r.incr("gen:refresh:x")
        return await worker.coalesced(r, "refresh:x", work)

    async def work():
        active.append(1)
        assert len(active) == 1, "two refreshes of one run in parallel"
        seen.append(r.d.get("gen:refresh:x"))
        started.set()
        await asyncio.sleep(0.01)
        active.pop()

    async def main():
        nonlocal started
        started = asyncio.Event()
        first = asyncio.create_task(request())
        await started.wait()  # first is mid-refresh when 5 more edits arrive (no timing guess: Windows sleeps >= 15 ms)
        rest = await asyncio.gather(*(request() for _ in range(5)))
        return await first, rest

    first, rest = asyncio.run(main())
    assert rest == [0] * 5  # the extra jobs return at once: no slot held, no duplicate work
    assert first == 2  # the holder went round once more for the burst
    assert seen[-1] == "6"  # and its last pass saw every request
    assert "lock:refresh:x" not in r.d


def test_request_after_release_runs_its_own_refresh():
    r, runs = _Redis(), []

    async def work():
        runs.append(1)

    async def one():
        await r.incr("gen:refresh:y")
        return await worker.coalesced(r, "refresh:y", work)

    assert asyncio.run(one()) == 1 and asyncio.run(one()) == 1 and len(runs) == 2
