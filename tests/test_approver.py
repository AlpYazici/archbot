"""Who may approve, and what: with `[tracker] approvers = ["asked"]` only
the person the bot asked when the plan reached the gate approves it — on the
issue or in its Slack thread — and an approval written, clicked or sent
before the plan on the gate was there never approves it."""

import asyncio
from datetime import timedelta

from archbot.models import AgentResult, Person, TriggerEvent, TriggerKind, utcnow
from archbot.simulation import build_engine
from archbot.slack_socket import _slack_time


async def _engine(tmp_path):
    engine, state = await build_engine(tmp_path)
    engine.settings.require_approval = True
    state["issue"].reporter = Person(account_id="acc-rep", name="Rep")
    engine.profile.tracker.approvers = ["asked"]
    engine.profile.tracker.slack_approves = True
    engine.profile.slack.people = {"acc-rep": "USLACKREP"}
    return engine, state


def _ev(issue_id, cid, body, **kw):
    return TriggerEvent(kind=TriggerKind.COMMENT_MENTION, issue_id=issue_id, comment_id=cid,
                        comment_body=body, mentioned=False, **kw)


def _slow_replan(engine, text="<plan>\n1. NEW PLAN: drop the table instead.\n</plan>\nchanged"):
    gate, started, seen = asyncio.Event(), asyncio.Event(), []

    async def replan(issue, body, workdir, session_id=None, agent_home=None, on_step=None,
                     handle=None, effort_override=None):
        seen.append(body)
        if len(seen) == 1:
            started.set()
            await gate.wait()
        return AgentResult(ok=True, session_id="sess-stub", text=text)
    engine.runner.replan = replan
    return gate, started, seen


async def _during_replan(engine, iid, approval: TriggerEvent, **kw):
    gate, started, seen = _slow_replan(engine, **kw)
    feedback = asyncio.create_task(engine.handle(
        _ev(iid, "c-fb", "please also drop the legacy table", author_id="acc-other", created_at=utcnow())))
    await started.wait()
    sent = asyncio.create_task(engine.handle(approval))
    await asyncio.sleep(0.2)
    gate.set()
    await asyncio.gather(feedback, sent)
    return seen


async def test_a_slack_or_dashboard_approval_sent_during_a_re_plan_never_approves_the_new_plan(tmp_path):
    for n, approval in enumerate(("slack", "dashboard")):
        engine, state = await _engine(tmp_path / str(n))
        iid = state["issue"].id
        await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=iid))
        (job,) = await engine.store.get_for_issue(iid)
        ts = f"{utcnow().timestamp():.6f}"
        event = (_ev(iid, f"slack-{ts}", "go", slack_user="USLACKREP", created_at=_slack_time(ts))
                 if approval == "slack" else engine.ui_message_event(job, "", approve=True))
        await _during_replan(engine, iid, event)
        (job,) = await engine.store.get_for_issue(iid)
        assert "NEW PLAN" in job.plan_text and not job.human_approved and not job.pr_url, approval
        assert any("before this plan reached the gate" in c for c in state["comments"]), approval


async def test_an_answer_during_a_re_plan_reaches_the_planner(tmp_path):
    """Questions open: a short answer starting with an approval word is an
    answer, not an approval — never swallowed as a stale one."""
    engine, state = await _engine(tmp_path)
    engine.runner.plan_outputs = ["1. Do it.\n<questions>\n- Use table A or B?\n</questions>"]
    iid = state["issue"].id
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=iid))
    seen = await _during_replan(engine, iid, _ev(iid, "c-ans", "go with table B", author_id="acc-rep",
                                                 created_at=utcnow()),
                                text="<plan>\n1. NEW\n</plan>\n<questions>\n- A or B?\n</questions>")
    assert seen == ["please also drop the legacy table", "go with table B"]
    assert not any("before this plan reached the gate" in c for c in state["comments"])


async def test_the_person_asked_stays_the_approver_when_a_reporter_changes(tmp_path):
    engine, state = await _engine(tmp_path)
    iid = state["issue"].id
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=iid))
    state["issue"].reporter = Person(account_id="acc-mallory", name="Mallory")
    later = utcnow() + timedelta(seconds=1)
    await engine.handle(_ev(iid, "c1", "go", author_id="acc-mallory", created_at=later))
    (job,) = await engine.store.get_for_issue(iid)
    assert not job.human_approved and state["comments"][-1].startswith("Approval not taken")
    await engine.handle(_ev(iid, "c2", "go", author_id="acc-rep", created_at=later))
    (job,) = await engine.store.get_for_issue(iid)
    assert job.human_approved and job.pr_url


async def test_with_nobody_to_ask_the_refusal_points_to_the_dashboard(tmp_path):
    engine, state = await _engine(tmp_path)
    iid = state["issue"].id
    state["issue"].reporter = None
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=iid))
    await engine.handle(_ev(iid, "c1", "go", author_id="acc-rep", created_at=utcnow() + timedelta(seconds=1)))
    assert state["comments"][-1] == ("Approval not taken: nobody on the issue may approve it (no reporter "
                                     "to ask): approve from the dashboard.")


async def test_an_updated_plan_addresses_the_person_who_must_approve_it(tmp_path):
    engine, state = await _engine(tmp_path)
    iid = state["issue"].id
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=iid))
    before = len(state["mentions"])
    engine.runner.replan_outputs = ["<plan>\n1. NEW PLAN\n</plan>\nchanged"]
    await engine.handle(_ev(iid, "c-fb", "please also drop the legacy table", author_id="acc-other",
                            created_at=utcnow()))
    assert {"issue": iid, "to": "acc-rep"} in state["mentions"][before:]


async def test_a_mention_beside_the_approval_word_still_approves_while_questions_are_open(tmp_path):
    engine, state = await _engine(tmp_path)
    engine.runner.plan_outputs = ["1. Do it.\n<questions>\n- Use table A or B?\n</questions>"]
    iid = state["issue"].id
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=iid))
    await engine.handle(_ev(iid, "c1", "@712020:bot-account go", author_id="acc-rep",
                            created_at=utcnow() + timedelta(seconds=1)))
    (job,) = await engine.store.get_for_issue(iid)
    assert job.human_approved and job.pr_url


async def test_the_pr_asks_the_asked_persons_github_user_else_the_default_reviewers(tmp_path):
    for n, (users, expected) in enumerate((({"acc-rep": "rep-gh"}, ["rep-gh"]), ({}, ["lead-gh"]))):
        engine, state = await _engine(tmp_path / str(n))
        engine.settings.require_approval = False
        engine.profile.pr.github_users = users
        engine.profile.pr.default_reviewers = ["lead-gh"]
        await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id))
        [pr] = [c for c in engine.github.calls if "body" in c]
        assert pr["reviewers"] == expected


async def test_the_pr_is_a_draft_unless_the_profile_says_ready(tmp_path):
    for n, draft in enumerate((True, False)):
        engine, state = await _engine(tmp_path / str(n))
        engine.settings.require_approval = False
        engine.profile.pr.draft = draft
        await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id))
        [pr] = [c for c in engine.github.calls if "body" in c]
        assert pr["draft"] is draft
