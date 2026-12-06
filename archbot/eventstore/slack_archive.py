"""The Slack archive: the threads the bot opened, every recorded message, the name directory
and the nightly channel notes.
"""

from __future__ import annotations

import json
import re
from datetime import datetime

from .base import EventStoreBase, iso

# Slack messages that are conversation: plain ones, file shares, thread
# broadcasts, /me and other bots' posts — not joins, topic changes and the like.
_SLACK_TALK = ("(subtype IS NULL OR subtype IN "
               "('file_share', 'thread_broadcast', 'me_message', 'bot_message'))")


class SlackArchivePart(EventStoreBase):
    """The `slack_threads`, `slack_messages`, `slack_directory` and `slack_notes` tables."""

    async def add_slack_thread(self, thread_ts: str, channel: str, key: str, kind: str, text: str) -> None:
        await self._write(
            "INSERT OR IGNORE INTO slack_threads (thread_ts, channel, key, kind, text, ts) "
            "VALUES (?, ?, ?, ?, ?, ?)", (thread_ts, channel, key, kind, text[:8000], iso()))

    async def slack_thread(self, thread_ts: str) -> dict | None:
        rows = await self._read("SELECT * FROM slack_threads WHERE thread_ts = ?", (thread_ts,))
        return rows[0] if rows else None

    async def slack_thread_for(self, key: str) -> dict | None:
        rows = await self._read(
            "SELECT * FROM slack_threads WHERE key = ? ORDER BY ts DESC LIMIT 1", (key,))
        return rows[0] if rows else None

    # ---------------- Slack messages, names, notes ----------------

    async def record_slack_message(self, row: dict, edit: bool = False) -> None:
        """One message (`channel`, `ts`, `thread_ts`, `user`, `text`,
        `subtype`, `files`, `edited_ts`). A recorded message is never
        overwritten by a new copy (backfill vs. live); an edit updates its
        text, files and edited_ts (and records it when it was never seen)."""
        on_conflict = "DO NOTHING"
        if edit:
            on_conflict = ("DO UPDATE SET text = excluded.text, files = excluded.files, "
                           "edited_ts = COALESCE(excluded.edited_ts, edited_ts), "
                           "changed_at = excluded.changed_at")
        now = iso()
        await self._write(
            "INSERT INTO slack_messages (channel, ts, thread_ts, user, text, subtype, files, "
            "edited_ts, received_at, changed_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            f"ON CONFLICT(channel, ts) {on_conflict}",
            (row["channel"], row["ts"], row.get("thread_ts"), row.get("user"),
             (row.get("text") or "")[:40_000], row.get("subtype"),
             json.dumps(row.get("files") or []), row.get("edited_ts"), now, now))

    async def slack_message_files(self, channel: str, ts: str) -> list[dict]:
        rows = await self._read(
            "SELECT files FROM slack_messages WHERE channel = ? AND ts = ?", (channel, ts))
        return json.loads(rows[0]["files"] or "[]") if rows else []

    async def delete_slack_message(self, channel: str, ts: str) -> None:
        """A message its author deleted: marked, and its text and files'
        text gone — nothing keeps what a person took back."""
        await self._write(
            "UPDATE slack_messages SET deleted = 1, text = '', files = NULL, changed_at = ? "
            "WHERE channel = ? AND ts = ?", (iso(), channel, ts))

    async def slack_changes(self, since: datetime | None) -> tuple[list[dict], list[dict]]:
        """What the Assistant's render brings up to date: (channel, ts) of
        every message recorded, edited or deleted since `since`, and
        (channel, day) of every note written since then (all without)."""
        cut = iso(since) if since else ""
        msgs = await self._read(
            "SELECT channel, ts FROM slack_messages WHERE changed_at > ?",
            (cut,))
        notes = await self._read("SELECT channel, day FROM slack_notes WHERE ts > ?", (cut,))
        return msgs, notes

    async def slack_messages(self, channel: str, *, thread_ts: str | None = None,
                             since: str | None = None, until: str | None = None,
                             limit: int = 200) -> list[dict]:
        """A channel's conversation (deleted messages and channel events such
        as joins left out), oldest first: the latest `limit` of a thread (its
        root and replies) or of the [since, until) ts range."""
        sql = f"SELECT * FROM slack_messages WHERE channel = ? AND deleted = 0 AND {_SLACK_TALK}"
        args: list = [channel]
        if thread_ts:
            sql += " AND (ts = ? OR thread_ts = ?)"
            args += [thread_ts, thread_ts]
        if since:
            sql += " AND ts >= ?"
            args.append(since)
        if until:
            sql += " AND ts < ?"
            args.append(until)
        rows = await self._read(sql + " ORDER BY ts DESC LIMIT ?", (*args, limit))
        for r in rows:
            r["files"] = json.loads(r["files"] or "[]")
        return rows[::-1]

    async def slack_activity(self, since: str, until: str) -> dict[str, int]:
        """{channel: conversation messages} in the [since, until) ts range."""
        rows = await self._read(
            "SELECT channel, COUNT(*) AS n FROM slack_messages WHERE deleted = 0 "
            f"AND {_SLACK_TALK} AND ts >= ? AND ts < ? GROUP BY channel ORDER BY channel",
            (since, until))
        return {r["channel"]: r["n"] for r in rows}

    async def slack_channel_count(self) -> int:
        """How many channels have recorded messages."""
        return (await self._read("SELECT COUNT(DISTINCT channel) AS n FROM slack_messages"))[0]["n"]

    async def slack_channels(self) -> list[dict]:
        """The Slack channels the directory knows: [{id, name}] by name."""
        return [{"id": r["id"], "name": r["name"]} for r in await self._read(
            "SELECT id, name FROM slack_directory WHERE kind = 'channel' ORDER BY name")]

    async def slack_name(self, sid: str) -> dict | None:
        rows = await self._read("SELECT * FROM slack_directory WHERE id = ?", (sid,))
        return rows[0] if rows else None

    async def set_slack_name(self, sid: str, kind: str, name: str) -> None:
        await self._write(
            "INSERT INTO slack_directory (id, kind, name, updated_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET kind = excluded.kind, name = excluded.name, "
            "updated_at = excluded.updated_at", (sid, kind, name, iso()))

    async def set_slack_note(self, channel: str, day: str, text: str) -> None:
        await self._write(
            "INSERT INTO slack_notes (channel, day, text, ts) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(channel, day) DO UPDATE SET text = excluded.text, ts = excluded.ts",
            (channel, day, text, iso()))

    async def slack_mentions(self, terms: list[str], since: str, limit: int = 5) -> list[dict]:
        """The latest channel messages since the ts `since` naming any of
        `terms` (issue keys) — direct messages left out —, newest first."""
        if not terms:
            return []
        like = " OR ".join("text LIKE ?" for _ in terms)
        rows = await self._read(
            f"SELECT * FROM slack_messages WHERE deleted = 0 AND {_SLACK_TALK} AND ts >= ? "
            f"AND channel NOT LIKE 'D%' AND ({like}) ORDER BY ts DESC",
            (since, *(f"%{t}%" for t in terms)))
        # The whole key: ACME-12 is not named by a message about ACME-123.
        named = re.compile(r"(?<![\w-])(?:" + "|".join(map(re.escape, terms)) + r")(?![\w-])")
        rows = [r for r in rows if named.search(r["text"] or "")][:limit]
        for r in rows:
            r["files"] = json.loads(r["files"] or "[]")
        return rows

    async def slack_notes(self, day: str) -> list[dict]:
        return await self._read("SELECT * FROM slack_notes WHERE day = ? ORDER BY channel", (day,))

    async def slack_note_days(self, limit: int = 60) -> list[str]:
        """The days that have channel notes, newest first."""
        rows = await self._read("SELECT DISTINCT day FROM slack_notes ORDER BY day DESC LIMIT ?",
                                (limit,))
        return [r["day"] for r in rows]
