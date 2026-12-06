"""Conversations: every agent step and every human message of a job is a
`messages` row, streamed live (SSE `message`); platform messages (dashboard /
CLI) and the agent's answers to them never reach Jira; ask mode resumes a
job's build session read-only."""

import asyncio
import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_api import FakeEngine as _StoreEngine
from test_steering import SESSION, SteerableFakeRunner

from archbot import redact
from archbot.agent_process import RunHandle
from archbot.agent_runner import AgentRunner
from archbot.agent_stream import MESSAGE_CAP, AnswerSink, stream_messages
from archbot.config import Settings
from archbot.engine import AskRefused
from archbot.event_bus import bus
from archbot.eventstore import EventStore
from archbot.git_ops import run_git
from archbot.models import AgentResult, Job, Phase, TriggerEvent, TriggerKind
from archbot.projects import Projects
from archbot.prompts import build_steer_prompt
from archbot.server import create_app
from archbot.simulation import build_engine


def _assistant(*blocks):
    return {"type": "assistant", "message": {"content": list(blocks)}}


def _tool_result(content, is_error=False):
    return {"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": "t1", "content": content, "is_error": is_error}]}}


# ---------------- stream-json -> messages ----------------

def test_assistant_blocks_become_agent_messages():
    msgs = stream_messages(_assistant(
        {"type": "thinking", "thinking": "where is the flag?"},
        {"type": "text", "text": "Reading the config."},
        {"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "app/config.py", "limit": 40}},
    ))
    assert [(m["role"], m["kind"], m["text"]) for m in msgs] == [
        ("agent", "thinking", "where is the flag?"),
        ("agent", "text", "Reading the config."),
        ("agent", "tool_use", "Read app/config.py"),
    ]
    assert msgs[2]["data"] == {"tool": "Read", "tool_use_id": "t1",
                               "input": {"file_path": "app/config.py", "limit": 40}}
    assert all("truncated" not in m["data"] for m in msgs)


def test_tool_results_become_tool_messages():
    [plain] = stream_messages(_tool_result("1 passed"))
    assert (plain["role"], plain["kind"], plain["text"]) == ("tool", "tool_result", "1 passed")
    assert plain["data"] == {"tool_use_id": "t1", "is_error": False}
    [blocks] = stream_messages(_tool_result(
        [{"type": "text", "text": "line 1"}, {"type": "image", "source": {}}], is_error=True))
    assert blocks["text"] == "line 1\n[image]" and blocks["data"]["is_error"] is True


def test_long_texts_and_inputs_are_cut_and_flagged():
    [result] = stream_messages(_tool_result("x" * (MESSAGE_CAP + 10)))
    assert len(result["text"]) == MESSAGE_CAP and result["data"]["truncated"] is True
    [call] = stream_messages(_assistant({"type": "tool_use", "id": "t2", "name": "Write", "input": {
        "file_path": "big.txt", "content": "y" * 5000, "edits": [{"old": "a" * 2000}]}}))
    inp = call["data"]["input"]
    assert inp["file_path"] == "big.txt" and len(inp["content"]) == 1000
    assert inp["edits"].startswith('[{"old": "aaa') and len(inp["edits"]) == 1000
    assert call["data"]["truncated"] is True and call["text"] == "Write big.txt"


@pytest.mark.parametrize("event", [
    {"type": "system", "subtype": "init", "model": "m"},
    {"type": "result", "subtype": "success", "result": "done"},
    {"type": "rate_limit_event", "rate_limit_info": {}},
    {"type": "user", "message": {"content": "the prompt as a string"}},
    _assistant({"type": "text", "text": ""}, {"type": "redacted_thinking", "data": "…"}),
])
def test_other_events_are_no_messages(event):
    assert stream_messages(event) == []


def _stream_cmd(*events) -> list[str]:
    """A fake `claude`: prints the stream-json lines, then a result."""
    lines = [json.dumps(e) for e in events] + [json.dumps(
        {"type": "result", "subtype": "success", "is_error": False, "result": "done", "session_id": "s1"})]
    code = "\n".join(f"print({line!r})" for line in lines)
    return [sys.executable, "-c", code, "--effort", "low", "--tools", "Read", "--session-id", "s1"]


_EVENTS = (_assistant({"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "pytest -q"}}),
           _tool_result("3 passed"), _assistant({"type": "text", "text": "All green."}))


def _collecting_handle():
    got: list[dict] = []
    handle = RunHandle()

    async def sink(msg):
        got.append(msg)
    handle.on_message = sink
    return handle, got


def test_exec_streams_messages_to_the_handle_on_the_host():
    r = AgentRunner(Settings())
    handle, got = _collecting_handle()
    res = asyncio.run(r._exec(_stream_cmd(*_EVENTS), cwd=None, container_name=None, prompt="",
                              handle=handle))
    assert res.ok and res.text == "done"
    assert [(m["role"], m["kind"], m["text"]) for m in got] == [
        ("agent", "tool_use", "Bash pytest -q"), ("tool", "tool_result", "3 passed"),
        ("agent", "text", "All green.")]


def test_container_runs_stream_messages_the_same_way(monkeypatch, tmp_path):
    # The container backend wraps the CLI in `docker run`; the stream it
    # prints is parsed by the same `_exec`, so the conversation is identical.
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "tok-container-0001")
    r = AgentRunner(Settings(run_agent_in_container=True))
    wrapped = {}

    def fake_wrap(cmd, host_workdir, name, agent_home=None, extra_mounts=None, account="a1", **_):
        wrapped["name"] = name
        return _stream_cmd(*_EVENTS)
    monkeypatch.setattr(r, "_container_wrap", fake_wrap)
    handle, got = _collecting_handle()
    res = asyncio.run(r._run(["claude", "--effort", "low", "--tools", "Read"], str(tmp_path), "q",
                             handle=handle))
    assert res.ok and wrapped["name"].startswith("archbot-")
    assert [m["kind"] for m in got] == ["tool_use", "tool_result", "text"]


def test_a_failing_sink_never_breaks_the_run():
    r = AgentRunner(Settings())
    handle = RunHandle()

    async def broken(msg):
        raise RuntimeError("db down")
    handle.on_message = broken
    res = asyncio.run(r._exec(_stream_cmd(*_EVENTS), cwd=None, container_name=None, prompt="",
                              handle=handle))
    assert res.ok


def test_the_answer_sink_records_the_final_text_once():
    # A run whose final text becomes its answer: every step in order, the
    # texts held until the next message, the last one dropped when the
    # answer repeats it (whole, or the start a cut message keeps).
    def run(answer, final="All green."):
        got = []

        async def sink(msg):
            got.append((msg["kind"], msg["text"]))

        async def go():
            steps = AnswerSink(sink)
            handle = RunHandle()
            handle.on_message = steps
            for ev in (_assistant({"type": "text", "text": "Reading the config."},
                                  {"type": "tool_use", "id": "t1", "name": "Read", "input": {}}),
                       _tool_result("x = 1"), _assistant({"type": "text", "text": final})):
                await handle.emit(ev)
            await steps.finish(answer)
        asyncio.run(go())
        return got

    steps = [("text", "Reading the config."), ("tool_use", "Read"), ("tool_result", "x = 1")]
    assert run("All green.") == steps                                   # the answer has it
    long = "y" * (MESSAGE_CAP + 50)
    assert run(long, final=long) == steps                               # cut to MESSAGE_CAP: still it
    assert run(None) == [*steps, ("text", "All green.")]                # no answer: the text stays
    assert run("Something else.") == [*steps, ("text", "All green.")]


def test_ask_command_resumes_the_session_read_only(monkeypatch):
    r = AgentRunner(Settings())
    seen = {}

    async def fake_run(cmd, workdir, prompt, agent_home=None, on_step=None, handle=None, **kw):
        seen.update(cmd=cmd, prompt=prompt)
        from archbot.models import AgentResult
        return AgentResult(ok=True, text="because")

    monkeypatch.setattr(r, "_run", fake_run)
    from archbot.models import IssueContext
    asyncio.run(r.ask(IssueContext(id="i", identifier="K-1", title="t"), "why?", "/wd", "sess-9"))
    cmd = seen["cmd"]
    assert cmd[cmd.index("--resume") + 1] == "sess-9"
    assert cmd[cmd.index("--tools") + 1] == "Read,Glob,Grep" and "--allowedTools" not in cmd
    assert cmd[cmd.index("--permission-mode") + 1] == "dontAsk"
    assert cmd[cmd.index("--max-turns") + 1] == "20"
    assert "<comment>\nwhy?\n</comment>" in seen["prompt"]


# ---------------- persistence, SSE, secrets ----------------

async def test_runs_are_recorded_and_streamed_with_their_run_id(tmp_path):
    engine, state = await build_engine(tmp_path)
    q = bus.subscribe()
    try:
        await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id))
    finally:
        bus.unsubscribe(q)
    job = (await engine.store.get_for_issue(state["issue"].id))[0]
    msgs = await engine.events.messages(job.id)
    plan = [m for m in msgs if m["data"].get("phase") == "planning"]
    assert [(m["role"], m["kind"]) for m in plan] == [
        ("agent", "thinking"), ("agent", "tool_use"), ("tool", "tool_result"), ("agent", "text")]
    assert [m["seq"] for m in plan] == [0, 1, 2, 3]
    assert {m["data"]["agent"] for m in plan} == {"planner"}
    assert {m["data"]["agent"] for m in msgs if m["data"].get("phase") == "implementing"} == {"implementer"}
    # The run's id links its messages to its `runs` row.
    runs = {r["run_id"]: r["phase"] for r in await engine.events.runs(job_id=job.id)}
    assert all(runs[m["run_id"]] == m["data"]["phase"] for m in msgs if m["run_id"])
    assert len({m["run_id"] for m in plan}) == 1
    # The progress lines are status messages of no run, never tracker comments.
    status = [m for m in msgs if not m["run_id"]]
    assert [(m["role"], m["kind"]) for m in status] == [("system", "status")] * 2
    assert status[0]["text"] == "Preparing the plan…"
    assert status[1]["text"].startswith("Implementing the plan (`test` → `arch-bot/")
    assert not any("Preparing" in c or "Implementing" in c for c in state["comments"])
    live = []
    while not q.empty():
        ev = q.get_nowait()
        if ev["type"] == "message":
            live.append(ev)
    assert [ev["message"] for ev in live] == msgs
    assert all(ev["job"] == job.id and ev["issue"] == job.issue_id for ev in live)


async def test_credentials_never_get_stored(tmp_path, monkeypatch):
    engine, _ = await build_engine(tmp_path)
    token = "sk-ant-oat01-" + "Q" * 30
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", token)
    monkeypatch.setenv("GITHUB_APP_PRIVATE_KEY", "-----BEGIN KEY-----\nabcdefgh\n-----END KEY-----")
    monkeypatch.setenv("PROJECT_KEYS", "PROJ,OTHER")                 # not a credential
    job = Job(id="i:demo", issue_id="i", issue_identifier="K-1", title="t", phase=Phase.IMPLEMENTING)
    sink = engine._message_sink(job, "implementing", "implementer", "run-1")
    await sink({"role": "tool", "kind": "tool_result", "text": f"CLAUDE_CODE_OAUTH_TOKEN={token}",
                "data": {"input": {"command": f"echo {token}"}}})
    await sink({"role": "agent", "kind": "text", "text": "key: -----BEGIN KEY-----\nabcdefgh\n-----END KEY----- PROJ,OTHER",
                "data": {}})
    stored = json.dumps(await engine.events.messages(job.id))
    assert token not in stored and "abcdefgh" not in stored
    assert "[secret masked]" in stored and "PROJ,OTHER" in stored


def test_scrub_env_also_catches_json_escaped_values(monkeypatch):
    monkeypatch.setenv("SLACK_BOT_TOKEN", 'xoxb-"quoted"\\value')
    escaped = json.dumps({"t": 'xoxb-"quoted"\\value'})
    assert "quoted" not in redact.scrub_env(escaped)
    assert redact.scrub_env("short") == "short"


async def test_intelligence_loop_runs_are_recorded(tmp_path):
    # A loop's job page shows what its agent did (the dashboard lists it).
    engine, _ = await build_engine(tmp_path)
    loop_job = Job(id="insight:scan", issue_id="insight:scan", issue_identifier="scan", title="t",
                   phase=Phase.PLANNING)
    await engine._message_sink(loop_job, "scan", "scanner", "r")(
        {"role": "agent", "kind": "text", "text": "2 findings", "data": {}})
    (msg,) = await engine.events.messages(loop_job.id)
    assert (msg["text"], msg["data"]["phase"]) == ("2 findings", "scan")


# ---------------- origins: dashboard / CLI vs Jira ----------------

async def _live_plan(tmp_path):
    engine, state = await build_engine(tmp_path)
    engine.settings.require_approval = True
    runner = SteerableFakeRunner()
    engine.runner = runner
    task = asyncio.create_task(engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED,
                                                          issue_id=state["issue"].id)))
    await runner.wait_for(0)                     # the plan run is live
    job = (await engine.store.get_for_issue(state["issue"].id))[0]
    return engine, state, runner, task, job


@pytest.mark.parametrize("origin", ["dashboard", "cli"])
async def test_platform_message_steers_and_the_reply_stays_off_jira(tmp_path, origin):
    engine, state, runner, task, job = await _live_plan(tmp_path)
    assert engine.steerable(job.id)
    posted = len(state["comments"])
    await engine.handle(engine.ui_message_event(job, "keep the flag off by default", origin=origin))
    await runner.release(1)                      # the steering run completes
    await asyncio.wait_for(task, timeout=10)

    assert runner.steer_calls == [(Phase.PLANNING, ["keep the flag off by default"], SESSION)]
    assert runner.steer_origins == [origin]           # the prompt says where the answer goes
    new = state["comments"][posted:]
    assert not any("Got your comment" in c or "Message from the" in c for c in new)
    msgs = await engine.events.messages(job.id)
    human = [m for m in msgs if m["role"] == "human"]
    assert [(m["kind"], m["text"], m["data"]["origin"]) for m in human] == [
        ("steer", "keep the flag off by default", origin)]
    [reply] = [m for m in msgs if m["kind"] == "reply"]
    assert reply["text"] == "Got your comment, taking it into account."
    assert reply["data"] == {"phase": "steer", "origin": origin}
    steer_run = [r for r in await engine.events.runs(job_id=job.id) if r["phase"] == "steer"]
    assert reply["run_id"] == steer_run[0]["run_id"]
    # The streamed final text held the reply: the reply once, the rest as the step.
    assert [(m["kind"], m["text"]) for m in msgs if m["run_id"] == reply["run_id"]] == [
        ("reply", "Got your comment, taking it into account."), ("text", "steered result")]
    assert not any("<reply>" in m["text"] for m in msgs)


async def test_jira_comment_steers_and_the_reply_is_posted(tmp_path):
    engine, state, runner, task, job = await _live_plan(tmp_path)
    await engine.handle(TriggerEvent(kind=TriggerKind.COMMENT_MENTION, issue_id=job.issue_id,
                                     comment_id="c1", comment_body="also log it", mentioned=False))
    await runner.release(1)
    await asyncio.wait_for(task, timeout=10)
    # Delivered as it streamed; the result's copy is only stripped: posted once.
    assert state["comments"].count("Got your comment, taking it into account.") == 1
    assert runner.steer_origins == ["jira"]
    msgs = await engine.events.messages(job.id)
    assert [(m["kind"], m["data"]["origin"]) for m in msgs if m["role"] == "human"] == [("steer", "jira")]
    assert [m["data"]["origin"] for m in msgs if m["kind"] == "reply"] == ["jira"]


async def test_one_steering_run_per_origin(tmp_path):
    # Comments of both origins queued for one interruption: the Jira ones
    # are answered on the issue, the dashboard one in the conversation only.
    engine, state, runner, task, job = await _live_plan(tmp_path)
    engine._steer[job.id] = [("a", "jira"), ("b", "dashboard"), ("c", "jira")]
    await engine._running[job.id].interrupt()
    await runner.release(1)
    await runner.release(2)
    await asyncio.wait_for(task, timeout=10)
    assert [c for _, c, _ in runner.steer_calls] == [["a", "c"], ["b"]]
    assert state["comments"].count("Got your comment, taking it into account.") == 1
    replies = [m["data"]["origin"] for m in await engine.events.messages(job.id) if m["kind"] == "reply"]
    assert replies == ["jira", "dashboard"]


REPLY = "Got your comment, taking it into account."


def _comment_event(engine, job, origin: str) -> TriggerEvent:
    """A comment of `origin` while the job's run is live."""
    if origin == "jira":
        return TriggerEvent(kind=TriggerKind.COMMENT_MENTION, issue_id=job.issue_id,
                            comment_id="c1", comment_body="also log it", mentioned=False)
    return engine.ui_message_event(job, "also log it", origin=origin)


@pytest.mark.parametrize("origin", ["jira", "dashboard", "cli"])
async def test_a_reply_written_first_is_delivered_as_it_streams(tmp_path, origin):
    # As the steer prompt asks: the <reply> first, then more work, then a
    # final text (the CLI's result) without it — recorded and, for Jira,
    # posted once, the moment it streams, before the work goes on.
    engine, state, runner, task, job = await _live_plan(tmp_path)
    runner.steer_stream = [
        _assistant({"type": "text", "text": f"<reply>{REPLY}</reply>\nLooking again."}),
        _assistant({"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "a.py"}}),
        _tool_result("x = 1"),
        _assistant({"type": "text", "text": "steered result"})]
    runner.steer_text = "steered result"
    posted = len(state["comments"])
    await engine.handle(_comment_event(engine, job, origin))
    await runner.release(1)
    await asyncio.wait_for(task, timeout=10)

    assert state["comments"][posted:].count(REPLY) == (1 if origin == "jira" else 0)
    msgs = await engine.events.messages(job.id)
    [reply] = [m for m in msgs if m["kind"] == "reply"]
    assert (reply["text"], reply["data"]) == (REPLY, {"phase": "steer", "origin": origin})
    assert [(m["kind"], m["text"]) for m in msgs if m["run_id"] == reply["run_id"]] == [
        ("reply", REPLY), ("text", "Looking again."), ("tool_use", "Read a.py"),
        ("tool_result", "x = 1"), ("text", "steered result")]
    assert not any("<reply>" in m["text"] for m in msgs)
    assert (await engine.store.get(job.id)).plan_text == "steered result"


async def test_a_reply_only_in_the_result_is_delivered_once(tmp_path):
    # Nothing streamed held the block (e.g. a step cut before it closed):
    # the result's <reply> is delivered after the run, and stripped.
    engine, state, runner, task, job = await _live_plan(tmp_path)
    runner.steer_stream = []
    posted = len(state["comments"])
    await engine.handle(_comment_event(engine, job, "jira"))
    await runner.release(1)
    await asyncio.wait_for(task, timeout=10)
    assert state["comments"][posted:].count(REPLY) == 1
    assert [m["text"] for m in await engine.events.messages(job.id) if m["kind"] == "reply"] == [REPLY]
    assert (await engine.store.get(job.id)).plan_text == "steered result"


async def test_platform_message_answer_without_a_run_stays_off_jira(tmp_path):
    # Not running, no gate, no PR: the read-only reply answers in the
    # conversation; the same question as a Jira comment is answered there.
    engine, state = await build_engine(tmp_path, make_change=False)
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id))
    job = (await engine.store.get_for_issue(state["issue"].id))[0]
    assert job.phase.value == "done" and not job.pr_url
    posted = len(state["comments"])
    await engine.handle(engine.ui_message_event(job, "why was nothing changed?"))
    assert state["comments"][posted:] == []
    msgs = await engine.events.messages(job.id)
    reply = msgs[-1]
    assert (reply["kind"], reply["data"]) == ("reply", {"phase": "reply", "origin": "dashboard"})
    assert reply["text"] == "Re: 'why was nothing changed?' — looks fine."
    # The streamed final text is the reply: recorded once, not also as a step.
    assert [m["text"] for m in msgs].count(reply["text"]) == 1
    assert [m["kind"] for m in msgs if m["run_id"] == reply["run_id"]] == ["reply"]

    await engine.handle(TriggerEvent(kind=TriggerKind.COMMENT_MENTION, issue_id=job.issue_id,
                                     comment_id="c2", comment_body="and the docs?", mentioned=False))
    assert state["comments"][posted:] == ["Re: 'and the docs?' — looks fine."]
    assert (await engine.events.messages(job.id))[-1]["data"]["origin"] == "jira"


async def test_platform_feedback_at_the_gate_is_a_decision_on_jira(tmp_path):
    engine, state = await build_engine(tmp_path)
    engine.settings.require_approval = True
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id))
    job = (await engine.store.get_for_issue(state["issue"].id))[0]
    engine.runner.replan_outputs = ["<plan>\n1. Flag first.\n</plan>"]
    await engine.handle(engine.ui_message_event(job, "add a flag first", origin="cli"))
    assert "💬 Message from the CLI:\n\nadd a flag first" in state["comments"]
    assert any("Updated plan" in c for c in state["comments"])
    human = [m for m in await engine.events.messages(job.id) if m["role"] == "human"]
    assert [(m["kind"], m["data"]["origin"]) for m in human] == [("text", "cli")]


# ---------------- ask mode ----------------

async def _at_gate(tmp_path):
    engine, state = await build_engine(tmp_path)
    engine.settings.require_approval = True
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id))
    job = (await engine.store.get_for_issue(state["issue"].id))[0]
    assert job.phase.value == "awaiting_approval" and job.agent_session_id
    return engine, state, job


async def test_ask_answers_in_the_conversation_without_changing_anything(tmp_path):
    engine, state, job = await _at_gate(tmp_path)
    posted, updated = len(state["comments"]), job.plan_text
    asked, task = await engine.ui_ask(job, "cli", "why a file and not a setting?")
    await asyncio.wait_for(task, timeout=10)

    after = await engine.store.get(job.id)
    assert after.phase.value == "awaiting_approval" and after.plan_text == updated
    assert state["comments"][posted:] == []                      # nothing on the issue
    [call] = engine.runner.ask_calls
    assert call["session"] == job.agent_session_id and call["agent_home"] is None
    assert call["workdir"] == engine.sandbox.worktree(engine.registry.get(job.repo_key), job.branch)
    msgs = [m for m in await engine.events.messages(job.id) if m["data"].get("phase") == "ask"
            or m["kind"] == "ask"]
    assert [(m["role"], m["kind"]) for m in msgs] == [          # the answer once, not as a step too
        ("human", "ask"), ("agent", "tool_use"), ("tool", "tool_result"), ("agent", "answer")]
    assert msgs[0]["data"] == {"origin": "cli"} and msgs[0]["id"] == asked
    assert msgs[-1]["data"]["ask"] == asked                     # the answer names its question
    [run] = [r for r in await engine.events.runs(job_id=job.id) if r["phase"] == "ask"]
    assert run["run_id"] == msgs[-1]["run_id"] and after.usage_by_phase["ask"].runs == 1


async def test_ask_refused_without_a_resumable_session(tmp_path):
    engine, _state, job = await _at_gate(tmp_path)
    with pytest.raises(AskRefused, match="no agent session"):
        await engine.ui_ask(job.model_copy(update={"agent_session_id": None}), "dashboard", "q")
    with pytest.raises(AskRefused, match="no branch to read"):
        await engine.ui_ask(job.model_copy(update={"branch": None}), "dashboard", "q")
    # Container backend: the per-job agent home must still hold the session.
    engine.settings.run_agent_in_container = True
    with pytest.raises(AskRefused, match="session files are gone"):
        await engine.ui_ask(job, "dashboard", "q")
    home = Path(engine.settings.agent_home_root) / job.id.replace(":", "_")
    (home / "projects" / "-workspace").mkdir(parents=True)
    (home / "projects" / "-workspace" / f"{job.agent_session_id}.jsonl").write_text("{}\n")
    assert engine._ask_target(job)[1] == str(home)
    engine.settings.run_agent_in_container = False
    await engine.store.set_setting("paused", True)
    with pytest.raises(AskRefused, match="(?i)paus"):
        await engine.ui_ask(job, "dashboard", "q")
    assert not [m for m in await engine.events.messages(job.id) if m["kind"] == "ask"]


async def _git(cwd, *args) -> str:
    return (await run_git(list(args), cwd=str(cwd)))[1]


async def test_ask_after_the_pr_rebuilds_the_pushed_branch_read_only(tmp_path):
    # Implement removed the worktree after the PR: the ask gets a DETACHED
    # checkout of the pushed branch at the job's worktree path (the session's
    # project dir), no branch is created or moved, nothing is pushed, and
    # the checkout is removed again.
    engine, state = await build_engine(tmp_path)          # straight through to the PR
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id))
    job = (await engine.store.get_for_issue(state["issue"].id))[0]
    repo = engine.registry.get(job.repo_key)
    assert job.pr_url and engine.sandbox.worktree(repo, job.branch) is None
    origin = tmp_path / "origin.git"
    tip, branches = await _git(origin, "rev-parse", job.branch), await _git(repo.local_path, "branch")
    posted, seen, real = len(state["comments"]), {}, engine.runner.ask

    async def ask(issue, question, workdir, session_id, agent_home=None, handle=None):
        seen.update(head=await _git(workdir, "rev-parse", "--abbrev-ref", "HEAD"),
                    sha=await _git(workdir, "rev-parse", "HEAD"),
                    path=engine.sandbox.worktree(repo, job.branch) == workdir,
                    feature=(Path(workdir) / "feature.txt").read_text())
        return await real(issue, question, workdir, session_id, agent_home=agent_home, handle=handle)
    engine.runner.ask = ask

    asked, task = await engine.ui_ask(job, "cli", "which file did you add?")
    await asyncio.wait_for(task, timeout=10)
    assert seen == {"head": "HEAD", "sha": tip, "path": True, "feature": "implemented DEMO-42\n"}
    assert engine.runner.ask_calls[0]["session"] == job.agent_session_id
    assert engine.sandbox.worktree(repo, job.branch) is None          # removed again
    assert await _git(origin, "rev-parse", job.branch) == tip          # nothing pushed
    assert await _git(repo.local_path, "branch") == branches           # no branch made or moved
    last = (await engine.events.messages(job.id))[-1]
    assert (last["kind"], last["data"]["ask"]) == ("answer", asked)
    assert state["comments"][posted:] == []
    assert (await engine.store.get(job.id)).phase == job.phase


async def test_ask_on_a_branch_never_pushed_says_why(tmp_path):
    engine, state = await build_engine(tmp_path, make_change=False)   # done, nothing pushed
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id))
    job = (await engine.store.get_for_issue(state["issue"].id))[0]
    assert job.phase.value == "done" and not job.pr_url and job.branch
    asked, task = await engine.ui_ask(job, "dashboard", "why was nothing changed?")
    await asyncio.wait_for(task, timeout=10)
    last = (await engine.events.messages(job.id))[-1]
    assert (last["role"], last["kind"], last["data"]["ask"]) == ("system", "status", asked)
    assert last["text"].startswith(f"No answer: the job's worktree is gone and branch {job.branch} "
                                   "could not be checked out from the remote (was it pushed?)")
    assert not getattr(engine.runner, "ask_calls", [])


def test_steer_prompt_says_where_the_answer_goes():
    jira = build_steer_prompt(["c"], "English", "jira")
    assert "comment(s) on the issue" in jira and "posted as a comment on the issue" in jira
    for origin in ("dashboard", "cli"):
        platform = build_steer_prompt(["c"], "English", origin)
        assert "posted as a comment" not in platform
        assert "in the platform (not on the issue)" in platform
        assert "shown in the job's conversation, not on the issue" in platform


async def test_live_steps_and_runs_never_carry_credentials(tmp_path, monkeypatch):
    engine, _ = await build_engine(tmp_path)
    token = "sk-ant-oat01-" + "R" * 30
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", token)
    job = Job(id="i:demo", issue_id="i", issue_identifier="K-1", title="t", phase=Phase.IMPLEMENTING,
              context_manifest={"role": "implementer", "note": f"saw {token}"})
    q = bus.subscribe()
    try:
        engine._step_cb("i", job, "implementing")({"kind": "tool", "tool": "Bash", "text": f"echo {token}"})
        live = q.get_nowait()
    finally:
        bus.unsubscribe(q)
    assert job.steps[-1] == {"kind": "tool", "tool": "Bash", "text": "echo [secret masked]",
                             "phase": "implementing"}
    assert live["step"] == job.steps[-1]
    await engine._account(job, "implementing", AgentResult(
        ok=False, error=f"auth failed for {token}", system_prompt=f"sys {token}",
        prompt=f"do {token}", text=f"printed {token}", tools="Read"))
    [run] = await engine.events.runs(job_id=job.id)
    assert token not in json.dumps(run)
    assert (run["output"], run["prompt"], run["tools"]) == ("printed [secret masked]",
                                                            "do [secret masked]", "Read")
    assert json.loads(run["context"]) == {"role": "implementer", "note": "saw [secret masked]"}


async def test_a_failed_ask_says_so_in_the_conversation(tmp_path):
    engine, _state, job = await _at_gate(tmp_path)
    engine.runner.fail = True
    asked, task = await engine.ui_ask(job, "dashboard", "q")
    await asyncio.wait_for(task, timeout=10)
    last = (await engine.events.messages(job.id))[-1]
    assert (last["role"], last["kind"], last["text"]) == ("system", "status", "No answer: stub failure")
    assert last["data"] == {"phase": "ask", "ask": asked}


# ---------------- API ----------------

class _ApiEngine(_StoreEngine):
    """Records what the conversation endpoints ask of the engine."""

    def __init__(self, store, registry, path, live=False, refuse=None):
        super().__init__(store, registry)
        self.live, self.refuse, self.calls = live, refuse, []
        self.events = EventStore(path)

    def steerable(self, job_id):
        return self.live

    def issue_busy(self, issue_id):
        return False

    async def ui_announce(self, job, actor, approve):
        self.calls.append(("announce", actor, approve))

    def ui_message_event(self, job, message, approve=False, origin="dashboard", after_step=False):
        self.calls.append(("message", message, origin))
        return TriggerEvent(kind=TriggerKind.COMMENT_MENTION, issue_id=job.issue_id,
                            comment_body=message, origin=origin)

    async def ui_ask(self, job, origin, question):
        if self.refuse:
            raise AskRefused(self.refuse)
        self.calls.append(("ask", question, origin))
        return 7, None


def _api(tmp_path, **kw):
    from archbot.repos import RepoRegistry
    from archbot.store import JobStore

    settings = Settings(repo_clones_root=str(tmp_path), db_path=str(tmp_path / "s.db"))
    store = JobStore(settings.db_path)
    asyncio.run(store.save(Job(id="i1:demo", issue_id="i1", issue_identifier="K-1", title="t",
                               phase=Phase.DONE)))
    engine = _ApiEngine(store, RepoRegistry([]), settings.db_path, **kw)
    engine.projects = Projects.open(settings)
    return engine, TestClient(create_app(settings, engine=engine))


def test_ask_endpoint_asks_a_job_that_is_not_running(tmp_path):
    engine, client = _api(tmp_path)
    with client as c:
        r = c.post("/api/jobs/i1:demo/ask", json={"text": "why?"}, headers={"X-Archbot-Client": "cli"})
    assert r.status_code == 200 and r.json() == {"queued": True, "mode": "ask", "message_id": 7}
    assert engine.calls == [("ask", "why?", "cli")]


def test_ask_endpoint_steers_a_running_job(tmp_path):
    engine, client = _api(tmp_path, live=True)
    with client as c:
        r = c.post("/api/jobs/i1:demo/ask", json={"text": "stop and explain"})
    assert r.json() == {"queued": True, "mode": "steer"}
    assert engine.calls == [("announce", "dashboard", False), ("message", "stop and explain", "dashboard")]


def test_ask_endpoint_409_with_the_reason(tmp_path):
    _, client = _api(tmp_path, refuse="the job's worktree is gone")
    with client as c:
        r = c.post("/api/jobs/i1:demo/ask", json={"text": "why?"})
        assert c.post("/api/jobs/i1:demo/ask", json={"text": ""}).status_code == 422
    assert r.status_code == 409 and r.json()["detail"] == "the job's worktree is gone"


def test_message_endpoint_carries_the_client_surface_as_origin(tmp_path):
    engine, client = _api(tmp_path)
    with client as c:
        c.post("/api/jobs/i1:demo/message", json={"message": "hi"}, headers={"X-Archbot-Client": "cli"})
        c.post("/api/jobs/i1:demo/message", json={"message": "hello"})
    assert [x for x in engine.calls if x[0] == "message"] == [
        ("message", "hi", "cli"), ("message", "hello", "dashboard")]


def test_messages_endpoint_pages_in_order(tmp_path):
    engine, client = _api(tmp_path)

    async def seed():
        for i in range(5):
            await engine.events.record_message("i1:demo", "agent", "text", f"m{i}", run_id="r", seq=i,
                                               data={"phase": "planning"})
        await engine.events.record_message("other", "agent", "text", "elsewhere")
    asyncio.run(seed())
    with client as c:
        first = c.get("/api/jobs/i1:demo/messages", params={"limit": 2}).json()
        rest = c.get("/api/jobs/i1:demo/messages", params={"after": first[-1]["id"]}).json()
        by_issue = c.get("/api/jobs/i1/messages").json()            # issue-id fallback
        assert c.get("/api/jobs/i1:demo/messages", params={"limit": 0}).status_code == 422
    assert [m["text"] for m in first] == ["m0", "m1"]
    assert [m["text"] for m in rest] == ["m2", "m3", "m4"]
    assert len(by_issue) == 5
    assert set(first[0]) == {"id", "ts", "job_id", "thread_id", "run_id", "seq", "role", "kind",
                             "text", "data"}
    assert first[0]["data"] == {"phase": "planning"} and first[0]["thread_id"] is None
