import json

import pytest

from archbot.models import AgentResult, TriggerEvent, TriggerKind
from archbot.simulation import build_engine

# ---------------- approval gate (comment-driven) ----------------

async def _gated_engine(tmp_path, **kw):
    engine, state = await build_engine(tmp_path, **kw)
    engine.settings.require_approval = True
    return engine, state


async def test_gate_stops_after_plan(tmp_path):
    engine, state = await _gated_engine(tmp_path)
    issue_id = state["issue"].id
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue_id))

    job = (await engine.store.get_for_issue(issue_id))[0]
    assert job.phase.value == "awaiting_approval"
    assert job.pr_url is None and state["attachments"] == []
    assert any("Waiting for your approval" in c for c in state["comments"])


async def test_comment_go_runs_implement(tmp_path):
    engine, state = await _gated_engine(tmp_path)
    issue_id = state["issue"].id
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue_id))
    await engine.handle(
        TriggerEvent(
            kind=TriggerKind.COMMENT_MENTION, issue_id=issue_id, comment_body="@arch-bot go"
        )
    )

    job = (await engine.store.get_for_issue(issue_id))[0]
    assert job.phase.value == "done"
    assert job.pr_url and len(state["attachments"]) == 1


async def test_plain_approval_without_mention(tmp_path):
    # "approved, go ahead please" — no @mention — must approve the plan.
    engine, state = await _gated_engine(tmp_path)
    issue_id = state["issue"].id
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue_id))
    await engine.handle(
        TriggerEvent(
            kind=TriggerKind.COMMENT_MENTION,
            issue_id=issue_id,
            comment_body="approved, go ahead please",
            mentioned=False,
        )
    )
    job = (await engine.store.get_for_issue(issue_id))[0]
    assert job.phase.value == "done"
    assert job.pr_url and len(state["attachments"]) == 1


async def test_unmentioned_question_on_owned_issue_gets_reply(tmp_path):
    # On an issue the bot owns, a plain question (no mention, no approval word)
    # gets a read-only answer (via the gate re-plan path — the plan is
    # untouched) and the plan keeps waiting.
    engine, state = await _gated_engine(tmp_path)
    issue_id = state["issue"].id
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue_id))
    before = len(state["comments"])
    await engine.handle(
        TriggerEvent(
            kind=TriggerKind.COMMENT_MENTION,
            issue_id=issue_id,
            comment_body="do you think this change is risky?",
            mentioned=False,
        )
    )
    job = (await engine.store.get_for_issue(issue_id))[0]
    assert job.phase.value == "awaiting_approval"
    assert len(state["comments"]) > before  # a reply was posted
    assert job.pr_url is None


async def test_unmentioned_comment_without_job_is_ignored(tmp_path):
    # No job on the issue -> plain chatter is not the bot's business.
    engine, state = await _gated_engine(tmp_path)
    issue_id = state["issue"].id
    await engine.handle(
        TriggerEvent(
            kind=TriggerKind.COMMENT_MENTION,
            issue_id=issue_id,
            comment_body="let us discuss this tomorrow",
            mentioned=False,
        )
    )
    assert state["comments"] == []


async def test_question_while_awaiting_stays_gated(tmp_path):
    # A non-approval comment on an awaiting plan goes to the re-plan path (a
    # question just gets an answer) — it must NOT start the implementation.
    engine, state = await _gated_engine(tmp_path)
    issue_id = state["issue"].id
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue_id))
    await engine.handle(
        TriggerEvent(
            kind=TriggerKind.COMMENT_MENTION,
            issue_id=issue_id,
            comment_body="@arch-bot is this plan risky?",
        )
    )
    job = (await engine.store.get_for_issue(issue_id))[0]
    assert job.phase.value == "awaiting_approval"
    assert job.pr_url is None and state["attachments"] == []


async def test_pr_result_once_as_comment(tmp_path):
    # The completion (PR line, KPIs, the summary collapsed) arrives exactly
    # once, as a comment.
    engine, state = await build_engine(tmp_path)
    issue_id = state["issue"].id
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue_id))
    job = (await engine.store.get_for_issue(issue_id))[0]
    assert job.pr_url
    done = [c for c in state["comments"] if "PR opened" in c]
    assert len(done) == 1
    assert done[0].startswith(f"✅ Draft PR opened: {job.pr_url}\n- Verify:")
    assert done[0].endswith(f":::expand Details\n{job.summary}\n:::")


# ---------------- 👍 approval ----------------

@pytest.mark.parametrize("body", ["👍", "👍🏽", ":+1:", ":thumbsup:", "harika ✅"])
async def test_emoji_comment_approves_awaiting_plan(tmp_path, body):
    engine, state = await _gated_engine(tmp_path)
    issue_id = state["issue"].id
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue_id))
    await engine.handle(
        TriggerEvent(
            kind=TriggerKind.COMMENT_MENTION,
            issue_id=issue_id,
            comment_body=body,
            mentioned=False,
        )
    )
    job = (await engine.store.get_for_issue(issue_id))[0]
    assert job.phase.value == "done" and job.pr_url


async def test_bare_thumbs_on_done_job_silently_ignored(tmp_path):
    # A stray 👍 on a finished job must trigger NOTHING: no revision run, no
    # reply, no comment.
    engine, state = await build_engine(tmp_path)  # no gate -> straight to done
    issue_id = state["issue"].id
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue_id))
    assert (await engine.store.get_for_issue(issue_id))[0].phase.value == "done"

    comments, sessions = len(state["comments"]), len(engine.runner.sessions)
    await engine.handle(
        TriggerEvent(
            kind=TriggerKind.COMMENT_MENTION,
            issue_id=issue_id,
            comment_id="c_thumb",
            comment_body="👍",
            mentioned=False,
        )
    )
    assert len(state["comments"]) == comments      # no comment posted
    assert len(engine.runner.sessions) == sessions  # no agent run
    assert len(engine.github.calls) == 1            # no second PR


async def test_bare_thumbs_during_live_run_does_not_interrupt(tmp_path):
    # A live run (implementing/planning) is never killed over a stray 👍.
    from archbot.agent_process import RunHandle

    engine, state = await _gated_engine(tmp_path)
    issue_id = state["issue"].id
    handle = RunHandle()
    engine._running[f"{issue_id}:demo"] = handle
    try:
        await engine.handle(
            TriggerEvent(
                kind=TriggerKind.COMMENT_MENTION,
                issue_id=issue_id,
                comment_body=" 👍🏽 ",
                mentioned=False,
            )
        )
    finally:
        engine._running.clear()
    assert not handle.steered and engine._steer == {}


# ---------------- repo-unresolved path ----------------

async def test_unresolved_repo_warns_once_across_retriggers(tmp_path):
    # A redelivered/duplicate trigger without a repo component must not repeat the
    # warning.
    from archbot.repos import RepoRegistry
    engine, state = await _gated_engine(tmp_path)
    real_registry = engine.registry
    engine.registry = RepoRegistry([])  # nothing resolvable
    issue_id = state["issue"].id

    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue_id))
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue_id))
    warnings = [c for c in state["comments"] if "could not determine which repo" in c]
    assert len(warnings) == 1
    job = (await engine.store.get_for_issue(issue_id))[0]
    assert job.phase.value == "error"
    engine.registry = real_registry


async def test_the_unresolved_repo_warning_names_the_components_to_use(tmp_path):
    engine, state = await _gated_engine(tmp_path, extra_repos=("api",))
    state["issue"].components = ["no-such-repo"]
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id))
    assert "one of `demo`, `api` —, then reply here with an approval" in state["comments"][-1]


async def test_a_repo_the_task_names_is_picked_without_the_picker(tmp_path):
    """No component, but the description names a repo key as a word (not
    inside a longer key): it becomes the sub-task's component and the plan
    goes there at once, saying so, with no repo picker run."""
    engine, state = await _gated_engine(tmp_path, extra_repos=("demo-api",))
    issue = state["issue"]
    issue.components = []
    issue.description = "Fix the export in demo-api (the demo-api-v2 client stays)."
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue.id))
    assert state["fields"][-1] == {"issue": issue.id, "field": "components", "value": [{"name": "demo-api"}]}
    [job] = await engine.store.get_for_issue(issue.id)
    assert job.repo_key == "demo-api" and job.phase.value == "awaiting_approval"
    assert "I picked the repo myself: `demo-api` — named in the task's text." in state["comments"][-1]
    assert not getattr(engine.runner, "analyst_calls", [])
    [ev] = await engine.events.events(kind_prefix="archbot.repo_picked")
    assert json.loads(ev["payload"]) == {"repos": ["demo-api"], "how": "named", "why": "named in the task's text."}


async def test_the_repo_picker_picks_a_repo_and_the_plan_waits_at_the_gate(tmp_path):
    """No component and no repo key in the text: the read-only repo picker
    answers; its key becomes the sub-task's component, the plan names the
    repo and why, and waits at the gate though the chore tier would skip it."""
    from pathlib import Path

    engine, state = await build_engine(tmp_path, extra_repos=("api",))      # no require_approval
    for r in engine.registry.repos:                                          # the pool clones
        Path(r.local_path).mkdir(parents=True, exist_ok=True)
    issue = state["issue"]
    issue.components, issue.labels = [], ["chore"]
    engine.runner.analyst_outputs = {"deep_analyst": [
        "<repos>`api`, nope</repos>\n<why>The beta flag is read in api's settings.</why>"]}
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue.id))
    [call] = engine.runner.analyst_calls
    assert call["role"] == "deep_analyst" and call["effort"] == "low"
    assert set(call["related"]) == {"demo", "api"} and "Repository keys: demo, api" in call["prompt"]
    assert state["fields"][-1] == {"issue": issue.id, "field": "components", "value": [{"name": "api"}]}
    [job] = await engine.store.get_for_issue(issue.id)
    assert (job.repo_key, job.tier, job.phase.value) == ("api", "chore", "awaiting_approval")
    assert state["attachments"] == []
    plan = state["comments"][-1]
    assert "🧭 No component of the issue maps to a repo, so I picked the repo myself: `api` — " \
           "The beta flag is read in api's settings." in plan
    assert "Waiting for your approval" in plan
    [ev] = await engine.events.events(kind_prefix="archbot.repo_picked")
    assert json.loads(ev["payload"])["repos"] == ["api"] and json.loads(ev["payload"])["how"] == "agent"


@pytest.mark.parametrize("answer", ["<repos>nope</repos><why>x</why>", "no answer block", None])
async def test_nothing_the_repo_picker_answers_waits_for_a_component(tmp_path, answer):
    """An unknown key, no `<repos>` block or a failed run: the sub-task waits
    for its component as before; a redelivery runs no second pick."""
    engine, state = await _gated_engine(tmp_path, extra_repos=("api",))
    issue = state["issue"]
    issue.components = []
    calls = []

    async def analyst(*args, **kw):
        calls.append(args)
        return AgentResult(ok=answer is not None, text=answer or "", error=None if answer else "boom")
    engine.runner.analyst = analyst
    for _ in range(2):
        await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue.id))
    assert len(calls) == 1 and not state.get("fields")
    [job] = await engine.store.get_for_issue(issue.id)
    assert job.repo_key is None and job.phase.value == "error"
    assert [c for c in state["comments"] if "could not determine which repo" in c] == [state["comments"][-1]]
    assert "one of `demo`, `api`" in state["comments"][-1]


async def test_repo_added_then_start_comment_replans(tmp_path):
    # After the repo component arrives, "repo added, you can start" re-plans.
    from archbot.repos import RepoRegistry
    engine, state = await _gated_engine(tmp_path)
    real_registry = engine.registry
    engine.registry = RepoRegistry([])
    issue_id = state["issue"].id
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue_id))

    engine.registry = real_registry  # the component now resolves
    await engine.handle(
        TriggerEvent(
            kind=TriggerKind.COMMENT_MENTION,
            issue_id=issue_id,
            comment_body="repo added, you can start",
            mentioned=False,
        )
    )
    job = (await engine.store.get_for_issue(issue_id))[0]
    assert job.phase.value == "awaiting_approval"
    assert job.plan_text


async def test_same_comment_body_deduped_within_window(tmp_path):
    # Same text with DIFFERENT comment ids (e.g. a redelivered webhook with a
    # new id) within the dedup window must be handled once.
    engine, state = await _gated_engine(tmp_path)
    issue_id = state["issue"].id
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue_id))
    before = len(state["comments"])
    for cid in ("c_webhook", "c_webhook_retry"):
        await engine.handle(
            TriggerEvent(
                kind=TriggerKind.COMMENT_MENTION,
                issue_id=issue_id,
                comment_id=cid,
                comment_body="is this change risky?",
                mentioned=True,
            )
        )
    replies = len(state["comments"]) - before
    assert replies == 1


async def test_an_approval_written_before_the_plan_reached_the_gate_does_not_approve_it(tmp_path):
    """A "go" written while the plan was being made waited for the issue's
    lock: processed after the plan posted, it would approve a plan its author
    never saw."""
    from datetime import timedelta

    engine, state = await _gated_engine(tmp_path)
    issue_id = state["issue"].id
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue_id))
    (job,) = await engine.store.get_for_issue(issue_id)

    def go(cid, at):
        return TriggerEvent(kind=TriggerKind.COMMENT_MENTION, issue_id=issue_id, comment_id=cid,
                            comment_body="go", mentioned=False, created_at=at)
    await engine.handle(go("early", job.gate_since - timedelta(seconds=30)))
    (job,) = await engine.store.get_for_issue(issue_id)
    assert job.phase.value == "awaiting_approval" and not job.human_approved
    assert any("before this plan reached the gate" in c for c in state["comments"])

    await engine.handle(go("later", job.gate_since + timedelta(seconds=30)))
    (job,) = await engine.store.get_for_issue(issue_id)
    assert job.pr_url and job.human_approved


async def test_only_the_profiles_approvers_approve_and_slack_when_allowed(tmp_path):
    """`[tracker] approvers` names who may approve by a comment (empty:
    anyone, as before); `slack_approves = false` keeps a Slack thread reply
    from approving. The dashboard's Approve is not affected."""
    from archbot.models import Person

    engine, state = await _gated_engine(tmp_path)
    issue_id = state["issue"].id
    state["issue"].reporter = Person(account_id="acc-rep", name="Rep")
    engine.profile.tracker.approvers = ["reporter"]
    engine.profile.tracker.slack_approves = False
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue_id))

    def go(cid, author=None):
        return TriggerEvent(kind=TriggerKind.COMMENT_MENTION, issue_id=issue_id, comment_id=cid,
                            comment_body="go", mentioned=False, author_id=author)
    await engine.handle(go("c1", "acc-someone"))
    await engine.handle(go("slack-1700000000.000100", "acc-rep"))
    (job,) = await engine.store.get_for_issue(issue_id)
    assert job.phase.value == "awaiting_approval" and not job.human_approved
    notes = [c for c in state["comments"] if c.startswith("Approval not taken")]
    assert notes == ["Approval not taken: only the issue's reporter may approve.",
                     "Approval not taken: a reply in Slack does not approve; approve on the issue."]

    await engine.handle(go("c2", "acc-rep"))
    (job,) = await engine.store.get_for_issue(issue_id)
    assert job.pr_url and job.human_approved


def test_a_comment_carries_its_author():
    from test_jira_webhook import _comment_created

    from archbot.jira_webhook import parse_event

    assert parse_event(_comment_created("ACME-1", "go", author_id="human_1"), "bot_1").author_id == "human_1"


async def test_the_gate_asks_the_reporter_in_jira_and_slack_and_only_they_approve(tmp_path):
    """The plan at the gate mentions the person the bot asks (the parent's
    reporter, else the sub-task's) on the issue and tags them in Slack
    (`[slack] people`); with `approvers = ["asked"]` only they approve — on
    the issue or by a reply in the Slack thread."""
    from archbot.models import Person

    engine, state = await _gated_engine(tmp_path)
    issue_id = state["issue"].id
    state["issue"].reporter = Person(account_id="acc-rep", name="Rep")
    engine.profile.tracker.approvers = ["asked"]
    engine.profile.slack.people = {"acc-rep": "USLACKREP"}
    alerts = []

    async def alert(kind, text, key=None):
        alerts.append((kind, text))
    engine.slack.alert = alert
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue_id))
    plan = next(c for c in state["comments"] if "📋 **Plan**" in c)
    assert "⏸️ @Rep " in plan and {"issue": issue_id, "to": "acc-rep"} in state["mentions"]
    assert any(k == "decision" and "approval by <@USLACKREP>" in t for k, t in alerts)

    def slack_go(cid, user):
        return TriggerEvent(kind=TriggerKind.COMMENT_MENTION, issue_id=issue_id, comment_id=cid,
                            comment_body="go", mentioned=True, slack_user=user)
    await engine.handle(slack_go("slack-1700000000.000100", "USOMEONE"))
    (job,) = await engine.store.get_for_issue(issue_id)
    assert not job.human_approved and any("only the person asked for it" in c for c in state["comments"])
    await engine.handle(slack_go("slack-1700000001.000100", "USLACKREP"))
    (job,) = await engine.store.get_for_issue(issue_id)
    assert job.pr_url and job.human_approved
