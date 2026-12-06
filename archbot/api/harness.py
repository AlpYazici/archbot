"""A project's versioned files (/api/factory; archbot/harness.py keeps
them): a revision's files, one file, the history and the diffs, writes,
deletes and rollbacks (each a new revision, an `archbot.harness_revision`
event); the agent roles; and the dashboard's switches, a profile / instance
value each."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel

from ..event_bus import bus
from ..harness import (
    AGENTS,
    CONFIG_FILES,
    INSTANCE_TOML,
    Harness,
    HarnessConflict,
    HarnessError,
    dir_path,
    with_value,
)
from ..project_scope import INSTANCE, scope
from ..workpackage import roles
from .request_context import actor_of, events_of, projects_of, settings_of

router = APIRouter(prefix="/api/factory")


# A project's files are named as in its profile directory: the config files
# by their name (`profile.toml`, `policy.toml`, `analysis-format.toml`), the
# harness files `harness/<path>` (the write endpoints also take the bare
# `<path>`); the instance's three files by their name. `?project=` names the
# project, or `instance`; without it only the only project — with several a
# 400 (`project` is required: project_scope.ProjectScopeError, server.py). Every
# change is a new revision (author, reason); a write that changes nothing
# creates none.

_HARNESS = "harness/"


def _kind(path: str) -> str:
    return ("skill" if path.startswith("skills/") else "rule" if path.startswith("rules/")
            else "config" if path in (AGENTS, INSTANCE_TOML, *CONFIG_FILES) else "guidance")


def _project(request: Request, project: str | None) -> Harness:
    projects = projects_of(request)
    try:
        return projects.get(project) if project else projects.current()
    except KeyError as exc:
        raise HTTPException(404, exc.args[0]) from None


@router.get("/harness")
async def harness(request: Request, rev: int | None = None, project: str | None = None) -> dict:
    """The files of the project's active revision (or of revision `rev`)."""
    h = _project(request, project)
    active = h.active()
    rev = rev or active.rev
    try:
        snapshot = active.files if rev == active.rev else h.files(rev)
    except KeyError as exc:
        raise HTTPException(404, exc.args[0]) from None
    files = [{"path": dir_path(p, h.kind), "kind": _kind(p), "size": len(c.encode())}
             for p, c in snapshot.items()]
    return {"profile": active.profile.name if active.profile else h.project,
            "language": active.profile.language if active.profile else None, "rev": rev,
            "files": sorted(files, key=lambda f: f["path"])}


@router.get("/agents")
async def agents(request: Request, project: str | None = None) -> dict:
    """Every agent role of the project (`instance`: the installation's own
    roles): its settings, facts, harness and inputs (workpackage.roles)."""
    with scope(_project(request, project).project):
        return roles(settings_of(request), projects_of(request))


@router.get("/harness/file")
async def harness_file(path: str, request: Request, rev: int | None = None,
                       project: str | None = None) -> dict:
    """A file of the project's active revision (or of revision `rev`)."""
    h = _project(request, project)
    rev = rev or h.active().rev
    try:
        snap = path.removeprefix(_HARNESS)
        if not (path.startswith(_HARNESS) or dir_path(snap, h.kind) == path):
            raise KeyError(path)
        content = h.files(rev)[snap]
    except KeyError:
        raise HTTPException(404, f"no {path} in harness revision {rev}") from None
    return {"path": path, "rev": rev, "content": content}


@router.get("/harness/history")
async def harness_history(request: Request, limit: int = 100,
                          project: str | None = None) -> list[dict]:
    """Revisions newest first: rev, ts, author, reason, changed paths."""
    h = _project(request, project)
    rows = await asyncio.to_thread(h.history, max(1, min(limit, 1000)))
    return [{**r, "changed": [dir_path(p, h.kind) for p in r["changed"]]} for r in rows]


@router.get("/harness/diff")
async def harness_diff(request: Request, to: int, from_: int = Query(alias="from"),
                       project: str | None = None) -> dict:
    """A unified diff per changed path from revision `from` to `to` (both
    revisions of the project)."""
    h = _project(request, project)
    try:
        files = await asyncio.to_thread(h.diff, from_, to)
    except KeyError as exc:
        raise HTTPException(404, exc.args[0]) from None
    return {"from": from_, "to": to,
            "files": [{**f, "path": dir_path(f["path"], h.kind)} for f in files]}


async def record_revision(request: Request, project: str, rev: int, author: str,
                          reason: str) -> None:
    """A new revision of `project` (or the instance), recorded as an
    `archbot.harness_revision` event."""
    await events_of(request).record_event(
        "archbot", "archbot.harness_revision", origin="human",
        payload={"project": project, "rev": rev, "author": author, "reason": reason})
    bus.publish({"type": "factory"})


async def _harness_change(request: Request, project: str | None, author: str | None,
                          reason: str, change) -> dict:
    """Run `change(harness, author, reason)` (a write) on the project; 400
    when it would leave an invalid harness, 404 for an unknown file /
    revision."""
    if not reason.strip():
        raise HTTPException(400, "a reason is required")
    if (author or "").startswith("learning:"):
        # Reserved for a learning applied through its regression replay
        # (learned_rules.apply_learning), never a client's claim.
        raise HTTPException(400, "the author 'learning:…' is reserved for applied learnings")
    author = author or actor_of(request)
    h = _project(request, project)
    try:
        rev = await asyncio.to_thread(change, h, author, reason.strip())
    except HarnessConflict as exc:
        raise HTTPException(409, str(exc)) from None
    except HarnessError as exc:
        raise HTTPException(400, str(exc)) from None
    except KeyError as exc:
        raise HTTPException(404, exc.args[0]) from None
    if rev is not None:
        await record_revision(request, h.project, rev, author, reason)
    return {"rev": rev or h.active().rev, "changed": rev is not None}


class HarnessFileIn(BaseModel):
    path: str
    content: str
    reason: str
    author: str | None = None
    # The revision the edit started from: 409 when a later one changed the file.
    base_rev: int | None = None


@router.put("/harness/file")
async def harness_put(body: HarnessFileIn, request: Request, project: str | None = None) -> dict:
    """Create or replace a file → a new revision (none when unchanged); 409
    when `base_rev` is given and a later revision changed the file."""
    path = body.path.removeprefix(_HARNESS)
    return await _harness_change(request, project, body.author, body.reason,
                                 lambda h, a, r: h.write(path, body.content, author=a, reason=r,
                                                         base_rev=body.base_rev))


@router.delete("/harness/file")
async def harness_delete(path: str, reason: str, request: Request,
                         author: str | None = None, project: str | None = None) -> dict:
    """Delete a file → a new revision."""
    path = path.removeprefix(_HARNESS)
    return await _harness_change(request, project, author, reason,
                                 lambda h, a, r: h.delete(path, author=a, reason=r))


# ---------------- bot settings (the dashboard's switches) ----------------
#
# A few profile / instance values the dashboard edits directly — each change
# a new revision of its file (harness.with_value keeps the rest of the file),
# validated like any harness write, in the history, rollback-able.

# (file, table, key, type) of each switch; the file's owner: a project's
# profile.toml, or the installation's instance.toml.
SETTINGS = (
    ("profile.toml", "pr", "draft", bool),
    ("profile.toml", "pr", "default_reviewers", list),
    ("profile.toml", "slack", "merge_reminders_dm", bool),
    ("profile.toml", "slack", "merge_reminders_authors", bool),
    ("profile.toml", "slack", "critical_channel", str),
    (INSTANCE_TOML, "schedule", "reminders_at", str),
)


def _setting_value(request: Request, h: Harness, file: str, table: str, key: str):
    """A switch's value as the active revision reads it (defaults included)."""
    owner = projects_of(request).instance_config if file == INSTANCE_TOML else h.active().profile
    return getattr(getattr(owner, table), key)


@router.get("/settings")
async def settings_get(request: Request, project: str | None = None) -> dict:
    """The dashboard's switches of the project (and the installation's), with
    their values, and the Slack channels the bot knows (for a channel pick)."""
    h = _project(request, project)
    return {
        "project": h.project,
        "settings": [{"file": f, "table": t, "key": k, "type": typ.__name__,
                      "value": _setting_value(request, h, f, t, k)} for f, t, k, typ in SETTINGS],
        "channels": await events_of(request).slack_channels(),
    }


class SettingIn(BaseModel):
    file: str
    table: str
    key: str
    value: bool | int | str | list[str]
    author: str | None = None


@router.put("/settings")
async def settings_put(body: SettingIn, request: Request, project: str | None = None) -> dict:
    """Set one switch: a new revision of its file (400 for an unknown switch,
    a value of the wrong type, or one the file's validation refuses)."""
    kind = next((typ for f, t, k, typ in SETTINGS if (f, t, k) == (body.file, body.table, body.key)), None)
    if kind is None:
        raise HTTPException(400, f"not a dashboard setting: {body.table}.{body.key}")
    if not (isinstance(body.value, kind) and not (kind is not bool and isinstance(body.value, bool))
            and (kind is not list or all(isinstance(v, str) for v in body.value))):
        raise HTTPException(400, f"{body.table}.{body.key} takes a {kind.__name__}")
    target = INSTANCE if body.file == INSTANCE_TOML else project
    reason = f"dashboard setting {body.table}.{body.key} = {body.value!r}"

    def change(h, author, why):
        text = h.active().files.get(body.file, "")
        return h.write(body.file, with_value(text, body.table, body.key, body.value), author=author, reason=why)
    return await _harness_change(request, target, body.author, reason, change)


class RollbackIn(BaseModel):
    rev: int
    reason: str = ""
    author: str | None = None


@router.post("/harness/rollback")
async def harness_rollback(body: RollbackIn, request: Request,
                           project: str | None = None) -> dict:
    """A new revision with the files of revision `rev`."""
    return await _harness_change(request, project, body.author,
                                 body.reason or f"rollback to rev {body.rev}",
                                 lambda h, a, r: h.rollback(body.rev, author=a, reason=r))
