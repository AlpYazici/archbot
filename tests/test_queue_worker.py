"""The worker pool (queue_worker.JobQueue): a tracker event whose issue is
busy waits for the issue in a task of its own, so comments on a long-running
issue never stall the other issues' intake."""

import asyncio

from archbot.models import TriggerEvent, TriggerKind
from archbot.queue_worker import JobQueue


class SlowEngine:
    """`handle` holds the issue's lock; comment "x1" until `gate` opens."""

    def __init__(self):
        self.gate = asyncio.Event()
        self.done: list[str] = []
        self.users: dict[str, int] = {}
        self.locks: dict[str, asyncio.Lock] = {}

    def issue_busy(self, issue_id):
        return bool(self.users.get(issue_id))

    async def handle(self, event):
        iid = event.issue_id
        self.users[iid] = self.users.get(iid, 0) + 1
        try:
            async with self.locks.setdefault(iid, asyncio.Lock()):
                if event.comment_id == "x1":
                    await self.gate.wait()
                self.done.append(event.comment_id)
        finally:
            self.users[iid] -= 1


def _comment(issue, cid):
    return TriggerEvent(kind=TriggerKind.COMMENT_MENTION, issue_id=issue, comment_id=cid,
                        comment_body="hi")


async def _until(cond):
    for _ in range(200):
        if cond():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("timed out")


async def test_comments_on_a_busy_issue_do_not_stall_the_others():
    engine = SlowEngine()
    queue = JobQueue(engine, concurrency=2)
    await queue.start()
    try:
        queue.enqueue_nowait(_comment("X", "x1"))       # a long run holds X
        await _until(lambda: engine.issue_busy("X"))
        for cid in ("x2", "x3", "x4"):                  # more than the workers
            queue.enqueue_nowait(_comment("X", cid))
        queue.enqueue_nowait(_comment("Y", "y1"))
        await _until(lambda: "y1" in engine.done)
        assert engine.done == ["y1"]

        engine.gate.set()
        await _until(lambda: len(engine.done) == 5)
        assert [c for c in engine.done if c.startswith("x")] == ["x1", "x2", "x3", "x4"]
    finally:
        await queue.stop()


async def test_stop_cancels_the_parked_events():
    engine = SlowEngine()
    queue = JobQueue(engine, concurrency=1)
    await queue.start()
    queue.enqueue_nowait(_comment("X", "x1"))
    await _until(lambda: engine.issue_busy("X"))
    await queue.stop()
    assert engine.done == [] and not queue._parked
