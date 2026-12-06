"""GET /api/usage: what the agent runs spent over a rolling window, from
the `runs` table; the wire shape of one usage bucket (also the job views')."""

from __future__ import annotations

from datetime import datetime, timedelta

from fastapi import APIRouter, Request

from ..models import LOOP_JOB_PREFIX, Job, JobUsage, usage_routine, utcnow
from .request_context import engine_of, known_project

router = APIRouter(prefix="/api")


def usage_view(usage: JobUsage) -> dict:
    """Wire shape for one usage bucket — shared by every aggregate below and by
    `_job_view`, so the dashboard reads the same keys everywhere."""
    return {
        "cost_usd": round(usage.cost_usd, 6),
        "tokens_in": usage.input_tokens,
        "tokens_out": usage.output_tokens,
        "cache_read_tokens": usage.cache_read_tokens,
        "cache_creation_tokens": usage.cache_creation_tokens,
        "duration_ms": usage.duration_ms,
        "runs": usage.runs,
    }


async def runs_in_view(engine, key: str | None, since: datetime) -> list[tuple[dict, Job | None]]:
    """The runs since `since` (without their texts) with their jobs, in the
    project `key`'s view: a run's project is its job's, else its repo's; a
    run of none (the Assistant, the Slack role) is in every project's."""
    jobs = {j.id: j for j in await engine.store.list_all()}
    out = []
    for run in await engine.events.runs(since=since, light=True):
        job = jobs.get(run["job_id"] or "")
        proj = (job.project if job else None) or (engine.registry.project_of(run["repo"])
                                                  if run["repo"] else None)
        if not (key and proj and proj != key):
            out.append((run, job))
    return out


@router.get("/usage")
async def usage(request: Request, days: int = 7, project: str | None = None) -> dict:
    """Workspace usage aggregates over a rolling window, from the `runs`
    table — what each agent run spent when it ran, whatever happened to its
    job since (re-run, deleted). A run's project is its job's, else its
    repo's; a run of none (the Assistant, the Slack role) counts in every
    project's view. Attribution: task (the work item's key, else the loop or
    the phase), routine (`usage_routine`), model, account."""
    days = max(1, min(days, 365))
    since = utcnow() - timedelta(days=days)
    engine, key = engine_of(request), known_project(request, project)
    total = JobUsage()
    by_day: dict[str, JobUsage] = {}
    by_repo: dict[str, JobUsage] = {}
    by_phase: dict[str, JobUsage] = {}
    attribution: dict[str, dict[str, JobUsage]] = {k: {} for k in ("task", "routine", "model", "account")}
    for run, job in await runs_in_view(engine, key, since):
        jid, phase = run["job_id"] or "", run["phase"]
        u = JobUsage(input_tokens=run["input_tokens"], output_tokens=run["output_tokens"],
                     cache_read_tokens=run["cache_read"], cache_creation_tokens=run["cache_creation"],
                     cost_usd=run["cost_usd"] or 0.0, duration_ms=run["duration_ms"] or 0, runs=1)
        routine = usage_routine(jid, phase) if jid else phase
        loop = not jid or jid.startswith(LOOP_JOB_PREFIX)
        task = routine if loop else (job.issue_identifier if job else run["issue"] or jid)
        total.add(u)
        by_day.setdefault(run["ts"][:10], JobUsage()).add(u)
        by_repo.setdefault(run["repo"] or (job.repo_key if job else "") or "", JobUsage()).add(u)
        by_phase.setdefault(phase, JobUsage()).add(u)
        for dim, name in (("task", task), ("routine", routine), ("model", run["model"] or "unknown"),
                          ("account", run["account"])):
            attribution[dim].setdefault(name, JobUsage()).add(u)

    def _rows(buckets: dict[str, JobUsage], key: str) -> list[dict]:
        rows = [{key: name, **usage_view(u)} for name, u in buckets.items()]
        rows.sort(key=lambda r: r["cost_usd"], reverse=True)
        return rows

    return {
        "days": days,
        "totals": usage_view(total),
        "by_day": sorted(
            ({"date": d, **usage_view(u)} for d, u in by_day.items()),
            key=lambda r: r["date"],
        ),
        "by_repo": _rows(by_repo, "repo_key"),
        "by_phase": _rows(by_phase, "phase"),
        **{f"by_{dim}": _rows(buckets, dim) for dim, buckets in attribution.items()},
    }
