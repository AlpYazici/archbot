"""Factory event store (E): append/dedup, runs with context, outcome upsert,
candidate fingerprint dedup, retention prune, online backup of the one
database file — and the engine writing a complete trail for one issue end to
end."""

import asyncio
import sqlite3
from contextlib import closing
from datetime import timedelta

from archbot.eventstore import EventStore
from archbot.models import RunUsage, TriggerEvent, TriggerKind, utcnow
from archbot.simulation import build_engine
from archbot.store import JobStore


async def test_delivery_id_dedups(tmp_path):
    es = EventStore(str(tmp_path / "e.db"))
    assert await es.record_event("github", "github.pull_request.opened", delivery_id="d1")
    assert not await es.record_event("github", "github.pull_request.opened", delivery_id="d1")
    # internal events have no delivery id and never collide
    assert await es.record_event("archbot", "archbot.x")
    assert await es.record_event("archbot", "archbot.x")
    assert len(await es.events()) == 3
    assert [e["kind"] for e in await es.events(kind_prefix="github.")] == ["github.pull_request.opened"]


async def test_unknown_origin_is_normalized(tmp_path):
    es = EventStore(str(tmp_path / "e.db"))
    await es.record_event("github", "k", origin="martian")
    assert (await es.events())[0]["origin"] == "unknown"


async def test_runs_and_token_sum(tmp_path):
    es = EventStore(str(tmp_path / "e.db"))
    u = RunUsage(input_tokens=100, output_tokens=50, cache_read_tokens=9999, cache_creation_tokens=10)
    await es.record_run(phase="planning", ok=True, job_id="j1", usage=u, context={"pages": ["ba"]})
    await es.record_run(phase="implementing", ok=False, job_id="j2", usage=None, error="boom")
    runs = await es.runs()
    assert runs[0]["context"] == '{"pages": ["ba"]}' and runs[1]["ok"] == 0
    since = utcnow() - timedelta(hours=1)
    assert await es.tokens_since(since) == 160          # cache reads excluded
    assert await es.tokens_since(since, job_id="j2") == 0


async def test_a_retried_job_keeps_every_outcome(tmp_path):
    es = EventStore(str(tmp_path / "e.db"))
    await es.record_outcome("j1", outcome="failed", reason="verify")
    await es.record_outcome("j1", outcome="pr_opened", first_pass=True)
    rows = await es.outcomes()
    assert [r["outcome"] for r in rows] == ["failed", "pr_opened"] and rows[1]["first_pass"] == 1


async def test_outcome_rejects_unknown_field(tmp_path):
    es = EventStore(str(tmp_path / "e.db"))
    try:
        await es.record_outcome("j1", outcome="x", bogus=1)
    except ValueError:
        return
    raise AssertionError("expected ValueError")


async def test_candidate_fingerprint_once_per_week(tmp_path):
    es = EventStore(str(tmp_path / "e.db"))
    assert await es.add_candidate("sentry", "fp1", "crash")
    assert not await es.add_candidate("sentry", "fp1", "crash again")
    assert await es.add_candidate("sentry", "fp2", "other")
    assert len(await es.candidates()) == 2


async def test_prune_and_backup_of_the_whole_file(tmp_path):
    path = str(tmp_path / "archbot.db")
    es, store = EventStore(path), JobStore(path)
    await store.set_setting("paused", True)
    await es.record_event("tracker", "k", payload={"secret": "pii"})
    assert await es.prune(retention_days=0) == 1
    assert (await es.events())[0]["payload"] is None
    await es.record_message("j1", "agent", "text", "what the agent said")
    assert await es.prune_messages(retention_days=1) == 0      # within the period: kept
    assert await es.prune_messages(retention_days=0) == 1      # past it: the row goes
    assert await es.messages("j1") == []
    await es.record_run(phase="planning", ok=True, job_id="j1", usage=RunUsage(input_tokens=5, cost_usd=0.5),
                        system_prompt="sys", prompt="the issue", output="the plan", context={"pages": []})
    assert await es.prune_run_texts(retention_days=1) == 0     # within the period: kept
    assert await es.prune_run_texts(retention_days=0) == 1     # past it: the texts go
    (run,) = await es.runs()
    assert (run["system_prompt"], run["prompt"], run["output"]) == (None, None, None)
    assert run["cost_usd"] == 0.5 and run["context"]           # the row stays for the metrics
    dest = await es.backup(str(tmp_path / "bk" / "copy.db"))
    copy = sqlite3.connect(dest)
    assert copy.execute("SELECT count(*) FROM events").fetchone()[0] == 1
    assert copy.execute("SELECT value FROM settings WHERE key = 'paused'").fetchone()[0] == "true"
    copy.close()
    es.close()
    store.close()


async def test_engine_leaves_a_complete_trail(tmp_path):
    engine, state = await build_engine(tmp_path)
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id))

    kinds = [e["kind"] for e in await engine.events.events()]
    assert "tracker.assigned" in kinds and "archbot.pr_opened" in kinds
    phases = [r["phase"] for r in await engine.events.runs()]
    assert phases[:2] == ["planning", "implementing"] and "review" in phases
    out = await engine.events.outcomes()
    assert len(out) == 1
    assert out[0]["outcome"] == "pr_opened" and out[0]["tier"] == "standard"
    assert out[0]["issue"] == "DEMO-42" and out[0]["pr_url"].endswith("/pull/1")


async def test_failed_job_records_failed_outcome(tmp_path):
    engine, state = await build_engine(tmp_path, fail=True)
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id))
    out = await engine.events.outcomes()
    assert out and out[0]["outcome"] == "failed" and out[0]["reason"]


def test_backup_cli_copies_and_rotates(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from archbot import cli
    from archbot.config import get_settings
    from archbot.models import Job, Phase

    path = str(tmp_path / "archbot.db")
    monkeypatch.setenv("ARCHBOT_DB_PATH", path)
    monkeypatch.setenv("ARCHBOT_BACKUP_DIR", str(tmp_path / "bk"))
    get_settings.cache_clear()
    try:
        store, es = JobStore(path), EventStore(path)
        asyncio.run(store.save(Job(id="j1", issue_id="j1", issue_identifier="A-1", phase=Phase.DONE)))
        asyncio.run(es.record_event("archbot", "archbot.x"))
        store.close()
        es.close()
        (tmp_path / "bk").mkdir()
        for i in range(15):
            (tmp_path / "bk" / f"archbot-2000010{i:02d}-000000.db").write_text("old")
        r = CliRunner().invoke(cli.app, ["backup"])
        assert r.exit_code == 0, r.output
        assert "payloads pruned (> 180 d): 0" in r.output and "messages deleted (> 180 d): 0" in r.output
        assert "run texts pruned (> 180 d): 0" in r.output
        copies = sorted((tmp_path / "bk").iterdir())
        assert len(copies) == 14 and all(p.name.startswith("archbot-") for p in copies)
        with closing(sqlite3.connect(copies[-1])) as db:   # the new one: the whole file
            assert db.execute("SELECT id FROM jobs").fetchall() == [("j1",)]
            assert db.execute("SELECT kind FROM events").fetchall() == [("archbot.x",)]
    finally:
        get_settings.cache_clear()


def test_backup_cli_without_a_copy_only_prunes(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from archbot import cli
    from archbot.config import get_settings

    path = str(tmp_path / "archbot.db")
    monkeypatch.setenv("ARCHBOT_DB_PATH", path)
    monkeypatch.setenv("ARCHBOT_BACKUP_DIR", str(tmp_path / "bk"))
    monkeypatch.setenv("ARCHBOT_BACKUP_COPY", "false")
    get_settings.cache_clear()
    try:
        EventStore(path).close()
        r = CliRunner().invoke(cli.app, ["backup"])
        assert r.exit_code == 0, r.output
        assert "no copy (backup_copy is off)" in r.output and "payloads pruned" in r.output
        assert not (tmp_path / "bk").exists()
    finally:
        get_settings.cache_clear()


def test_events_endpoint_lists_events_without_payloads(tmp_path):
    from fastapi.testclient import TestClient
    from test_github_webhook import FakeEngine

    from archbot.config import Settings
    from archbot.server import create_app

    eng = FakeEngine(str(tmp_path / "e.db"))
    app = create_app(Settings(), engine=eng)
    with TestClient(app) as c:
        import asyncio
        asyncio.run(eng.events.record_event("tracker", "tracker.assigned", payload={"x": 1}))
        rows = c.get("/api/factory/events").json()
    assert rows[0]["kind"] == "tracker.assigned" and "payload" not in rows[0]


async def test_slack_mentions_name_the_whole_key(tmp_path):
    es = EventStore(str(tmp_path / "e.db"))
    for i, text in enumerate(("ACME-123 is done", "about ACME-12 now", "see ACME-12.", "ACME-1234")):
        await es.record_slack_message({"channel": "C1", "ts": f"{1760000000 + i}.000100", "user": "U1",
                                       "text": text})
    got = [m["text"] for m in await es.slack_mentions(["ACME-12"], since="0")]
    assert got == ["see ACME-12.", "about ACME-12 now"]
    es.close()


async def test_a_deleted_slack_message_keeps_no_text(tmp_path):
    es = EventStore(str(tmp_path / "e.db"))
    await es.record_slack_message({"channel": "C1", "ts": "1760000000.000100", "user": "U1",
                                   "text": "my password is hunter2",
                                   "files": [{"id": "F1", "name": "a.txt", "text": "secret"}]})
    await es.delete_slack_message("C1", "1760000000.000100")
    row = es._conn.execute("SELECT text, files, deleted FROM slack_messages").fetchone()
    assert (row["text"], row["files"], row["deleted"]) == ("", None, 1)
    es.close()
