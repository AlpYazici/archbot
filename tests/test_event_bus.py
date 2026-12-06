import pytest

from archbot.api import event_stream
from archbot.event_bus import OVERFLOW, EventBus, bus


async def test_event_bus_publish_subscribe():
    b = EventBus()
    q1 = b.subscribe()
    q2 = b.subscribe()
    b.publish({"type": "jobs", "issue": "i1"})
    assert (await q1.get())["issue"] == "i1"
    assert (await q2.get())["issue"] == "i1"


async def test_event_bus_unsubscribe():
    b = EventBus()
    q = b.subscribe()
    b.unsubscribe(q)
    b.publish({"type": "x"})  # no subscribers -> no error
    assert q.empty()


def test_a_subscriber_that_falls_behind_gets_overflow_instead_of_its_backlog():
    b = EventBus()
    q = b.subscribe()
    for i in range(101):  # maxsize 100: the 101st overflows, no raise
        b.publish({"type": "jobs", "n": i})
    assert q.get_nowait() is OVERFLOW and q.empty()


async def test_the_stream_of_a_client_that_fell_behind_ends():
    """It reconnects and refetches (the dashboard's catch-up on reopen)
    instead of silently missing what the bus dropped."""
    stream = (await event_stream.events(None)).body_iterator
    assert await stream.__anext__() == "retry: 3000\n\n"
    for i in range(101):
        bus.publish({"type": "jobs", "n": i})
    with pytest.raises(StopAsyncIteration):
        await stream.__anext__()


async def test_a_refresh_from_another_process_reaches_the_dashboards():
    """The scheduler's steps change the database in their own processes:
    their refresh call publishes on the server's bus."""
    from archbot.api import factory

    q = bus.subscribe()
    try:
        assert await factory.refresh() == {"ok": True}
        assert [q.get_nowait()["type"] for _ in range(q.qsize())] == ["factory", "jobs"]
    finally:
        bus.unsubscribe(q)
