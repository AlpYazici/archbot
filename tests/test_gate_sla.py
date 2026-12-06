"""Approval-gate SLA: reminder, then release + the stop transition."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

from archbot.engine.reminders import _working_days
from archbot.models import TriggerEvent, TriggerKind
from archbot.simulation import build_engine

ACME = str(Path(__file__).resolve().parents[1] / "examples" / "acme" / "projects" / "acme")


def test_working_days():
    fri = datetime(2026, 10, 9, 10, tzinfo=UTC)
    assert _working_days(fri, fri + timedelta(days=3)) == 1       # Sat, Sun skipped
    assert _working_days(fri, fri + timedelta(days=7)) == 5
    assert _working_days(fri, fri + timedelta(hours=20)) == 0


async def _gated(tmp_path):
    engine, state = await build_engine(tmp_path, profile_dir=ACME)
    engine.policy.flow.require_business_analysis = False
    engine.policy.flow.technical_analysis = "off"
    engine.settings.require_approval = True
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id))
    job = (await engine.store.get_for_issue(state["issue"].id))[0]
    assert job.phase.value == "awaiting_approval" and job.gate_since
    return engine, state, job


async def test_reminder_once_then_release(tmp_path):
    engine, state, job = await _gated(tmp_path)
    start = job.gate_since
    assert await engine.sweep_gates(start + timedelta(days=1)) == {"reminded": 0, "expired": 0}
    r = await engine.sweep_gates(start + timedelta(days=4))
    assert r["reminded"] == 1 and any("waiting for approval" in c for c in state["comments"])
    assert (await engine.sweep_gates(start + timedelta(days=4)))["reminded"] == 0
    r = await engine.sweep_gates(start + timedelta(days=9))
    assert r["expired"] == 1
    job = (await engine.store.get_for_issue(state["issue"].id))[0]
    assert job.phase.value == "error" and job.error == "approval expired"
    assert state["state_changes"][-1]["state"] == "Stop"


async def test_an_updated_plan_restarts_the_gate_clock(tmp_path):
    # A re-plan on feedback is a new plan at the gate: its wait starts now,
    # its reminder is due again.
    engine, state, job = await _gated(tmp_path)
    old = job.gate_since - timedelta(days=6)
    await engine.store.save(job.model_copy(update={"gate_since": old, "gate_reminded": True}))
    engine.runner.replan_outputs = ["<plan>\n1. Smaller step first.\n</plan>"]
    await engine.handle(TriggerEvent(kind=TriggerKind.COMMENT_MENTION, issue_id=state["issue"].id,
                                     comment_body="split it, do the flag first", mentioned=False))
    job = await engine.store.get(job.id)
    assert job.plan_text == "1. Smaller step first." and job.gate_since > old + timedelta(days=5)
    assert not job.gate_reminded


async def test_the_bots_approved_unmerged_prs_are_reminded_of_nightly(tmp_path):
    """`[slack] merge_reminders` tags them in one message per project with
    the PRs approved but not merged; none without them, a PR not approved
    or already merged not listed."""
    from archbot.models import Job, Phase

    engine, _ = await build_engine(tmp_path)
    urls = {n: f"https://github.com/example/demo/pull/{n}" for n in (1, 2, 3)}
    for n, url in urls.items():
        await engine.store.save(Job(id=f"i{n}:demo", issue_id=f"i{n}", issue_identifier=f"DEMO-{n}",
                                    title=f"Change {n}", repo_key="demo", phase=Phase.DONE, pr_url=url,
                                    project=engine.project_key()))
    states = {urls[1]: {"state": "open", "review": "approved", "draft": False},
              urls[2]: {"state": "open", "review": "review_required", "draft": False},
              urls[3]: {"state": "merged", "review": "approved", "draft": False}}

    async def pr_states(u):
        return {k: v for k, v in states.items() if k in u}, []
    engine.github.pr_states = pr_states
    posts = []

    async def post(channel, text, thread_ts=None):
        posts.append((channel, text))
    engine.slack.client.post = post
    engine.slack.enabled = lambda: True
    engine.profile.slack.channel = "C1"
    assert await engine.remind_merges() == 0 and posts == []       # no one to tag: off
    engine.profile.slack.merge_reminders = ["UREV"]
    assert await engine.remind_merges() == 1
    assert posts == [("C1", f"🔔 <@UREV> approved, not merged yet:\n• DEMO-1 — Change 1: {urls[1]}")]


async def test_the_reminder_can_go_to_the_asker_in_a_direct_message(tmp_path):
    """`merge_reminders_dm`: the PR is reminded of in a direct message to
    the person asked to approve its plan, when `[slack] people` maps them."""
    from archbot.models import Job, Person, Phase

    engine, state = await build_engine(tmp_path)
    url = "https://github.com/example/demo/pull/1"
    await engine.store.save(Job(id="i1:demo", issue_id=state["issue"].id, issue_identifier="DEMO-1",
                                title="Change 1", repo_key="demo", phase=Phase.DONE, pr_url=url,
                                project=engine.project_key()))

    async def pr_states(u):
        return {url: {"state": "open", "review": "approved", "draft": False}}, []
    engine.github.pr_states = pr_states
    posts = []

    async def post(channel, text, thread_ts=None):
        posts.append((channel, text))
    engine.slack.client.post = post
    engine.slack.enabled = lambda: True
    state["issue"].reporter = Person(account_id="acc-ana", name="Ana")
    engine.profile.slack.merge_reminders_dm = True
    assert await engine.remind_merges() == 0 and posts == []       # Ana has no Slack user
    engine.profile.slack.people = {"acc-ana": "UANA"}
    engine.profile.messages.merge_reminder = "Merge these:"
    assert await engine.remind_merges() == 1
    assert posts == [("UANA", f"Merge these:\n• DEMO-1 — Change 1: {url}")]
    [event] = [e for e in await engine.events.events() if e["kind"] == "archbot.merge_reminders"]
    assert '"count": 1' in event["payload"] and url in event["payload"]


def test_the_sweep_runs_the_gates_whatever_the_optional_steps_do(tmp_path, monkeypatch):
    """`archbot sweep`: a failing candidate list or merge reminder (a bad
    query, Slack down) never holds back the approval-gate sweep."""
    from typer.testing import CliRunner

    from archbot import cli, engine, intake

    ran = []

    async def gates(self):
        ran.append("gates")
        return {"reminded": 0, "expired": 0}

    async def boom(*a, **kw):
        raise RuntimeError("Jira says 400")
    monkeypatch.setattr(engine.Engine, "sweep_gates", gates)
    monkeypatch.setattr(engine.Engine, "remind_merges", boom)
    monkeypatch.setattr(intake, "post_candidates", boom)
    monkeypatch.setenv("ARCHBOT_DB_PATH", str(tmp_path / "archbot.db"))
    monkeypatch.setenv("ARCHBOT_WORKSPACES_ROOT", str(tmp_path / "ws"))
    cli.get_settings.cache_clear()
    result = CliRunner().invoke(cli.app, ["sweep"])
    assert result.exit_code == 0 and ran == ["gates"]
    assert "approved PRs reminded of: 0; candidates listed: 0" in result.output


async def test_the_authors_of_approved_human_prs_get_a_direct_message(tmp_path):
    """`merge_reminders_authors`: a person's own approved PR (no change
    request standing) is reminded of to its author, by their GitHub login
    mapped to a tracker account and on to Slack; the bot's own branches and
    authors nobody maps get nothing."""
    engine, _ = await build_engine(tmp_path)
    found = [{"url": "https://github.com/example/demo/pull/7", "title": "Fix export", "head": "fix/export",
              "author": "Ana-GH"},
             {"url": "https://github.com/example/demo/pull/8", "title": "Bot", "head": "arch-bot/DEMO-1-x",
              "author": "Ana-GH"},
             {"url": "https://github.com/example/demo/pull/9", "title": "Other", "head": "feat/y",
              "author": "stranger"}]
    asked = []

    async def approved_prs(slugs):
        asked.append(slugs)
        return found
    engine.github.approved_prs = approved_prs
    posts = []

    async def post(channel, text, thread_ts=None):
        posts.append((channel, text))
    engine.slack.client.post = post
    engine.slack.enabled = lambda: True
    engine.profile.pr.github_users = {"acc-ana": "ana-gh"}
    engine.profile.slack.people = {"acc-ana": "UANA"}
    assert await engine.remind_merges() == 0 and posts == [] and asked == []    # off
    engine.profile.slack.merge_reminders_authors = True
    engine.profile.messages.author_merge_reminder = "Test and merge:"
    assert await engine.remind_merges() == 1
    assert posts == [("UANA", "Test and merge:\n• Fix export: https://github.com/example/demo/pull/7")]
