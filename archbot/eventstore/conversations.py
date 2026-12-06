"""Conversations: every job's messages (agent steps and human messages) and the Assistant's
threads.
"""

from __future__ import annotations

import json
from datetime import datetime

from .base import EventStoreBase, iso


class ConversationsPart(EventStoreBase):
    """The `messages` and `assistant_threads` tables."""

    async def record_message(
        self, job_id: str | None, role: str, kind: str, text: str, *, thread_id: str | None = None,
        run_id: str | None = None, seq: int | None = None, data: dict | None = None,
    ) -> dict:
        """Append one message to a job's conversation (or, with `thread_id`
        and no job, to an Assistant thread); returns it as `messages()` does."""
        ts = iso()
        cur = await self._write(
            "INSERT INTO messages (ts, job_id, thread_id, run_id, seq, role, kind, text, data) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (ts, job_id, thread_id, run_id, seq, role, kind, text, json.dumps(data) if data else None),
        )
        return {"id": cur.lastrowid, "ts": ts, "job_id": job_id, "thread_id": thread_id,
                "run_id": run_id, "seq": seq, "role": role, "kind": kind, "text": text,
                "data": data or {}}

    async def messages(self, job_id: str, after: int = 0, limit: int = 500) -> list[dict]:
        """A job's conversation in order, from after message id `after`."""
        return await self._messages("job_id", job_id, after, limit)

    async def thread_messages(self, thread_id: str, after: int = 0, limit: int = 500) -> list[dict]:
        """An Assistant thread in order, from after message id `after`."""
        return await self._messages("thread_id", thread_id, after, limit)

    async def _messages(self, column: str, key: str, after: int, limit: int) -> list[dict]:
        rows = await self._read(
            f"SELECT * FROM messages WHERE {column} = ? AND id > ? ORDER BY id LIMIT ?",
            (key, after, limit),
        )
        for r in rows:
            r["data"] = json.loads(r["data"] or "{}")
        return rows

    async def close_orphan_asks(self, before: datetime) -> int:
        """A restart kills a question being answered: every ask (job ask mode
        or Assistant thread) older than `before` with neither an answer nor a
        status gets one `status`. One statement, so a second call adds nothing."""
        cur = await self._write(
            "INSERT INTO messages (ts, job_id, thread_id, role, kind, text, data) "
            "SELECT ?, a.job_id, a.thread_id, 'system', 'status', ?, "
            "json_object('phase', CASE WHEN a.job_id IS NULL THEN 'assistant' ELSE 'ask' END, "
            "'ask', a.id) FROM messages a WHERE a.kind = 'ask' AND a.ts < ? "
            "AND NOT EXISTS (SELECT 1 FROM messages r WHERE r.kind IN ('answer', 'status') "
            "AND json_extract(r.data, '$.ask') = a.id)",
            (iso(), "No answer: the server restarted while answering - ask again", iso(before)))
        return cur.rowcount

    async def action_message(self, action_id: str) -> dict | None:
        """The `action` message of an Assistant thread carrying `action_id`."""
        rows = await self._read(
            "SELECT * FROM messages WHERE thread_id IS NOT NULL AND kind = 'action' "
            "AND json_extract(data, '$.action_id') = ?", (action_id,))
        if not rows:
            return None
        rows[0]["data"] = json.loads(rows[0]["data"] or "{}")
        return rows[0]

    async def set_message_data(self, message_id: int, data: dict) -> None:
        await self._write("UPDATE messages SET data = ? WHERE id = ?", (json.dumps(data), message_id))

    async def changed_job_ids(self, since: datetime) -> set[str]:
        """Jobs whose conversation or outcome was written since `since`."""
        rows = await self._read(
            "SELECT DISTINCT job_id FROM messages WHERE job_id IS NOT NULL AND ts > ? "
            "UNION SELECT job_id FROM job_outcomes WHERE ts > ?", (iso(since), iso(since)))
        return {r["job_id"] for r in rows}

    # ---------------- Assistant threads (assistant.py) ----------------

    async def create_thread(self, thread_id: str, title: str, origin: str, *,
                            slack_channel: str | None = None, slack_ts: str | None = None) -> dict | None:
        """A new thread (None when a thread of the same Slack thread came
        first — the caller reads that one)."""
        now = iso()
        await self._write(
            "INSERT OR IGNORE INTO assistant_threads (id, title, origin, created_at, updated_at, "
            "slack_channel, slack_ts) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (thread_id, title, origin, now, now, slack_channel, slack_ts))
        return await self.thread(thread_id)

    async def thread(self, thread_id: str) -> dict | None:
        rows = await self._read("SELECT * FROM assistant_threads WHERE id = ?", (thread_id,))
        return rows[0] if rows else None

    async def slack_assistant_thread(self, channel: str, thread_ts: str) -> dict | None:
        rows = await self._read(
            "SELECT * FROM assistant_threads WHERE slack_channel = ? AND slack_ts = ?",
            (channel, thread_ts))
        return rows[0] if rows else None

    async def threads(self, limit: int = 500) -> list[dict]:
        """The Assistant's threads, newest first (by last activity)."""
        return await self._read(
            "SELECT * FROM assistant_threads ORDER BY updated_at DESC, created_at DESC LIMIT ?",
            (limit,))

    async def touch_thread(self, thread_id: str, session_id: str | None = None) -> None:
        """Mark activity on a thread; `session_id` once a run answered."""
        await self._write(
            "UPDATE assistant_threads SET updated_at = ?, session_id = COALESCE(?, session_id) "
            "WHERE id = ?", (iso(), session_id, thread_id))

    async def set_thread_model(self, thread_id: str, model: str | None) -> None:
        """The model a question of the thread is answered with (None: the
        `assistant` role's); the thread keeps the latest."""
        await self._write("UPDATE assistant_threads SET model = ? WHERE id = ?", (model, thread_id))
