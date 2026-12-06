"""What bounds the work: the work caps (/api/limits, limits.py), the agent
runtime's account pool (/api/accounts) and the queue of work waiting
(/api/queue)."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, StrictInt

from ..models import utcnow
from .request_context import actor_of, engine_of, known_project, settings_of

router = APIRouter(prefix="/api")


# A cap value: a non-negative int (0 = unlimited), or null to clear an override.
_Cap = Annotated[StrictInt, Field(ge=0)] | None


class LimitsIn(BaseModel):
    """Partial override update: `{"global": {key: int|null}, "repos":
    {repo_key: {key: int|null}}}`."""

    model_config = ConfigDict(extra="forbid")
    global_: dict[str, _Cap] = Field(default_factory=dict, alias="global")
    repos: dict[str, dict[str, _Cap]] = Field(default_factory=dict)


@router.get("/limits")
async def get_limits(request: Request, project: str | None = None) -> dict:
    """The global caps and the repos' (only `project`'s with the filter)."""
    return await engine_of(request).limits_view(known_project(request, project))


@router.put("/limits")
async def put_limits(body: LimitsIn, request: Request) -> dict:
    """Set or clear runtime overrides of the work caps; publishes SSE
    `{"type": "limits"}` and re-checks the queues."""
    try:
        return await engine_of(request).set_limits(body.global_, body.repos, actor_of(request))
    except ValueError as exc:
        raise HTTPException(422, detail=str(exc))


@router.get("/accounts")
async def get_accounts(request: Request) -> dict:
    """The agent runtime's account pool (`runtime`: its name): per account
    its state (ok | cooling | over_threshold), the 5-hour / 7-day
    utilization the claude CLI last reported (with reset and switch point;
    the whole subscription's, other use of the account included), the bot's
    own tokens in each window (`own_tokens`), status; which one is active.
    Labels only, never credentials. SSE `{"type": "accounts"}` on change."""
    engine, now = engine_of(request), utcnow()
    accounts = await engine.accounts.snapshot()
    for a in accounts:
        for name, span in (("five_hour", timedelta(hours=5)), ("seven_day", timedelta(days=7))):
            w = a[name]
            start = (datetime.fromisoformat(w["resets_at"]) if w["resets_at"] else now) - span
            w["own_tokens"] = await engine.events.tokens_since(start, account=a["label"])
    return {"accounts": accounts, "runtime": settings_of(request).runtime.name}


@router.get("/queue")
async def get_queue(request: Request, project: str | None = None) -> dict:
    """Queued jobs and mandatory reviews; SSE `{"type": "queue"}` on change."""
    return await engine_of(request).queue_view(known_project(request, project))
