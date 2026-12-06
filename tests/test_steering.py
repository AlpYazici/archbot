"""Mid-run steering: a user comment interrupts the live agent run, the same
session is resumed with the comment, a short answer is posted, and the phase
continues to completion."""

import asyncio
import uuid
from pathlib import Path

from archbot import agent_process
from archbot.agent_process import RunHandle
from archbot.agent_runner import AgentRunner
from archbot.config import Settings
from archbot.models import AgentResult, IssueContext, Phase, TriggerEvent, TriggerKind
from archbot.simulation import _stream, build_engine

SESSION = "sess-steer-1"


class SteerableFakeRunner:
    """Agent stand-in whose runs stay 'live' until the test releases them.
    Honors handle.interrupt() the way a killed subprocess would: the run ends
    with error == "steered" and the pre-known session id."""

    def __init__(self):
        self.gates: list[asyncio.Event] = []   # one per run, in start order
        self.steer_calls: list[tuple] = []     # (phase, comments, session_id)
        self.steer_origins: list[str] = []     # where each steer's answer goes
        # A steering run's final text (its result) and the stream-json events
        # it emits (None: just that final text, as a live run streams it).
        self.steer_text = "<reply>Got your comment, taking it into account.</reply>\nsteered result"
        self.steer_stream: list[dict] | None = None

    async def _live(self, handle) -> bool:
        """Block until released or interrupted; True == the run was steered."""
        gate = asyncio.Event()
        self.gates.append(gate)
        while not gate.is_set():
            if handle is not None and handle.steered:
                return True
            await asyncio.sleep(0.001)
        return False

    async def wait_for(self, index: int) -> None:
        while len(self.gates) <= index:
            await asyncio.sleep(0.001)

    async def release(self, index: int) -> None:
        await self.wait_for(index)
        self.gates[index].set()

    async def plan(self, issue, workdir, session_id=None, agent_home=None, on_step=None, handle=None, effort_override=None, tools=None):
        if await self._live(handle):
            return AgentResult(ok=False, error="steered", session_id=SESSION)
        return AgentResult(ok=True, session_id=SESSION, text="original plan")

    async def implement(self, issue, plan_text, workdir, session_id=None, agent_home=None, on_step=None, handle=None, effort_override=None, model_override=None, tests=None):
        if await self._live(handle):
            return AgentResult(ok=False, error="steered", session_id=SESSION)
        (Path(workdir) / "feature.txt").write_text("done\n")
        return AgentResult(ok=True, session_id=SESSION, text="implemented")

    async def reply(self, issue, comment_body, workdir, session_id=None, agent_home=None, on_step=None, handle=None):
        return AgentResult(ok=True, session_id=SESSION, text=f"answer: {comment_body}")

    async def replan(self, issue, comment_body, workdir, session_id=None, agent_home=None, on_step=None, handle=None, effort_override=None):
        # Ungated (no _live): a question at the gate answers immediately and
        # never shifts the steer-gate indices.
        return AgentResult(ok=True, session_id=SESSION, text=f"answer: {comment_body}")

    async def review_diff(self, issue, plan_text, diff_text, workdir, agent_home=None, on_step=None, handle=None, effort_override=None, integrity=None, tools=None, model_override=None):
        # Ungated (no _live) so the review pass never shifts gate indices.
        return AgentResult(ok=True, session_id="sess-review", text="<verdict>OK</verdict>")

    async def steer(self, issue, phase, comments, workdir, session_id, agent_home=None, on_step=None, handle=None, origin="jira"):
        self.steer_calls.append((phase, list(comments), session_id))
        self.steer_origins.append(origin)
        if await self._live(handle):
            return AgentResult(ok=False, error="steered", session_id=SESSION)
        if phase == Phase.IMPLEMENTING:
            (Path(workdir) / "steered.txt").write_text("steered\n")
        if self.steer_stream is None:
            await _stream(handle, self.steer_text)
        for event in self.steer_stream or []:
            await handle.emit(event)
        return AgentResult(ok=True, session_id=SESSION, text=self.steer_text)


async def _engine(tmp_path, require_approval=True):
    engine, state = await build_engine(tmp_path)
    engine.settings.require_approval = require_approval
    runner = SteerableFakeRunner()
    engine.runner = runner
    return engine, state, runner


def _comment_event(issue_id, cid, body):
    return TriggerEvent(
        kind=TriggerKind.COMMENT_MENTION, issue_id=issue_id,
        comment_id=cid, comment_body=body, mentioned=False,
    )


async def test_comment_during_planning_steers(tmp_path):
    engine, state, runner = await _engine(tmp_path)
    issue_id = state["issue"].id
    task = asyncio.create_task(
        engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue_id))
    )
    await runner.wait_for(0)  # the plan run is live
    await engine.handle(_comment_event(issue_id, "c1", "also remember this"))
    await runner.release(1)   # let the steering run complete
    await asyncio.wait_for(task, timeout=10)

    job = (await engine.store.get_for_issue(issue_id))[0]
    assert job.phase.value == "awaiting_approval"
    assert job.plan_text == "steered result"          # post-steer plan, tag stripped
    assert job.agent_session_id == SESSION           # steered run kept the id
    assert runner.steer_calls == [(Phase.PLANNING, ["also remember this"], SESSION)]
    assert any(c == "Got your comment, taking it into account." for c in state["comments"])


async def test_comment_during_implementing_steers(tmp_path):
    engine, state, runner = await _engine(tmp_path, require_approval=False)
    issue_id = state["issue"].id
    task = asyncio.create_task(
        engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue_id))
    )
    await runner.release(0)   # plan completes un-steered
    await runner.wait_for(1)  # the implement run is live
    await engine.handle(_comment_event(issue_id, "c1", "also change that file"))
    await runner.release(2)   # steering run completes and writes steered.txt
    await asyncio.wait_for(task, timeout=10)

    job = (await engine.store.get_for_issue(issue_id))[0]
    assert job.phase.value == "done" and job.pr_url   # PR still opens after steering
    assert job.summary == "steered result"
    assert "steered.txt" in job.changed_files
    assert runner.steer_calls[0][0] == Phase.IMPLEMENTING
    assert any(c == "Got your comment, taking it into account." for c in state["comments"])


async def test_an_after_step_message_waits_for_the_run_instead_of_interrupting_it(tmp_path):
    # The dashboard's "after this step": the live implement run is not
    # killed; it finishes, then the message is answered on its session.
    engine, state, runner = await _engine(tmp_path, require_approval=False)
    issue_id = state["issue"].id
    task = asyncio.create_task(
        engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue_id)))
    await runner.release(0)                       # the plan
    await runner.wait_for(1)                      # the implement run is live
    job = (await engine.store.get_for_issue(issue_id))[0]
    await engine.handle(engine.ui_message_event(job, "also log it", after_step=True))
    await asyncio.sleep(0.05)
    assert not runner.steer_calls and len(runner.gates) == 2    # still the same live run
    await runner.release(1)                       # it finishes on its own
    await runner.release(2)                       # then the queued message is answered
    await asyncio.wait_for(task, timeout=10)
    assert runner.steer_calls[0][1] == ["also log it"]
    job = (await engine.store.get_for_issue(issue_id))[0]
    assert job.phase.value == "done" and job.pr_url


async def test_duplicate_steer_comment_deduped(tmp_path):
    # Same body twice in quick succession (the other channel's copy) -> one steer.
    engine, state, runner = await _engine(tmp_path)
    issue_id = state["issue"].id
    task = asyncio.create_task(
        engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue_id))
    )
    await runner.wait_for(0)
    await engine.handle(_comment_event(issue_id, "c1", "same comment"))
    await engine.handle(_comment_event(issue_id, "c2", "same comment"))
    await runner.release(1)
    await asyncio.wait_for(task, timeout=10)

    assert len(runner.steer_calls) == 1
    assert runner.steer_calls[0][1] == ["same comment"]


async def test_two_different_comments_both_delivered(tmp_path):
    # A second, different comment interrupts the steering run itself.
    engine, state, runner = await _engine(tmp_path)
    issue_id = state["issue"].id
    task = asyncio.create_task(
        engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue_id))
    )
    await runner.wait_for(0)
    await engine.handle(_comment_event(issue_id, "c1", "first comment"))
    await runner.wait_for(1)  # first steering run is live
    await engine.handle(_comment_event(issue_id, "c2", "second comment"))
    await runner.release(2)   # second steering run completes
    await asyncio.wait_for(task, timeout=10)

    delivered = [c for call in runner.steer_calls for c in call[1]]
    assert "first comment" in delivered and "second comment" in delivered
    job = (await engine.store.get_for_issue(issue_id))[0]
    assert job.phase.value == "awaiting_approval"


async def test_comment_with_no_live_run_takes_replan_path(tmp_path):
    # AWAITING_APPROVAL has no live run -> the gate re-plan path (a question
    # gets an answer, the plan stays), no steering.
    engine, state, runner = await _engine(tmp_path)
    issue_id = state["issue"].id
    task = asyncio.create_task(
        engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue_id))
    )
    await runner.release(0)
    await asyncio.wait_for(task, timeout=10)
    job = (await engine.store.get_for_issue(issue_id))[0]
    assert job.phase.value == "awaiting_approval"

    await engine.handle(_comment_event(issue_id, "c9", "is this plan risky?"))
    assert runner.steer_calls == []
    assert any("answer: is this plan risky?" in c for c in state["comments"])
    job = (await engine.store.get_for_issue(issue_id))[0]
    assert job.phase.value == "awaiting_approval"


async def test_a_run_that_fails_as_a_comment_lands_is_not_resumed(tmp_path):
    # The run is killed as stuck at the instant a comment is queued for it:
    # the failure stands. Resuming the stuck session with the comment would
    # turn it into an OK result; the queued comment is dropped with a status.
    engine, state, runner = await _engine(tmp_path, require_approval=False)
    issue_id = state["issue"].id
    orig = runner.implement

    async def implement(issue, plan_text, workdir, handle=None, **kw):
        result = await orig(issue, plan_text, workdir, handle=handle, **kw)
        if result.error == "steered":
            return AgentResult(ok=False, error="stuck: the same tool call failed 3 times in a row",
                               session_id=SESSION)
        return result
    runner.implement = implement
    task = asyncio.create_task(
        engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue_id))
    )
    await runner.release(0)   # plan completes un-steered
    await runner.wait_for(1)  # the implement run is live
    await engine.handle(_comment_event(issue_id, "c1", "try the other way"))
    await asyncio.wait_for(task, timeout=10)

    job = (await engine.store.get_for_issue(issue_id))[0]
    assert job.phase.value == "error" and "stuck: the same tool call" in job.error
    assert runner.steer_calls == [] and engine._steer == {}
    kinds = [(m["role"], m["kind"]) for m in await engine.events.messages(job.id)]
    assert ("human", "steer") in kinds and ("system", "status") in kinds


# ---------------- runner units ----------------

def _settings(**kw) -> Settings:
    base = {}
    base.update(kw)
    return Settings(**base)


def _issue() -> IssueContext:
    return IssueContext(id="i", identifier="ACME-1", title="t")


def test_build_command_presets_session_id_for_new_session():
    cmd = AgentRunner(_settings()).build_command("S", "Read", "low", "/wd", "dontAsk")
    sid = cmd[cmd.index("--session-id") + 1]
    uuid.UUID(sid)  # a valid, pre-generated session id
    assert "--resume" not in cmd
    assert AgentRunner._session_from_cmd(cmd) == sid


def test_build_command_resume_wins_over_session_id():
    cmd = AgentRunner(_settings()).build_command(
        "S", "Read", "low", "/wd", "dontAsk", resume_session="abc"
    )
    assert cmd[cmd.index("--resume") + 1] == "abc"
    assert "--session-id" not in cmd
    assert AgentRunner._session_from_cmd(cmd) == "abc"


def test_steer_plan_phase_stays_readonly(monkeypatch):
    # Safety invariant: a plan-phase steer must not gain write tools.
    r = AgentRunner(_settings())
    captured = {}

    async def fake_run(cmd, workdir, prompt=None, agent_home=None, on_step=None, handle=None,
                       require_container=False, role=None, tools_dir=None):
        captured["cmd"] = cmd
        captured["require_container"] = require_container
        return AgentResult(ok=True, text="x")

    monkeypatch.setattr(r, "_run", fake_run)
    asyncio.run(r.steer(_issue(), Phase.PLANNING, ["c"], "/wd", "sess"))
    cmd = captured["cmd"]
    assert "--allowedTools" not in cmd  # `--tools`: absent from the set, not just denied
    tools = cmd[cmd.index("--tools") + 1]
    assert "Edit" not in tools and "Write" not in tools and "Bash" not in tools
    assert cmd[cmd.index("--permission-mode") + 1] == "dontAsk"
    assert cmd[cmd.index("--resume") + 1] == "sess"
    assert captured["require_container"] is False


def test_steer_implement_phase_matches_implement_tools(monkeypatch):
    r = AgentRunner(_settings())
    captured = {}

    async def fake_run(cmd, workdir, prompt=None, agent_home=None, on_step=None, handle=None,
                       require_container=False, role=None, tools_dir=None):
        captured["cmd"] = cmd
        captured["require_container"] = require_container
        return AgentResult(ok=True, text="x")

    monkeypatch.setattr(r, "_run", fake_run)
    asyncio.run(r.steer(_issue(), Phase.IMPLEMENTING, ["c"], "/wd", "sess"))
    cmd = captured["cmd"]
    assert cmd[cmd.index("--allowedTools") + 1] == r.settings.agent_allowed_tools
    deny = cmd[cmd.index("--disallowedTools") + 1]
    assert "git" in deny and "gh" in deny
    assert cmd[cmd.index("--resume") + 1] == "sess"
    # Write-capable steer must go through the same container-only barrier.
    assert captured["require_container"] is True


async def test_interrupt_without_process_is_safe():
    h = RunHandle()
    await h.interrupt()
    await h.interrupt()  # idempotent, never raises
    assert h.steered


async def test_interrupt_sends_sigint_then_escalates(monkeypatch):
    # A process that ignores SIGINT (never exits on its own) gets force-killed
    # once the grace period's wait_for(..., timeout=10) gives up.
    import os
    import signal

    h = RunHandle()

    class FakeProc:
        pid = 999999991
        returncode = None

        async def wait(self):
            raise TimeoutError()  # stands in for "grace period elapsed"

    sent = []
    monkeypatch.setattr(os, "killpg", lambda pgid, sig: sent.append(sig))
    monkeypatch.setattr(os, "getpgid", lambda pid: pid)

    async def fake_kill_group(proc):
        sent.append("force-killed")

    monkeypatch.setattr(agent_process, "kill_group", fake_kill_group)
    h.proc = FakeProc()
    await h.interrupt()
    assert sent[0] == signal.SIGINT
    assert sent[-1] == "force-killed"


async def test_interrupt_container_uses_docker_kill_sigint(monkeypatch):
    h = RunHandle()
    h.container = "archbot-test"

    class FakeProc:
        returncode = None

        async def wait(self):
            return None

    h.proc = FakeProc()
    calls = []

    async def fake_docker_kill(name, sig="KILL"):
        calls.append(sig)

    monkeypatch.setattr(agent_process, "docker_kill", fake_docker_kill)
    await h.interrupt()
    assert calls == ["INT"]  # proc.wait() returns immediately, no escalation needed


async def test_comment_during_multi_repo_planning_steers_all(tmp_path):
    # Fan-out + steering: a comment while TWO repos' plan runs are live
    # interrupts BOTH runs; each session gets the comment and each reply is
    # posted with its repo tag.
    engine, state = await build_engine(tmp_path, extra_repos=("demo2",))
    engine.settings.require_approval = True
    runner = SteerableFakeRunner()
    engine.runner = runner
    state["issue"].components = ["demo", "demo2"]
    issue_id = state["issue"].id

    task = asyncio.create_task(
        engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue_id))
    )
    await runner.wait_for(1)  # both plan runs are live
    await engine.handle(_comment_event(issue_id, "c1", "remember this in both repos"))
    await runner.release(2)   # let both steering runs complete
    await runner.release(3)
    await asyncio.wait_for(task, timeout=10)

    jobs = await engine.store.get_for_issue(issue_id)
    assert len(jobs) == 2
    assert all(j.phase.value == "awaiting_approval" for j in jobs)
    assert all(j.plan_text == "steered result" for j in jobs)
    assert len(runner.steer_calls) == 2
    assert all(c == ["remember this in both repos"] for _, c, _ in runner.steer_calls)
    replies = [c for c in state["comments"] if "Got your comment" in c]
    assert any(c.startswith("**demo** · ") for c in replies)
    assert any(c.startswith("**demo2** · ") for c in replies)


async def test_comment_between_runs_is_still_steering(tmp_path):
    # A comment that lands while the phase is between two runs (no live
    # handle) is queued for the phase instead of waiting behind its lock.
    engine, state, runner = await _engine(tmp_path)
    issue_id = state["issue"].id
    task = asyncio.create_task(
        engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue_id))
    )
    await runner.wait_for(0)
    job_id = f"{issue_id}:demo"
    engine._running.pop(job_id)            # simulate the gap between two runs
    await asyncio.wait_for(engine.handle(_comment_event(issue_id, "c1", "gap comment")), 5)
    assert engine._steer[job_id] == [("gap comment", "jira")]
    await runner.release(0)                # the plan run ends normally…
    await runner.release(1)                # …and the queued comment is drained
    await asyncio.wait_for(task, timeout=10)
    assert runner.steer_calls[0][1] == ["gap comment"]
