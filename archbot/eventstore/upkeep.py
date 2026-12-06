"""Retention and backup: dropping the old payloads, texts and messages, and the online copy of
the whole database file.
"""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import timedelta
from pathlib import Path

from ..models import utcnow
from .base import EventStoreBase, iso


class UpkeepPart(EventStoreBase):
    """Pruning and the online backup."""

    async def prune(self, retention_days: int) -> int:
        """Drop raw payloads older than the retention period; the event row
        (kind, origin, ids, ts) stays for metrics. Returns rows affected."""
        cutoff = iso(utcnow() - timedelta(days=retention_days))
        cur = await self._write(
            "UPDATE events SET payload = NULL WHERE ts < ? AND payload IS NOT NULL", (cutoff,)
        )
        return cur.rowcount

    async def prune_messages(self, retention_days: int) -> int:
        """Delete conversation messages older than the retention period (they
        carry agent output and human text; no metric reads them). Returns
        rows deleted."""
        cutoff = iso(utcnow() - timedelta(days=retention_days))
        cur = await self._write("DELETE FROM messages WHERE ts < ?", (cutoff,))
        return cur.rowcount

    async def prune_run_texts(self, retention_days: int) -> int:
        """Drop the texts of runs older than the retention period (system
        prompt, prompt, tools, output — the bulk of the file); the row with
        its usage, model, account and context manifest stays for the
        metrics. Returns rows affected."""
        cutoff = iso(utcnow() - timedelta(days=retention_days))
        cur = await self._write(
            "UPDATE runs SET system_prompt = NULL, prompt = NULL, tools = NULL, output = NULL "
            "WHERE ts < ? AND (system_prompt IS NOT NULL OR prompt IS NOT NULL "
            "OR tools IS NOT NULL OR output IS NOT NULL)", (cutoff,))
        return cur.rowcount

    async def backup(self, dest: str) -> str:
        """Consistent online copy of the whole database file — history, jobs,
        settings, repos (safe while the bot runs)."""
        Path(dest).parent.mkdir(parents=True, exist_ok=True)
        async with self._lock:
            def go():
                target = sqlite3.connect(dest)
                try:
                    self._conn.backup(target)
                finally:
                    target.close()
            await asyncio.to_thread(go)
        return dest
