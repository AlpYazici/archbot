"""Dashboard controls and context views: stop (live run and at the gate),
message / approve through the comment path, the recorded prompts per run,
and the read-only harness API."""

import asyncio
import json

from fastapi.testclient import TestClient
from test_steering import SteerableFakeRunner

from archbot.config import Settings
from archbot.models import Phase, TriggerEvent, TriggerKind
from archbot.projects import Projects
from archbot.simulation import build_engine


async def test_stop_kills_the_live_run_and_no_pr_opens(tmp_path):
    engine, state = await build_engine(tmp_path)
    runner = SteerableFakeRunner()
    engine.runner = runner
    task = asyncio.create_task(engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED,
                                                          issue_id=state["issue"].id)))
    await runner.wait_for(0)
    job_id = f"{state['issue'].id}:demo"
    assert await engine.ui_stop(job_id, "alice@x") == "stopping"
    await asyncio.wait_for(task, timeout=10)
    job = await engine.store.get(job_id)
    assert job.phase.value == "error" and "stopped from the dashboard" in job.error
    assert not engine.github.calls
    assert any("Stopped from the dashboard by alice@x" in c for c in state["comments"])
    assert job_id not in engine._stopped                       # flag cleared on failure


async def test_stop_at_the_gate_and_approve_from_ui(tmp_path):
    engine, state = await build_engine(tmp_path)
    engine.settings.require_approval = True
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id))
    job = (await engine.store.get_for_issue(state["issue"].id))[0]
    # The approval is left on the issue, in the profile's words.
    engine.profile.messages.dashboard_approval = "Freigegeben von {actor}."
    await engine.ui_announce(job, "alice", approve=True)
    assert state["comments"][-1] == "✅ Freigegeben von alice."
    ev = engine.ui_message_event(job, "", approve=True)
    assert ev.comment_body == engine.profile.tracker.approval_words[0]
    await engine.handle(ev)
    job = await engine.store.get(job.id)
    assert job.pr_url and job.human_approved

    engine2, state2 = await build_engine(tmp_path / "b")
    engine2.settings.require_approval = True
    await engine2.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state2["issue"].id))
    job2 = (await engine2.store.get_for_issue(state2["issue"].id))[0]
    assert await engine2.ui_stop(job2.id, "bob") == "stopped"
    assert (await engine2.store.get(job2.id)).phase.value == "error"


async def test_dashboard_feedback_at_the_gate_never_approves(tmp_path):
    """"Request changes" on the job page sends the reviewer's text through
    /message: a short text with an approval word re-plans instead of
    approving (only the Approve button approves); the same words as a Jira
    comment still approve."""
    engine, state = await build_engine(tmp_path)
    engine.settings.require_approval = True
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id))
    job = (await engine.store.get_for_issue(state["issue"].id))[0]
    engine.runner.replan_outputs = ["<plan>\n1. Flag first.\n</plan>"]
    await engine.handle(engine.ui_message_event(job, "don't implement yet, add a flag"))
    job = await engine.store.get(job.id)
    assert job.phase.value == "awaiting_approval" and not job.human_approved
    assert job.plan_text == "1. Flag first."

    await engine.handle(TriggerEvent(kind=TriggerKind.COMMENT_MENTION, issue_id=state["issue"].id,
                                     comment_body="ok, implement", mentioned=False))
    job = await engine.store.get(job.id)
    assert job.human_approved and job.pr_url


async def test_an_approval_is_recorded_with_where_it_came_from(tmp_path):
    engine, state = await build_engine(tmp_path)
    engine.settings.require_approval = True
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id))
    job = (await engine.store.get_for_issue(state["issue"].id))[0]
    await engine.handle(TriggerEvent(kind=TriggerKind.COMMENT_MENTION, issue_id=state["issue"].id,
                                     comment_id="c-7", comment_body="ok, implement",
                                     mentioned=False))
    [ev] = await engine.events.events(kind_prefix="archbot.approved", job_id=job.id)
    assert json.loads(ev["payload"]) == {"origin": "jira", "comment_id": "c-7"}
    assert ev["origin"] == "human" and ev["issue"] == job.issue_identifier


async def test_runs_record_what_the_agent_was_given(tmp_path):
    engine, state = await build_engine(tmp_path)
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id))
    job = (await engine.store.get_for_issue(state["issue"].id))[0]
    # The stub runner does not build prompts; a real AgentResult carries them.
    from archbot.models import AgentResult
    await engine._account(job, "planning", AgentResult(
        ok=True, text="plan", system_prompt="SYS", prompt="<issue>…</issue>", tools="Read,Glob,Grep"))
    runs = await engine.events.runs(job_id=job.id)
    last = await engine.events.run(runs[-1]["id"])
    assert (last["system_prompt"], last["prompt"], last["tools"], last["output"]) == (
        "SYS", "<issue>…</issue>", "Read,Glob,Grep", "plan")


def test_runs_and_harness_api(tmp_path):
    from pathlib import Path

    from test_github_webhook import FakeEngine as _Base

    from archbot.server import create_app

    class FakeEngine(_Base):
        async def paused(self):
            return False

    eng = FakeEngine(str(tmp_path / "e.db"))
    asyncio.run(eng.events.record_run(phase="planning", ok=True, job_id="j1",
                                      system_prompt="SYS", prompt="P", tools="Read"))
    asyncio.run(eng.events.record_run(phase="review", ok=True, job_id="j1", system_prompt="SYS2"))
    acme = str(Path(__file__).resolve().parents[1] / "examples" / "acme" / "projects" / "acme")
    settings = Settings(profile_dir=acme, db_path=str(tmp_path / "h.db"))
    eng.projects = Projects.open(settings)
    with TestClient(create_app(settings, engine=eng)) as c:
        runs = c.get("/api/factory/jobs/j1/runs").json()
        assert runs[0]["has_prompt"] and "prompt" not in runs[0]
        full = c.get(f"/api/factory/runs/{runs[0]['id']}").json()
        assert full["system_prompt"] == "SYS" and full["tools"] == "Read"
        listed = c.get("/api/factory/runs?limit=1").json()      # light and bounded, like the job's
        assert len(listed) == 1 and listed[0]["has_system_prompt"] and "system_prompt" not in listed[0]
        h = c.get("/api/factory/harness").json()
        kinds = {f["path"]: f["kind"] for f in h["files"]}
        assert kinds["harness/skills/review/SKILL.md"] == "skill"
        assert kinds["harness/rules/migrations.md"] == "rule"
        assert kinds["policy.toml"] == "config"
        assert "Review checklist" in c.get("/api/factory/harness/file",
                                           params={"path": "harness/skills/review/SKILL.md"}).json()["content"]
        assert c.get("/api/factory/harness/file", params={"path": "../../pyproject.toml"}).status_code == 404


async def test_a_stop_ends_with_the_flow_it_stopped(tmp_path):
    # A stop that landed in a phase which does not fail the job (a reply, a
    # revision) never poisons the issue's next event.
    engine, state = await build_engine(tmp_path)
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id))
    job = (await engine.store.get_for_issue(state["issue"].id))[0]
    engine._stopped[job.id] = "stopped from the dashboard by alice"
    await engine.handle(TriggerEvent(kind=TriggerKind.COMMENT_MENTION, issue_id=state["issue"].id,
                                     comment_body="why this approach?", mentioned=True))
    assert job.id not in engine._stopped


async def test_the_issue_lock_stays_while_another_event_waits(tmp_path):
    # The first event's end evicts the issue's state only when nobody waits
    # on its lock: a third event never runs beside the second.
    engine, state = await build_engine(tmp_path)
    iid, gates, log = state["issue"].id, {"first": asyncio.Event(), "second": asyncio.Event()}, []

    async def dispatch(event):
        log.append(("start", event.comment_body))
        if event.comment_body in gates:
            await gates[event.comment_body].wait()
        log.append(("end", event.comment_body))
    engine._dispatch = dispatch

    def handle(body):
        return asyncio.create_task(engine.handle(TriggerEvent(
            kind=TriggerKind.COMMENT_MENTION, issue_id=iid, comment_body=body, mentioned=True)))
    t1 = handle("first")
    await asyncio.sleep(0.05)
    t2 = handle("second")
    await asyncio.sleep(0.05)
    gates["first"].set()
    await t1
    t3 = handle("third")
    await asyncio.sleep(0.05)
    assert ("start", "third") not in log                       # still behind the second
    gates["second"].set()
    await asyncio.gather(t2, t3)
    assert log == [("start", "first"), ("end", "first"), ("start", "second"), ("end", "second"),
                   ("start", "third"), ("end", "third")]
    assert iid not in engine._locks                             # evicted once idle


async def test_a_transient_tracker_error_never_fails_the_issues_jobs(tmp_path):
    # Jira briefly down while a comment is handled: the jobs keep their
    # phase (a gate stays a gate) instead of all turning to errors.
    from archbot.jira_client import JiraError
    engine, state = await build_engine(tmp_path)
    engine.settings.require_approval = True
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id))
    job = (await engine.store.get_for_issue(state["issue"].id))[0]
    assert job.phase.value == "awaiting_approval"

    async def down(event):
        raise JiraError("GET /rest/api/3/issue/1 -> HTTP 503: busy", transient=True)
    engine._dispatch = down
    await engine.handle(TriggerEvent(kind=TriggerKind.COMMENT_MENTION, issue_id=state["issue"].id,
                                     comment_body="why?", mentioned=True))
    job = await engine.store.get(job.id)
    assert job.phase.value == "awaiting_approval" and not job.error
    assert [e["kind"] for e in await engine.events.events(kind_prefix="archbot.tracker_unavailable")]


async def test_an_approval_while_paused_waits_instead_of_implementing(tmp_path):
    # The brakes (pause, token ceiling, no account) hold an approval too:
    # nothing is implemented, the plan stays at the gate, the issue is told.
    engine, state = await build_engine(tmp_path)
    engine.settings.require_approval = True
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id))
    job = (await engine.store.get_for_issue(state["issue"].id))[0]

    async def braked():
        return "the factory is paused."
    engine.brakes = braked
    await engine.handle(TriggerEvent(kind=TriggerKind.COMMENT_MENTION, issue_id=state["issue"].id,
                                     comment_body="approve", mentioned=False))
    job = await engine.store.get(job.id)
    assert job.phase.value == "awaiting_approval" and not job.pr_url
    assert not getattr(engine.runner, "implement_calls", [])
    assert any("the factory is paused" in c for c in state["comments"])


async def test_a_stop_while_verify_runs_opens_no_pr(tmp_path):
    # No agent is live during verify, but the flow is: the stop marks the
    # job, and the policy gate refuses the commit — never "nothing to stop".
    from test_verify import ScriptedVerifier
    engine, state = await build_engine(tmp_path)
    engine.registry.get("demo").verify = ["t"]
    job_id = f"{state['issue'].id}:demo"
    answers = []
    scripted = ScriptedVerifier([])

    async def verify(settings, repo, workdir, **kw):
        if not kw.get("keep_going") and not answers:
            answers.append(await engine.ui_stop(job_id, "alice"))
        return await scripted(settings, repo, workdir, **kw)
    engine.verify_runner = verify
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id))
    job = await engine.store.get(job_id)
    assert answers == ["stopping"]
    assert job.phase.value == "error" and "stopped from the dashboard" in job.error and not job.pr_url
    assert not engine.github.calls


async def test_taking_the_bot_off_the_sub_task_stops_its_unfinished_work(tmp_path):
    """Unassigning the bot is a person taking the work back: a live run is
    killed and no PR opens, a plan at the gate is released and a later
    approval implements nothing; assigning it again starts over. Outside
    the issue's lock — the running flow holds it."""
    engine, state = await build_engine(tmp_path)
    runner = SteerableFakeRunner()
    engine.runner = runner
    issue_id = state["issue"].id
    task = asyncio.create_task(engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue_id)))
    await runner.wait_for(0)
    await asyncio.wait_for(engine.handle(TriggerEvent(kind=TriggerKind.UNASSIGNED, issue_id=issue_id,
                                                      delivery_id="jira:changelog:1")), timeout=5)
    await asyncio.wait_for(task, timeout=10)
    job = await engine.store.get(f"{issue_id}:demo")
    assert job.phase.value == "error" and "unassigned from the bot" in job.error and not job.pr_url
    assert not engine.github.calls
    assert any(c.startswith("⏹️ Stopped because the sub-task was unassigned") for c in state["comments"])

    engine, state = await build_engine(tmp_path / "gate")
    engine.settings.require_approval = True
    issue_id = state["issue"].id
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue_id))
    await engine.handle(TriggerEvent(kind=TriggerKind.UNASSIGNED, issue_id=issue_id))
    [job] = await engine.store.get_for_issue(issue_id)
    assert job.phase.value == "error" and job.error.startswith("stopped because")
    await engine.handle(TriggerEvent(kind=TriggerKind.COMMENT_MENTION, issue_id=issue_id, comment_id="c9",
                                     comment_body=engine.profile.tracker.approval_words[0]))
    assert not (await engine.store.get(job.id)).pr_url and not engine.github.calls
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue_id))
    assert (await engine.store.get(job.id)).phase.value == "awaiting_approval"


async def test_closing_the_sub_task_releases_its_plan_at_the_gate(tmp_path):
    engine, state = await build_engine(tmp_path)
    engine.settings.require_approval = True
    issue_id = state["issue"].id
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue_id))
    await engine.handle(TriggerEvent(kind=TriggerKind.CLOSED, issue_id=issue_id))
    [job] = await engine.store.get_for_issue(issue_id)
    assert job.phase.value == "error" and "closed in the tracker" in job.error
    assert state["comments"][-1] == "⏹️ Stopped because the sub-task was closed in the tracker."


async def test_unassigning_leaves_an_open_pr_alone(tmp_path):
    engine, state = await build_engine(tmp_path)
    issue_id = state["issue"].id
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue_id))
    [job] = await engine.store.get_for_issue(issue_id)
    assert job.pr_url
    job.phase = Phase.PR_OPEN
    await engine.store.save(job)
    before = list(state["comments"])
    await engine.handle(TriggerEvent(kind=TriggerKind.UNASSIGNED, issue_id=issue_id))
    assert (await engine.store.get(job.id)).phase.value == "pr_open" and state["comments"] == before


def test_the_dashboards_switches_read_and_write_their_files(tmp_path):
    """GET /api/factory/settings: the switches with their values and the
    Slack channels; PUT: one value, a new revision of its file (the
    project's profile, or the installation's instance.toml); a switch it
    does not know, a wrong type or a value the file refuses: 400."""
    from archbot.server import create_app

    engine, _ = asyncio.run(build_engine(tmp_path))
    asyncio.run(engine.events.set_slack_name("CMGMT", "channel", "arch-internal"))
    with TestClient(create_app(engine.settings, engine=engine)) as c:
        c.headers["Content-Type"] = "application/json"
        got = c.get("/api/factory/settings").json()
        values = {(s["table"], s["key"]): s["value"] for s in got["settings"]}
        assert values[("pr", "draft")] is True and values[("schedule", "reminders_at")] == ""
        assert got["channels"] == [{"id": "CMGMT", "name": "arch-internal"}]

        def put(table, key, value, file="profile.toml"):
            return c.put("/api/factory/settings", json={"file": file, "table": table, "key": key, "value": value})
        assert put("pr", "draft", False).json()["changed"] is True
        assert put("slack", "critical_channel", "CMGMT").status_code == 200
        assert put("pr", "default_reviewers", ["lead"]).status_code == 200
        assert put("schedule", "reminders_at", "15:00", file="instance.toml").status_code == 200
        values = {(s["table"], s["key"]): s["value"] for s in c.get("/api/factory/settings").json()["settings"]}
        assert values[("pr", "draft")] is False and values[("slack", "critical_channel")] == "CMGMT"
        assert values[("pr", "default_reviewers")] == ["lead"] and values[("schedule", "reminders_at")] == "15:00"
        assert engine.profile.pr.draft is False                      # the engine reads the new revision
        assert put("pr", "template", "x").status_code == 400         # not a switch
        assert put("pr", "draft", "no").status_code == 400            # wrong type
        assert put("schedule", "reminders_at", "25:00", file="instance.toml").status_code == 400
