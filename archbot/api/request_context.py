"""What the /api modules read from a request: the app's settings, projects
registry, engine and event store, a `?project=` key, the client surface that
acts; and the repo registry's reload after a change."""

from __future__ import annotations

from fastapi import HTTPException, Request

from ..config import Settings
from ..projects import Projects
from ..repos import RepoRegistry


def settings_of(request: Request) -> Settings:
    return request.app.state.settings


def projects_of(request: Request) -> Projects:
    return request.app.state.projects


def engine_of(request: Request):
    return request.app.state.engine


def reload_registry(request: Request) -> None:
    request.app.state.engine.registry = RepoRegistry.load(settings_of(request))


def known_project(request: Request, project: str | None) -> str | None:
    """A `?project=` value: None (the whole installation) or a known
    project's key; 404 for any other."""
    if project is not None and project not in projects_of(request):
        raise HTTPException(404, detail=f"unknown project {project!r}")
    return project


def events_of(request: Request):
    return request.app.state.engine.events


def actor_of(request: Request) -> str:
    # The shared API token carries no identity: name the client surface.
    return "cli" if request.headers.get("x-archbot-client") == "cli" else "dashboard"
