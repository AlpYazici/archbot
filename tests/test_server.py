import hashlib
import hmac
import json
import time

from fastapi.testclient import TestClient

from archbot.config import Settings
from archbot.projects import Projects
from archbot.server import create_app


class _FakeTracker:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None


class _MemoryStore:
    """The settings part of JobStore, in memory (the API's sessions)."""

    def __init__(self):
        self.settings = {}

    async def get_setting(self, key):
        return self.settings.get(key)

    async def set_setting(self, key, value):
        self.settings[key] = value


class FakeEngine:
    def __init__(self):
        self.projects = Projects.open(Settings())
        self.seen = []
        self.tracker_factory = _FakeTracker
        self.store = _MemoryStore()

    async def handle(self, event):
        self.seen.append(event)

    def issue_busy(self, issue_id):
        return False

    async def recover_stuck(self):
        pass

    def start(self, submit):
        pass

    def kick(self):
        pass

    def close(self):
        pass


def _settings(**kw) -> Settings:
    base = {"jira_base_url": "https://example.atlassian.net", "jira_webhook_secret": "sekret", "dry_run": True}
    base.update(kw)
    return Settings(**base)


def _now_ms() -> int:
    return int(time.time() * 1000)


def _signed(secret: str, payload: dict) -> tuple[bytes, str]:
    payload = {"timestamp": _now_ms(), **payload}
    raw = json.dumps(payload).encode()
    sig = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return raw, sig


async def _fake_bot_id(settings: Settings, projects) -> str:
    """Stand-in for `server._resolve_bot_account_id` — keeps assignment tests
    off the network (the real one calls Jira's `GET /myself`)."""
    return "bot_1"


def _assign_payload(issue_key: str = "ACME-1", assignee_id: str = "bot_1") -> dict:
    return {
        "webhookEvent": "jira:issue_updated",
        "issue": {"id": "10001", "key": issue_key, "fields": {"issuetype": {"name": "Sub-task"}}},
        "changelog": {"id": "cl_1", "items": [{"field": "assignee", "from": None, "to": assignee_id}]},
    }


def test_health():
    app = create_app(_settings(), engine=FakeEngine())
    with TestClient(app) as client:
        r = client.get("/health")
        assert r.status_code == 200 and r.json()["ok"] is True


def test_webhook_bad_signature_rejected():
    app = create_app(_settings(), engine=FakeEngine())
    with TestClient(app) as client:
        r = client.post("/webhook", content=b"{}", headers={"x-hub-signature": "sha256=nope"})
        assert r.status_code == 401


def test_webhook_missing_signature_header_rejected():
    app = create_app(_settings(), engine=FakeEngine())
    with TestClient(app) as client:
        r = client.post("/webhook", content=b"{}")
        assert r.status_code == 401


def test_webhook_no_secret_configured_service_unavailable():
    # No secret at all -> the endpoint cannot authenticate anyone; fail closed
    # with 503 rather than silently accepting unsigned requests.
    app = create_app(_settings(jira_webhook_secret=None), engine=FakeEngine())
    with TestClient(app) as client:
        r = client.post("/webhook", content=b"{}")
        assert r.status_code == 503


def test_webhook_non_dict_payload_400():
    raw = b"[]"
    sig = "sha256=" + hmac.new(b"sekret", raw, hashlib.sha256).hexdigest()
    app = create_app(_settings(), engine=FakeEngine())
    with TestClient(app) as client:
        r = client.post("/webhook", content=raw, headers={"x-hub-signature": sig})
        assert r.status_code == 400


def test_webhook_stale_timestamp_rejected():
    payload = {**_assign_payload(), "timestamp": _now_ms() - 3600_000}
    raw = json.dumps(payload).encode()
    sig = "sha256=" + hmac.new(b"sekret", raw, hashlib.sha256).hexdigest()
    app = create_app(_settings(), engine=FakeEngine())
    with TestClient(app) as client:
        r = client.post("/webhook", content=raw, headers={"x-hub-signature": sig})
        assert r.status_code == 401


def test_webhook_valid_assignment_enqueued(monkeypatch):
    # The bot's accountId is resolved from a live `GET /myself` at startup;
    # stub it so the test stays offline.
    monkeypatch.setattr("archbot.server._resolve_bot_account_id", _fake_bot_id)
    raw, sig = _signed("sekret", _assign_payload(assignee_id="bot_1"))
    app = create_app(_settings(), engine=FakeEngine())
    with TestClient(app) as client:
        r = client.post("/webhook", content=raw, headers={"x-hub-signature": sig})
        assert r.status_code == 200
        assert r.json().get("queued") == "assigned"


def test_webhook_assignment_to_other_user_ignored(monkeypatch):
    monkeypatch.setattr("archbot.server._resolve_bot_account_id", _fake_bot_id)
    raw, sig = _signed("sekret", _assign_payload(assignee_id="human_2"))
    app = create_app(_settings(), engine=FakeEngine())
    with TestClient(app) as client:
        r = client.post("/webhook", content=raw, headers={"x-hub-signature": sig})
        assert r.status_code == 200 and r.json().get("ignored") is True


def test_webhook_irrelevant_ignored():
    payload = {
        "webhookEvent": "jira:issue_updated",
        "issue": {"id": "1", "key": "ACME-1"},
        "changelog": {"id": "cl_2", "items": [{"field": "labels", "fromString": "", "toString": "bug"}]},
    }
    raw, sig = _signed("sekret", payload)
    app = create_app(_settings(), engine=FakeEngine())
    with TestClient(app) as client:
        r = client.post("/webhook", content=raw, headers={"x-hub-signature": sig})
        assert r.status_code == 200 and r.json().get("ignored") is True


def test_built_assets_are_cached_for_good_and_large_answers_compressed(tmp_path):
    # The dashboard is reached over a VPN: hashed assets are cached by the
    # browser, answers above a KB go gzipped.
    ui = tmp_path / "ui"
    (ui / "_next" / "static" / "chunks").mkdir(parents=True)
    (ui / "index.html").write_text("<html>" + "x" * 4000 + "</html>")
    (ui / "_next" / "static" / "chunks" / "a1b2.js").write_text("console.log(1);" * 200)
    app = create_app(_settings(ui_dir=str(ui)), engine=FakeEngine())
    with TestClient(app) as c:
        asset = c.get("/_next/static/chunks/a1b2.js", headers={"Accept-Encoding": "gzip"})
        assert asset.headers["cache-control"] == "public, max-age=31536000, immutable"
        assert asset.headers.get("content-encoding") == "gzip"
        page = c.get("/", headers={"Accept-Encoding": "gzip"})
        assert "immutable" not in page.headers.get("cache-control", "")
        assert page.headers.get("content-encoding") == "gzip"
