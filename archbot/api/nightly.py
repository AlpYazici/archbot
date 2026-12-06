"""What the nightly routine produced, read-only (/api/factory): the knowledge
copy and the repo maps (knowledge.py), the Slack channel notes
(slack.write_notes), the observer / retro reports and the database
backups."""

from __future__ import annotations

import re
from datetime import UTC, date, datetime
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request

from .. import knowledge
from .request_context import events_of, known_project

router = APIRouter(prefix="/api/factory")


@router.get("/knowledge")
async def knowledge_status(request: Request, project: str | None = None) -> dict:
    """The sources and their counts, the last sync, each repo's map version /
    age — of the installation, or of `project`."""
    return await knowledge.status(request.app.state.engine, known_project(request, project))


@router.get("/knowledge/items")
async def knowledge_items(source: str, request: Request, space: str | None = None) -> list[dict]:
    """A source's items without their content, for opening one: `key`,
    `title`, `url`, `version`, `updated_at` and `path` (a Confluence page's
    ancestor titles, root first), in tree order; `space` keeps one space."""
    rows = [r for r in await events_of(request).knowledge_items(source)
            if space is None or r["meta"].get("space") == space]
    out = [{"key": r["key"], "title": r["title"], "url": r["url"], "version": r["version"],
            "updated_at": r["updated_at"],
            "path": [a["title"] for a in r["meta"].get("ancestors") or []]} for r in rows]
    return sorted(out, key=lambda r: [*r["path"], r["title"]])


@router.get("/knowledge/item")
async def knowledge_item(source: str, key: str, request: Request) -> dict:
    """One item in full: a Confluence page copy or a repo map (markdown)."""
    row = await events_of(request).knowledge_item(source, key)
    if row is None:
        raise HTTPException(404, "unknown knowledge item")
    return row


# ---------------- Slack notes (slack.write_notes, read-only) ----------------

@router.get("/slack/notes")
async def slack_notes(request: Request, day: str | None = None) -> dict:
    """The nightly channel notes of `day` (YYYY-MM-DD; default the newest
    day with notes) and the days that have notes, newest first (at most
    60). Channel names come from the recorded directory only."""
    if day is not None:
        try:
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
                raise ValueError
            date.fromisoformat(day)
        except ValueError:
            raise HTTPException(400, "day must be YYYY-MM-DD") from None
    es = events_of(request)
    days = await es.slack_note_days()
    day = day or (days[0] if days else None)
    notes = await es.slack_notes(day) if day else []
    return {"day": day, "days": days, "notes": [
        {"channel": n["channel"], "name": (await es.slack_name(n["channel"]) or {}).get("name"),
         "text": n["text"], "ts": n["ts"]} for n in notes]}


# ---------------- nightly routine artefacts (read-only) ----------------

def _report_kind(name: str) -> str:
    for kind in ("observer", "retro", "baseline"):
        if name.startswith(f"{kind}-"):
            return kind
    return "other"


def _files(directory: str, pattern: str) -> list[dict]:
    """Files matching `pattern` directly in `directory`, newest first."""
    d = Path(directory)
    if not d.is_dir():
        return []
    rows = []
    for p in d.glob(pattern):
        if p.is_file():
            st = p.stat()
            rows.append({"name": p.name, "size": st.st_size,
                         "mtime": datetime.fromtimestamp(st.st_mtime, UTC).isoformat()})
    rows.sort(key=lambda r: r["mtime"], reverse=True)
    return rows


@router.get("/reports")
async def list_reports(request: Request) -> list[dict]:
    """The nightly observer / weekly retro markdown reports (settings.reports_dir)."""
    return [{**r, "kind": _report_kind(r["name"])}
            for r in _files(request.app.state.settings.reports_dir, "*.md")]


@router.get("/reports/file")
async def report_file(name: str, request: Request) -> dict:
    if "/" in name or "\\" in name or name.startswith(".") or not name.endswith(".md"):
        raise HTTPException(400, "invalid report name")
    target = Path(request.app.state.settings.reports_dir) / name
    if not target.is_file():
        raise HTTPException(404, "unknown report")
    return {"name": name, "content": target.read_text(errors="replace")[:500_000]}


@router.get("/backups")
async def list_backups(request: Request) -> list[dict]:
    """The nightly database backups (settings.backup_dir). The backup step
    records no event, so its files are its heartbeat."""
    return _files(request.app.state.settings.backup_dir, "archbot-*.db")
