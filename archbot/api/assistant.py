"""The Assistant's threads (/api/assistant; the Assistant is
archbot/assistant.py): list them, start one, ask its next question, read
it; and confirm or dismiss an action it proposed — a confirmed one runs
through the job controls (jobs.py)."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query, Request

from .. import assistant_tools
from ..assistant import ActionNotPending, AssistantBusy
from .jobs import AskIn, approve_plan, load_job, send_message
from .request_context import actor_of, engine_of, settings_of

router = APIRouter(prefix="/api")


def _origin(request: Request) -> str:
    """An Assistant thread's client surface: web | cli."""
    return "cli" if actor_of(request) == "cli" else "web"


class AssistantAskIn(AskIn):
    """A question to the Assistant; `model` one of the runtime's
    `assistant_models` (anything else 422), absent = the `assistant` role's."""

    model: str | None = None


def _checked_model(request: Request, body: AssistantAskIn) -> str | None:
    if error := settings_of(request).runtime.model_error(body.model):
        raise HTTPException(422, detail=error)
    return body.model


async def _thread(request: Request, thread_id: str) -> dict:
    thread = await engine_of(request).events.thread(thread_id)
    if thread is None:
        raise HTTPException(404, detail="thread not found")
    return thread


@router.get("/assistant/threads")
async def assistant_threads(request: Request) -> list[dict]:
    """The Assistant's threads, newest first: id, title, origin (web | cli |
    slack), created_at, updated_at, running, model (of the latest question;
    null = the role's)."""
    engine = engine_of(request)
    return [engine.assistant.view(t) for t in await engine.events.threads()]


@router.post("/assistant/threads")
async def assistant_new_thread(body: AssistantAskIn, request: Request) -> dict:
    """A new thread (titled by the question's first line): the question is
    recorded and answered in the background with `model` (SSE
    `assistant_thread`, `message`)."""
    model = _checked_model(request, body)
    assistant = engine_of(request).assistant
    thread = await assistant.create_thread(body.text, _origin(request))
    await assistant.start(thread, body.text, _origin(request), model=model)
    return {"id": thread["id"]}


@router.post("/assistant/threads/{thread_id}/messages")
async def assistant_ask(thread_id: str, body: AssistantAskIn, request: Request) -> dict:
    """The next question of a thread, answered on its session with `model`
    in the background; 409 while the thread's previous question is
    answered."""
    model = _checked_model(request, body)
    thread = await _thread(request, thread_id)
    try:
        await engine_of(request).assistant.start(thread, body.text, _origin(request), model=model)
    except AssistantBusy as exc:
        raise HTTPException(409, detail=str(exc))
    return {"ok": True}


@router.get("/assistant/threads/{thread_id}/messages")
async def assistant_messages(
    thread_id: str, request: Request, after: int = 0, limit: int = Query(500, ge=1, le=2000),
) -> list[dict]:
    """A thread, ascending, after message id `after` — the row shape of the
    job conversation (job_id null, thread_id set): questions (`human` /
    `ask`), the run's steps, the `answer` (`data.ask`: the question's id,
    `data.actions`: the proposals' ids), proposals (`agent` / `action`,
    `data`: action_id, kind, job_id, text, status, result) and `system` /
    `status` notes."""
    await _thread(request, thread_id)
    return await engine_of(request).events.thread_messages(thread_id, after=after, limit=limit)


async def _execute(request: Request, action: dict) -> tuple[bool, str]:
    """A confirmed proposal through the job controls (jobs.py): the confirming
    client is the origin, the actor says the Assistant proposed it."""
    actor = f"{actor_of(request)} (proposed by the Assistant)"
    if action["kind"] == "create_issue":
        return await assistant_tools.create_issue(engine_of(request), action["issue"],
                                                  actor_of(request))
    try:
        job = await load_job(request, action["job_id"])
        if action["kind"] == "approve":
            await approve_plan(request, job, actor)
            return True, f"approval queued for {job.issue_identifier}"
        if action["kind"] == "stop":
            result = await engine_of(request).ui_stop(job.id, actor)
            return result in ("stopping", "stopped"), result
        if action["kind"] == "changes" and job.phase.value != "awaiting_approval":
            return False, f"job is {job.phase.value}, not awaiting approval"
        await send_message(request, job, action["text"], actor)
        return True, f"message queued for {job.issue_identifier}"
    except HTTPException as exc:
        return False, str(exc.detail)


@router.post("/assistant/actions/{action_id}/confirm")
async def confirm_action(action_id: str, request: Request) -> dict:
    """Execute a pending proposal (nothing runs without this call): 404
    unknown, 409 already decided; `ok` false with the reason when the job
    control refused it (the action is then `failed`)."""
    try:
        ok, result = await engine_of(request).assistant.resolve(
            action_id, lambda action: _execute(request, action))
    except KeyError:
        raise HTTPException(404, detail="action not found")
    except ActionNotPending as exc:
        raise HTTPException(409, detail=str(exc))
    return {"ok": ok, "result": result}


@router.post("/assistant/actions/{action_id}/dismiss")
async def dismiss_action(action_id: str, request: Request) -> dict:
    try:
        await engine_of(request).assistant.resolve(action_id)
    except KeyError:
        raise HTTPException(404, detail="action not found")
    except ActionNotPending as exc:
        raise HTTPException(409, detail=str(exc))
    return {"ok": True}
