"""The jobs (/api/jobs): the list, one job's view, its live tracker issue
and PR diff, its conversation, and the controls a comment on the issue
would reach (stop, message, ask, approve; delete drops the record); and
the PRs the jobs opened (/api/prs). The tracker's and GitHub's answers are
reused for a minute (`_cached`)."""

from __future__ import annotations

import asyncio
import time

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

from .. import policy as pol
from .. import project_scope
from ..agent_stream import STUCK
from ..engine import AskRefused
from ..event_bus import bus
from ..github import pr_ref
from ..models import Job, Phase, has_tracker_issue
from .request_context import actor_of, engine_of, known_project, projects_of
from .usage import usage_view

router = APIRouter(prefix="/api")


async def load_job(request: Request, job_id: str) -> Job:
    """Job by id, else the first job of the issue with that id: the
    repo-less placeholder's id is its issue id, and the repo jobs replace it
    once a repo is resolved, so a link to it lands on one of them."""
    store = engine_of(request).store
    job = await store.get(job_id)
    if job is None:
        jobs = await store.get_for_issue(job_id)
        job = jobs[0] if jobs else None
    if job is None:
        raise HTTPException(404, detail="job not found")
    return job


def _stuck_reason(job: Job) -> str | None:
    """The no-progress signal a failed job was stopped on: its error's text
    after agent_stream.STUCK (up to the verify loop's own suffix), else None.
    The error's first line only: the verify output below it is the agent's."""
    error = (job.error or "").split("\n", 1)[0]
    if job.phase != Phase.ERROR or STUCK not in error:
        return None
    reason = error.split(STUCK, 1)[1]
    return reason.split("; verification failed", 1)[0].strip() or None


def _policies(request: Request) -> dict[str, pol.Policy]:
    """Every project's active policy by key (the job views' risk paths)."""
    projects = projects_of(request)
    return {key: projects.get(key).active().policy for key in projects}


def _risk_paths(job: Job, policy: pol.Policy | None) -> list[str]:
    """Why the job's risk class is high: what the policy gate recorded (the
    high-risk paths and content hits of the finished change), else the
    paths its project's `[risk] high` globs match among the change's files
    or the paths its plan names. Empty without a policy (no project)."""
    if job.risk_reasons:
        return job.risk_reasons
    if policy is None:
        return []
    return pol.high_paths(job.changed_files or pol.paths_in_text(job.plan_text), policy)


def job_list(request: Request, jobs: list[Job]) -> list[dict]:
    """Job views for a list: each with its last step only (a list shows the
    live sub-status; the job page reads the job's own view for all of them)."""
    policies = _policies(request)
    return [{**_job_view(j, policies.get(j.project)), "steps": j.steps[-1:]} for j in jobs]


def _job_view(job: Job, policy: pol.Policy | None) -> dict:
    return {
        "id": job.id,
        "project": job.project,       # "" = the installation's own (the Slack role's runs)
        "issue_identifier": job.issue_identifier,
        "title": job.title,
        "issue_url": job.issue_url,
        "has_issue": has_tracker_issue(job.id),
        "repo_key": job.repo_key,
        "base_branch": job.base_branch,
        "pr_base": job.pr_base,
        "branch": job.branch,
        "phase": job.phase.value,
        "pr_url": job.pr_url,
        "summary": job.summary,
        "plan_text": job.plan_text,
        # The planner's open questions: non-empty holds the job at the gate
        # until a human answers.
        "questions": job.questions,
        "changed_files": job.changed_files,
        "steps": job.steps,
        "error": job.error,
        "verify_attempts": job.verify_attempts,
        "verify_failed": job.verify_failed,
        "verify_preexisting": job.verify_preexisting,
        "review_verdict": job.review_verdict,
        "review_findings": job.review_findings,
        # Why the last reviewer run gave no review (failed / empty), else None.
        "not_reviewed": job.not_reviewed,
        # [finding, reason] per refuted finding; the first pass's finding
        # count and how many the fix rounds cleared (the outcome's counts).
        "review_refuted": job.review_refuted,
        "review_found": job.review_found,
        "review_fixed": job.review_fixed,
        "risk_class": job.risk_class,
        "risk_paths": _risk_paths(job, policy),
        "diff_lines": job.diff_lines,
        "test_files": job.test_files,
        "test_integrity": [f.model_dump() for f in job.test_integrity],
        "base_tests_failed": job.base_tests_failed,
        "dependency_changes": [d.model_dump() for d in job.dependency_changes],
        "tester_commit": job.tester_commit,
        "tester_files": job.tester_files,
        "hidden_tests": job.hidden_tests,
        "hidden_tests_failed": job.hidden_tests_failed,
        # Held-back tests restored under another name (the implementer wrote
        # its own file at their path): {path: restored as}.
        "hidden_renamed": job.hidden_renamed,
        # The agent's `<blocked>` reason while it holds the job at the gate.
        "blocked": job.blocked if job.phase == Phase.AWAITING_APPROVAL else None,
        "stuck": _stuck_reason(job),
        "criteria_ids": job.criteria_ids,
        "criteria_covered": job.criteria_covered,
        "criteria_verdicts": job.criteria_verdicts,
        "criteria_verdict": job.criteria_verdict,
        # A human approved the plan at the gate (an auto-approving tier did not).
        "human_approved": job.human_approved,
        "gate_since": job.gate_since.isoformat() if job.gate_since else None,
        "queued_at": job.queued_at.isoformat() if job.queued_at else None,
        "queue_reason": job.queue_reason,
        "usage_total": usage_view(job.usage_total),
        "usage_by_phase": {p: usage_view(u) for p, u in job.usage_by_phase.items()},
        "updated_at": job.updated_at.isoformat(),
        "created_at": job.created_at.isoformat(),
        "duration_seconds": max(0, round((job.updated_at - job.created_at).total_seconds())),
    }


@router.get("/jobs")
async def list_jobs(request: Request, project: str | None = None) -> list[dict]:
    return job_list(request, await engine_of(request).store.list_all(
        project=known_project(request, project)))


# The tracker and GitHub answer in a second or two: a job page opened again
# within this many seconds (and before the job changes) reuses the answer.
_EXTERNAL_TTL = 60.0
_external: dict[str, tuple[float, dict]] = {}


async def _cached(key: str, fetch) -> dict:
    """`fetch()`'s answer, reused for _EXTERNAL_TTL seconds; a failure is
    never cached."""
    hit = _external.get(key)
    if hit and time.monotonic() - hit[0] < _EXTERNAL_TTL:
        return hit[1]
    value = await fetch()
    if len(_external) > 256:
        _external.clear()
    _external[key] = (time.monotonic(), value)
    return value


@router.get("/jobs/{job_id:path}/issue")
async def job_issue(job_id: str, request: Request) -> dict:
    """Live Jira issue behind a job: description, state, labels, comments,
    its parent, the parent's other sub-tasks and the analysis pages (the
    issue's own links, else the parent's)."""
    job = await load_job(request, job_id)
    return await _cached(f"issue:{job.id}:{job.updated_at}", lambda: _job_issue(request, job))


async def _job_issue(request: Request, job: Job) -> dict:
    if not has_tracker_issue(job.id):
        raise HTTPException(404, detail="job has no tracker issue")
    factory = getattr(engine_of(request), "tracker_factory", None)
    if factory is None:
        raise HTTPException(400, detail="jira not configured")
    try:
        with project_scope.scope(job.project or None):     # its project's custom fields
            async with factory() as tracker:
                issue = await tracker.get_issue(job.issue_id)
                parent = await tracker.get_issue(issue.parent["id"]) if issue.parent else None
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, detail=f"jira fetch failed: {exc}")
    return {
        "identifier": issue.identifier,
        "title": issue.title,
        "description": issue.description,
        "url": issue.url,
        "state": issue.state,
        "labels": issue.labels,
        "parent": issue.parent,
        "sub_issues": issue.sub_issues,
        "siblings": [s for s in (parent.sub_issues if parent else []) if s["id"] != issue.id],
        "business_analysis_url": issue.business_analysis_url or (parent and parent.business_analysis_url),
        "technical_analysis_url": issue.technical_analysis_url or (parent and parent.technical_analysis_url),
        "attachments": issue.attachments,
        "comments": [
            {"id": c.id, "user": c.user_name, "body": c.body,
             "created_at": str(c.created_at) if c.created_at else None}
            for c in issue.comments
        ],
    }


# Patch text one diff response carries at most; files past it come without
# their patch (`truncated`) so a huge PR cannot flood the browser.
_PATCH_BUDGET = 1_500_000


@router.get("/jobs/{job_id:path}/diff")
async def job_diff(job_id: str, request: Request) -> dict:
    """The job's PR from GitHub: state, description and every changed file
    with its unified-diff patch (the PR files API, paginated)."""
    job = await load_job(request, job_id)
    return await _cached(f"diff:{job.id}:{job.updated_at}", lambda: _job_diff(request, job))


async def _job_diff(request: Request, job: Job) -> dict:
    ref = pr_ref(job.pr_url)
    if ref is None:
        return {"pr_url": job.pr_url, "files": [], "additions": 0, "deletions": 0,
                "changed_files": len(job.changed_files), "truncated": False}
    gh = engine_of(request).github
    try:
        pr, files = await asyncio.gather(gh.pull(*ref), gh.pr_files(*ref))
    except Exception as exc:  # noqa: BLE001 — GitHub / credentials; shown in the dashboard
        raise HTTPException(400, detail=f"GitHub fetch failed: {str(exc)[:200]}")
    budget, rows = _PATCH_BUDGET, []
    for f in files:
        patch = f.get("patch")
        dropped = patch is not None and len(patch) > budget
        if patch is not None and not dropped:
            budget -= len(patch)
        rows.append({
            "path": f.get("filename"),
            "previous_path": f.get("previous_filename"),
            "status": f.get("status"),
            "additions": f.get("additions", 0),
            "deletions": f.get("deletions", 0),
            "patch": None if dropped else patch,
            "truncated": dropped,
        })
    changed = pr.get("changed_files", len(rows))
    return {
        "pr_url": pr.get("html_url") or job.pr_url,
        "number": ref[1],
        "title": pr.get("title"),
        "body": pr.get("body"),
        "state": "merged" if pr.get("merged") else pr.get("state"),
        "draft": bool(pr.get("draft")),
        "additions": pr.get("additions", 0),
        "deletions": pr.get("deletions", 0),
        "changed_files": changed,
        "files": rows,
        "truncated": changed > len(rows) or any(r["truncated"] for r in rows),
    }


@router.get("/prs")
async def list_prs(request: Request, project: str | None = None) -> dict:
    """Every PR the bot opened (jobs with a PR url; mandatory reviews of
    human PRs excluded), newest first, with its live GitHub state. The list
    survives GitHub being unreachable: `github` is then null and `errors`
    says why."""
    engine = engine_of(request)
    jobs = [j for j in await engine.store.list_all(project=known_project(request, project))
            if j.pr_url and not j.id.startswith("pr:")]
    urls = sorted(j.pr_url for j in jobs)
    # GitHub's states, reused like the job page's answers (an answer with
    # errors is never reused: the next call asks again).
    key = f"prs:{','.join(urls)}:{max((j.updated_at for j in jobs), default='')}"
    hit = _external.get(key)
    if hit and time.monotonic() - hit[0] < _EXTERNAL_TTL:
        states, errors = hit[1], []
    else:
        states, errors = await engine.github.pr_states(urls)
        if not errors:
            _external[key] = (time.monotonic(), states)
    rows = []
    for j in sorted(jobs, key=lambda j: j.updated_at, reverse=True):
        ref = pr_ref(j.pr_url)
        rows.append({
            "job_id": j.id,
            "project": j.project,
            "issue_identifier": j.issue_identifier,
            "title": j.title,
            "repo_key": j.repo_key,
            "phase": j.phase.value,
            "pr_url": j.pr_url,
            "number": ref[1] if ref else None,
            "branch": j.branch,
            "updated_at": j.updated_at.isoformat(),
            "github": states.get(j.pr_url),
        })
    return {"prs": rows, "errors": errors}


@router.delete("/jobs/{job_id:path}")
async def delete_job(job_id: str, request: Request) -> dict:
    # Removes the tracking record. Does not kill an in-flight subprocess; the
    # per-issue lock prevents a concurrent re-run of the same issue anyway.
    await engine_of(request).store.delete(job_id)
    bus.publish({"type": "jobs"})
    return {"ok": True, "deleted": job_id}


# ---------------- dashboard controls (same paths as tracker comments) ----------------

class MessageIn(BaseModel):
    message: str = Field(min_length=1, max_length=10_000)
    # A live run: answered when its current step ends instead of now.
    after_step: bool = False


async def send_message(request: Request, job: Job, text: str, actor: str,
                       after_step: bool = False) -> dict:
    """A message to the job's agent — the comment path — from the client
    surface of `request` (its origin), announced as `actor`; `after_step`:
    a live run gets it when its current step ends instead of now."""
    engine = engine_of(request)
    await engine.ui_announce(job, actor, approve=False)
    request.app.state.queue.enqueue_nowait(
        engine.ui_message_event(job, text, origin=actor_of(request), after_step=after_step))
    return {"queued": True}


async def approve_plan(request: Request, job: Job, actor: str) -> dict:
    """Approve the plan of a job at the gate (409 elsewhere)."""
    engine = engine_of(request)
    if job.phase.value != "awaiting_approval":
        raise HTTPException(409, f"job is {job.phase.value}, not awaiting approval")
    await engine.ui_announce(job, actor, approve=True)
    request.app.state.queue.enqueue_nowait(
        engine.ui_message_event(job, "", approve=True, origin=actor_of(request)))
    return {"queued": True}


@router.post("/jobs/{job_id:path}/stop")
async def stop_job(job_id: str, request: Request) -> dict:
    return {"result": await engine_of(request).ui_stop(job_id, actor_of(request))}


@router.post("/jobs/{job_id:path}/message")
async def message_job(job_id: str, body: MessageIn, request: Request) -> dict:
    """Steer a live run, give plan feedback at the gate, request a revision
    or talk to the agent — the path a comment on the issue takes, with the
    client surface (dashboard / cli) as its origin: the message and the
    agent's answer stay in the job's conversation; only decisions (plan
    feedback at the gate, a PR revision) are left on the issue."""
    return await send_message(request, await load_job(request, job_id), body.message,
                              actor_of(request), after_step=body.after_step)


class AskIn(BaseModel):
    text: str = Field(min_length=1, max_length=10_000)


@router.post("/jobs/{job_id:path}/ask")
async def ask_job(job_id: str, body: AskIn, request: Request) -> dict:
    """Ask a job a question. Not running: ask mode — its build session
    answers read-only in its worktree (a finished job's pushed branch is
    checked out again for it), in the background (no phase change, nothing
    on the issue; `ask` / `answer` messages, SSE `message`). `message_id` is
    the question's message; the answer (or the `status` saying why there is
    none) carries it as `data.ask`. 409 with the reason when the session
    cannot be resumed or the brakes are on. Running: a message (as
    /message) that steers the live run."""
    engine = engine_of(request)
    job = await load_job(request, job_id)
    if engine.steerable(job.id):
        return {**await message_job(job_id, MessageIn(message=body.text), request), "mode": "steer"}
    try:
        message_id, _ = await engine.ui_ask(job, actor_of(request), body.text)
    except AskRefused as exc:
        raise HTTPException(409, detail=str(exc))
    return {"queued": True, "mode": "ask", "message_id": message_id}


@router.get("/jobs/{job_id:path}/messages")
async def job_messages(
    job_id: str, request: Request, after: int = 0, limit: int = Query(500, ge=1, le=2000),
) -> list[dict]:
    """The job's conversation, ascending, after message id `after` (pages of
    `limit`); live additions arrive as SSE `message` events carrying the same
    row: id, ts, job_id, thread_id, run_id, seq, role (agent | human | tool |
    system), kind, text and data — the run's phase and agent role, a human
    message's origin (jira | dashboard | cli), tool name and input,
    `truncated`."""
    job = await load_job(request, job_id)
    return await engine_of(request).events.messages(job.id, after=after, limit=limit)


# Registered after every GET /jobs/<id>/<suffix> route: a `path` job id
# (a PR review's `pr:<owner>/<repo>#<n>` holds a slash) would otherwise
# swallow the suffix.
@router.get("/jobs/{job_id:path}")
async def get_job(job_id: str, request: Request) -> dict:
    job = await load_job(request, job_id)
    return _job_view(job, _policies(request).get(job.project))


@router.post("/jobs/{job_id:path}/approve")
async def approve_job(job_id: str, request: Request) -> dict:
    return await approve_plan(request, await load_job(request, job_id), actor_of(request))
