"""Events and deliveries: the signals recorded as `events` rows, which webhook deliveries
were handled, and the counts and states read off the events.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from typing import Any

from .base import EventStoreBase, iso

_ORIGINS = ("agent", "human", "tool", "unknown")


class EventsPart(EventStoreBase):
    """The `events` and `deliveries` tables."""

    async def record_event(
        self, source: str, kind: str, *, origin: str = "unknown",
        delivery_id: str | None = None, issue: str | None = None,
        repo: str | None = None, pr: str | None = None, job_id: str | None = None,
        payload: Any = None, ts: datetime | None = None,
    ) -> bool:
        """Append one event. Returns False when `delivery_id` was already
        recorded (a redelivered webhook) — the caller then drops it."""
        if origin not in _ORIGINS:
            origin = "unknown"
        body = None if payload is None else json.dumps(payload, default=str)[:200_000]
        try:
            await self._write(
                "INSERT INTO events (ts, source, kind, origin, delivery_id, issue, repo, pr, job_id, payload) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (iso(ts), source, kind, origin, delivery_id, issue, repo, pr, job_id, body),
            )
        except sqlite3.IntegrityError:
            return False
        return True

    async def events(
        self, since: datetime | None = None, kind_prefix: str | None = None,
        pr: str | None = None, limit: int = 1000, job_id: str | None = None,
    ) -> list[dict]:
        sql, args = "SELECT * FROM events WHERE 1=1", []
        if since:
            sql += " AND ts >= ?"
            args.append(iso(since))
        if kind_prefix:
            sql += " AND kind LIKE ?"
            args.append(kind_prefix + "%")
        if pr:
            sql += " AND pr = ?"
            args.append(pr)
        if job_id:
            sql += " AND job_id = ?"
            args.append(job_id)
        sql += " ORDER BY id DESC LIMIT ?"
        args.append(limit)
        return await self._read(sql, tuple(args))

    async def delivery_handled(self, delivery_id: str) -> bool:
        """Whether the engine dispatched this delivery to the end."""
        return bool(await self._read("SELECT 1 FROM deliveries WHERE delivery_id = ?", (delivery_id,)))

    async def unhandled_github(self, since: datetime) -> list[dict]:
        """The GitHub events recorded since `since` (their payloads) whose
        delivery the engine never handled to the end, oldest first."""
        return await self._read(
            "SELECT payload FROM events e WHERE source = 'github' AND delivery_id IS NOT NULL "
            "AND ts >= ? AND NOT EXISTS (SELECT 1 FROM deliveries d WHERE d.delivery_id = e.delivery_id) "
            "ORDER BY id", (iso(since),))

    async def mark_delivery_handled(self, delivery_id: str) -> None:
        await self._write("INSERT OR IGNORE INTO deliveries (delivery_id, handled_at) VALUES (?, ?)",
                          (delivery_id, iso()))

    async def closed_prs(self) -> set[str]:
        """PR urls whose latest close / reopen event is a close."""
        rows = await self._read(
            "SELECT pr, kind FROM events WHERE pr IS NOT NULL AND kind IN "
            "('github.pull_request.closed', 'github.pull_request.reopened') ORDER BY ts, id"
        )
        state = {r["pr"]: r["kind"].endswith(".closed") for r in rows}
        return {pr for pr, closed in state.items() if closed}

    async def count_since(self, kind_prefix: str, since: datetime) -> int:
        rows = await self._read("SELECT COUNT(*) AS n FROM events WHERE kind LIKE ? AND ts >= ?",
                                (kind_prefix + "%", iso(since)))
        return int(rows[0]["n"])
