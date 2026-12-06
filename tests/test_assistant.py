"""The Assistant (assistant.py): its private folder (jobs and Slack, rendered
incrementally, masked, never under the knowledge folder), the /factory mount
only it gets, threads with one resumable session each and one run at a time,
the brakes, the live status, proposed actions (parsed and validated in code,
executed only by a confirm through the dashboard's own job controls), the
API contract and its SSE events. Offline, the scripted runner."""

import asyncio
import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from test_knowledge import _add_dirs, _cmds, _system
from typer.testing import CliRunner

from archbot import assistant as assistant_mod
from archbot import cli, limits, project_scope, redact
from archbot.agent_roles import INSTANCE_ROLES, parse_agents
from archbot.agent_runner import AgentRunner
from archbot.assistant import AssistantBusy, parse_actions
from archbot.config import Settings
from archbot.event_bus import bus
from archbot.models import AgentResult, Job, Phase, RunUsage, utcnow
from archbot.project_scope import INSTANCE
from archbot.server import create_app
from archbot.simulation import build_engine

ROOT = Path(__file__).resolve().parents[1]
MESSAGE_KEYS = {"id", "ts", "job_id", "thread_id", "run_id", "seq", "role", "kind", "text", "data"}


async def _engine(tmp_path):
    engine, state = await build_engine(tmp_path / "e")
    engine.settings.knowledge_dir = str(tmp_path / "knowledge")
    return engine, state


def _job(id="i1:demo", key="K-1", phase=Phase.AWAITING_APPROVAL, **kw) -> Job:
    return Job(id=id, issue_id=id.split(":")[0], issue_identifier=key, title=f"Title of {key}",
               repo_key="demo", phase=phase, **kw)


def _slack(es, channel, when: datetime, text, user="U1"):
    return es.record_slack_message({"channel": channel, "ts": f"{when.timestamp():.6f}",
                                    "user": user, "text": text})


async def _ask(engine, text="what waits?", origin="web"):
    thread = await engine.assistant.create_thread(text, origin)
    reply = await (await engine.assistant.start(thread, text, origin))
    return thread, reply


# ---------------- the private folder ----------------

async def test_render_writes_jobs_and_slack_outside_the_knowledge_folder(tmp_path):
    engine, _ = await _engine(tmp_path)
    engine.profile.privacy = redact.PrivacyRules(mask=["email"])   # the jobs
    engine.instance.slack.mask = ["phone"]                               # Slack: the instance's rules
    es = engine.events
    await engine.store.save(_job(plan_text="1. Add the flag.", pr_url="https://gh.example/pr/1",
                                 tier="standard", review_verdict="OK"))
    await engine.store.save(_job("insight:scan", "scan", phase=Phase.DONE))     # a loop: no file
    await es.record_outcome("i1:demo", outcome="pr_opened", issue="K-1")
    await es.record_message("i1:demo", "human", "text", "ping bob@example.com", data={"origin": "jira"})
    for kind, text in (("thinking", "musing"), ("tool_use", "Read app/config.py"), ("text", "Plan ready.")):
        await es.record_message("i1:demo", "agent", kind, text, run_id="r1",
                                data={"agent": "planner", "phase": "planning"})
    await es.record_message("i1:demo", "tool", "tool_result", "the file body", run_id="r1")
    await es.record_message("i1:demo", "agent", "answer", "Plan ready.", run_id="r1",
                            data={"agent": "planner", "phase": "planning"})
    day = datetime(2026, 10, 17, 10, 0, tzinfo=engine.instance.tz)
    await es.set_slack_name("C1", "channel", "general")
    await es.set_slack_name("U1", "user", "Ada")
    await _slack(es, "C1", day, "deploy failed, call +90 532 123 45 67 or mail ada@example.com")
    await _slack(es, "D9", day, "a direct message")
    await _slack(es, "C2", day, "an ignored channel")
    engine.instance.slack.ignore_channels = ["C2"]
    await es.set_slack_note("C1", "2026-10-17", "- the deploy failed, +90 532 123 45 67 knows")

    out = await engine.assistant.render()
    root = Path(engine.settings.assistant_dir)
    job = (root / "jobs" / "i1-demo.md").read_text()
    for part in ("# K-1 · Title of K-1", "> Job `i1:demo` · repo demo · phase awaiting_approval · tier standard",
                 "PR: https://gh.example/pr/1", "- Outcome: pr_opened", "- Review: OK",
                 "## Plan\n\n1. Add the flag.", "human (jira): ping [email masked]",
                 "planner → Read app/config.py", "planner [planning]: Plan ready."):
        assert part in job, part
    assert "musing" not in job and "the file body" not in job and job.count("Plan ready.") == 1
    assert sorted(p.name for p in (root / "jobs").iterdir()) == ["i1-demo.md"]
    day_file = (root / "slack" / "C1" / "2026-10-17.md").read_text()
    assert day_file.startswith("# #general · 2026-10-17")
    assert "## Note\n\n- the deploy failed, [phone masked] knows" in day_file
    assert "Ada: deploy failed, call [phone masked] or mail ada@example.com" in day_file
    assert "532" not in day_file
    assert sorted(p.name for p in (root / "slack").iterdir()) == ["C1"]     # no DM, no ignored
    index = (root / "FACTORY.md").read_text()
    assert "- `jobs/i1-demo.md` — K-1 · demo · awaiting_approval · PR https://gh.example/pr/1" in index
    assert "- #general — `slack/C1/` — 1 day(s), 2026-10-17 … 2026-10-17" in index
    assert out["jobs"] == 1
    # The job agents' folder holds none of it.
    kdir = Path(engine.settings.knowledge_dir)
    assert not (kdir / "jobs").exists() and not (kdir / "slack").exists()


async def test_render_is_incremental(tmp_path, monkeypatch):
    monkeypatch.setattr(assistant_mod, "_RENDER_MARGIN", timedelta(0))
    engine, _ = await _engine(tmp_path)
    es, a = engine.events, engine.assistant
    await engine.store.save(_job())
    await engine.store.save(_job("i2:demo", "K-2"))
    day = datetime(2026, 10, 17, 10, 0, tzinfo=engine.instance.tz)
    await _slack(es, "C1", day, "first")
    await _slack(es, "C1", day + timedelta(days=1), "second day")
    assert (await a.render())["jobs"] == 2
    again = await a.render()
    assert again["jobs"] == 0 and again["written"] <= 1                    # FACTORY.md at most

    await es.record_message("i2:demo", "human", "text", "news", data={"origin": "dashboard"})
    written = []
    real = assistant_mod.write_if_changed
    monkeypatch.setattr(assistant_mod, "write_if_changed",
                        lambda path, text: written.append(path.name) or real(path, text))
    assert (await a.render())["jobs"] == 1
    assert written == ["i2-demo.md", "FACTORY.md"]

    # A Slack message, an edit, a delete: only that channel-day again.
    written.clear()
    await _slack(es, "C1", day + timedelta(hours=1), "later that day")
    await a.render()
    assert written == ["2026-10-17.md", "FACTORY.md"]
    root = Path(engine.settings.assistant_dir) / "slack" / "C1"
    assert "later that day" in (root / "2026-10-17.md").read_text()
    await es.delete_slack_message("C1", f"{(day + timedelta(hours=1)).timestamp():.6f}")
    await a.render()
    assert "later that day" not in (root / "2026-10-17.md").read_text()
    await es.delete_slack_message("C1", f"{(day + timedelta(days=1)).timestamp():.6f}")
    await a.render()
    assert sorted(p.name for p in root.iterdir()) == ["2026-10-17.md"]   # nothing left that day

    # A deleted job's file goes.
    await engine.store.delete("i2:demo")
    await a.render()
    assert sorted(p.name for p in (root.parents[1] / "jobs").iterdir()) == ["i1-demo.md"]
    assert await engine.store.get_setting("assistant.render")


async def test_render_refuses_a_folder_inside_the_knowledge_folder(tmp_path):
    engine, _ = await _engine(tmp_path)
    engine.settings.assistant_dir = str(Path(engine.settings.knowledge_dir) / "factory")
    with pytest.raises(RuntimeError, match="outside knowledge_dir"):
        await engine.assistant.render()
    engine.settings.assistant_dir = engine.settings.knowledge_dir
    with pytest.raises(RuntimeError, match="outside knowledge_dir"):
        await engine.assistant.render()


def test_the_nightly_routine_renders_after_the_slack_notes(monkeypatch):
    steps = []

    class Done:
        returncode = 0

    monkeypatch.setattr(cli.service.subprocess, "run", lambda argv, **kw: steps.append(argv[-1]) or Done())
    assert CliRunner().invoke(cli.app, ["scheduler", "--once"]).exit_code == 0
    assert steps.index("slack-notes") < steps.index("assistant-render") < steps.index("digest")
    r = CliRunner().invoke(cli.app, ["assistant-render"])
    assert r.exit_code == 0 and r.output.startswith("assistant folder: ")


# ---------------- what the role sees ----------------

def test_only_the_assistant_gets_the_factory_folder(monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "tok")
    kdir, fdir, pool = tmp_path / "knowledge", tmp_path / "assistant", tmp_path / "pool" / "demo"
    kdir.mkdir()
    (kdir / "INDEX.md").write_text("x")
    r = AgentRunner(Settings(run_agent_in_container=True, knowledge_dir=str(kdir),
                             assistant_dir=str(fdir), sandbox_cache_dir=str(tmp_path / "c")))
    for role, cmd in _cmds(r, monkeypatch).items():                # every job / loop agent
        argv = r._container_wrap(cmd, str(tmp_path / "wd"), "n")
        assert "/factory" not in cmd and not any(":/factory" in a for a in argv), role
    seen = {}

    async def fake_run(cmd, workdir, prompt, agent_home=None, handle=None, extra_mounts=None, **kw):
        seen.update(cmd=cmd, mounts=extra_mounts)
        return AgentResult(ok=True, text="")
    monkeypatch.setattr(r, "_run", fake_run)
    asyncio.run(r.assistant("q", "/host/t1", repos={"demo": str(pool)}, session_id="s1"))
    cmd = seen["cmd"]
    assert _add_dirs(cmd) == ["/workspace", "/knowledge", "/factory", "/repos/demo"]
    assert cmd[cmd.index("--tools") + 1] == "Read,Glob,Grep" and "--allowedTools" not in cmd
    assert cmd[cmd.index("--permission-mode") + 1] == "dontAsk"
    assert cmd[cmd.index("--max-turns") + 1] == "40" and cmd[cmd.index("--resume") + 1] == "s1"
    assert cmd[cmd.index("--effort") + 1] == "medium"
    system = _system(cmd)
    for part in ("/factory — the factory's own records", "FACTORY.md", "/knowledge — the knowledge folder",
                 "demo at /repos/demo", '<action kind="approve"', "never claim"):
        assert part in system, part
    t1 = tmp_path / "t1"
    with project_scope.scope(INSTANCE):            # as the run does: the knowledge folder's root
        argv = r._container_wrap(cmd, str(t1), "n", extra_mounts=seen["mounts"])
    mounts = [argv[i + 1] for i, a in enumerate(argv) if a == "-v"]
    assert {f"{fdir.resolve()}:/factory:ro", f"{kdir.resolve()}:/knowledge:ro",
            f"{pool}:/repos/demo:ro"} <= set(mounts)
    assert [m for m in mounts if m.endswith(":rw")] == [
        f"{t1}:/workspace:rw", f"{t1}.cache:/sandbox-cache:rw"]

    host = AgentRunner(Settings(knowledge_dir=str(kdir), assistant_dir=str(fdir)))
    monkeypatch.setattr(host, "_run", fake_run)
    asyncio.run(host.assistant("q", "/host/t1", repos={"demo": str(pool)}))
    assert _add_dirs(seen["cmd"]) == ["/host/t1", str(kdir.resolve()), str(fdir.resolve()), str(pool)]
    assert "--session-id" in seen["cmd"]


def test_the_assistant_role_is_the_instances():
    acme = parse_agents((ROOT / "examples/acme/instance/agents.toml").read_text(),
                        INSTANCE_ROLES)["assistant"]
    assert (acme.model, acme.effort, acme.knowledge) == ("sonnet", "medium", "index")
    assert "assistant" in (ROOT / "archbot/default_instance/agents.toml").read_text()


# ---------------- threads and runs ----------------

async def test_a_thread_answers_resumes_and_records_its_runs(tmp_path):
    engine, _ = await _engine(tmp_path)
    es, a = engine.events, engine.assistant
    Path(engine.registry.repos[0].local_path).mkdir(parents=True)        # a pool clone
    q = bus.subscribe()
    try:
        thread, reply = await _ask(engine, "Why did K-1 fail?\nand more", "web")
    finally:
        bus.unsubscribe(q)
    assert (thread["title"], thread["origin"]) == ("Why did K-1 fail?", "web")
    assert reply.ok and reply.text == "Nothing stands out (see `FACTORY.md`)."
    msgs = await es.thread_messages(thread["id"])
    # The run's final text is the answer — recorded once, not also as a step.
    assert [(m["role"], m["kind"]) for m in msgs] == [
        ("human", "ask"), ("agent", "tool_use"), ("tool", "tool_result"), ("agent", "answer")]
    assert [m["text"] for m in msgs].count(reply.text) == 1
    assert {m["thread_id"] for m in msgs} == {thread["id"]} and {m["job_id"] for m in msgs} == {None}
    assert msgs[0]["data"] == {"origin": "web"}
    assert msgs[-1]["data"] == {"phase": "assistant", "agent": "assistant", "ask": msgs[0]["id"],
                                "actions": []}
    [run] = [r for r in await es.runs() if r["phase"] == "assistant"]
    # It ran in the instance's file set: its revision is the one recorded.
    assert run["job_id"] is None
    assert run["harness_rev"] == engine.projects.instance().active().rev
    assert run["harness_rev"] != engine.projects.current().active().rev
    assert json.loads(run["context"]) == {"assistant_thread": thread["id"]}
    assert run["run_id"] == msgs[-1]["run_id"] == msgs[1]["run_id"]
    assert (await es.thread(thread["id"]))["session_id"] == "sess-assistant-1"
    [first] = engine.runner.assistant_calls
    assert "<status>\nStatus at" in first["prompt"] and "<question>\nWhy did K-1 fail?" in first["prompt"]
    assert first["session"] is None and first["agent_home"] is None
    assert first["workdir"] == str(Path(engine.settings.workspaces_root) / "_assistant" / thread["id"])
    assert first["repos"] == {"demo": engine.registry.repos[0].local_path}
    # Rendered before the run.
    assert (Path(engine.settings.assistant_dir) / "FACTORY.md").is_file()

    await (await a.start(await es.thread(thread["id"]), "and then?", "web"))
    second = engine.runner.assistant_calls[1]
    assert second["session"] == "sess-assistant-1" and second["workdir"] == first["workdir"]
    assert [m["text"] for m in await es.thread_messages(thread["id"]) if m["kind"] == "ask"] == [
        "Why did K-1 fail?\nand more", "and then?"]

    events = []
    while not q.empty():
        events.append(q.get_nowait())
    states = [e for e in events if e["type"] == "assistant_thread"]
    assert states == [{"type": "assistant_thread", "id": thread["id"], "running": True},
                      {"type": "assistant_thread", "id": thread["id"], "running": False}]
    live = [e for e in events if e["type"] == "message"]
    assert [e["message"] for e in live] == msgs
    assert all(e["thread_id"] == thread["id"] and e["job_id"] is None for e in live)


async def test_a_question_picks_its_model_and_the_thread_keeps_it(tmp_path):
    engine, _ = await _engine(tmp_path)
    es, a = engine.events, engine.assistant
    thread = await a.create_thread("q", "web")
    assert a.view(thread)["model"] is None                                   # the role's
    await (await a.start(thread, "q", "web", model="opus"))
    assert engine.runner.assistant_calls[-1]["model"] == "opus"
    assert a.view(await es.thread(thread["id"]))["model"] == "opus"          # shown on reopening
    await (await a.start(await es.thread(thread["id"]), "and fable?", "web", model="fable"))
    assert (await es.thread(thread["id"]))["model"] == "fable"
    await (await a.start(await es.thread(thread["id"]), "and you?", "web"))   # no pick: the role's
    assert engine.runner.assistant_calls[-1]["model"] is None
    assert (await es.thread(thread["id"]))["model"] is None
    # Each run's row names the model that answered.
    assert [r["model"] for r in await es.runs() if r["phase"] == "assistant"] == [
        "opus", "fable", "sonnet"]


def test_the_runner_answers_with_the_picked_model(monkeypatch, tmp_path):
    r = AgentRunner(Settings(knowledge_dir=str(tmp_path / "k"), assistant_dir=str(tmp_path / "a")))
    cmds = []

    async def fake_exec(cmd, **kw):
        cmds.append(cmd)
        return AgentResult(ok=True, text="hi")       # the CLI named no model
    monkeypatch.setattr(r, "_exec", fake_exec)
    res = asyncio.run(r.assistant("q", "/host/t1", repos={}, model="opus"))
    assert cmds[-1][cmds[-1].index("--model") + 1] == "opus" and res.model == "opus"
    assert cmds[-1][cmds[-1].index("--effort") + 1] == "medium"             # effort stays the role's
    asyncio.run(r.assistant("q", "/host/t1", repos={}))
    role = r._model("assistant")
    assert (cmds[-1][cmds[-1].index("--model") + 1] if "--model" in cmds[-1] else None) == role


async def test_container_threads_keep_a_agent_home_and_resume_only_what_exists(tmp_path):
    engine, _ = await _engine(tmp_path)
    engine.settings.run_agent_in_container = True
    es, a = engine.events, engine.assistant
    thread, _ = await _ask(engine)
    home = Path(engine.settings.agent_home_root) / f"assistant-{thread['id']}"
    assert engine.runner.assistant_calls[0]["agent_home"] == str(home) and home.is_dir()
    await (await a.start(await es.thread(thread["id"]), "again", "web"))
    assert engine.runner.assistant_calls[1]["session"] is None          # no transcript: fresh
    session = (await es.thread(thread["id"]))["session_id"]
    (home / "projects" / "-workspace").mkdir(parents=True)
    (home / "projects" / "-workspace" / f"{session}.jsonl").write_text("{}\n")
    await (await a.start(await es.thread(thread["id"]), "and again", "web"))
    assert engine.runner.assistant_calls[2]["session"] == session


async def test_one_run_per_thread(tmp_path):
    engine, _ = await _engine(tmp_path)
    a, gate = engine.assistant, asyncio.Event()
    real = engine.runner.assistant

    async def slow(*args, **kw):
        await gate.wait()
        return await real(*args, **kw)
    engine.runner.assistant = slow
    thread = await a.create_thread("q", "web")
    task = await a.start(thread, "q", "web")
    assert a.view(thread)["running"] is True
    with pytest.raises(AssistantBusy):
        await a.start(thread, "again", "web")
    other = await a.create_thread("other", "cli")
    alongside = await a.start(other, "other", "cli")                    # another thread runs
    gate.set()
    assert (await task).ok and (await alongside).ok
    assert a.view(thread)["running"] is False
    asked = [m["text"] for m in await engine.events.thread_messages(thread["id"]) if m["kind"] == "ask"]
    assert asked == ["q"]                                               # the refused one is not kept


async def test_the_brakes_hold_the_assistant(tmp_path):
    engine, _ = await _engine(tmp_path)
    await engine.store.set_setting("paused", True)
    thread, reply = await _ask(engine)
    assert not reply.ok and reply.text == "Not answering now: the factory is paused."
    last = (await engine.events.thread_messages(thread["id"]))[-1]
    assert (last["role"], last["kind"], last["text"]) == ("system", "status", reply.text)
    assert last["data"]["ask"] is not None and not hasattr(engine.runner, "assistant_calls")
    assert not engine.assistant.running(thread["id"])

    await engine.store.set_setting("paused", False)
    await limits.set_override(engine.store, limits.GLOBAL, "max_tokens_per_day", 1)
    await engine.events.record_run(phase="planning", ok=True, usage=RunUsage(input_tokens=5))
    _, reply = await _ask(engine)
    assert not reply.ok and "daily token ceiling" in reply.text


async def test_a_failed_run_says_so(tmp_path):
    engine, _ = await _engine(tmp_path)
    engine.runner.fail = True
    thread, reply = await _ask(engine)
    assert not reply.ok and reply.text == "No answer: stub failure"
    assert (await engine.events.thread(thread["id"]))["session_id"] is None
    [run] = [r for r in await engine.events.runs() if r["phase"] == "assistant"]
    assert run["ok"] == 0


async def test_the_live_status(tmp_path):
    engine, _ = await _engine(tmp_path)
    now, es = utcnow(), engine.events
    for job in (_job(gate_since=now - timedelta(hours=3)),
                _job("i2:demo", "K-2", Phase.IMPLEMENTING),
                _job("i3:demo", "K-3", Phase.QUEUED, queue_reason="the factory is paused."),
                _job("i4:demo", "K-4", Phase.ERROR, error="verify failed 3 times")):
        await engine.store.save(job)
    old = _job("i5:demo", "K-5", Phase.ERROR, error="long ago")
    await engine.store.save(old)
    await engine.store._exec("UPDATE jobs SET data = ? WHERE id = ?", (old.model_copy(
        update={"updated_at": now - timedelta(days=9)}).model_dump_json(), old.id))
    for pr in ("https://gh/pr/1", "https://gh/pr/2"):
        await es.record_event("archbot", "archbot.pr_opened", pr=pr)
    await es.record_event("github", "github.pull_request.closed", pr="https://gh/pr/2")
    status = await engine.assistant.snapshot()
    for part in ("- Paused: no. Dry run: yes. Tokens today: 0.",
                 "- Live runs (1):\n  - K-2 (demo), job `i2:demo`: implementing",
                 "- Waiting at the approval gate (1):\n  - K-1 (demo), job `i1:demo`, for 3 h",
                 "- Queued (1):\n  - K-3 (demo), job `i3:demo`: the factory is paused.",
                 "- Failed in the last 7 days (1):\n  - K-4 (demo), job `i4:demo`: verify failed 3 times",
                 "- Open bot PRs: 1", "- Claude accounts: a1 "):
        assert part in status, part
    assert "K-5" not in status
    engine.settings.agent_runtime = "openai"
    assert "- OpenAI-compatible accounts: a1 " in await engine.assistant.snapshot()


# ---------------- actions ----------------

def test_action_blocks_are_parsed_out_of_the_answer():
    text, found = parse_actions('Do it.\n<action kind="Approve" job=" i1:demo "></action>\n'
                                '<action job="i2:demo" kind="say">Hello\nthere</action>\n'
                                '<ACTION kind="stop" job="i3:demo"/>')
    assert text == "Do it."
    assert found == [{"kind": "approve", "job": "i1:demo", "text": ""},
                     {"kind": "say", "job": "i2:demo", "text": "Hello\nthere"},
                     {"kind": "stop", "job": "i3:demo", "text": ""}]
    assert parse_actions("no actions") == ("no actions", [])


async def test_the_answer_is_masked_like_the_question(tmp_path, monkeypatch):
    """The answer is posted where it was asked (a Slack channel): what the
    tools brought back is masked before it is kept."""
    monkeypatch.setenv("JIRA_BOT_API_TOKEN", "jira-tok-1234567890")
    engine, _ = await _engine(tmp_path)
    engine.runner.assistant_outputs = ["The token is jira-tok-1234567890 and hidden\u200btext."]
    _, reply = await _ask(engine)
    assert "jira-tok-1234567890" not in reply.text and "hiddentext" in reply.text


async def test_proposals_are_validated_and_never_run_by_themselves(tmp_path):
    engine, state = await _engine(tmp_path)
    for job in (_job(), _job("i2:demo", "K-2", Phase.DONE), _job("i3:demo", "K-3", Phase.IMPLEMENTING),
                _job("pr:example/demo#7", "example/demo#7")):
        await engine.store.save(job)
    engine.runner.assistant_outputs = [("K-1 waits for you.\n"
                                       '<action kind="approve" job="i1:demo"></action>\n'
                                       '<action kind="changes" job="K-1">Split the migration.</action>\n'
                                       '<action kind="say" job="i2:demo">Add a changelog entry.</action>\n'
                                       '<action kind="stop" job="i3:demo"/>\n'
                                       '<action kind="approve" job="i2:demo"></action>\n'
                                       '<action kind="merge" job="i1:demo"></action>\n'
                                       '<action kind="say" job="nope">x</action>\n'
                                       '<action kind="say" job="i2:demo"></action>\n'
                                       '<action kind="approve" job="pr:example/demo#7"></action>')]
    posted = len(state["comments"])
    thread, reply = await _ask(engine)
    assert reply.text == "K-1 waits for you." and len(reply.actions) == 4
    msgs = await engine.events.thread_messages(thread["id"])
    tail = msgs[[m["kind"] for m in msgs].index("answer") - 5:]
    assert [m["text"] for m in tail[:5]] == [
        "Proposed action dropped: approve i2:demo: the job is done, not awaiting approval",
        "Proposed action dropped: merge i1:demo: unknown action (one of approve, changes, stop, say)",
        "Proposed action dropped: say nope: no such job",
        "Proposed action dropped: say i2:demo: no text",
        "Proposed action dropped: approve pr:example/demo#7: not a work item's job"]
    answer, actions = tail[5], tail[6:]
    assert "text" not in [m["kind"] for m in msgs]          # the raw blocks never show as a step
    assert [(m["role"], m["kind"]) for m in actions] == [("agent", "action")] * 4
    assert [(m["data"]["kind"], m["data"]["job_id"], m["data"]["text"], m["data"]["status"])
            for m in actions] == [("approve", "i1:demo", "", "pending"),
                                  ("changes", "i1:demo", "Split the migration.", "pending"),
                                  ("say", "i2:demo", "Add a changelog entry.", "pending"),
                                  ("stop", "i3:demo", "", "pending")]
    assert all(set(m["data"]) == {"action_id", "kind", "job_id", "text", "status"} for m in actions)
    assert answer["data"]["actions"] == [m["data"]["action_id"] for m in actions]
    assert [m["text"] for m in actions] == [
        "Proposed: approve the plan of K-1 (demo)",
        "Proposed: request changes to the plan of K-1 (demo): Split the migration.",
        "Proposed: say to K-2 (demo): Add a changelog entry.", "Proposed: stop K-3 (demo)"]
    # Nothing ran: phases, conversations, the issue and the event trail are untouched.
    assert (await engine.store.get("i1:demo")).phase == Phase.AWAITING_APPROVAL
    assert (await engine.store.get("i3:demo")).phase == Phase.IMPLEMENTING
    assert await engine.events.messages("i1:demo") == [] and state["comments"][posted:] == []
    assert not await engine.events.events(kind_prefix="archbot.ui_")


# ---------------- the API ----------------

def _client(engine, queued: list, client: str | None = None) -> httpx.AsyncClient:
    app = create_app(engine.settings, engine=engine)
    app.state.engine, app.state.settings = engine, engine.settings
    app.state.queue = SimpleNamespace(enqueue_nowait=queued.append)
    # The dashboard sends every call as JSON; the CLI names itself.
    headers = {"X-Archbot-Client": client} if client else {"Content-Type": "application/json"}
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://archbot",
                             headers=headers)


async def _settle(engine):
    await asyncio.gather(*list(engine._tasks))


async def test_the_api_contract(tmp_path):
    engine, _ = await _engine(tmp_path)
    gate = asyncio.Event()
    real = engine.runner.assistant

    async def slow(*args, **kw):
        await gate.wait()
        return await real(*args, **kw)
    async with _client(engine, []) as web, _client(engine, [], "cli") as cli_:
        assert (await web.get("/api/assistant/threads")).json() == []
        r = await web.post("/api/assistant/threads", json={"text": "first question"})
        assert r.status_code == 200 and set(r.json()) == {"id"}
        first = r.json()["id"]
        await _settle(engine)
        long = "x" * 120 + "\nsecond line"
        second = (await cli_.post("/api/assistant/threads", json={"text": long})).json()["id"]
        await _settle(engine)
        threads = (await web.get("/api/assistant/threads")).json()
        assert [t["id"] for t in threads] == [second, first]                     # newest first
        assert all(set(t) == {"id", "title", "origin", "created_at", "updated_at", "running", "model"}
                   for t in threads)
        assert [(t["origin"], t["title"], t["running"], t["model"]) for t in threads] == [
            ("cli", "x" * 79 + "…", False, None), ("web", "first question", False, None)]

        msgs = (await web.get(f"/api/assistant/threads/{first}/messages")).json()
        assert all(set(m) == MESSAGE_KEYS for m in msgs)
        assert [m["kind"] for m in msgs] == ["ask", "tool_use", "tool_result", "answer"]
        assert [m["id"] for m in msgs] == sorted(m["id"] for m in msgs)
        page = (await web.get(f"/api/assistant/threads/{first}/messages",
                              params={"after": msgs[1]["id"], "limit": 2})).json()
        assert [m["id"] for m in page] == [m["id"] for m in msgs[2:4]]
        assert (await web.get(f"/api/assistant/threads/{first}/messages",
                              params={"limit": 0})).status_code == 422

        engine.runner.assistant = slow
        r = await web.post(f"/api/assistant/threads/{first}/messages", json={"text": "and then?"})
        assert r.json() == {"ok": True}
        busy = await cli_.post(f"/api/assistant/threads/{first}/messages", json={"text": "hello?"})
        assert busy.status_code == 409 and "still answering" in busy.json()["detail"]
        assert (await web.get("/api/assistant/threads")).json()[0]["running"] is True
        gate.set()
        await _settle(engine)
        assert (await web.get("/api/assistant/threads")).json()[0]["running"] is False

        for path in ("/api/assistant/threads/nope/messages",):
            assert (await web.get(path)).status_code == 404
            assert (await web.post(path, json={"text": "q"})).status_code == 404
        assert (await web.post("/api/assistant/threads", json={"text": ""})).status_code == 422


async def test_the_openai_runtime_offers_no_model_choice(tmp_path):
    engine, _ = await _engine(tmp_path)
    engine.settings.agent_runtime = "openai"
    async with _client(engine, []) as web:
        for pick in ("opus", "gpt-4o", ""):
            r = await web.post("/api/assistant/threads", json={"text": "q", "model": pick})
            assert r.status_code == 422, pick
        assert await engine.events.threads() == []
        assert (await web.post("/api/assistant/threads", json={"text": "q"})).status_code == 200
        await _settle(engine)
        assert engine.runner.assistant_calls[-1]["model"] is None
        status = (await web.get("/api/status")).json()
        assert status["runtime"] == "openai" and status["assistant_models"] == []


async def test_the_api_takes_a_model_from_the_allow_list(tmp_path):
    engine, _ = await _engine(tmp_path)
    async with _client(engine, []) as web:
        for bad in ("haiku", "claude-opus-4", "OPUS", "", 1):
            r = await web.post("/api/assistant/threads", json={"text": "q", "model": bad})
            assert r.status_code == 422, bad
        assert await engine.events.threads() == [] and not hasattr(engine.runner, "assistant_calls")
        tid = (await web.post("/api/assistant/threads", json={"text": "q", "model": "opus"})).json()["id"]
        await _settle(engine)
        assert engine.runner.assistant_calls[-1]["model"] == "opus"
        assert [t["model"] for t in (await web.get("/api/assistant/threads")).json()] == ["opus"]

        path = f"/api/assistant/threads/{tid}/messages"
        assert (await web.post(path, json={"text": "q", "model": "haiku"})).status_code == 422
        assert (await web.post(path, json={"text": "next", "model": "fable"})).json() == {"ok": True}
        await _settle(engine)
        assert engine.runner.assistant_calls[-1]["model"] == "fable"
        assert (await web.get("/api/assistant/threads")).json()[0]["model"] == "fable"
        assert (await web.post(path, json={"text": "no pick"})).json() == {"ok": True}
        await _settle(engine)
        assert engine.runner.assistant_calls[-1]["model"] is None             # the role's
        assert (await web.get("/api/assistant/threads")).json()[0]["model"] is None
        assert len(engine.runner.assistant_calls) == 3                        # refused ones never ran


async def test_confirm_runs_the_dashboard_controls_once(tmp_path):
    engine, state = await _engine(tmp_path)
    for job in (_job(), _job("i2:demo", "K-2", Phase.DONE),
                _job("i3:demo", "K-3", Phase.QUEUED, queue_reason="waiting")):
        await engine.store.save(job)
    engine.runner.assistant_outputs = [('Here.\n<action kind="approve" job="i1:demo"></action>\n'
                                       '<action kind="say" job="i2:demo">hi</action>\n'
                                       '<action kind="stop" job="i3:demo"></action>\n'
                                       '<action kind="changes" job="i1:demo">smaller</action>\n'
                                       '<action kind="say" job="i1:demo">later</action>')]
    queued, cli_queued = [], []
    async with _client(engine, queued) as web, _client(engine, cli_queued, "cli") as cli_:
        tid = (await web.post("/api/assistant/threads", json={"text": "what waits?"})).json()["id"]
        await _settle(engine)
        msgs = (await web.get(f"/api/assistant/threads/{tid}/messages")).json()
        ids = [m["data"]["action_id"] for m in msgs if m["kind"] == "action"]
        assert len(ids) == 5 and queued == []

        def confirm(c, i):
            return c.post(f"/api/assistant/actions/{ids[i]}/confirm")
        q = bus.subscribe()
        try:
            r = await confirm(web, 0)
        finally:
            bus.unsubscribe(q)
        assert r.json() == {"ok": True, "result": "approval queued for K-1"}
        [ev] = queued
        assert (ev.issue_id, ev.approval, ev.origin) == ("i1", True, "dashboard")
        assert "✅ Approved from the dashboard by dashboard (proposed by the Assistant)." in state["comments"]
        [ui] = await engine.events.events(kind_prefix="archbot.ui_approve")
        assert json.loads(ui["payload"]) == {"actor": "dashboard (proposed by the Assistant)"}
        events = []
        while not q.empty():
            events.append(q.get_nowait())
        [updated] = [e["message"] for e in events if e["type"] == "message"]   # re-sent, same id
        assert updated["data"]["action_id"] == ids[0] and updated["data"]["status"] == "confirmed"
        assert (await confirm(web, 0)).status_code == 409                        # once
        assert (await web.post("/api/assistant/actions/nope/confirm")).status_code == 404

        r = await confirm(cli_, 1)
        assert r.json() == {"ok": True, "result": "message queued for K-2"}
        assert (cli_queued[0].comment_body, cli_queued[0].origin, cli_queued[0].approval) == ("hi", "cli", False)
        assert (await confirm(web, 2)).json() == {"ok": True, "result": "stopped"}
        assert (await engine.store.get("i3:demo")).phase == Phase.ERROR

        job = await engine.store.get("i1:demo")                                  # moved on meanwhile
        await engine.store.save(job.model_copy(update={"phase": Phase.IMPLEMENTING}))
        assert (await confirm(web, 3)).json() == {
            "ok": False, "result": "job is implementing, not awaiting approval"}
        assert (await web.post(f"/api/assistant/actions/{ids[4]}/dismiss")).json() == {"ok": True}
        assert (await web.post(f"/api/assistant/actions/{ids[4]}/dismiss")).status_code == 409
        assert (await confirm(web, 4)).status_code == 409
        assert (await web.post("/api/assistant/actions/nope/dismiss")).status_code == 404
        rows = [m["data"] for m in (await web.get(f"/api/assistant/threads/{tid}/messages")).json()
                if m["kind"] == "action"]
        assert [(d["status"], d.get("result")) for d in rows] == [
            ("confirmed", "approval queued for K-1"), ("confirmed", "message queued for K-2"),
            ("confirmed", "stopped"), ("failed", "job is implementing, not awaiting approval"),
            ("dismissed", None)]
    assert len(queued) == 1 and len(cli_queued) == 1


async def test_restart_closes_unanswered_questions(tmp_path):
    engine, _ = await _engine(tmp_path)
    es = engine.events
    thread, _ = await _ask(engine, "answered")              # answered by the scripted runner
    lost = await es.record_message(None, "human", "ask", "lost", thread_id=thread["id"])
    job_lost = await es.record_message("i1:demo", "human", "ask", "job lost")
    started = utcnow()
    later = await es.record_message(None, "human", "ask", "after startup", thread_id=thread["id"])

    assert await es.close_orphan_asks(started) == 2
    assert await es.close_orphan_asks(started) == 0          # a second restart adds nothing

    def statuses(msgs):
        return [(m["data"]["ask"], m["text"]) for m in msgs if m["kind"] == "status"]
    text = "No answer: the server restarted while answering - ask again"
    assert statuses(await es.thread_messages(thread["id"])) == [(lost["id"], text)]
    assert statuses(await es.messages("i1:demo")) == [(job_lost["id"], text)]
    assert later["id"] not in [m["data"].get("ask") for m in await es.thread_messages(thread["id"])]


async def test_each_channel_keeps_its_own_memory(tmp_path):
    # A new thread in the same Slack channel gets the channel's earlier
    # questions and answers; another channel and the dashboard never do.
    engine, _ = await _engine(tmp_path)
    a = engine.assistant
    engine.runner.assistant_outputs = ["ACME-1052 is with Dana, Ready for Dev.",
                                       "Still Ready for Dev.", "Nothing else waits.", "Fine."]
    first = await a.slack_thread("C1", "100.1", "who has ACME-1052?")
    await (await a.start(first, "[2026-10-20 18:04] Sam: who has ACME-1052?", "slack"))
    second = await a.slack_thread("C1", "200.1", "and now?")
    await (await a.start(second, "[2026-10-21 09:00] Sam: and now?", "slack"))
    other = await a.slack_thread("C2", "300.1", "anything?")
    await (await a.start(other, "[2026-10-21 09:05] Ada: anything?", "slack"))
    web = await a.create_thread("status?", "web")
    await (await a.start(web, "status?", "web"))

    prompts = [c["prompt"] for c in engine.runner.assistant_calls]
    assert "<memory>" not in prompts[0]
    assert "who has ACME-1052?" in prompts[1] and "ACME-1052 is with Dana" in prompts[1]
    assert "who has ACME-1052" not in prompts[2] and "who has ACME-1052" not in prompts[3]
    memory = await a.memory("C1")
    assert memory.count("\n- ") == 2 and "and now?" in memory and "Still Ready for Dev." in memory
    assert await a.memory("dashboard") and "Fine." in await a.memory("dashboard")
