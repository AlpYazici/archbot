"""Workflow tiers: the PARENT's issue type `Hotfix` and a `chore` label on the
sub-task map onto a handful of EXISTING toggles (approval gate, effort
override, self-review, urgent tone), resolved at dispatch. Neither = today's
behavior unchanged; the verify gate runs for every tier. Priority `Highest`
or a security label separately raises the self-review pass to xhigh effort.
Which issue type / labels mean what comes from the profile (`tracker`)."""

import asyncio

from test_verify import ScriptedVerifier

from archbot.agent_runner import AgentRunner
from archbot.config import Settings
from archbot.engine.tiers import (
    TIER_CHORE,
    TIER_HOTFIX,
    TIER_STANDARD,
    resolve_review_effort,
    resolve_tier,
)
from archbot.models import AgentResult, IssueContext, TriggerEvent, TriggerKind
from archbot.profile import DEFAULT_PROFILE_DIR
from archbot.simulation import build_engine
from tests.profile_dirs import load_profile

GATE = "Waiting for your approval"
TRACKER = load_profile(DEFAULT_PROFILE_DIR).tracker

HOTFIX_PARENT = {"id": "p", "identifier": "ACME-1", "title": "Parent issue", "issue_type": "Hotfix"}
STORY_PARENT = {"id": "p", "identifier": "ACME-1", "title": "Parent issue", "issue_type": "Story"}


def _issue(labels=(), parent=None, priority=None):
    return IssueContext(
        id="i", identifier="ACME-1", title="t", labels=list(labels),
        parent=parent, priority=priority,
    )


def _trigger(state):
    return TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id)


async def _job(engine, state):
    return (await engine.store.get_for_issue(state["issue"].id))[0]


async def _gated_engine(tmp_path, labels=(), parent=None):
    """Engine with the approval gate ON (build_engine defaults it off) and the
    demo issue carrying the given labels/parent."""
    engine, state = await build_engine(tmp_path)
    engine.settings.require_approval = True
    state["issue"].labels = list(labels)
    if parent is not None:
        state["issue"].parent = parent
    return engine, state


# ---------------- resolution (pure code) ----------------


def test_resolve_tier_label_matrix():
    assert resolve_tier(_issue([]), TRACKER) is TIER_STANDARD
    assert resolve_tier(_issue(["bug"]), TRACKER) is TIER_STANDARD
    assert resolve_tier(_issue(["security"]), TRACKER) is TIER_STANDARD
    assert resolve_tier(_issue(["chore"]), TRACKER) is TIER_CHORE
    assert resolve_tier(_issue(["Chore"]), TRACKER) is TIER_CHORE  # case-insensitive


def test_resolve_tier_hotfix_from_parent_issue_type():
    # Hotfix is an issue TYPE on the PARENT, never a label.
    assert resolve_tier(_issue([], parent=HOTFIX_PARENT), TRACKER) is TIER_HOTFIX
    assert resolve_tier(_issue([], parent=STORY_PARENT), TRACKER) is TIER_STANDARD
    # Parent Hotfix wins even when the sub-task itself is chore.
    assert resolve_tier(_issue(["chore"], parent=HOTFIX_PARENT), TRACKER) is TIER_HOTFIX


def test_resolve_review_effort_matrix():
    assert resolve_review_effort(_issue([]), TRACKER) is None
    assert resolve_review_effort(_issue(["security"]), TRACKER) == "xhigh"
    assert resolve_review_effort(_issue([], priority="Highest"), TRACKER) == "xhigh"
    assert resolve_review_effort(_issue([], priority="Low"), TRACKER) is None


def test_tier_toggle_table():
    as_tuple = lambda t: (t.auto_approve, t.effort_override, t.self_review, t.urgent)
    assert as_tuple(TIER_CHORE) == (True, "low", False, False)
    assert as_tuple(TIER_STANDARD) == (False, None, True, False)
    assert as_tuple(TIER_HOTFIX) == (True, "high", True, True)


# ---------------- chore ----------------


async def test_chore_skips_gate_and_reviewer_low_effort_verify_still_runs(tmp_path):
    engine, state = await _gated_engine(tmp_path, ["chore"])
    engine.registry.get("demo").verify = ["./check.sh"]
    scripted = ScriptedVerifier([[("./check.sh", 0, "ok")]])
    engine.verify_runner = scripted
    await engine.handle(_trigger(state))

    job = await _job(engine, state)
    assert job.phase.value == "done" and job.pr_url  # straight through, PR open
    assert job.tier == "chore"  # the admission label (jobs.tier column)
    assert not any(GATE in c for c in state["comments"])  # no approval gate
    assert engine.runner.efforts == [("plan", "low"), ("implement", "low")]
    assert engine.runner.review_calls == []  # reviewer skipped
    assert scripted.calls == 1  # verify gate STILL ran
    assert not any("🚨" in c for c in state["comments"])


# ---------------- hotfix ----------------


async def test_hotfix_skips_gate_high_effort_reviewer_on_urgent_tone(tmp_path):
    engine, state = await _gated_engine(tmp_path, parent=HOTFIX_PARENT)
    await engine.handle(_trigger(state))

    job = await _job(engine, state)
    assert job.phase.value == "done" and job.pr_url
    assert not any(GATE in c for c in state["comments"])
    assert engine.runner.efforts == [("plan", "high"), ("implement", "high")]
    assert len(engine.runner.review_calls) == 1  # reviewer stays on
    # Urgent tone on the plan comment, and on both start status messages
    # (planning + implement) in the job's conversation.
    assert [c for c in state["comments"] if "🚨" in c] == [
        c for c in state["comments"] if c.startswith("🚨 📋 **Plan** · ")]
    assert sum("🚨" in c for c in state["comments"]) == 1
    status = [m["text"] for m in await engine.events.messages(job.id) if m["kind"] == "status"]
    assert sum(t.startswith("🚨 ") for t in status) == 2


async def test_hotfix_beats_chore_when_both_present(tmp_path):
    engine, state = await _gated_engine(tmp_path, ["chore"], parent=HOTFIX_PARENT)
    await engine.handle(_trigger(state))

    job = await _job(engine, state)
    assert job.phase.value == "done" and job.pr_url and job.tier == "hotfix"
    assert engine.runner.efforts == [("plan", "high"), ("implement", "high")]
    assert len(engine.runner.review_calls) == 1


# ---------------- standard (bug / feature / unlabeled) — today's behavior ----------------


async def test_standard_keeps_gate_adaptive_effort_and_reviewer(tmp_path):
    engine, state = await _gated_engine(tmp_path, ["bug"])
    await engine.handle(_trigger(state))

    job = await _job(engine, state)
    assert job.phase.value == "awaiting_approval"  # gate intact
    assert any(GATE in c for c in state["comments"])
    assert not any("🚨" in c for c in state["comments"])

    await engine.handle(
        TriggerEvent(
            kind=TriggerKind.COMMENT_MENTION, issue_id=state["issue"].id,
            comment_id="c1", comment_body="approved", mentioned=False,
        )
    )
    job = await _job(engine, state)
    assert job.phase.value == "done" and job.pr_url
    # No override anywhere: the runner's adaptive heuristic stays in charge.
    assert engine.runner.efforts == [("plan", None), ("implement", None)]
    assert len(engine.runner.review_calls) == 1


async def test_unlabeled_is_standard(tmp_path):
    engine, state = await _gated_engine(tmp_path, [])
    await engine.handle(_trigger(state))
    assert (await _job(engine, state)).phase.value == "awaiting_approval"
    assert (await _job(engine, state)).plan_text


async def test_chore_reviewer_skip_never_overrides_disabled_setting(tmp_path):
    # settings.self_review_enabled=False wins for every tier (hotfix included).
    engine, state = await _gated_engine(tmp_path, parent=HOTFIX_PARENT)
    engine.settings.self_review_enabled = False
    await engine.handle(_trigger(state))
    job = await _job(engine, state)
    assert job.phase.value == "done" and job.pr_url
    assert engine.runner.review_calls == []


# ---------------- review effort (priority / security label) ----------------


async def test_security_label_raises_review_to_xhigh(tmp_path):
    engine, state = await build_engine(tmp_path)  # no gate: plan -> PR
    state["issue"].labels = ["security"]
    await engine.handle(_trigger(state))

    job = await _job(engine, state)
    assert job.phase.value == "done" and job.pr_url
    assert engine.runner.review_calls[0]["effort"] == "xhigh"


async def test_unlabeled_review_effort_is_default(tmp_path):
    engine, state = await build_engine(tmp_path)
    await engine.handle(_trigger(state))

    job = await _job(engine, state)
    assert job.phase.value == "done" and job.pr_url
    assert engine.runner.review_calls[0]["effort"] is None


# ---------------- runner command shape ----------------


def test_runner_effort_override_wins_over_choose_effort(monkeypatch):
    runner = AgentRunner(Settings(agent_effort="adaptive"))
    captured = {}

    async def fake_run(cmd, workdir, prompt=None, agent_home=None, on_step=None, handle=None,
                       require_container=False, role=None, tools_dir=None):
        captured["cmd"] = cmd
        return AgentResult(ok=True, text="")

    monkeypatch.setattr(runner, "_run", fake_run)
    issue = _issue(["security"])  # heuristic alone would pick xhigh

    def effort():
        return captured["cmd"][captured["cmd"].index("--effort") + 1]

    asyncio.run(runner.plan(issue, "/wd", effort_override="low"))
    assert effort() == "low"
    asyncio.run(runner.implement(issue, "plan", "/wd", effort_override="low"))
    assert effort() == "low"
    asyncio.run(runner.revise(issue, "c", "/wd", effort_override="high"))
    assert effort() == "high"
    asyncio.run(runner.implement(issue, "plan", "/wd"))  # None ⇒ adaptive as before
    assert effort() == "xhigh"
