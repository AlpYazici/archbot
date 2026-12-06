"""GET /api/connections: every external service from in-process and
database state only — ids and order, Jira's contact from the poller,
Confluence's spaces from the last knowledge sync, Slack off by default, the
agent accounts by label only, never a token."""

import asyncio

import pytest
from fastapi.testclient import TestClient

from archbot.poller import Poller
from archbot.profile import KnowledgeProfile
from archbot.runtimes import CLAUDE
from archbot.server import create_app
from archbot.simulation import build_engine

T1, T2, T3 = "2026-10-18T10:00:00+00:00", "2026-10-18T10:01:00+00:00", "2026-10-18T10:02:00+00:00"
ATLASSIAN = {"jira_base_url": "https://example.atlassian.net", "jira_bot_email": "bot@example.com",
             "jira_bot_api_token": "jira-secret"}


def _engine(tmp_path, monkeypatch, **tokens):
    """A real engine with no service configuration from the environment and
    the Claude tokens `tokens` (label → token)."""
    for label, var in CLAUDE.label_vars("oauth").items():
        if label in tokens:
            monkeypatch.setenv(var, tokens[label])
        else:
            monkeypatch.delenv(var, raising=False)

    async def bot_id(settings, projects):
        return "acc-1" if settings.jira_bot_api_token else None
    monkeypatch.setattr("archbot.server._resolve_bot_account_id", bot_id)
    engine, _ = asyncio.run(build_engine(tmp_path / "e"))
    for key in ("jira_bot_email", "jira_bot_api_token", "slack_bot_token", "slack_app_token",
                "github_app_private_key"):
        setattr(engine.settings, key, None)
    for key in ("jira_base_url", "github_app_id", "github_org"):
        setattr(engine.settings, key, "")
    return engine


@pytest.fixture
def engine(tmp_path, monkeypatch):
    return _engine(tmp_path, monkeypatch)


def _client(engine, **settings) -> TestClient:
    """One app per test: its shutdown closes the engine's database."""
    for key, value in settings.items():
        setattr(engine.settings, key, value)
    return TestClient(create_app(engine.settings, engine=engine))


def _services(c) -> dict:
    body = c.get("/api/connections").json()
    assert body["dry_run"] is True
    return {s["id"]: s for s in body["services"]}


def _poll(monkeypatch, status: dict) -> None:
    monkeypatch.setattr(Poller, "status", lambda self: status)


def test_every_service_in_order_and_nothing_configured(engine):
    async def setup():
        for channel, ts in (("C1", "1.0"), ("C1", "2.0"), ("C2", "1.0")):
            await engine.events.record_slack_message({"channel": channel, "ts": ts, "text": "hi"})
    asyncio.run(setup())
    with _client(engine) as c:
        body = c.get("/api/connections").json()
    assert [s["id"] for s in body["services"]] == ["jira", "confluence", "github", "claude", "slack"]
    assert all(set(s) == {"id", "configured", "connected", "last_contact", "last_error",
                          "last_error_at", "details"} for s in body["services"])
    by = {s["id"]: s for s in body["services"]}
    assert (by["jira"]["configured"], by["jira"]["connected"]) == (False, None)
    assert by["jira"]["details"] == {"site": "", "projects": [], "cursor": None, "bot_account": False}
    assert (by["confluence"]["configured"], by["confluence"]["connected"]) == (False, None)
    assert by["confluence"]["details"] == {"spaces": [], "last_sync": None, "writes_analysis": False}
    # GitHub always has the host credentials; polling is off in the tests.
    assert (by["github"]["configured"], by["github"]["connected"]) == (True, None)
    assert by["github"]["details"] == {"auth": "host", "app_id": None, "orgs": [], "repos": 1}
    # Slack is off without its tokens; what was recorded still counts.
    assert (by["slack"]["configured"], by["slack"]["connected"]) == (False, None)
    assert by["slack"]["details"] == {"channel": "", "socket": False, "channels_recorded": 2,
                                      "last_event": None, "reconnects": 0}
    assert (by["claude"]["configured"], by["claude"]["connected"]) == (False, None)


def test_jira_is_connected_until_an_error_comes_after_the_last_poll(engine, monkeypatch):
    asyncio.run(engine.store.set_setting("poll.jira", {"cursor": T2, "floor": T1}))
    _poll(monkeypatch, {"jira": {"last_ok": T2, "last_error": "HTTPError: 502", "last_error_at": T1},
                        "github": {"last_ok": None, "last_error": None, "last_error_at": None}})
    engine.profile.tracker.project_keys = ["ABC"]
    with _client(engine, github_org="org-a, org-b", **ATLASSIAN) as c:
        by = _services(c)
        jira = by["jira"]
        assert (jira["configured"], jira["connected"], jira["last_contact"]) == (True, True, T2)
        assert (jira["last_error"], jira["last_error_at"]) == ("HTTPError: 502", T1)
        assert jira["details"] == {"site": "https://example.atlassian.net", "projects": ["ABC"],
                                   "cursor": T2, "bot_account": True}
        assert by["github"]["connected"] is None
        assert by["github"]["details"]["orgs"] == ["org-a", "org-b"]
        # The same credentials: Confluence is configured, but no sync reached it yet.
        assert (by["confluence"]["configured"], by["confluence"]["connected"]) == (True, None)

        _poll(monkeypatch, {"jira": {"last_ok": T2, "last_error": "HTTPError: 401",
                                     "last_error_at": T3}})
        jira = _services(c)["jira"]
        assert (jira["connected"], jira["last_error"], jira["last_error_at"]) == (
            False, "HTTPError: 401", T3)


def test_confluence_spaces_and_errors_from_the_last_sync(engine):
    engine.profile.knowledge = KnowledgeProfile(confluence_spaces=["ACME", "DOCS", "OPS"])

    async def sync(confluence: dict) -> str:
        await engine.events.record_event("archbot", "archbot.knowledge", origin="agent",
                                         payload={"confluence": confluence, "repos": {}})
        return (await engine.events.events(kind_prefix="archbot.knowledge", limit=1))[0]["ts"]

    async def setup() -> str:
        for pid, space in (("1", "ACME"), ("2", "ACME"), ("3", "DOCS")):
            await engine.events.put_knowledge("confluence", pid, title=pid, url="", version="1",
                                              content="x", meta={"space": space})
        return await sync({"spaces": {"ACME": 2, "DOCS": 1}, "fetched": 3,
                           "errors": ["OPS: no such space", "DOCS/3: HTTP 500"]})
    ts = asyncio.run(setup())
    with _client(engine, **ATLASSIAN) as c:
        conf = _services(c)["confluence"]
        assert (conf["configured"], conf["connected"], conf["last_contact"]) == (True, False, ts)
        assert (conf["last_error"], conf["last_error_at"]) == ("OPS: no such space", ts)
        assert conf["details"] == {"spaces": [{"key": "ACME", "pages": 2, "error": None},
                                              {"key": "DOCS", "pages": 1, "error": "3: HTTP 500"},
                                              {"key": "OPS", "pages": 0, "error": "no such space"}],
                                   "last_sync": ts, "writes_analysis": False}

        # An error that names no space (e.g. no credentials) holds for every space.
        asyncio.run(sync({"errors": ["ConfluenceError: HTTP 401"]}))
        conf = _services(c)["confluence"]
        assert conf["connected"] is False
        assert {s["error"] for s in conf["details"]["spaces"]} == {"ConfluenceError: HTTP 401"}

        ts = asyncio.run(sync({"spaces": {"ACME": 2, "DOCS": 1, "OPS": 0}, "errors": []}))
        conf = _services(c)["confluence"]
        assert (conf["connected"], conf["last_contact"], conf["last_error"]) == (True, ts, None)


def test_claude_accounts_by_label_never_a_token(tmp_path, monkeypatch):
    engine = _engine(tmp_path, monkeypatch, a1="sk-ant-oat01-first-secret",
                     a2="sk-ant-oat01-second-secret")
    asyncio.run(engine.events.record_run(phase="planning", ok=True, job_id="j1"))
    with _client(engine) as c:
        raw = c.get("/api/connections").text
        claude = _services(c)["claude"]
        engine.settings.agent_runtime = "openai"
        openai = _services(c)["claude"]
    assert "secret" not in raw
    assert (claude["configured"], claude["connected"]) == (True, True)
    assert claude["details"]["accounts"] == [
        {"label": "a1", "kind": "oauth", "state": "ok", "active": True},
        {"label": "a2", "kind": "oauth", "state": "ok", "active": False}]
    assert claude["last_contact"] == claude["details"]["last_run"] is not None
    assert claude["details"]["in_container"] is engine.settings.run_agent_in_container
    assert claude["details"]["runtime"] == "Claude"                  # the card's title
    assert openai["details"]["runtime"] == "OpenAI-compatible"
