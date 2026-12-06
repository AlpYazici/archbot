"""What the learning side puts before a person (/api/factory, insights.py):
a learning's drafted rule to apply after its regression replay, the
suggestion inbox (deep dive, accept, dismiss), and the intake's look at an
issue on demand (intake.py)."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from .. import insights, intake, learned_rules
from ..harness import HarnessError
from ..project_scope import scope
from .request_context import actor_of, events_of, known_project, projects_of

router = APIRouter(prefix="/api/factory")


class ApplyIn(BaseModel):
    # Override the drafted rule (a human edits it before applying).
    rule_path: str | None = None
    rule_text: str | None = None
    # Roles whose rules lists get the rule too (roles without a list see it anyway).
    roles: list[str] | None = None
    # Apply without the regression replay (said in the revision's reason).
    force: bool = False


@router.get("/learnings/{lid}/replay")
async def learning_replay_plan(lid: int, request: Request) -> dict:
    """What applying the learning would replay (replay.py): the jobs of its
    class, the others, and the agent runs that costs."""
    try:
        return await learned_rules.replay_plan(request.app.state.engine, lid)
    except KeyError as exc:
        raise HTTPException(404, exc.args[0]) from None


@router.post("/learnings/{lid}/apply")
async def learning_apply(lid: int, request: Request, body: ApplyIn | None = None) -> dict:
    """Apply a learning's drafted rule (learned_rules.apply_learning). The
    regression replay runs in the background (many agent runs): the answer
    is the replay's plan, the `factory` SSE event announces the result on
    the learning — a new harness revision authored `learning:<id>` (with
    `roles`, also their rules lists) when it passes. `force` applies at
    once, without the replay."""
    body = body or ApplyIn()
    engine = request.app.state.engine
    args = {"rule_path": body.rule_path, "rule_text": body.rule_text, "roles": body.roles}
    try:
        if body.force:
            return await learned_rules.apply_learning(
                engine, lid, actor_of(request), force=True, **args)
        plan = await learned_rules.replay_plan(engine, lid, check=True, **args)
    except HarnessError as exc:
        raise HTTPException(400, str(exc)) from None
    except KeyError as exc:
        raise HTTPException(404, exc.args[0]) from None
    task = asyncio.create_task(
        learned_rules.apply_learning(engine, lid, actor_of(request), **args))
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)
    return {"replaying": True, **plan}


# ---------------- suggestion inbox (insights.py) ----------------

_TASKS: set = set()   # background deep dives (kept referenced until done)


@router.get("/suggestions")
async def list_suggestions(request: Request, status: str | None = None,
                           project: str | None = None) -> list[dict]:
    """The inbox, newest first — all (the installation's own carry `project`
    null), or `project`'s."""
    return await events_of(request).suggestions(status=status,
                                                project=known_project(request, project))


@router.get("/suggestions/{sid}")
async def get_suggestion(sid: int, request: Request) -> dict:
    s = await events_of(request).suggestion(sid)
    if s is None:
        raise HTTPException(404, "unknown suggestion")
    return s


@router.post("/suggestions/{sid}/deep-dive")
async def suggestion_deep_dive(sid: int, request: Request) -> dict:
    """Ask for a deep analysis; runs in the background (minutes), the
    `factory` SSE event announces the report."""
    engine = request.app.state.engine
    s = await engine.events.suggestion(sid)
    if s is None:
        raise HTTPException(404, "unknown suggestion")
    with scope(insights.item_project(projects_of(request), s)):     # its project's policy
        if not engine.policy.insights.deep_analysis:
            raise HTTPException(409, "deep analysis is off in the policy")
    task = asyncio.create_task(insights.deep_dive(engine, sid, actor_of(request)))
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)
    return {"started": True}


@router.post("/intake/{key}/preview")
async def intake_preview(key: str, request: Request) -> dict:
    """The intake's first look at issue `key` (any issue of a project, the
    `[intake] jql` or not), returned and never posted; minutes — one
    deep-analyst run."""
    engine = request.app.state.engine
    project = projects_of(request).for_issue(key)
    if project is None:
        raise HTTPException(404, "the issue is in no project")
    with scope(project):
        if braked := await engine.brakes():
            raise HTTPException(409, braked)
        return {"look": await intake.look(engine, key, post=False)}


class AcceptIn(BaseModel):
    action: str   # issue | page


@router.post("/suggestions/{sid}/accept")
async def suggestion_accept(sid: int, body: AcceptIn, request: Request) -> dict:
    return {"result": await insights.accept(request.app.state.engine, sid, body.action,
                                            actor_of(request))}


@router.post("/suggestions/{sid}/dismiss")
async def suggestion_dismiss(sid: int, request: Request) -> dict:
    if filed := await insights.dismiss(request.app.state.engine, sid, actor_of(request)):
        return {"dismissed": False, "reason": f"already filed: {filed}"}
    return {"dismissed": True}
