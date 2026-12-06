"""Slack: one thread per work item, alerts by kind, comment mirroring, reply
routing (only under the bot's own messages, now arriving through the socket),
the daily digest, its own mask for Slack texts — and Slack staying inert
without its configuration."""

import time
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from archbot import redact, slack
from archbot.config import Settings
from archbot.instance import InstanceSlack, parse_instance
from archbot.models import TriggerEvent, TriggerKind
from archbot.projects import Projects
from archbot.simulation import build_engine
from archbot.slack_socket import SlackSocket
from tests.profile_dirs import load_profile


def test_slack_texts_have_their_own_mask():
    root = Path(__file__).resolve().parents[1] / "examples" / "acme"
    acme = load_profile(root / "projects" / "acme")
    instance = parse_instance((root / "instance" / "instance.toml").read_text())
    assert instance.slack.mask == ["secret", "email", "phone"] and acme.privacy.mask == []
    default = Projects.open(Settings()).instance_config
    assert default.slack.mask == list(redact.BUILTIN)    # default: strict
    rules = InstanceSlack(mask=["email"], patterns={"ticket": r"\bT-\d+\b"}).rules()
    assert redact.mask("a@b.io T-12 +90 532 123 45 67", rules)[0] == (
        "[email masked] [ticket masked] +90 532 123 45 67")
    with pytest.raises(ValueError, match="unknown privacy class"):
        InstanceSlack(mask=["ssn"])


class FakeSlack:
    def __init__(self):
        self.posts, self.uploads, self.calls, self._n = [], [], [], 0

    async def post(self, channel, text, thread_ts=None):
        self._n += 1
        ts = f"1700000000.{self._n:06d}"
        self.posts.append({"channel": channel, "text": text, "thread_ts": thread_ts, "ts": ts})
        return ts

    async def upload(self, channel, filename, content, title, comment="", thread_ts=None):
        self.uploads.append({"filename": filename, "thread_ts": thread_ts, "size": len(content)})
        return True

    async def api(self, method, token=None, **params):
        self.calls.append((method, params))
        if method == "users.info":
            return {"ok": True, "user": {"real_name": f"Name of {params['user']}"}}
        if method == "conversations.info":
            return {"ok": True, "channel": {"name": f"chan-{params['channel'].lower()}"}}
        return {"ok": True}


async def _engine(tmp_path):
    engine, state = await build_engine(tmp_path)
    engine.settings.slack_bot_token = "xoxb-test"
    engine.settings.slack_app_token = "xapp-test"
    engine.profile.slack.channel = "C1"
    engine.instance.slack.digest_channel = "C9"
    engine.slack.client = FakeSlack()
    return engine, state


async def test_off_without_channel(tmp_path):
    engine, _state = await build_engine(tmp_path)
    engine.slack.client = FakeSlack()
    await engine.slack.alert("job_failed", "x", "i1")
    assert engine.slack.client.posts == []


async def test_tokens_turn_slack_on_alerts_need_the_projects_channel(tmp_path):
    engine, _ = await _engine(tmp_path)
    engine.profile.slack.channel = ""
    engine.instance.slack.digest_channel = ""
    assert engine.slack.enabled() and slack.enabled(engine.settings)   # recording, answers, notes
    await engine.slack.alert("job_failed", "x", "i1")
    await engine.slack.mirror("i1", "a comment")
    assert engine.slack.client.posts == []
    assert await slack.send_digest(engine) == "slack digest off"


async def test_inert_without_both_tokens(tmp_path):
    engine, _state = await _engine(tmp_path)
    engine.settings.slack_app_token = None
    assert not engine.slack.enabled() and not slack.enabled(engine.settings)
    await engine.slack.alert("job_failed", "x", "i1")
    assert engine.slack.client.posts == []
    sock = SlackSocket(engine, lambda e: True, engine.settings, engine.projects)
    sock.start()
    assert sock._tasks == [] and sock.status()["enabled"] is False
    await sock.stop()
    assert await slack.write_notes(engine) == "slack off"


def test_webhook_route_is_gone_and_health_reports_slack(tmp_path):
    from archbot.server import create_app

    with TestClient(create_app(Settings(db_path=str(tmp_path / "a.db")))) as c:
        assert c.post("/webhook/slack", content=b"{}").status_code == 404
        health = c.get("/api/factory/health").json()
    assert health["slack"]["enabled"] is False and health["slack"]["connected"] is False
    assert "slack_signing_secret" not in Settings.model_fields


async def test_one_thread_per_item_alert_filter_and_mirror(tmp_path):
    engine, _state = await _engine(tmp_path)
    engine.profile.slack.alerts = ["job_failed", "decision"]
    await engine.slack.alert("ci_red", "not wanted", "i1")
    await engine.slack.alert("decision", "approve?", "i1")
    await engine.slack.alert("job_failed", "boom", "i1")
    await engine.comment("i1", "bot comment")
    posts = engine.slack.client.posts
    assert [p["text"] for p in posts] == ["approve?", "boom", "bot comment"]
    root = posts[0]["ts"]
    assert posts[0]["thread_ts"] is None and posts[1]["thread_ts"] == root == posts[2]["thread_ts"]
    await engine.comment("i2", "no thread yet")                 # nothing to mirror into
    assert len(posts) == 3


async def test_an_account_at_its_switch_point_or_limit_is_an_alert(tmp_path):
    # The pool is the installation's: the alert says when the account is back
    # and whether new work waits (no other account left).
    engine, _ = await _engine(tmp_path)
    engine.projects.instance_config.accounts.switch_at_5h = 0.9
    reset = int(datetime.now(UTC).timestamp()) + 3600
    info = {"status": "allowed", "unifiedWindows": {"five_hour": {"utilization": 0.95, "resetsAt": reset}}}
    await engine.accounts.observe("a1", info)
    await engine.accounts.observe("a1", info)                   # the same snapshot: no second alert
    await engine.accounts.cool("a1", None)
    texts = [p["text"] for p in engine.slack.client.posts]
    assert len(texts) == 2
    assert texts[0].startswith("⏸️ Claude account a1: its 5-hour usage reached the switch point")
    assert "new work waits" in texts[0] and "hit its usage limit" in texts[1]
    engine.settings.agent_runtime = "openai"                    # the runtime names its accounts
    await engine._account_alert("archbot.account_cooling", {
        "account": "a1", "until": datetime.fromtimestamp(reset, UTC).isoformat()})
    assert engine.slack.client.posts[-1]["text"].startswith("⏸️ OpenAI-compatible account a1: ")
    engine.profile.slack.alerts = ["job_failed"]
    await engine.accounts.cool("a1", None)
    assert len(engine.slack.client.posts) == 3                  # the project did not ask for it


async def test_gate_decision_goes_to_slack(tmp_path):
    engine, state = await _engine(tmp_path)
    engine.settings.require_approval = True
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id))
    texts = [p["text"] for p in engine.slack.client.posts]
    assert any("waits for approval" in t for t in texts)
    assert not any("Waiting for your approval" in t for t in texts)   # the alert asks, once


async def test_reply_routing(tmp_path):
    engine, _state = await _engine(tmp_path)
    await engine.slack.alert("decision", "approve?", "i1")
    root = engine.slack.client.posts[0]["ts"]
    hub = engine.slack
    assert await hub.route_reply({"type": "message", "text": "hi", "ts": "9.1"}) is None           # channel
    assert await hub.route_reply({"type": "message", "text": "x", "ts": "9.2", "thread_ts": "8.0"}) is None
    assert await hub.route_reply({"type": "message", "text": "x", "ts": "9.3", "thread_ts": root,
                                  "bot_id": "B1"}) is None
    assert await hub.route_reply({"type": "message", "text": "go", "ts": "9.4", "thread_ts": root,
                                  "user": "U1"}) == ("issue", "i1", "go", "U1")
    routed = await hub.route_reply({"type": "message", "text": "mail ops@example.com", "ts": "9.6",
                                    "thread_ts": root, "user": "U1"})
    assert "ops@example.com" not in routed[2] and routed[2] == hub.mask("mail ops@example.com")
    await engine.events.add_slack_thread("7.7", "C1", "suggestion:3", "insight_high", "root text")
    assert (await hub.route_reply({"type": "message", "text": "why?", "ts": "9.5",
                                   "thread_ts": "7.7", "user": "U1"}))[0] == "ask"


async def test_slack_reply_approves_the_plan(tmp_path):
    """A reply in the item's thread, delivered by the socket, is echoed to the
    tracker and approves the plan — once, however often Slack delivers it."""
    engine, state = await _engine(tmp_path)
    engine.settings.require_approval = True
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id))
    root = engine.slack.client.posts[0]["ts"]
    queued = []
    sock = SlackSocket(engine, queued.append, engine.settings, engine.projects)
    # Written now: a reply from before the plan reached the gate would not approve it.
    payload = {"type": "event_callback", "event_id": "Ev1", "event": {
        "type": "message", "channel": "C1", "text": "go", "user": "U1", "ts": f"{time.time():.6f}",
        "thread_ts": root}}
    await sock.dispatch(payload)
    await sock.dispatch(payload)                     # redelivered: no second trigger
    assert [(t.kind, t.comment_body, t.origin) for t in queued] == [
        (TriggerKind.COMMENT_MENTION, "go", "jira")]
    assert sum("From Slack (U1)" in m for m in state["comments"]) == 1
    await engine.handle(queued[0])
    jobs = await engine.store.get_for_issue(state["issue"].id)
    assert jobs and jobs[0].pr_url


async def test_digest(tmp_path):
    engine, state = await _engine(tmp_path)
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id))
    md = await slack.digest_markdown(engine)
    assert "# archbot digest" in md and "DEMO-42" in md        # the instance's display name
    name = await slack.send_digest(engine)
    assert name.endswith((".md", ".pdf"))
    up = engine.slack.client.uploads[-1]
    assert up["thread_ts"] == engine.slack.client.posts[-1]["ts"]
    assert engine.slack.client.posts[-1]["channel"] == "C9"    # the instance's digest channel
    assert (await engine.events.slack_thread(up["thread_ts"]))["key"].startswith("digest:")


async def test_the_digest_tells_failures_refusals_and_waits_apart(tmp_path):
    # A failure (⚠️), the agent's own <blocked> (🚧) and a gate waiting for a
    # person (⏸️) are three different things for the reader.
    engine, _ = await _engine(tmp_path)
    for jid, outcome, reason in (("a", "failed", "verify failed"), ("b", "agent_blocked", "tests contradict"),
                                 ("c", "blocked", "no business analysis")):
        await engine.events.record_outcome(jid, issue=f"K-{jid}", repo="demo", outcome=outcome, reason=reason)
    text = await slack.digest_markdown(engine)
    assert "⚠️ K-a (demo): verify failed" in text and "🚧 K-b (demo): tests contradict" in text
    assert "⏸️ K-c (demo): no business analysis" in text
