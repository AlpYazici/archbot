"""The night overseer (insights.oversee): yesterday's Slack notes and the
open suggestions, checked against the tracker with the live read-only tools,
its findings with Jira drafts into the inbox (keys outside the project
dropped, a high one alerted); and the nightly compaction of the Assistant's
channel memories. Offline: the scripted runner."""

import json
from datetime import datetime, timedelta

from archbot import insights
from archbot.simulation import build_engine


async def _engine(tmp_path):
    engine, state = await build_engine(tmp_path / "e")
    engine.profile.tracker.project_keys = ["DEMO"]
    engine.settings.slack_bot_token, engine.settings.slack_app_token = "xoxb-t", "xapp-t"
    engine.profile.slack.channel = "C9"
    from test_slack import FakeSlack
    engine.slack.client = FakeSlack()
    return engine, state


FINDINGS = {"scanner": [('<findings>[{"kind": "missing_issue", "severity": "high", '
                        '"title": "Export timeouts have no issue", "issues": ["X-1"], "repos": [], '
                        '"why": "#ops, 2026-10-19: exports time out; no issue found.", '
                        '"draft": {"title": "Export times out after 60 s", '
                        '"description": "## Problem\\nExports time out.\\n## Criteria\\n- finishes"}}, '
                        '{"kind": "issue_update", "severity": "low", "title": "DEMO-42 needs the new limit", '
                        '"issues": ["DEMO-42"], "repos": [], "why": "#ops agreed a 5 MB limit."}]</findings>')]}


async def test_the_overseer_files_its_findings_with_drafts(tmp_path):
    engine, _ = await _engine(tmp_path)
    day = (datetime.now(engine.instance.tz) - timedelta(days=1)).date()
    await engine.events._write("INSERT INTO slack_notes (channel, day, text, ts) VALUES (?, ?, ?, ?)",
                               ("C1", day.isoformat(), "- Exports time out since Monday.", "1"))
    old = await engine.events.add_suggestion("scanner", "risk", "An older finding",
                                             project=engine.project_key())
    engine.runner.analyst_outputs = {k: list(v) for k, v in FINDINGS.items()}
    added = await insights.oversee(engine)

    [call] = engine.runner.analyst_calls
    assert call["role"] == "scanner" and call["tools"].endswith("/tools.sock")
    assert "Exports time out since Monday." in call["prompt"] and f"#{old} risk: An older finding" in call["prompt"]
    assert "jira_search" in call["system"]
    rows = {s["id"]: s for s in await engine.events.suggestions()}
    missing, update = (rows[i] for i in added)
    assert (missing["source"], missing["kind"], missing["severity"]) == ("overseer", "missing_issue", "high")
    assert missing["evidence"]["issues"] == [] and missing["evidence"]["draft"]["title"] == "Export times out after 60 s"
    assert update["evidence"]["issues"] == ["DEMO-42"]
    [alert] = [p["text"] for p in engine.slack.client.posts]
    assert alert.startswith(f"🌙 Overseer #{missing['id']} (missing_issue)")
    assert await insights.oversee(engine) == []                      # the same findings again: deduplicated


async def test_no_notes_no_run(tmp_path):
    engine, _ = await _engine(tmp_path)
    assert await insights.oversee(engine) == [] and not getattr(engine.runner, "analyst_calls", [])


async def test_channel_memories_are_compacted_at_night(tmp_path):
    engine, _ = await _engine(tmp_path)
    store = engine.store
    await store.set_setting("assistant.memory:C1", {"entries": [f"q{i} → a{i}" for i in range(30)]})
    await store.set_setting("assistant.memory:C2", {"entries": ["q → a"] * 5})
    engine.runner.analyst_outputs = {"slack": ["- Exports were discussed; ACME-1052 is with Dana."]}
    assert await engine.assistant.compact_memories() == 1
    c1 = await store.get_setting("assistant.memory:C1")
    assert c1["summary"].startswith("- Exports were discussed") and c1["entries"] == [f"q{i} → a{i}" for i in range(20, 30)]
    [call] = engine.runner.analyst_calls
    assert "- q0 → a0" in call["prompt"] and "q20" not in call["prompt"]
    assert len((await store.get_setting("assistant.memory:C2"))["entries"]) == 5
    memory = await engine.assistant.memory("C1")
    assert memory.startswith("Summary of earlier conversations:\n- Exports were discussed")
    assert json.dumps(memory).count("q2") >= 1
