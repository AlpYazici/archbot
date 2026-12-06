"""The event store's kernel: the connection, the lock every read and write goes through,
and the timestamp format. Every part builds on it.
"""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import datetime

from ..models import utcnow
from ..store import connect
from .schema import SCHEMA


def iso(dt: datetime | None = None) -> str:
    return (dt or utcnow()).isoformat()


class EventStoreBase:
    """The connection and its two doors: `_write` and `_read`."""

    def __init__(self, path: str):
        self.path = path
        self._conn = connect(path)
        self._conn.executescript(SCHEMA)
        self._lock = asyncio.Lock()

    async def _write(self, sql: str, args: tuple) -> sqlite3.Cursor:
        async with self._lock:
            def go():
                # Commit, or roll back on an error (a duplicate delivery id):
                # an open transaction would lock the shared file for the others.
                with self._conn:
                    return self._conn.execute(sql, args)
            return await asyncio.to_thread(go)

    async def _read(self, sql: str, args: tuple = ()) -> list[dict]:
        async with self._lock:
            rows = await asyncio.to_thread(lambda: self._conn.execute(sql, args).fetchall())
        return [dict(r) for r in rows]

    def close(self) -> None:
        self._conn.close()
