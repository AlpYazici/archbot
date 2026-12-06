"""A person taking a sub-task back — unassigning the bot or closing it —
stops everything of it that is not done: the live runs, the plans at the
gate, and the work waiting without a PR (a closed analysis gate, a missing
component), with one comment; an assignment that is no longer true starts
nothing; a stopped job is neither retried by an approval nor counted as an
agent failure."""

import asyncio

from test_flow_gates import _assign, _comment
from test_flow_gates import _engine as _gate_engine
from test_multi_repo import _multi_engine
from test_steering import SESSION, SteerableFakeRunner

from archbot.models import AgentResult, Person, Phase, TriggerEvent, TriggerKind
from archbot.simulation import build_engine


async def test_an_assignment_taken_back_or_closed_since_starts_nothing(tmp_path):
    engine, state = await build_engine(tmp_path)
    issue = state["issue"]
    issue.assignee_id = ""                                   # unassigned again
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue.id))
    issue.assignee_id, issue.closed = "bot_1", True          # still the bot's, but closed
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue.id))
    assert await engine.store.get_for_issue(issue.id) == []
    issue.closed = False
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue.id))
    assert await engine.store.get_for_issue(issue.id)


async def test_work_waiting_at_the_analysis_gate_does_not_resume_after_it(tmp_path):
    engine, state = await _gate_engine(tmp_path, ba=False, flow="human")
    [job] = await _assign(engine, state)
    assert job.analysis_gate_closed
    await engine.handle(TriggerEvent(kind=TriggerKind.CLOSED, issue_id=state["issue"].id))
    assert state["comments"][-1] == "⏹️ Stopped because the sub-task was closed in the tracker."
    before = len(state["comments"])
    await engine.handle(_comment(state, "is it fine now?", "c1"))
    assert not any("Not starting" in c for c in state["comments"][before:])


async def test_a_missing_component_wait_is_withdrawn_and_only_an_approver_takes_it(tmp_path):
    engine, state = await _multi_engine(tmp_path)
    issue = state["issue"]
    issue.components, issue.title = [], "Fix the health check"     # the repo picker finds none
    issue.reporter = Person(account_id="acc-rep", name="Rep")
    engine.profile.tracker.approvers = ["reporter"]
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue.id))
    assert "could not determine which repo" in state["comments"][-1]
    issue.components = ["demo"]
    approve = engine.profile.tracker.approval_words[0]
    await engine.handle(TriggerEvent(kind=TriggerKind.COMMENT_MENTION, issue_id=issue.id, comment_id="x1",
                                     comment_body=approve, author_id="someone-else", mentioned=False))
    assert state["comments"][-1].startswith("Approval not taken: only the issue's reporter")
    await engine.handle(TriggerEvent(kind=TriggerKind.UNASSIGNED, issue_id=issue.id))
    await engine.handle(TriggerEvent(kind=TriggerKind.COMMENT_MENTION, issue_id=issue.id, comment_id="x2",
                                     comment_body=approve, author_id=None, mentioned=False))
    jobs = await engine.store.get_for_issue(issue.id)
    assert all(j.repo_key is None and j.error.startswith("stopped ") for j in jobs)


async def test_a_re_plan_the_withdrawal_stops_leaves_the_gate(tmp_path):
    engine, state = await build_engine(tmp_path)
    engine.settings.require_approval = True
    runner = SteerableFakeRunner()
    engine.runner = runner
    issue_id = state["issue"].id

    async def replan(issue, comment_body, workdir, session_id=None, agent_home=None, on_step=None,
                     handle=None, effort_override=None):
        if await runner._live(handle):
            return AgentResult(ok=False, error="steered", session_id=SESSION)
        return AgentResult(ok=True, session_id=SESSION, text="new plan")
    runner.replan = replan
    task = asyncio.create_task(engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue_id)))
    await runner.release(0)
    await asyncio.wait_for(task, 10)
    task = asyncio.create_task(engine.handle(TriggerEvent(
        kind=TriggerKind.COMMENT_MENTION, issue_id=issue_id, comment_id="f1",
        comment_body="please also log it", mentioned=False)))
    await runner.wait_for(1)
    await engine.handle(TriggerEvent(kind=TriggerKind.UNASSIGNED, issue_id=issue_id, delivery_id="u"))
    await asyncio.wait_for(task, 10)
    [job] = await engine.store.get_for_issue(issue_id)
    assert job.phase == Phase.ERROR and job.error.startswith("stopped because")
    assert not any("could not update the plan" in c for c in state["comments"])


async def test_a_multi_repo_withdrawal_is_one_comment(tmp_path):
    engine, state = await _multi_engine(tmp_path)
    issue_id = state["issue"].id
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue_id))
    before = len(state["comments"])
    await engine.handle(TriggerEvent(kind=TriggerKind.UNASSIGNED, issue_id=issue_id))
    assert [c for c in state["comments"][before:] if c.startswith("⏹️")] == [
        "⏹️ Stopped because the sub-task was unassigned from the bot (assign it again to start over)."]
    assert all(j.phase == Phase.ERROR for j in await engine.store.get_for_issue(issue_id))


async def test_a_stopped_job_keeps_the_stop_and_is_no_agent_failure(tmp_path):
    """A run killed by a stop fails its phase: the job's error is the stop
    itself (never "implementation failed: …", which an approval would
    retry), with no failure report and no `failed` outcome."""
    engine, state = await build_engine(tmp_path)
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id))
    [job] = await engine.store.get_for_issue(state["issue"].id)
    outcomes = len(await engine.events.outcomes())
    before = len(state["comments"])
    engine._stopped[job.id] = "stopped because the sub-task was closed in the tracker"
    await engine._fail_job(job, "implementation_failed", repo="",
                           error="stopped because the sub-task was closed")
    assert job.error == "stopped because the sub-task was closed in the tracker"
    assert state["comments"][before:] == [] and len(await engine.events.outcomes()) == outcomes
