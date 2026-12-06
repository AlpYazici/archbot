"""GitHub webhook (E): fail-closed, HMAC, delivery-id dedup, origin tagging,
ignored actions, and the queue handing GitHub events to the engine."""

import hashlib
import hmac
import json

from fastapi.testclient import TestClient

from archbot.config import Settings
from archbot.eventstore import EventStore
from archbot.github_webhook import parse
from archbot.instance import OriginsProfile
from archbot.projects import Projects
from archbot.server import create_app

SECRET = "gh-secret"


class FakeEngine:
    def __init__(self, path):
        self.events = EventStore(path)
        self.projects = Projects.open(Settings(db_path=path))
        self.github_seen = []

    async def handle(self, event):
        pass

    async def handle_github(self, event):
        self.github_seen.append(event)

    async def recover_stuck(self):
        pass

    def start(self, submit):
        pass

    def kick(self):
        pass

    def close(self):
        self.events.close()


def _pr_payload(ref="feature/x", action="opened", login="alice"):
    return {
        "action": action,
        "repository": {"full_name": "org/app"},
        "pull_request": {
            "number": 7, "html_url": "https://github.com/org/app/pull/7", "title": "T",
            "head": {"ref": ref, "sha": "abc"}, "base": {"ref": "main"},
            "user": {"login": login}, "draft": False, "merged": False,
            "additions": 10, "deletions": 2,
        },
    }


def _post(client, payload, delivery="d-1", event="pull_request", secret=SECRET):
    raw = json.dumps(payload).encode()
    sig = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return client.post("/webhook/github", content=raw, headers={
        "x-hub-signature-256": sig, "x-github-delivery": delivery, "x-github-event": event,
    })


def _app(tmp_path, **kw):
    s = Settings(github_webhook_secret=SECRET, jira_webhook_secret="x", **kw)
    eng = FakeEngine(str(tmp_path / "e.db"))
    return create_app(s, engine=eng), eng


def test_fail_closed_without_secret(tmp_path):
    app = create_app(Settings(), engine=FakeEngine(str(tmp_path / "e.db")))
    with TestClient(app) as c:
        assert _post(c, _pr_payload()).status_code == 503


def test_bad_signature_rejected(tmp_path):
    app, _ = _app(tmp_path)
    with TestClient(app) as c:
        assert _post(c, _pr_payload(), secret="wrong").status_code == 401


def test_pr_recorded_once_and_queued(tmp_path):
    app, eng = _app(tmp_path)
    with TestClient(app) as c:
        r1 = _post(c, _pr_payload())
        r2 = _post(c, _pr_payload())  # redelivery
    assert r1.json()["queued"] == "pull_request.opened"
    assert r2.json()["duplicate"] is True
    assert len(eng.github_seen) == 1
    ev = eng.github_seen[0]
    assert ev.origin == "human" and ev.pr_number == 7 and ev.repo == "org/app"


def test_ignored_action(tmp_path):
    app, eng = _app(tmp_path)
    with TestClient(app) as c:
        r = _post(c, _pr_payload(action="labeled"))
    assert r.json()["ignored"] is True and not eng.github_seen


def test_origin_classification():
    o = OriginsProfile(tool_branch_prefixes=["cursor/"], tool_authors=["cursor[bot]"])
    assert parse("pull_request", "d", _pr_payload("arch-bot/X-1"), o, "arch-bot/").origin == "agent"
    assert parse("pull_request", "d", _pr_payload("cursor/fix"), o, "arch-bot/").origin == "tool"
    assert parse("pull_request", "d", _pr_payload("f", login="Cursor[bot]"), o, "arch-bot/").origin == "tool"
    assert parse("pull_request", "d", _pr_payload("f"), o, "arch-bot/").origin == "human"


def test_ci_event_maps_to_pr():
    payload = {
        "action": "completed",
        "repository": {"full_name": "org/app"},
        "check_suite": {
            "conclusion": "failure", "head_branch": "arch-bot/X-1", "head_sha": "s",
            "pull_requests": [{"number": 3, "head": {"ref": "arch-bot/X-1", "sha": "s"}, "base": {"ref": "main"}}],
        },
    }
    ev = parse("check_suite", "d", payload, OriginsProfile(), "arch-bot/")
    assert ev.kind == "check_suite.completed" and ev.conclusion == "failure"
    assert ev.pr_number == 3 and ev.origin == "agent"
    assert ev.pr_url == "https://github.com/org/app/pull/3"
