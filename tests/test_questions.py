"""The bot asks a human: planner questions (`<questions>`, parsed in code) go
to the reporter of the sub-task's PARENT (fallback: the sub-task's own
reporter) as a mention, hold the plan at the approval gate whatever the
tier, and the answer re-plans the same session. Never an assignee."""

import json

from archbot.engine.contracts import split_questions
from archbot.engine.tracker_io import ask_whom
from archbot.models import IssueContext, Person, TriggerEvent, TriggerKind
from archbot.simulation import build_engine

PARENT_REP = Person(account_id="acc-parent-rep", name="Parent Rep")
SUB_REP = Person(account_id="acc-sub-rep", name="Sub Rep")
PLAN = "1. Add `feature.txt`.\n2. Verify it exists."
ASKING = f"{PLAN}\n<questions>\n- Which flag name should the UI show?\n</questions>"


# ---------------- parsing (pure code) ----------------


def test_split_questions_present():
    qs, rest = split_questions(
        f"{PLAN}\n<questions>\n- Which API?\n\n2) Any deadline?\n</questions>")
    assert qs == ["Which API?", "Any deadline?"] and rest == PLAN


def test_split_questions_empty_or_absent():
    assert split_questions(f"{PLAN}\n<questions></questions>") == ([], PLAN)
    assert split_questions(f"{PLAN}\n<QUESTIONS>\n  \n- \n</QUESTIONS>") == ([], PLAN)
    assert split_questions(PLAN) == ([], PLAN)


def test_split_questions_malformed():
    # Unclosed: the block runs to the end of the output (a truncated block
    # still holds the plan at the gate).
    assert split_questions(f"{PLAN}\n<questions>\nWhich API?") == (["Which API?"], PLAN)
    # A stray closing tag is no block; two blocks are both read.
    assert split_questions("plan </questions>") == ([], "plan </questions>")
    assert split_questions("<questions>a?</questions> mid <questions>b?</questions>") == (
        ["a?", "b?"], "mid")


def test_ask_whom_fallback_order():
    sub = IssueContext(id="s", identifier="X-2", title="t", reporter=SUB_REP)
    parent = IssueContext(id="p", identifier="X-1", title="p", reporter=PARENT_REP)
    assert ask_whom(sub, parent) == PARENT_REP                        # the parent's reporter
    assert ask_whom(sub, parent.model_copy(update={"reporter": None})) == SUB_REP
    assert ask_whom(sub, None) == SUB_REP                             # no parent
    assert ask_whom(sub.model_copy(update={"reporter": None}), None) is None


# ---------------- engine ----------------


async def _engine(tmp_path, labels=("chore",), parent_reporter=PARENT_REP, sub_reporter=SUB_REP):
    """Chore tier (no approval gate of its own) unless `labels` says
    otherwise; the parent is a separate issue with its own reporter."""
    engine, state = await build_engine(tmp_path)
    issue = state["issue"]
    issue.labels, issue.reporter = list(labels), sub_reporter
    issue.parent = {"id": "p", "identifier": "DEMO-1", "title": "Parent", "issue_type": "Story"}
    state["issues"] = {"p": IssueContext(id="p", identifier="DEMO-1", title="Parent",
                                         issue_type="Story", reporter=parent_reporter)}
    return engine, state


async def _job(engine, state):
    return (await engine.store.get_for_issue(state["issue"].id))[0]


def _comment(state, body, cid):
    return TriggerEvent(kind=TriggerKind.COMMENT_MENTION, issue_id=state["issue"].id,
                        comment_id=cid, comment_body=body, mentioned=False)


async def _asked(engine) -> list[dict]:
    return [json.loads(e["payload"]) for e in await engine.events.events()
            if e["kind"] == "archbot.question_asked"]


async def test_questions_hold_a_chore_at_the_gate_and_ask_the_parent_reporter(tmp_path):
    engine, state = await _engine(tmp_path)
    engine.runner.plan_outputs = [ASKING]
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id))

    job = await _job(engine, state)
    assert job.phase.value == "awaiting_approval" and not job.pr_url
    assert job.questions == ["Which flag name should the UI show?"]
    assert job.plan_text == PLAN                                     # questions are not the plan
    assert not engine.github.calls and not state["state_changes"]   # nothing implemented
    plan = next(c for c in state["comments"] if "📋 **Plan**" in c)
    assert "### ❓ Questions" in plan and "@Parent Rep please answer these" in plan
    assert "- Which flag name should the UI show?" in plan
    assert state["mentions"] == [{"issue": state["issue"].id, "to": "acc-parent-rep"}]
    # The plan comment is the gate: its header counts the questions, which
    # stay visible above the approval hint; the full plan is collapsed.
    assert state["comments"][-1] == plan and " · open questions: 1" in plan.split("\n")[0]
    assert plan.index("### ❓ Questions") < plan.index("⏸️ @Parent Rep Waiting for your approval") < plan.index(
        ":::expand Full plan")
    # Measurable wait; the payload carries the accountId, never a name.
    events = [e for e in await engine.events.events() if e["kind"] == "archbot.question_asked"]
    assert [json.loads(e["payload"]) for e in events] == [{"count": 1, "to": "acc-parent-rep"}]
    assert "Parent Rep" not in events[0]["payload"]
    # Never an assignee: the only tracker writes are comments.
    assert not state.get("fields") and not state.get("labels")


async def test_without_questions_a_chore_runs_straight_through(tmp_path):
    engine, state = await _engine(tmp_path)
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id))
    job = await _job(engine, state)
    assert job.pr_url and job.questions == []
    assert not state.get("mentions") and not await _asked(engine)


async def test_answer_replans_the_same_session_then_approval_implements(tmp_path):
    engine, state = await _engine(tmp_path)
    engine.runner.plan_outputs = [ASKING]
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id))
    seen = []
    orig = engine.runner.replan

    async def replan(issue, comment_body, workdir, **kw):
        seen.append((comment_body, kw.get("session_id")))
        return await orig(issue, comment_body, workdir, **kw)
    engine.runner.replan = replan
    engine.runner.replan_outputs = [(f"<plan>\n{PLAN}\n3. Label it `Beta`.\n</plan>\nLabel added.\n"
                                    "<questions></questions>")]

    await engine.handle(_comment(state, "Call it Beta.", "c-answer"))
    job = await _job(engine, state)
    assert seen == [("Call it Beta.", "sess-stub")]                  # the answer, same session
    assert job.phase.value == "awaiting_approval" and job.questions == []
    assert "Label it `Beta`" in job.plan_text and not engine.github.calls
    assert len(state["mentions"]) == 2          # no new question; the updated plan asks the approver

    await engine.handle(_comment(state, "go", "c-go"))
    job = await _job(engine, state)
    assert job.pr_url and job.human_approved


async def test_an_answer_to_open_questions_is_never_an_approval(tmp_path):
    """"go with Beta" answers the question (it re-plans); only an approval
    alone ("go", "👍") approves while the questions are open."""
    engine, state = await _engine(tmp_path)
    engine.runner.plan_outputs = [ASKING]
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id))
    engine.runner.replan_outputs = [(f"<plan>\n{PLAN}\n3. Label it `Beta`.\n</plan>\n"
                                    "<questions>\n- Beta for every user?\n</questions>")]
    await engine.handle(_comment(state, "go with Beta", "c-answer"))
    job = await _job(engine, state)
    assert job.phase.value == "awaiting_approval" and not job.human_approved
    assert "Label it `Beta`" in job.plan_text and not engine.github.calls

    await engine.handle(_comment(state, "Go.", "c-go"))
    job = await _job(engine, state)
    assert job.pr_url and job.human_approved


async def test_follow_up_questions_ask_the_reporter_again(tmp_path):
    engine, state = await _engine(tmp_path, labels=())                # standard tier
    engine.settings.require_approval = True
    engine.runner.plan_outputs = [ASKING]
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id))
    engine.runner.replan_outputs = [("Beta it is, but one more thing.\n<questions>\n"
                                    "Should regular users see it disabled?\n</questions>")]

    await engine.handle(_comment(state, "Call it Beta.", "c-answer"))
    job = await _job(engine, state)
    assert job.questions == ["Should regular users see it disabled?"] and job.plan_text == PLAN
    reply = state["comments"][-1]
    assert reply.startswith("Beta it is") and "@Parent Rep please answer these" in reply
    assert [m["to"] for m in state["mentions"]] == ["acc-parent-rep", "acc-parent-rep"]
    assert [p["count"] for p in await _asked(engine)] == [1, 1]


async def test_falls_back_to_the_sub_task_reporter_then_to_nobody(tmp_path):
    engine, state = await _engine(tmp_path, parent_reporter=None)
    engine.runner.plan_outputs = [ASKING]
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id))
    assert state["mentions"] == [{"issue": state["issue"].id, "to": "acc-sub-rep"}]

    engine, state = await _engine(tmp_path / "nobody", parent_reporter=None, sub_reporter=None)
    engine.runner.plan_outputs = [ASKING]
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id))
    plan = next(c for c in state["comments"] if "📋 **Plan**" in c)
    assert "Please answer these before I implement:" in plan and not state.get("mentions")
    assert (await _job(engine, state)).phase.value == "awaiting_approval"
    assert await _asked(engine) == [{"count": 1, "to": None}]
