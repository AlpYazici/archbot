"""GET /api/events: the dashboard's stream of state-change events (the
event_bus.py bus), its signal to refetch."""

from __future__ import annotations

import asyncio
import json

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse

from ..event_bus import OVERFLOW, bus

router = APIRouter(prefix="/api")


@router.get("/events")
async def events(request: Request) -> StreamingResponse:
    """SSE stream of state-change events; the dashboard refetches on each event
    instead of polling. Emits a keepalive comment every 15s. A client that
    fell behind (the bus dropped its backlog) is disconnected: it reconnects
    and refetches, so no change is silently lost."""
    async def gen():
        q = bus.subscribe()
        try:
            yield "retry: 3000\n\n"
            while True:
                try:
                    ev = await asyncio.wait_for(q.get(), timeout=15)
                    if ev is OVERFLOW:
                        return
                    yield f"data: {json.dumps(ev)}\n\n"
                except TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            bus.unsubscribe(q)

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
