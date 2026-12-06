"""The factory's own record and state (/api/factory): the event store's
events, runs (with what each agent was given), outcomes, work candidates and
learnings; its health, the pause switch, the refresh signal and the
metrics."""

from __future__ import annotations

import json
import shutil
from datetime import datetime, timedelta
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from .. import metrics
from ..engine.capacity import disk_paths
from ..event_bus import bus
from ..models import utcnow
from .request_context import events_of, known_project, projects_of

router = APIRouter(prefix="/api/factory")


def _since(days: int):
    return utcnow() - timedelta(days=max(1, min(days, 365)))


# The payload fields an event row carries as its `detail` (the job page's
# one-line highlight), per kind; the rest of a payload stays server-side.
_DETAIL = {
    "archbot.plan_critic": ("verdict", "gaps", "revised"),
    "archbot.question_asked": ("count",),
    "archbot.approved": ("origin", "comment_id"),
    "archbot.ui_approve": ("actor",),
    "archbot.ui_message": ("actor",),
    "archbot.ui_stop": ("actor",),
    "archbot.ui_ask": ("actor",),
    "archbot.queued": ("reason",),
    "archbot.dequeued": ("waited_seconds",),
    "archbot.blocked": ("reason",),
    "archbot.tests_written": ("visible", "held_back"),
    "archbot.escalated": ("role", "model"),
    "archbot.analysis.technical": ("url",),
    "archbot.ci_fix": ("ok", "attempt"),
    "archbot.pr_review": ("verdict", "findings"),
    "archbot.merge_reminders": ("count", "prs"),
}


@router.get("/events")
async def list_events(request: Request, days: int = 7, kind: str | None = None, limit: int = 200,
                      job_id: str | None = None) -> list[dict]:
    """Events newest first, each with the `detail` fields of its kind
    (`_DETAIL`; none for other kinds) — never its raw payload."""
    rows = await events_of(request).events(since=_since(days), kind_prefix=kind,
                                           limit=max(1, min(limit, 1000)), job_id=job_id)
    for r in rows:
        payload = r.pop("payload", None)
        keys = _DETAIL.get(r["kind"], ())
        data = json.loads(payload) if keys and payload else {}
        r["detail"] = {k: data[k] for k in keys if k in data}
    return rows


@router.get("/runs")
async def list_runs(request: Request, days: int = 7, job_id: str | None = None,
                    limit: int = 200) -> list[dict]:
    """The latest `limit` runs (≤ 1000) of `days`, oldest first, without the
    heavy text fields (`has_<field>` flags; `/runs/{id}` has them)."""
    rows = (await events_of(request).runs(since=_since(days),
                                          job_id=job_id))[-max(1, min(limit, 1000)):]
    return [_light(r) for r in rows]


@router.get("/outcomes")
async def list_outcomes(request: Request, days: int = 30) -> list[dict]:
    return await events_of(request).outcomes(since=_since(days))


@router.get("/candidates")
async def list_candidates(request: Request, days: int = 30) -> list[dict]:
    return await events_of(request).candidates(since=_since(days))


@router.get("/learnings")
async def list_learnings(request: Request, days: int = 90, project: str | None = None) -> list[dict]:
    return await events_of(request).learnings(since=_since(days),
                                              project=known_project(request, project))


@router.get("/health")
async def factory_health(request: Request) -> dict:
    """The factory's own health: paused?, last event, last observer run and
    whether it is stale (the nightly summary did not arrive), per polled
    source (jira / github) the last successful poll and the last error, the
    Slack connection (slack_socket.py) and the nightly routine's time
    (instance `[schedule] nightly_at`, HH:MM UTC)."""
    engine = request.app.state.engine
    settings = request.app.state.settings
    last = await events_of(request).events(limit=1)
    obs = await events_of(request).events(kind_prefix="archbot.observer", limit=1)
    stale = True
    if obs:
        age = utcnow() - datetime.fromisoformat(obs[0]["ts"])
        stale = age > timedelta(hours=settings.observer_stale_hours)
    return {
        "paused": await engine.paused(),
        "last_event": last[0]["ts"] if last else None,
        "last_observer": obs[0]["ts"] if obs else None,
        "observer_stale": stale,
        "poll": request.app.state.poller.status(),
        "slack": request.app.state.slack.status(),
        "nightly_at": projects_of(request).instance_config.schedule.nightly_at,
        "disk": {name: _disk(path) for name, path in disk_paths(settings).items()},
    }


def _disk(path: Path) -> dict | None:
    """A disk's bytes (total, used, free); None when unreadable."""
    try:
        return dict(zip(("total", "used", "free"), shutil.disk_usage(path)))
    except OSError:
        return None


class PauseIn(BaseModel):
    paused: bool


@router.get("/pause")
async def get_pause(request: Request) -> dict:
    return {"paused": await request.app.state.engine.paused()}


@router.post("/refresh")
async def refresh() -> dict:
    """Another process changed the database (the scheduler's nightly
    steps): the connected dashboards refetch."""
    for kind in ("factory", "jobs"):
        bus.publish({"type": kind})
    return {"ok": True}


@router.post("/pause")
async def set_pause(body: PauseIn, request: Request) -> dict:
    """Factory pause switch: no NEW work starts while paused — it waits in
    the queue (running jobs finish; hotfix tier is exempt). Persisted as the
    `paused` setting; the queues are re-checked either way."""
    engine = request.app.state.engine
    await engine.store.set_setting("paused", body.paused)
    await engine.events.record_event(
        "archbot", "archbot.pause" if body.paused else "archbot.resume", origin="human"
    )
    bus.publish({"type": "factory"})
    engine.kick()
    return {"paused": body.paused}


@router.get("/metrics")
async def get_metrics(request: Request, days: int = 30) -> dict:
    report = await metrics.compute(events_of(request), days=max(1, min(days, 365)))
    return report.as_dict()


# ---------------- runs (what each agent was given) ----------------

_HEAVY = ("system_prompt", "prompt", "output", "context")


@router.get("/jobs/{job_id:path}/runs")
async def job_runs(job_id: str, request: Request) -> list[dict]:
    """The job's agent runs in order, without the heavy text fields (the
    agent role is lifted out of the context manifest)."""
    out = []
    for r in await events_of(request).runs(job_id=job_id):
        role = json.loads(r["context"]).get("role") if r.get("context") else None
        out.append({**_light(r), "role": role})
    return out


def _light(row: dict) -> dict:
    """A run row with its heavy text fields replaced by `has_<field>` flags."""
    r = dict(row)
    for k in _HEAVY:
        r[f"has_{k}"] = bool(r.pop(k, None))
    return r


@router.get("/runs/{run_id}")
async def run_detail(run_id: int, request: Request) -> dict:
    """One run in full: system prompt, prompt, tools, context manifest, output."""
    r = await events_of(request).run(run_id)
    if r is None:
        raise HTTPException(404, "unknown run")
    r = dict(r)
    if r.get("context"):
        r["context"] = json.loads(r["context"])
    return r
