"""Knowledge items: the Confluence copy and the repo maps, as rows of the `knowledge` table.
"""

from __future__ import annotations

import json

from .base import EventStoreBase, iso


class KnowledgeItemsPart(EventStoreBase):
    """The `knowledge` table."""

    async def put_knowledge(self, source: str, key: str, *, title: str, url: str, version: str,
                            content: str | None, meta: dict) -> None:
        """Insert or update one item; `content=None` keeps the stored content
        (a page that only moved in the tree)."""
        await self._write(
            "INSERT INTO knowledge (source, key, title, url, version, updated_at, content, meta) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(source, key) DO UPDATE SET "
            "title = excluded.title, url = excluded.url, version = excluded.version, "
            "updated_at = excluded.updated_at, content = COALESCE(excluded.content, knowledge.content), "
            "meta = excluded.meta",
            (source, key, title, url, version, iso(), content, json.dumps(meta)))

    async def knowledge_items(self, source: str | None = None, content: bool = False) -> list[dict]:
        cols = "*" if content else "id, source, key, title, url, version, updated_at, meta"
        sql, args = f"SELECT {cols} FROM knowledge", ()
        if source:
            sql, args = sql + " WHERE source = ?", (source,)
        rows = await self._read(sql + " ORDER BY source, key", args)
        for r in rows:
            r["meta"] = json.loads(r["meta"] or "{}")
        return rows

    async def knowledge_item(self, source: str, key: str) -> dict | None:
        rows = await self._read("SELECT * FROM knowledge WHERE source = ? AND key = ?", (source, key))
        if not rows:
            return None
        rows[0]["meta"] = json.loads(rows[0]["meta"] or "{}")
        return rows[0]

    async def delete_knowledge(self, source: str, keys: list[str]) -> None:
        for key in keys:
            await self._write("DELETE FROM knowledge WHERE source = ? AND key = ?", (source, key))
