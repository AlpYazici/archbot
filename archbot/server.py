"""The FastAPI app: `create_app` assembles it (the lifespan, the error
handler, the middlewares, the routers, /health, the webhooks, the
dashboard) and `lifespan` starts and stops what runs behind it (engine,
job queue, poller, Slack socket). The /api routes and their guard live in
the api package (the guard in api/auth.py), the HMAC webhooks in webhooks.py.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
from contextlib import asynccontextmanager
from datetime import datetime
from functools import partial
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.gzip import GZipMiddleware

from . import api, github_auth, webhooks
from .config import Settings, get_settings
from .container import kill_orphan_sandboxes, sandbox_subnets
from .engine import Engine
from .jira_client import JiraClient
from .models import utcnow
from .poller import Poller
from .project_scope import ProjectScopeError
from .projects import Projects
from .queue_worker import JobQueue
from .slack_socket import SlackSocket
from .tracker import Tracker

log = logging.getLogger(__name__)

# Docker's default address pools: the sandboxes' while their network is unknown.
_DOCKER_POOLS = (ipaddress.ip_network("172.16.0.0/12"), ipaddress.ip_network("192.168.0.0/16"))


async def _read_sandbox_nets(app: FastAPI, settings: Settings) -> None:
    """Retry reading the sandbox network's subnets until it works."""
    while True:
        await asyncio.sleep(60)
        if nets := await sandbox_subnets(settings.agent_container_network):
            app.state.sandbox_nets = nets
            log.info("sandbox network %s read: %s", settings.agent_container_network, nets)
            return


async def _resolve_bot_account_id(settings: Settings, projects: Projects) -> str | None:
    if not (settings.jira_bot_email and settings.jira_bot_api_token):
        return None
    try:
        tracker: Tracker = JiraClient(settings, projects=projects)
        async with tracker as jira:
            return await jira.me()
    except Exception:  # noqa: BLE001 — best effort; mention filtering degrades gracefully
        log.warning("could not resolve bot account id; self-comment filtering disabled")
        return None


async def _sandbox_networks(app: FastAPI, settings: Settings) -> None:
    """Sets the sandboxes' networks, which the /api guard refuses (`app.state.sandbox_nets`)."""
    app.state.sandbox_nets = []
    if settings.run_agent_in_container:
        app.state.sandbox_nets = await sandbox_subnets(settings.agent_container_network)
        if not app.state.sandbox_nets:
            # Never fail open: until the network can be read, Docker's
            # default address pools count as the sandboxes'.
            log.error("the sandbox network %s could not be read: refusing /api from Docker's "
                      "default pools until it can", settings.agent_container_network)
            app.state.sandbox_nets = list(_DOCKER_POOLS)
            app.state.sandbox_retry = asyncio.create_task(_read_sandbox_nets(app, settings))


async def _recover(engine: Engine, settings: Settings, started: datetime) -> None:
    """Recovers the jobs a crash left mid-flight and closes the questions it left open."""
    # Recover any job a previous crash left mid-flight before serving.
    if settings.recover_on_startup:
        try:
            await engine.recover_stuck()
        except Exception:
            log.exception("startup recovery failed")
    try:
        await engine.events.close_orphan_asks(started)
    except Exception:
        log.exception("closing unanswered questions failed")


def _start_sources(app: FastAPI, settings: Settings) -> None:
    """Starts the event sources: Jira / GitHub polling and the Slack socket."""
    # Jira and GitHub events by polling (no inbound route needed).
    app.state.poller = Poller(app.state.engine, app.state.queue.enqueue_nowait, settings,
                              app.state.projects)
    app.state.poller.start()
    # Slack by an outbound websocket (Socket Mode); inert without its config.
    app.state.slack = SlackSocket(app.state.engine, app.state.queue.enqueue_nowait, settings,
                                  app.state.projects)
    app.state.slack.start()


async def _shutdown(app: FastAPI) -> None:
    """Clean teardown: stops Slack, polling and workers, closes the DB."""
    if retry := getattr(app.state, "sandbox_retry", None):
        retry.cancel()
    await app.state.slack.stop()
    await app.state.poller.stop()
    await app.state.queue.stop()
    try:
        app.state.engine.close()
    except Exception:
        log.exception("engine close failed")


@asynccontextmanager
async def lifespan(settings: Settings, engine: Engine | None, app: FastAPI):
    """Starts what runs behind the app, and stops it at shutdown."""
    started = utcnow()
    github_auth.configure(settings)
    # The projects and the instance: seeded from their directories into
    # an empty database; a broken configuration stops the start.
    p = app.state.projects
    log.info("projects %s, instance rev %s",
             ", ".join(f"{k} rev {p.get(k).active().rev}" for k in p),
             p.instance().active().rev)
    app.state.engine = engine or Engine(settings, projects=app.state.projects)
    app.state.queue = JobQueue(
        app.state.engine, settings.max_concurrent_jobs, settings.max_queue_size
    )
    # A restart ended the runs, not their sibling containers: those go first.
    await kill_orphan_sandboxes(settings.sandbox_owner)
    await _sandbox_networks(app, settings)
    await _recover(app.state.engine, settings, started)
    await app.state.queue.start()
    # Dequeued work goes through the same worker pool; queued work resumes.
    app.state.engine.start(app.state.queue.enqueue_nowait)
    app.state.bot_account_id = await _resolve_bot_account_id(settings, app.state.projects)
    _start_sources(app, settings)
    log.info(
        "archbot up (dry_run=%s, run_agent_in_container=%s, bot_account_id=%s)",
        settings.dry_run,
        settings.run_agent_in_container,
        app.state.bot_account_id,
    )
    try:
        yield
    finally:
        await _shutdown(app)


async def _project_required(request: Request, exc: ProjectScopeError) -> JSONResponse:
    """Several projects and the call named none: the caller must say which (400)."""
    return JSONResponse({"detail": str(exc)}, status_code=400)


async def _immutable_assets(request: Request, call_next):
    """Marks the build's content-hashed assets as cached for good."""
    response = await call_next(request)
    if request.url.path.startswith("/_next/static/"):
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    return response


async def health(request: Request) -> dict:
    """Liveness, with the mode the bot runs in."""
    settings = request.app.state.settings
    return {
        "ok": True,
        "dry_run": settings.dry_run,
        "backend": "container" if settings.run_agent_in_container else "host",
    }


def _mount_ui(app: FastAPI, settings: Settings) -> None:
    """Serves the dashboard's static build at / when `ui_dir` is a directory."""
    if settings.ui_dir and Path(settings.ui_dir).is_dir():
        app.mount("/", StaticFiles(directory=settings.ui_dir, html=True), name="ui")
        log.info("serving dashboard from %s", settings.ui_dir)


def create_app(settings: Settings | None = None, engine: Engine | None = None) -> FastAPI:
    """The app, assembled from its parts in a fixed order."""
    settings = settings or get_settings()

    # No /docs, /redoc or /openapi.json: outside /api they would describe it
    # past the token guard.
    app = FastAPI(title="archbot", lifespan=partial(lifespan, settings, engine), docs_url=None,
                  redoc_url=None, openapi_url=None)
    app.state.settings = settings
    # The projects' configuration: one registry, shared by the engine, the
    # API and the event sources (projects.py).
    app.state.projects = engine.projects if engine else Projects.open(settings)
    app.add_exception_handler(ProjectScopeError, _project_required)

    # The dashboard is reached over a VPN: compressed answers (the SSE stream
    # is left alone — text/event-stream is excluded by default), and the
    # build's content-hashed assets cached for good.
    app.add_middleware(GZipMiddleware, minimum_size=1024)
    app.middleware("http")(_immutable_assets)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[o.strip() for o in settings.ui_origins.split(",") if o.strip()],
        allow_methods=["*"],
        allow_headers=["*"],
    )
    # Added last, so it runs first: the guard is the outermost middleware.
    app.middleware("http")(api.auth.guard)

    # Management API (repos/jobs): reached over the internal network / a VPN only.
    app.include_router(api.router)
    app.get("/health")(health)
    app.include_router(webhooks.router)

    # Serve the dashboard SPA at / (added last so /health, /webhook, /api win).
    # Private access only (localhost / the internal network / a VPN).
    _mount_ui(app, settings)
    return app
