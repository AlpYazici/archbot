"""Agent usage tracking: capture (`parse_result`) → accumulate (engine) → aggregate
(`/api/usage`) → expose (`_job_view`). Cost is informational only — nothing
here may gate or block a flow."""

import asyncio
import json
import sqlite3
import sys
from datetime import timedelta

from fastapi.testclient import TestClient
from test_verify import ScriptedVerifier

from archbot.agent_runner import AgentRunner
from archbot.agent_stream import parse_result
from archbot.config import Settings
from archbot.eventstore import EventStore
from archbot.models import (
    AgentResult,
    Job,
    JobUsage,
    Phase,
    RunUsage,
    TriggerEvent,
    TriggerKind,
    usage_routine,
    utcnow,
)
from archbot.projects import Projects
from archbot.repos import RepoRegistry
from archbot.server import create_app
from archbot.simulation import STUB_USAGE, build_engine
from archbot.store import JobStore

# A real `result` event as the CLI emits it (fields verified against
# `claude --output-format stream-json`; trimmed to what we parse plus noise).
RESULT_EVENT = {
    "type": "result",
    "subtype": "success",
    "is_error": False,
    "result": "done",
    "session_id": "sess-1",
    "duration_ms": 2094,
    "duration_api_ms": 3086,
    "num_turns": 4,
    "total_cost_usd": 0.1783445,
    "usage": {
        "input_tokens": 2,
        "output_tokens": 4,
        "cache_creation_input_tokens": 17002,
        "cache_read_input_tokens": 15273,
        "service_tier": "standard",
        "server_tool_use": {"web_search_requests": 0},
    },
    "modelUsage": {"claude-opus-5": {"costUSD": 0.1777665}},
}


# ---------------- capture ----------------


def test_parse_extracts_usage_from_result_event():
    res = parse_result(json.dumps(RESULT_EVENT), "", 0)
    assert res.ok and res.text == "done"
    u = res.usage
    assert u is not None
    assert (u.input_tokens, u.output_tokens) == (2, 4)
    assert u.cache_creation_tokens == 17002 and u.cache_read_tokens == 15273
    assert u.cost_usd == 0.1783445
    assert u.duration_ms == 2094 and u.num_turns == 4


def test_parse_usage_tolerates_missing_keys():
    # Only a cost: token counters default to 0, the rest to None.
    res = parse_result(
        json.dumps({"subtype": "success", "total_cost_usd": 0.5}), "", 0
    )
    assert res.usage is not None
    assert res.usage.cost_usd == 0.5
    assert res.usage.input_tokens == 0 and res.usage.output_tokens == 0
    assert res.usage.duration_ms is None and res.usage.num_turns is None
    # Wrong types are ignored rather than raising.
    weird = parse_result(
        json.dumps({"subtype": "success", "num_turns": None,
                    "usage": {"input_tokens": "lots", "output_tokens": 7}}),
        "", 0,
    )
    assert weird.usage.input_tokens == 0 and weird.usage.output_tokens == 7


def test_parse_without_usage_leaves_it_none():
    # A result event with no usage at all, and the non-JSON fallback path.
    assert parse_result(json.dumps({"subtype": "success"}), "", 0).usage is None
    assert parse_result("plain text", "", 0).usage is None
    assert parse_result("", "boom", 1).usage is None


def test_parse_tolerates_newer_result_event_fields():
    # Fields the CLI has added to the `result` event since this parser was
    # written (permission_denials, subagent_stats, stop_reason, ttft_ms, ...):
    # unknown keys must be silently ignored, never raise.
    event = {
        **RESULT_EVENT,
        "stop_reason": "end_turn",
        "permission_denials": [],
        "subagent_stats": {"spawned": 0, "completed": 0},
        "api_error_status": None,
        "ttft_ms": 2377,
        "terminal_reason": "completed",
        "result_index": 0,
    }
    res = parse_result(json.dumps(event), "", 0)
    assert res.ok and res.usage is not None
    assert res.usage.cost_usd == RESULT_EVENT["total_cost_usd"]


def test_job_usage_add_folds_runs_and_totals():
    total = JobUsage()
    total.add(RunUsage(input_tokens=10, output_tokens=2, cost_usd=0.5, duration_ms=100))
    total.add(RunUsage(input_tokens=5, cost_usd=None, duration_ms=None))  # missing values
    assert total.runs == 2 and total.input_tokens == 15
    assert total.cost_usd == 0.5 and total.duration_ms == 100
    # Merging another accumulated bucket carries its run count, not 1.
    merged = JobUsage()
    merged.add(total)
    assert merged.runs == 2 and merged.input_tokens == 15


# ---------------- accumulate (engine) ----------------


def _trigger(state):
    return TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id)


async def test_engine_accumulates_usage_across_phases(tmp_path):
    # plan + implement + review, plus one verify failure -> one fix turn.
    engine, state = await build_engine(tmp_path)
    engine.registry.get("demo").verify = ["t"]

    engine.verify_runner = ScriptedVerifier([[("t", 1, "boom")]])  # then passes
    await engine.handle(_trigger(state))

    job = (await engine.store.get_for_issue(state["issue"].id))[0]
    assert job.phase.value == "done"
    by_phase = job.usage_by_phase
    assert set(by_phase) == {"planning", "implementing", "fix", "review"}
    assert all(u.runs == 1 for u in by_phase.values())
    # Totals are the sum of the per-phase buckets — one shared helper, no drift.
    assert job.usage_total.runs == 4
    assert job.usage_total.input_tokens == 4 * STUB_USAGE.input_tokens
    assert job.usage_total.output_tokens == 4 * STUB_USAGE.output_tokens
    assert job.usage_total.cache_read_tokens == 4 * STUB_USAGE.cache_read_tokens
    assert job.usage_total.cost_usd == 4 * STUB_USAGE.cost_usd
    assert job.usage_total.duration_ms == 4 * STUB_USAGE.duration_ms


async def test_reply_run_is_recorded_under_reply(tmp_path):
    engine, state = await build_engine(tmp_path)
    await engine.handle(_trigger(state))
    job = (await engine.store.get_for_issue(state["issue"].id))[0]
    before = job.usage_total.runs

    # A comment on an issue whose PR is open becomes a revision, so drop the PR
    # first to exercise the read-only reply path.
    job.pr_url = None
    await engine.store.save(job)
    await engine.handle(
        TriggerEvent(
            kind=TriggerKind.COMMENT_MENTION, issue_id=state["issue"].id,
            comment_body="@arch-bot how does this work?",
        )
    )
    job = (await engine.store.get_for_issue(state["issue"].id))[0]
    assert job.usage_by_phase["reply"].runs == 1
    assert job.usage_total.runs == before + 1


async def test_failed_run_without_usage_is_not_counted(tmp_path):
    # The stub's failure path reports no usage, exactly like an interrupted CLI
    # run that never emitted a `result` event.
    engine, state = await build_engine(tmp_path, fail=True)
    await engine.handle(_trigger(state))
    job = (await engine.store.get_for_issue(state["issue"].id))[0]
    assert job.phase.value == "error"
    assert job.usage_total.runs == 0 and job.usage_by_phase == {}


# ---------------- aggregate (/api/usage) + expose (_job_view) ----------------


class FakeEngine:
    def __init__(self, store, registry, events=None):
        self.store = store
        self.registry = registry
        self.events = events or EventStore(":memory:")

    async def recover_stuck(self):
        pass

    def start(self, submit):
        pass

    def kick(self):
        pass

    def close(self):
        pass

    async def handle(self, event):
        pass


def _usage(cost, tokens_in, tokens_out, runs=1):
    return JobUsage(
        cost_usd=cost, input_tokens=tokens_in, output_tokens=tokens_out,
        cache_read_tokens=7, cache_creation_tokens=3, duration_ms=1000 * runs, runs=runs,
    )


def _app(tmp_path, jobs=(), events=None):
    settings = Settings(
        repo_clones_root=str(tmp_path / "projects"),
        db_path=str(tmp_path / "s.db"),
    )
    (tmp_path / "projects").mkdir()
    store = JobStore(str(tmp_path / "s.db"))
    conn = sqlite3.connect(str(tmp_path / "s.db"))
    for job in jobs:
        conn.execute(
            "INSERT INTO jobs (id, issue_id, phase, data, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (job.id, job.issue_id, job.phase.value, job.model_dump_json(),
             job.created_at.isoformat(), job.updated_at.isoformat()),
        )
    conn.commit()
    conn.close()
    engine = FakeEngine(store, RepoRegistry([]), events)
    engine.projects = Projects.open(settings)
    return create_app(settings, engine=engine)


def _job(job_id, repo, days_ago, usage, by_phase=None):
    when = utcnow() - timedelta(days=days_ago)
    return Job(
        id=job_id, issue_id=job_id, issue_identifier="ACME-1", repo_key=repo,
        phase=Phase.DONE, usage_total=usage, usage_by_phase=by_phase or {},
        created_at=when, updated_at=when,
    )


def _run(events, monkeypatch, days_ago, phase, cost, job_id=None, repo=None, tokens=(0, 0),
         model=None, account="a1"):
    """One recorded run `days_ago` (its usage as the runner reports it)."""
    when = utcnow() - timedelta(days=days_ago)
    monkeypatch.setattr("archbot.eventstore.base.utcnow", lambda: when)
    asyncio.run(events.record_run(
        phase=phase, ok=True, job_id=job_id, repo=repo, model=model, account=account,
        usage=RunUsage(input_tokens=tokens[0], output_tokens=tokens[1], cost_usd=cost, duration_ms=1000)))
    monkeypatch.undo()


def test_usage_is_the_runs_by_day_repo_and_phase(tmp_path, monkeypatch):
    # The runs are the truth: a job re-run or deleted since keeps what its
    # runs spent; the window is the runs' time, not the job's last update.
    events = EventStore(":memory:")
    jobs = [_job("a", "alpha", 0, _usage(1.0, 100, 10)), _job("b", "alpha", 0, _usage(2.0, 200, 20))]
    app = _app(tmp_path, jobs, events)
    _run(events, monkeypatch, 0, "planning", 0.4, "a", "alpha", (40, 4))
    _run(events, monkeypatch, 0, "implementing", 0.6, "a", "alpha", (60, 6))
    _run(events, monkeypatch, 0, "implementing", 2.0, "b", "alpha", (200, 20))
    _run(events, monkeypatch, 3, "planning", 0.5, "gone", "beta", (50, 5))       # its job deleted
    _run(events, monkeypatch, 30, "planning", 99.0, "old", "beta", (9999, 999))  # outside 7 days
    with TestClient(app) as c:
        body = c.get("/api/usage?days=7").json()
        assert body["days"] == 7
        assert body["totals"]["cost_usd"] == 3.5 and body["totals"]["runs"] == 4
        assert body["totals"]["tokens_in"] == 350 and body["totals"]["tokens_out"] == 35
        days = body["by_day"]
        assert len(days) == 2 and days[0]["date"] < days[1]["date"] and days[-1]["cost_usd"] == 3.0
        assert [r["repo_key"] for r in body["by_repo"]] == ["alpha", "beta"]
        assert {r["phase"]: r["cost_usd"] for r in body["by_phase"]} == {"implementing": 2.6, "planning": 0.9}
        assert {r["task"] for r in body["by_task"]} == {"ACME-1", "gone"}
        assert c.get("/api/usage?days=60").json()["totals"]["cost_usd"] == 102.5
        assert c.get("/api/usage?days=1").json()["totals"]["cost_usd"] == 3.0


def test_usage_includes_the_assistants_job_less_runs(tmp_path, monkeypatch):
    events = EventStore(":memory:")
    app = _app(tmp_path, [_job("a", "alpha", 0, _usage(1.0, 100, 10))], events)
    _run(events, monkeypatch, 0, "assistant", 0.5, tokens=(5, 2), model="opus", account="a2")
    _run(events, monkeypatch, 0, "planning", 1.0, "a", "alpha", (100, 10))
    with TestClient(app) as c:
        body = c.get("/api/usage").json()
        assert body["totals"]["cost_usd"] == 1.5 and body["totals"]["runs"] == 2
        assert {r["phase"]: r["cost_usd"] for r in body["by_phase"]} == {"planning": 1.0, "assistant": 0.5}
        assert {r["repo_key"]: r["runs"] for r in body["by_repo"]} == {"alpha": 1, "": 1}
        assert [r["routine"] for r in body["by_routine"] if r["cost_usd"] == 0.5] == ["assistant"]
        assert [r["task"] for r in body["by_task"] if r["cost_usd"] == 0.5] == ["assistant"]
        assert {r["model"] for r in body["by_model"]} >= {"opus"}
        assert {r["account"] for r in body["by_account"]} >= {"a2"}


def test_usage_endpoint_empty_and_clamped_window(tmp_path):
    with TestClient(_app(tmp_path)) as c:
        body = c.get("/api/usage").json()
        assert body["days"] == 7 and body["totals"]["runs"] == 0
        assert body["by_day"] == [] and body["by_repo"] == [] and body["by_phase"] == []
        assert c.get("/api/usage?days=0").json()["days"] == 1
        assert c.get("/api/usage?days=9999").json()["days"] == 365


def test_status_reports_today_usage(tmp_path, monkeypatch):
    # Today's runs, whatever their jobs say (a job updated today carries the
    # spend of its earlier days too).
    events = EventStore(":memory:")
    app = _app(tmp_path, [_job("a", "alpha", 0, _usage(10.25, 100, 10))], events)
    _run(events, monkeypatch, 0, "planning", 1.25, "a", "alpha")
    _run(events, monkeypatch, 1, "planning", 9.0, "a", "alpha")       # before today's midnight
    with TestClient(app) as c:
        assert c.get("/api/status").json()["usage_today"] == {"cost_usd": 1.25, "runs": 1}


def test_job_view_exposes_usage(tmp_path):
    job = _job("a", "alpha", 0, _usage(1.5, 120, 12), {"planning": _usage(1.5, 120, 12)})
    with TestClient(_app(tmp_path, [job])) as c:
        body = c.get("/api/jobs/a").json()
        assert body["usage_total"]["cost_usd"] == 1.5
        assert body["usage_total"]["tokens_in"] == 120
        assert body["usage_total"]["tokens_out"] == 12
        assert body["usage_total"]["runs"] == 1
        assert body["usage_by_phase"]["planning"]["cost_usd"] == 1.5
        # Present (and zeroed) on a job that never ran an agent.
        assert c.get("/api/jobs").json()[0]["usage_total"]["runs"] == 1


def test_job_view_exposes_quality_fields(tmp_path):
    job = _job("a", "alpha", 0, _usage(0.5, 10, 1))
    job.risk_class, job.diff_lines, job.criteria_verdict = "medium", 42, "pass"
    job.criteria_ids, job.criteria_covered = ["AC1", "AC2"], ["AC1"]
    job.criteria_verdicts = {"AC1": ["met", "tests/test_x.py:3"]}
    job.test_files = ["tests/test_x.py"]
    with TestClient(_app(tmp_path, [job])) as c:
        body = c.get("/api/jobs/a").json()
        assert body["risk_class"] == "medium" and body["diff_lines"] == 42
        assert body["criteria_verdict"] == "pass"
        assert body["criteria_verdicts"] == {"AC1": ["met", "tests/test_x.py:3"]}
        assert body["criteria_ids"] == ["AC1", "AC2"] and body["criteria_covered"] == ["AC1"]
        assert body["test_files"] == ["tests/test_x.py"] and body["gate_since"] is None


# ---------------- attribution: task / routine / model / account ----------------


def _fake_cli(*events: dict) -> list[str]:
    """A fake `claude`: prints the given stream-json events, wired through _exec."""
    code = "\n".join(f"print({json.dumps(e)!r})" for e in events)
    return [sys.executable, "-c", code, "--effort", "low", "--allowedTools", "Read"]


async def _exec(cmd):
    return await AgentRunner(Settings())._exec(cmd, cwd=None, container_name=None, prompt="")


async def test_exec_captures_the_model_from_the_init_event():
    result = {**RESULT_EVENT, "modelUsage": {"claude-small": {"costUSD": 0.001},
                                             "claude-big": {"costUSD": 0.9}}}
    res = await _exec(_fake_cli({"type": "system", "subtype": "init", "model": "claude-init"}, result))
    assert res.model == "claude-init"
    # No init event: the costliest model of the result event.
    assert (await _exec(_fake_cli(result))).model == "claude-big"
    # Neither: unknown here; `_run` falls back to the requested `--model`.
    bare = {k: v for k, v in RESULT_EVENT.items() if k != "modelUsage"}
    assert (await _exec(_fake_cli(bare))).model is None


async def test_run_falls_back_to_the_requested_model_and_labels_the_account(monkeypatch):
    runner = AgentRunner(Settings())

    async def fake_exec(cmd, **kw):
        return AgentResult(ok=True)

    monkeypatch.setattr(runner, "_exec", fake_exec)
    res = await runner._run(["claude", "--model", "role-model"], "/tmp", "p")
    assert res.model == "role-model" and res.account == "a1"


def test_usage_routine_by_job_kind_and_phase():
    assert usage_routine("ACME-1:demo", "planning") == "subtask"
    assert usage_routine("ACME-1:demo", "review") == "subtask"
    assert usage_routine("ACME-1:demo", "technical_analysis") == "technical_analysis"
    assert usage_routine("pr:org/demo#7", "review") == "pr_review"
    assert usage_routine("insight:scan-20261010", "scan") == "nightly_scan"
    assert usage_routine("insight:deep-3", "deep_analysis") == "deep_analysis"
    assert usage_routine("insight:insight-20261010", "insight") == "weekly_insight"
    assert usage_routine("insight:slack-1", "slack_answer") == "slack_answer"


async def test_each_loop_runs_as_its_own_job(tmp_path):
    from archbot import insights
    from tests.test_insights import _engine as insights_engine

    engine, _ = await insights_engine(tmp_path)
    await insights.scan(engine)
    await insights.weekly(engine)
    await engine.slack.answer("digest:1", "why?", "root")
    loops = {j.id.split("-")[0]: j for j in await engine.store.list_all() if j.id.startswith("insight:")}
    assert set(loops) == {"insight:scan", "insight:insight", "insight:slack"}
    assert loops["insight:slack"].phase == Phase.DONE


async def test_mandatory_pr_review_records_usage(tmp_path):
    from tests.test_pr_review import _engine as pr_engine
    from tests.test_pr_review import _event, _open_pr

    engine, _ = await pr_engine(tmp_path)
    await _open_pr(tmp_path)
    await engine.handle_github(_event())
    job = await engine.store.get("pr:org/demo#7")
    assert {phase: u.runs for phase, u in job.usage_by_phase.items()} == {"review": 1}
    assert job.usage_total.runs == 1


async def test_reply_without_a_job_is_billed_to_a_reply_job(tmp_path):
    engine, state = await build_engine(tmp_path)
    await engine.handle(TriggerEvent(
        kind=TriggerKind.COMMENT_MENTION, issue_id=state["issue"].id,
        comment_body="@arch-bot how does this work?"))
    job = await engine.store.get(f"reply:{state['issue'].id}")
    assert job is not None and job.usage_by_phase["reply"].runs == 1


def test_usage_endpoint_aggregates_by_task_routine_model_account(tmp_path, monkeypatch):
    def job(job_id, ident):
        j = _job(job_id, "alpha", 0, JobUsage())
        j.issue_identifier = ident
        return j
    events = EventStore(":memory:")
    jobs = [job("a", "ACME-1"), job("b", "ACME-2"), job("pr:org/x#3", "org/x#3"),
            job("insight:scan-1", "scan-1"), job("old", "ACME-3"), job("bare", "ACME-9")]
    app = _app(tmp_path, jobs, events)
    for days, phase, cost, jid, model, account in (
            (0, "implementing", 1.0, "a", "opus", "a1"), (0, "implementing", 0.5, "a", "sonnet", "a1"),
            (0, "technical_analysis", 2.0, "a", "opus", "a1"),
            (0, "implementing", 0.75, "b", "opus", "a2"), (0, "review", 0.5, "pr:org/x#3", "opus", "a1"),
            (0, "scan", 0.1, "insight:scan-1", "sonnet", "a1"),
            (30, "implementing", 99.0, "old", "opus", "a1"), (0, "review", 0.25, "bare", None, "a1")):
        _run(events, monkeypatch, days, phase, cost, jid, "alpha", (10, 0), model=model, account=account)
    with TestClient(app) as c:
        body = c.get("/api/usage?days=7").json()

    def rows(key, name):
        return [(r[name], r["cost_usd"], r["runs"]) for r in body[key]]

    assert rows("by_task", "task") == [("ACME-1", 3.5, 3), ("ACME-2", 0.75, 1), ("org/x#3", 0.5, 1),
                                       ("ACME-9", 0.25, 1), ("nightly_scan", 0.1, 1)]
    assert rows("by_routine", "routine") == [("subtask", 2.5, 4), ("technical_analysis", 2.0, 1),
                                             ("pr_review", 0.5, 1), ("nightly_scan", 0.1, 1)]
    assert rows("by_model", "model") == [("opus", 4.25, 4), ("sonnet", 0.6, 2), ("unknown", 0.25, 1)]
    assert rows("by_account", "account") == [("a1", 4.35, 6), ("a2", 0.75, 1)]
    # Same row shape as the per-phase rows, and the other aggregates are there too.
    assert set(body["by_task"][0]) - {"task"} == set(body["by_phase"][0]) - {"phase"}
    assert {"days", "totals", "by_day", "by_repo", "by_phase"} <= set(body)
