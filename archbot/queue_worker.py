"""Bounded async worker pool feeding the engine.

The webhook handlers return fast (Jira/GitHub retry 408/429/5xx otherwise),
so they only enqueue a TriggerEvent (tracker) or a GitHubEvent. Workers
drain the queue and run the engine. The engine serializes per-issue with its
own locks, so N workers are safe; a tracker event whose issue is busy (a run,
verify, the review) waits for the issue's lock in a task of its own, never in
a worker — a few such comments must not stall all intake (they still take
the issue's lock one at a time).
"""

from __future__ import annotations

import asyncio
import logging

from .engine import Engine
from .models import DeployEvent, GitHubEvent, TriggerEvent

log = logging.getLogger(__name__)

QueuedEvent = TriggerEvent | GitHubEvent | DeployEvent


def _label(event: QueuedEvent) -> str:
    if isinstance(event, GitHubEvent):
        return f"{event.kind} {event.repo}#{event.pr_number}"
    if isinstance(event, DeployEvent):
        return f"deploy {event.status} {event.repo}@{event.environment}"
    return f"{event.kind.value} {event.issue_id}"


class JobQueue:
    def __init__(self, engine: Engine, concurrency: int = 2, max_size: int = 1000):
        self.engine = engine
        self.concurrency = max(1, concurrency)
        # Bounded so a burst with hung workers cannot grow memory without limit.
        # enqueue() will block/raise if full.
        self._q: asyncio.Queue[QueuedEvent] = asyncio.Queue(maxsize=max_size)
        self._workers: list[asyncio.Task] = []
        self._parked: set[asyncio.Task] = set()   # events waiting for their busy issue

    def enqueue_nowait(self, event: QueuedEvent) -> bool:
        """Non-blocking enqueue; returns False if the queue is full."""
        try:
            self._q.put_nowait(event)
            return True
        except asyncio.QueueFull:
            log.error("queue full (max=%d) — dropping %s", self._q.maxsize, _label(event))
            return False

    async def start(self) -> None:
        if self._workers:
            return
        self._workers = [
            asyncio.create_task(self._worker(i), name=f"archbot-worker-{i}")
            for i in range(self.concurrency)
        ]
        log.info("started %d workers", self.concurrency)

    async def _worker(self, n: int) -> None:
        while True:
            event = await self._q.get()
            try:
                if isinstance(event, TriggerEvent) and self.engine.issue_busy(event.issue_id):
                    task = asyncio.create_task(self._run(n, event))
                    self._parked.add(task)
                    task.add_done_callback(self._parked.discard)
                else:
                    await self._run(n, event)
            finally:
                self._q.task_done()

    async def _run(self, n: int, event: QueuedEvent) -> None:
        try:
            if isinstance(event, GitHubEvent):
                await self.engine.handle_github(event)
            elif isinstance(event, DeployEvent):
                await self.engine.handle_deploy(event)
            else:
                await self.engine.handle(event)
        except Exception:
            log.exception("worker %d failed on %s", n, _label(event))

    async def stop(self) -> None:
        # A parked event cut short is not handled: the poller reads it again.
        tasks = [*self._workers, *self._parked]
        for w in tasks:
            w.cancel()
        for w in tasks:
            try:
                await w
            except asyncio.CancelledError:
                pass
        self._workers = []
