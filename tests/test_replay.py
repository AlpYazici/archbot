"""The regression replay before a learned rule is applied (replay.py,
learned_rules.apply_learning): failed jobs become replayable (bounded), a replay
drives them through a scratch engine against the candidate revision — a
scripted runner and verifier, nothing reaches the live stores, tracker or
GitHub — and the gate applies only a rule that is regression-free and
catches a failure of its class; `force` applies without it; the rule
carries its `prevents:` line; the API and the CLI (rules to retire:
test_insights.py)."""

import asyncio
import json
import time
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from archbot import cli, learned_rules, limits
from archbot.agent_runner import AgentRunner
from archbot.config import Settings, get_settings
from archbot.eventstore import EventStore
from archbot.git_ops import run_git
from archbot.harness import HarnessError
from archbot.instance import InstanceConfig
from archbot.models import TriggerEvent, TriggerKind, utcnow
from archbot.observer import observe
from archbot.projects import Projects
from archbot.simulation import build_engine
from archbot.store import JobStore
from archbot.verifier import VerifyResult

RULE = "rules/verify.md"


def _verifier(passes):
    """run_verify stand-in: a job's checks pass when `passes(workdir, rule)`
    — `rule`: the candidate rule is in the worktree (the harness put it
    there); the base commit's run always passes. Each failure reads
    differently, so the loop runs to its cap (verify_failed, not stuck)."""
    calls = []

    async def run(settings, repo, workdir, known_failing=(), keep_going=False, shared_cache=False,
                  cache_dir=None, changed=None):
        ok = keep_going or passes(workdir, (Path(workdir) / ".claude" / RULE).is_file())
        calls.append(ok)
        return [VerifyResult(cmd, 0 if ok else 1, "ok" if ok else f"FAILED test_x ({len(calls)})")
                for cmd in repo.verify]
    return run


async def _failed(tmp_path, passes):
    """An engine whose demo job (DEMO-42) failed verification, observed
    into the replay set, and a learning of its class."""
    engine, state = await build_engine(tmp_path)
    engine.registry.get("demo").verify = ["./check.sh"]
    engine.verify_runner = _verifier(passes)
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id))
    (job,) = await engine.store.get_for_issue(state["issue"].id)
    assert job.phase.value == "error" and job.error.startswith("verification failed")
    await observe(engine.events, engine.store, engine.instance)
    lid = await engine.events.add_learning("verify_failed", "verify_failed: 2 occurrence(s)",
                                           [job.id], project=job.project)
    return engine, state, job, lid


async def _apply(engine, lid, **kw):
    return await learned_rules.apply_learning(engine, lid, "alice", rule_path=RULE,
                                         rule_text="Run ./check.sh before you finish.", **kw)


# ---------------- scratch settings ----------------

def test_scratch_jobs_keep_a_agent_home_in_container_mode(tmp_path):
    """The implementer resumes the planner's session: in container mode that
    session lives in the job's agent home, so a scratch job must have one
    (without it every real replay implement run failed at once)."""
    from archbot import replay
    from archbot.engine import Engine

    async def go():
        engine, _ = await build_engine(tmp_path)
        engine.settings.run_agent_in_container = True
        files = engine.projects.current().active().files
        s = replay.scratch_settings(engine, files, tmp_path / "scratch")
        return s, Engine(s).agent_home("job-1")

    s, home = asyncio.run(go())
    assert s.persist_issue_context and home and home.startswith(str(tmp_path / "scratch"))


async def test_scratch_engines_draw_from_the_live_account_pool(tmp_path):
    """Account state (cool-downs, utilization) is the installation's: a
    scratch engine's runs must pick from the live pool and feed it, not from
    a pool over the scratch database that knows no cooled-down account."""
    from archbot import replay

    engine, state = await build_engine(tmp_path)
    files = engine.projects.current().active().files
    s = replay.scratch_settings(engine, files, tmp_path / "scratch")
    scratch = replay.scratch_engine(engine, s, engine.registry.get("demo"), state)
    try:
        assert scratch.accounts is engine.accounts
        assert scratch.runner.accounts is engine.accounts
    finally:
        scratch.close()
        engine.close()


async def test_a_scratch_engine_and_its_runner_share_one_registry(tmp_path):
    from archbot import replay

    engine, state = await build_engine(tmp_path)
    engine.runner = AgentRunner(engine.settings, engine.projects)
    files = engine.projects.current().active().files
    s = replay.scratch_settings(engine, files, tmp_path / "scratch")
    scratch = replay.scratch_engine(engine, s, engine.registry.get("demo"), state)
    try:
        assert scratch.runner.projects is scratch.projects is not engine.projects
    finally:
        scratch.close()
        engine.close()


async def test_scratch_engines_write_nothing_to_github_or_the_wiki(tmp_path):
    """The live GitHub and wiki clients gate their writes on their own
    settings: a scratch engine's must read the scratch (dry-run) ones, or a
    replayed job missing its technical analysis writes a live wiki page."""
    from archbot import replay
    from archbot.confluence_client import ConfluenceClient
    from archbot.github import GitHubClient

    engine, state = await build_engine(tmp_path)
    engine.settings.dry_run = False
    engine.github = GitHubClient(engine.settings)
    engine.confluence_factory = lambda: ConfluenceClient(engine.settings)
    files = engine.projects.current().active().files
    s = replay.scratch_settings(engine, files, tmp_path / "scratch")
    scratch = replay.scratch_engine(engine, s, engine.registry.get("demo"), state)
    try:
        assert scratch.github.settings.dry_run and scratch.confluence_factory().settings.dry_run
        assert not engine.github.settings.dry_run
    finally:
        scratch.close()
        engine.close()


# ---------------- the replay set ----------------

async def test_failed_job_becomes_replayable(tmp_path):
    engine, state, job, _ = await _failed(tmp_path, lambda wd, rule: False)
    _, base, _ = await run_git(["rev-parse", "origin/test"], cwd=engine.registry.get("demo").local_path)
    assert job.base_sha == base
    assert job.snapshot["issue"]["description"] == state["issue"].description
    assert "work_package" not in job.snapshot["issue"] and job.snapshot["parent"] is None
    (row,) = await engine.events.replay_set()
    assert (row["job_id"], row["finding_class"], row["repo"], row["base_branch"], row["base_sha"],
            row["passed"]) == (job.id, "verify_failed", "demo", "test", base, 0)
    assert json.loads(row["issue"])["issue"]["identifier"] == "DEMO-42"
    report = await observe(engine.events, engine.store, engine.instance)       # once per job
    assert report.replay_set == 1 and "1 failed job(s) kept" in report.to_markdown()
    engine.close()


async def test_the_replay_set_is_bounded(tmp_path):
    es = EventStore(str(tmp_path / "e.db"))
    now = utcnow()
    for cls, n in (("a", 5), ("b", 3)):
        for i in range(n):
            await es.mark_replayable(f"{cls}{i}", ts=(now + timedelta(minutes=i)).isoformat(),
                                     project="p", repo="demo", base_branch="test", base_sha="s",
                                     finding_class=cls, issue={})
    assert await es.prune_replay_set(per_class=2, max_jobs=3) == 5
    assert [r["job_id"] for r in await es.replay_set()] == ["a4", "a3", "b2"]

    # Through the observer: the instance's [replay] bounds it; 0 turns it off.
    store = JobStore(str(tmp_path / "s.db"))
    instance = InstanceConfig()
    instance.replay.per_class = 0
    report = await observe(es, store, instance)
    assert report.replay_set == 0 and await es.replay_set() == []


# ---------------- the gate ----------------

async def test_a_replay_that_catches_the_failure_applies_the_rule(tmp_path):
    engine, state, job, lid = await _failed(tmp_path, lambda wd, rule: rule)
    comments, prs = len(state["comments"]), len(engine.github.calls)
    assert await learned_rules.replay_plan(engine, lid) == {
        "class": "verify_failed", "class_jobs": 1, "other_jobs": 0, "runs_min": 3, "runs_max": 20}

    out = await _apply(engine, lid)
    r = out["replay"]
    assert out["applied"] and out["rev"] == 3
    assert (r["state"], r["caught"], r["regressions"]) == ("passed", [job.id], [])
    (j,) = r["jobs"]
    assert (j["before"], j["after"], j["outcome"]) == (False, True, "dry_run") and j["runs"] >= 3
    h = engine.projects.current().active()
    assert h.files[RULE] == "Run ./check.sh before you finish.\nprevents: verify_failed\n"
    assert h.reason.endswith("replay: caught 1 of 1 verify_failed job(s), no regression in 1")
    lr = await engine.events.learning(lid)
    assert (lr["status"], lr["applied_rev"], json.loads(lr["replay"])["state"]) == ("merged", 3, "passed")
    (row,) = await engine.events.replay_set()
    assert row["passed"] == 1                         # a regression guard for later rules
    (ev,) = await engine.events.events(kind_prefix="archbot.replay")
    assert json.loads(ev["payload"])["passed"] is True

    # Nothing of the replay reached the live side; its scratch tree is gone.
    assert [o["job_id"] for o in await engine.events.outcomes()] == [job.id]
    assert (len(state["comments"]), len(engine.github.calls)) == (comments, prs)
    assert not any((Path(engine.settings.workspaces_root) / "_replay").iterdir())

    # Its spend counts once against the live daily ceiling and in no job's
    # runs: only the original job's own run rows are there.
    live = sum(x["input_tokens"] + x["output_tokens"] + x["cache_creation"]
               for x in await engine.events.runs())
    day = utcnow() - timedelta(days=1)
    assert r["tokens"] > 0 and await engine.events.tokens_since(day) == live + r["tokens"]
    assert {x["job_id"] for x in await engine.events.runs()} == {job.id}
    engine.close()


async def test_a_regression_refuses_the_rule(tmp_path):
    # The rule fixes DEMO-42 but breaks DEMO-7, a job a replay saw pass.
    engine, _, job, lid = await _failed(tmp_path, lambda wd, rule: rule != ("DEMO-7" in wd))
    (row,) = await engine.events.replay_set()
    snap = json.loads(row["issue"])
    snap["issue"].update(id="issue_guard", identifier="DEMO-7", title="Guard task")
    await engine.events.mark_replayable(
        "guard", ts=row["ts"], project=row["project"], repo="demo", base_branch="test",
        base_sha=row["base_sha"], finding_class="diff_too_large", issue=snap)
    await engine.events.set_replay_passed({"guard": True})

    out = await _apply(engine, lid)
    r = out["replay"]
    assert not out["applied"] and out["rev"] is None
    assert (r["caught"], r["regressions"], r["why"]) == ([job.id], ["guard"], "1 regression(s): guard")
    assert engine.projects.current().active().rev == 1
    lr = await engine.events.learning(lid)
    assert lr["status"] == "proposed" and json.loads(lr["replay"])["state"] == "refused"
    assert {r["job_id"]: r["passed"] for r in await engine.events.replay_set()} == {job.id: 0, "guard": 1}
    engine.close()


async def test_a_rule_that_catches_nothing_is_refused(tmp_path):
    engine, _, _job, lid = await _failed(tmp_path, lambda wd, rule: False)
    out = await _apply(engine, lid)
    assert not out["applied"]
    assert out["replay"]["why"] == "none of the 1 verify_failed job(s) passes with the rule"
    assert out["replay"]["jobs"][0]["reason"].startswith("verification failed")
    assert engine.projects.current().active().rev == 1
    engine.close()


async def test_force_applies_without_a_replay_and_says_so(tmp_path):
    engine, _, _, lid = await _failed(tmp_path, lambda wd, rule: False)
    out = await _apply(engine, lid, force=True)
    assert out["applied"] and out["replay"] is None
    h = engine.projects.current().active()
    assert h.reason.endswith("applied without the regression replay (forced by alice)")
    assert h.files[RULE].endswith("prevents: verify_failed\n")
    assert json.loads((await engine.events.learning(lid))["replay"])["state"] == "forced"
    assert await engine.events.events(kind_prefix="archbot.replay") == []
    engine.close()


def test_prevents_line_is_one_and_last():
    assert learned_rules.with_prevents("Lint first.\nprevents: old\n", "verify_failed") == (
        "Lint first.\nprevents: verify_failed")


# ---------------- API and CLI ----------------

def test_api_plan_and_background_apply(tmp_path):
    from test_github_webhook import FakeEngine as _Base

    from archbot.server import create_app

    settings = Settings(db_path=str(tmp_path / "h.db"))

    class FakeEngine(_Base):
        async def paused(self):
            return False

        async def brakes(self):
            return None

        async def record(self, coro):
            return await coro

        def project_key(self):
            return self.projects.project().project

        @property
        def instance(self):
            return self.projects.instance_config

    eng = FakeEngine(str(tmp_path / "e.db"))
    eng.settings, eng.projects = settings, Projects.open(settings)
    lid = asyncio.run(eng.events.add_learning("verify_failed", "verify_failed: 2", ["j1"]))
    with TestClient(create_app(settings, engine=eng)) as c:
        c.headers["Content-Type"] = "application/json"   # as the dashboard sends
        url = f"/api/factory/learnings/{lid}"
        assert c.get(f"{url}/replay").json() == {
            "class": "verify_failed", "class_jobs": 0, "other_jobs": 0, "runs_min": 0, "runs_max": 0}
        assert c.get("/api/factory/learnings/999/replay").status_code == 404
        assert c.post(f"{url}/apply").status_code == 400                    # nothing drafted
        body = {"rule_path": RULE, "rule_text": "Lint first."}
        assert c.post(f"{url}/apply", json=body).json() == {
            "replaying": True, "class": "verify_failed", "class_jobs": 0, "other_jobs": 0,
            "runs_min": 0, "runs_max": 0}
        for _ in range(100):                     # the replay runs in the background
            (lr,) = c.get("/api/factory/learnings").json()
            if json.loads(lr["replay"] or "{}").get("state") not in (None, "running"):
                break
            time.sleep(0.02)
        replay = json.loads(lr["replay"])
        assert (lr["status"], replay["state"], replay["why"]) == (
            "proposed", "refused", "no replayable job of class verify_failed")
        out = c.post(f"{url}/apply", json={**body, "force": True}).json()
        assert out["applied"] and out["rev"] == 3
        hist = c.get("/api/factory/harness/history").json()
        assert hist[0]["reason"].endswith("applied without the regression replay (forced by dashboard)")


def test_cli_apply_learning(tmp_path, monkeypatch):
    monkeypatch.setenv("ARCHBOT_DB_PATH", str(tmp_path / "archbot.db"))
    get_settings.cache_clear()
    try:
        es = EventStore(str(tmp_path / "archbot.db"))
        lid = asyncio.run(es.add_learning("verify_failed", "verify_failed: 2", ["j1"]))
        asyncio.run(es.update_learning(lid, rule_path=RULE, rule_text="Lint first."))
        r = CliRunner().invoke(cli.app, ["apply-learning", str(lid)])
        assert r.exit_code == 1 and "no replayable job of class verify_failed" in r.output
        r = CliRunner().invoke(cli.app, ["apply-learning", str(lid), "--force"])
        assert r.exit_code == 0 and f"learning #{lid} applied: rev 3, {RULE}" in r.output
        h = Projects.open(get_settings()).current().active()
        assert h.reason.endswith("(forced by cli)") and h.files[RULE].endswith("prevents: verify_failed\n")
        r = CliRunner().invoke(cli.app, ["apply-learning", str(lid), "--force"])
        assert r.exit_code == 2 and "merged" in r.output
    finally:
        get_settings.cache_clear()


async def test_no_replay_while_paused_or_at_the_daily_ceiling(tmp_path):
    engine, _, _, lid = await _failed(tmp_path, lambda wd, rule: rule)
    await engine.store.set_setting("paused", True)
    with pytest.raises(HarnessError, match="no replay now: the factory is paused"):
        await _apply(engine, lid)
    await engine.store.set_setting("paused", False)
    await limits.set_override(engine.store, limits.GLOBAL, "max_tokens_per_day", 1)
    with pytest.raises(HarnessError, match="daily token ceiling"):
        await _apply(engine, lid)
    assert engine.projects.current().active().rev == 1
    engine.close()
