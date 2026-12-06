"""Tiny in-process pub/sub for pushing state changes to the dashboard over SSE.

The engine publishes a lightweight event when jobs/repos change; the SSE endpoint
streams them to connected dashboards, which then refetch — so the UI updates only
on real changes instead of polling on a timer.
"""

from __future__ import annotations

import asyncio
import logging

log = logging.getLogger(__name__)


# What a subscriber that fell behind gets instead of its backlog.
OVERFLOW = {"type": "overflow"}


class EventBus:
    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue] = set()

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=100)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subscribers.discard(q)

    def publish(self, event: dict) -> None:
        """Non-blocking fan-out. A subscriber too slow to keep up gets its
        backlog replaced by `OVERFLOW`: its stream ends there, and the
        dashboard's reconnect refetches everything it missed."""
        for q in list(self._subscribers):
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:
                while not q.empty():
                    q.get_nowait()
                q.put_nowait(OVERFLOW)


# Process-global bus shared by the engine (publisher) and the SSE endpoint.
bus = EventBus()
