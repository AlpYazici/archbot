"""The projects (/api/projects; archbot/projects.py): the list, a new one, and a
project's whole file set keyed by its snapshot paths (the harness files
without `harness/`) with the repository pool as a pool.toml text — what
`archbot project export` writes and `archbot project import` reads."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from ..event_bus import bus
from ..harness import HarnessError
from ..project_scope import INSTANCE
from ..repos import RepoRegistry, parse_pool, pool_toml
from .harness import record_revision
from .request_context import actor_of, projects_of, reload_registry

projects_router = APIRouter(prefix="/api/projects")


@projects_router.get("")
async def list_projects(request: Request) -> list[dict]:
    """Every project (the instance's file set aside): key, profile name,
    active revision."""
    projects = projects_of(request)
    out = []
    for key in projects:
        active = projects.get(key).active()
        out.append({"key": key, "name": active.profile.name, "rev": active.rev})
    return out


class ProjectIn(BaseModel):
    key: str
    name: str = Field(min_length=1)


@projects_router.post("", status_code=201)
async def create_project(body: ProjectIn, request: Request) -> dict:
    """A new project from the package's default profile, named `name`: 201
    {key, name, rev}; 409 for an existing key, 422 for an invalid or
    reserved one (projects.KEY_RE)."""
    projects = projects_of(request)
    if body.key in projects:
        raise HTTPException(409, f"project {body.key!r} exists")
    author = actor_of(request)
    try:
        rev = await asyncio.to_thread(projects.create, body.key, body.name, author)
    except HarnessError as exc:
        raise HTTPException(422, str(exc)) from None
    await record_revision(request, body.key, rev, author, f"new project {body.name}")
    return {"key": body.key, "name": body.name, "rev": rev}


@projects_router.get("/{key}/files")
async def project_files(key: str, request: Request, rev: int | None = None) -> dict:
    """The project's files at revision `rev` (default: the active one) and
    its registered repos as a pool.toml (`instance`: its files, no pool)."""
    settings = request.app.state.settings
    try:
        rev, files = projects_of(request).export(key, rev)
    except KeyError as exc:
        raise HTTPException(404, exc.args[0]) from None
    return {"key": key, "rev": rev, "files": files,
            "pool": "" if key == INSTANCE else pool_toml(RepoRegistry.load(settings).for_project(key))}


class ProjectFilesIn(BaseModel):
    files: dict[str, str]
    pool: str = ""
    reason: str
    author: str | None = None


@projects_router.put("/{key}/files")
async def project_import(key: str, body: ProjectFilesIn, request: Request) -> dict:
    """Replace the project's files → one new revision (none when identical),
    then register the pool's repos the database lacks (a registered repo is
    never changed)."""
    settings = request.app.state.settings
    if not body.reason.strip():
        raise HTTPException(400, "a reason is required")
    try:
        pool = parse_pool(body.pool, settings.pool_dir)
    except ValueError as exc:
        raise HTTPException(400, f"pool.toml: {exc}") from None
    author = body.author or actor_of(request)
    try:
        rev, added = await asyncio.to_thread(projects_of(request).import_files, key, body.files,
                                             pool, author, body.reason.strip())
    except HarnessError as exc:
        raise HTTPException(400, str(exc)) from None
    except KeyError as exc:
        raise HTTPException(404, exc.args[0]) from None
    if rev is not None:
        await record_revision(request, key, rev, author, body.reason)
    if added:
        reload_registry(request)
        bus.publish({"type": "repos"})
    return {"rev": rev or projects_of(request).get(key).active().rev, "changed": rev is not None,
            "registered": added}
