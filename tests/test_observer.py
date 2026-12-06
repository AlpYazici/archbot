"""Night observer (O) and retro: failure classes, learnings (twice → one per
week), work candidates (production signals only, capped, deduped), review
lens counts, report + heartbeat, and the factory health staleness flag."""

from fastapi.testclient import TestClient

from archbot.config import Settings
from archbot.eventstore import EventStore
from archbot.instance import InstanceConfig
from archbot.metrics import retro
from archbot.models import Job, Phase
from archbot.observer import classify, observe
from archbot.store import JobStore


def test_classify():
    assert classify("verification failed (3 attempts): `npm test`") == "verify_failed"
    assert classify("policy: the diff is 1500 changed lines (limit 1000)") == "diff_too_large"
    assert classify("implementation failed (demo): stub failure") == "agent_run_failed"
    # a stuck run or fix loop is its own class, before the phase's
    assert classify("implementation failed: stuck: the same tool call failed 3 times in a row") == "stuck"
    assert classify("stuck: the fix turn changed no file; verification failed (1 attempts)") == "stuck"
    assert classify("something new") == "other"


async def _stores(tmp_path):
    return EventStore(str(tmp_path / "e.db")), JobStore(str(tmp_path / "s.db"))


async def test_learning_after_two_occurrences_once_per_week(tmp_path):
    es, store = await _stores(tmp_path)
    for j in ("a", "b"):
        await es.record_outcome(j, outcome="failed", reason="verification failed (3 attempts)")
    await es.record_outcome("c", outcome="failed", reason="token ceiling per job reached")
    r = await observe(es, store, InstanceConfig())
    assert r.classes["verify_failed"] == ["a", "b"] and r.learnings_added == ["verify_failed"]
    r2 = await observe(es, store, InstanceConfig())
    assert r2.learnings_added == []                      # once per class per week
    assert len(await es.learnings()) == 1


async def test_reviews_of_human_prs_are_no_failures_to_learn_from(tmp_path):
    es, store = await _stores(tmp_path)
    for j in ("pr:org/demo#1", "pr:org/demo#2"):
        await es.record_outcome(j, outcome="failed", reason="review failed: CLI crashed")
    r = await observe(es, store, InstanceConfig())
    assert r.outcomes == {} and r.classes == {} and r.learnings_added == []


async def test_candidates_from_production_signals_only_and_capped(tmp_path):
    es, store = await _stores(tmp_path)
    for i in range(4):
        await es.record_event("sentry", "sentry.issue", origin="human",
                              payload={"fingerprint": f"fp{i}", "title": f"crash {i}"})
    await es.record_event("sentry", "sentry.issue", origin="agent",
                          payload={"fingerprint": "self", "title": "factory-made"})
    await es.record_event("sentry", "sentry.issue", origin="human",
                          payload={"fingerprint": "fp0", "title": "crash 0 again"})
    instance = InstanceConfig()
    instance.limits.max_auto_issues_per_day = 3
    r = await observe(es, store, instance)
    assert len(r.candidates_added) == 3
    assert all("factory-made" not in c for c in r.candidates_added)
    assert len(await es.candidates()) == 3


async def test_review_lenses_and_ci_fixes(tmp_path):
    es, store = await _stores(tmp_path)
    await store.save(Job(id="j1", issue_id="i", issue_identifier="X-1", phase=Phase.DONE,
                         review_findings="security | high | a.py:1 | x\nconsistency | low | b | y"))
    await es.record_event("archbot", "archbot.ci_fix", origin="agent", job_id="j1", payload={"ok": False})
    await es.record_event("archbot", "archbot.ci_fix", origin="agent", job_id="j2", payload={"ok": True})
    r = await observe(es, store, InstanceConfig())
    assert r.review_lenses == {"security/high": 1, "consistency/low": 1}
    assert r.classes["review_security_high"] == ["j1"]
    assert r.ci_fixes == {"failed": 1, "ok": 1}
    md = r.to_markdown()
    assert "## Failure classes" in md and "security/high: 1" in md


async def test_retro_has_metrics_and_candidates(tmp_path):
    es, store = await _stores(tmp_path)
    await es.add_candidate("support", "t1", "export breaks")
    md = await retro(es, store, InstanceConfig())
    assert "# Factory retro" in md and "export breaks" in md


def test_observe_cli_writes_report_and_heartbeat(tmp_path, monkeypatch):
    import asyncio

    from typer.testing import CliRunner

    from archbot import cli
    from archbot.config import get_settings

    monkeypatch.setenv("ARCHBOT_DB_PATH", str(tmp_path / "archbot.db"))
    monkeypatch.setenv("ARCHBOT_REPORTS_DIR", str(tmp_path / "reports"))
    get_settings.cache_clear()
    try:
        r = CliRunner().invoke(cli.app, ["observe"])
        assert r.exit_code == 0, r.output
        assert list((tmp_path / "reports").glob("observer-*.md"))
        es = EventStore(str(tmp_path / "archbot.db"))
        assert asyncio.run(es.events(kind_prefix="archbot.observer"))
    finally:
        get_settings.cache_clear()


def test_factory_health_flags_stale_observer(tmp_path):
    from test_github_webhook import FakeEngine as _Base

    from archbot.server import create_app

    class FakeEngine(_Base):
        async def paused(self):
            return False

    eng = FakeEngine(str(tmp_path / "e.db"))
    with TestClient(create_app(Settings(), engine=eng)) as c:
        assert c.get("/api/factory/health").json()["observer_stale"] is True
        import asyncio
        asyncio.run(eng.events.record_event("archbot", "archbot.observer", origin="agent"))
        h = c.get("/api/factory/health").json()
    assert h["observer_stale"] is False and h["last_observer"]
    assert set(h["disk"]) == {"data", "root"} and h["disk"]["root"]["free"] > 0   # both disks
