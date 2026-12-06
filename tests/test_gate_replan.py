"""Plan feedback at the approval gate: a non-approval comment while
AWAITING_APPROVAL re-plans on the same session and re-arms the gate, so the
plan of record is never stale. Plus the approval heuristic: an approval WORD
only counts in a short comment, so long feedback containing
"continue"/"implement" mid-sentence does not green-light the OLD plan."""

from archbot.engine.approvals import _is_approval
from archbot.engine.contracts import split_plan
from archbot.models import TriggerEvent, TriggerKind
from archbot.profile import DEFAULT_PROFILE_DIR, TrackerProfile
from archbot.simulation import build_engine
from tests.profile_dirs import load_profile

WORDS = load_profile(DEFAULT_PROFILE_DIR).tracker.approval_regex()

# Typical gate feedback: long, no mention, and it even contains the word
# "continue" mid-sentence — must NOT approve.
FEEDBACK = (
    "instead of adding it at the bottom we can put the total expense value "
    "at the top, in the same pattern as the leave page; continue the "
    "month-based filter and previous months can be browsed; when the "
    "selected month changes the components show the ongoing values "
    "automatically. components should live in the shared folder"
)

NEW_PLAN = "1. `shared/MonthFilter.tsx` component.\n2. Total card at the top."


async def _awaiting(tmp_path, **kw):
    engine, state = await build_engine(tmp_path, **kw)
    engine.settings.require_approval = True
    await engine.handle(
        TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id)
    )
    return engine, state


# ---------------- approval heuristic (unit) ----------------

def test_short_approvals_still_approve():
    for body in ("go", "approved", "please proceed", "@arch-bot implement",
                 "ok, starting it", "fine, continue"):
        assert _is_approval(body, WORDS), body


def test_long_feedback_with_approval_word_is_not_approval():
    assert not _is_approval(FEEDBACK, WORDS)


def test_an_emoji_in_long_feedback_is_feedback():
    assert not _is_approval(FEEDBACK + " 👍", WORDS)
    assert not _is_approval("I like the plan ✅ " + FEEDBACK, WORDS)


def test_a_short_question_is_never_a_word_approval():
    for body in ("go?", "should I approve it?", "continue ? not sure"):
        assert not _is_approval(body, WORDS), body
    assert not _is_approval("go? 👍", WORDS)                   # nor with an emoji


def test_veto_words_make_a_short_approval_feedback():
    tracker = TrackerProfile(approval_words=["go", "ok", "sure"],
                             approval_vetoes=["but", "not", "don't", "dont", "nay", "n\u00f6pe"])
    words, vetoes = tracker.approval_regex(), tracker.veto_regex()
    for body in ("ok but rename it", "NOT ok", "don't go yet", "dont go", "sure nay",
                 "sure n\u00f6pe", "go \U0001F44D but wait"):
        assert not _is_approval(body, words, vetoes), body
    # Whole words only: a veto inside another word does not count.
    for body in ("ok", "go, nothing to add", "sure, buttons stay"):
        assert _is_approval(body, words, vetoes), body
    assert TrackerProfile(approval_words=["go"]).veto_regex() is None   # none configured


def test_split_plan():
    plan, rest = split_plan(f"preface\n<plan>\n{NEW_PLAN}\n</plan>\nMonth filter added.")
    assert plan == NEW_PLAN and rest == "preface\n\nMonth filter added."
    assert split_plan("sadece cevap") == (None, "sadece cevap")


# ---------------- gate re-plan (engine) ----------------

async def test_gate_feedback_updates_plan_and_rearms_gate(tmp_path):
    engine, state = await _awaiting(tmp_path)
    issue_id = state["issue"].id
    old_plan = (await engine.store.get_for_issue(issue_id))[0].plan_text
    engine.runner.replan_outputs = [f"<plan>\n{NEW_PLAN}\n</plan>\nMonth filter added."]

    await engine.handle(
        TriggerEvent(
            kind=TriggerKind.COMMENT_MENTION, issue_id=issue_id,
            comment_id="c_fb", comment_body=FEEDBACK, mentioned=False,
        )
    )
    job = (await engine.store.get_for_issue(issue_id))[0]
    assert job.phase.value == "awaiting_approval" and job.pr_url is None
    assert job.plan_text == NEW_PLAN and job.plan_text != old_plan
    # One updated-plan comment re-arms the gate: the re-plan's note, the
    # approval hint (no separate wait comment) and the new plan collapsed.
    updated = state["comments"][-1]
    assert updated.startswith("📋 **Updated plan** · ") and "\n\nMonth filter added." in updated
    assert "⏸️ Waiting for your approval: reply `go`" in updated
    assert updated.endswith(f":::expand Full plan\n{NEW_PLAN}\n:::")
    assert sum("Waiting for your approval" in c for c in state["comments"]) == 2
    # The feedback resumed the SAME session.
    assert engine.runner.sessions[-1] == "sess-stub"


async def test_approval_after_replan_implements_new_plan(tmp_path):
    engine, state = await _awaiting(tmp_path)
    issue_id = state["issue"].id
    engine.runner.replan_outputs = [f"<plan>\n{NEW_PLAN}\n</plan>"]
    await engine.handle(
        TriggerEvent(
            kind=TriggerKind.COMMENT_MENTION, issue_id=issue_id,
            comment_body=FEEDBACK, mentioned=False,
        )
    )
    await engine.handle(
        TriggerEvent(
            kind=TriggerKind.COMMENT_MENTION, issue_id=issue_id,
            comment_body="approve and continue", mentioned=False,
        )
    )
    job = (await engine.store.get_for_issue(issue_id))[0]
    assert job.phase.value == "done" and job.pr_url
    assert job.plan_text == NEW_PLAN  # implement ran off the UPDATED plan


async def test_question_at_gate_answers_without_touching_plan(tmp_path):
    engine, state = await _awaiting(tmp_path)
    issue_id = state["issue"].id
    old_plan = (await engine.store.get_for_issue(issue_id))[0].plan_text

    await engine.handle(
        TriggerEvent(
            kind=TriggerKind.COMMENT_MENTION, issue_id=issue_id,
            comment_body="do you think this change is risky?", mentioned=False,
        )
    )
    job = (await engine.store.get_for_issue(issue_id))[0]
    assert job.phase.value == "awaiting_approval"
    assert job.plan_text == old_plan
    assert any("plan unchanged" in c for c in state["comments"])
    assert not any("Updated plan" in c for c in state["comments"])


async def test_a_short_question_or_a_veto_at_the_gate_is_plan_feedback(tmp_path):
    engine, state = await _awaiting(tmp_path)
    engine.profile.tracker.approval_vetoes = ["but"]
    issue_id = state["issue"].id
    for i, body in enumerate(("go?", "go, but rename the flag first")):
        await engine.handle(TriggerEvent(kind=TriggerKind.COMMENT_MENTION, issue_id=issue_id,
                                         comment_id=f"c{i}", comment_body=body, mentioned=False))
        assert f"Re: {body!r} — plan unchanged." in state["comments"]   # the re-plan path answered
    job = (await engine.store.get_for_issue(issue_id))[0]
    assert job.phase.value == "awaiting_approval" and not job.human_approved
    assert not engine.github.calls and not state["state_changes"]


def test_an_emoji_follows_the_word_rules():
    # It counts like an approval word: a "?", a veto or a long comment make
    # it feedback (once, an emoji approved before any of these was checked).
    vetoes = TrackerProfile(approval_words=["go"], approval_vetoes=["but", "not"]).veto_regex()
    assert _is_approval("👍", WORDS, vetoes) and _is_approval(" ✅ 👍🏽 ", WORDS, vetoes)
    assert _is_approval("great ✅", WORDS, vetoes)
    assert not _is_approval("👍 but please do NOT implement this before Friday?", WORDS, vetoes)
    assert not _is_approval("✅ fixed the analysis, do not implement yet", WORDS, vetoes)


async def test_replan_failure_keeps_old_plan_awaiting(tmp_path):
    engine, state = await _awaiting(tmp_path)
    issue_id = state["issue"].id
    old_plan = (await engine.store.get_for_issue(issue_id))[0].plan_text
    engine.runner.fail = True
    await engine.handle(
        TriggerEvent(
            kind=TriggerKind.COMMENT_MENTION, issue_id=issue_id,
            comment_body=FEEDBACK, mentioned=False,
        )
    )
    engine.runner.fail = False
    job = (await engine.store.get_for_issue(issue_id))[0]
    assert job.phase.value == "awaiting_approval" and job.plan_text == old_plan
    assert any("could not update the plan" in c for c in state["comments"])


async def test_multi_repo_gate_feedback_replans_every_awaiting_job(tmp_path):
    engine, state = await build_engine(tmp_path, extra_repos=("beta",))
    engine.settings.require_approval = True
    issue = state["issue"]
    issue.components = ["demo", "beta"]
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue.id))
    jobs = await engine.store.get_for_issue(issue.id)
    assert len(jobs) == 2 and all(j.phase.value == "awaiting_approval" for j in jobs)

    engine.runner.replan_outputs = [
        f"<plan>\n{NEW_PLAN}\n</plan>", f"<plan>\n{NEW_PLAN}\n</plan>",
    ]
    await engine.handle(
        TriggerEvent(
            kind=TriggerKind.COMMENT_MENTION, issue_id=issue.id,
            comment_body=FEEDBACK, mentioned=False,
        )
    )
    jobs = await engine.store.get_for_issue(issue.id)
    assert all(j.phase.value == "awaiting_approval" for j in jobs)
    assert all(j.plan_text == NEW_PLAN for j in jobs)
    tagged = [c for c in state["comments"] if "📋 **Updated plan**" in c]
    assert len(tagged) == 2  # one repo-tagged plan comment per sub-job
    assert {c.split(" · ")[0] for c in tagged} == {"**demo**", "**beta**"}
    assert not any("Waiting for your approval" in c for c in tagged)
    # ONE wait comment after both.
    assert state["comments"][-1] == (
        "⏸️ I updated the plan based on your feedback. Waiting for your approval: reply `go` "
        "(or 👍) to have me implement it, or comment what to change.")
