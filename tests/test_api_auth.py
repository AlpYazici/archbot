"""The /api token guard (server.py + api/auth.py): a loopback bind without a
token is open, any other bind needs one unless `api_open`; with a token every /api call — the
SSE stream included — needs the bearer header or the session cookie; /health
and the HMAC webhooks are untouched; login / logout / session; the token is
compared in constant time and never logged."""

import asyncio
import hmac
import logging

import pytest
from fastapi.testclient import TestClient
from test_server import FakeEngine, _assign_payload, _fake_bot_id, _signed
from typer.testing import CliRunner

from archbot import cli
from archbot.api import auth
from archbot.config import Settings
from archbot.server import create_app

TOKEN = "s3cret-api-token"
BEARER = {"Authorization": f"Bearer {TOKEN}"}


def _app(**kw):
    return create_app(Settings(jira_webhook_secret="sekret", **kw), engine=FakeEngine())


def test_loopback_without_a_token_stays_open():
    with TestClient(_app()) as c:
        assert c.get("/api/session").json() == {"ok": True, "token": False}   # no logout to offer


def test_non_loopback_without_a_token_refuses_api():
    with TestClient(_app(host="0.0.0.0")) as c:
        r = c.get("/api/session")
        assert r.status_code == 403 and "ARCHBOT_API_TOKEN" in r.json()["detail"]
        assert c.post("/api/login", json={"token": "x"}).status_code == 403
        assert c.get("/health").status_code == 200


@pytest.mark.parametrize("token", [None, TOKEN])
def test_api_open_serves_any_bind_without_a_sign_in(token):
    # An explicit choice: no sign-in on any bind, a configured token ignored
    # (so the dashboard offers no sign-out).
    with TestClient(_app(host="192.0.2.20", api_open=True, api_token=token)) as c:
        assert c.get("/api/session").json() == {"ok": True, "token": False}


@pytest.mark.parametrize("host", ["127.0.0.1", "192.0.2.20"])
def test_a_token_requires_the_bearer_header_or_the_cookie(host):
    with TestClient(_app(host=host, api_token=TOKEN)) as c:
        r = c.get("/api/session")
        assert r.status_code == 401 and r.headers["www-authenticate"] == "Bearer"
        for bad in ("Bearer wrong", f"Basic {TOKEN}", "Bearer", f"Bearer {TOKEN}x"):
            assert c.get("/api/session", headers={"Authorization": bad}).status_code == 401
        assert c.get("/api/session", headers=BEARER).json() == {"ok": True, "token": True}
        assert c.get("/api/session", headers={"Authorization": f"bearer {TOKEN}"}).status_code == 200
        c.cookies.set(auth.COOKIE, "forged")
        assert c.get("/api/session").status_code == 401
        assert c.get("/api/does-not-exist").status_code == 401       # guard before routing


def test_login_sets_the_session_cookie_and_logout_clears_it():
    with TestClient(_app(api_token=TOKEN)) as c:
        c.headers["Content-Type"] = "application/json"   # as the dashboard sends
        assert c.post("/api/login", json={"token": "wrong"}).status_code == 401
        assert auth.COOKIE not in c.cookies
        r = c.post("/api/login", json={"token": TOKEN})
        assert r.status_code == 200
        cookie = r.headers["set-cookie"].lower()
        assert "httponly" in cookie and "samesite=strict" in cookie and "path=/" in cookie
        assert f"max-age={auth.SESSION_DAYS * 86400}" in cookie  # one sign-in per browser
        assert "secure" not in cookie                    # plain http inside the tailnet
        assert TOKEN.lower() not in cookie               # an HMAC of the token, not the token
        assert c.get("/api/session").status_code == 200  # the cookie alone is enough
        assert c.post("/api/logout").status_code == 200
        assert c.get("/api/session").status_code == 401


def test_the_cookie_is_secure_over_https():
    with TestClient(_app(api_token=TOKEN), base_url="https://testserver") as c:
        assert "secure" in c.post("/api/login", json={"token": TOKEN}).headers["set-cookie"].lower()


def test_login_without_a_configured_token():
    with TestClient(_app()) as c:
        assert c.post("/api/login", json={"token": "x"}).status_code == 400


def test_comparisons_are_constant_time(monkeypatch):
    calls = []
    real = hmac.compare_digest
    monkeypatch.setattr(hmac, "compare_digest", lambda a, b: calls.append(1) or real(a, b))
    with TestClient(_app(api_token=TOKEN)) as c:
        assert c.get("/api/session", headers=BEARER).status_code == 200
        assert calls
        calls.clear()
        assert c.post("/api/login", json={"token": TOKEN}).status_code == 200
        assert calls
        calls.clear()
        assert c.get("/api/session").status_code == 200   # by cookie
        assert calls


def test_health_and_webhooks_are_not_behind_the_token(monkeypatch):
    monkeypatch.setattr("archbot.server._resolve_bot_account_id", _fake_bot_id)
    with TestClient(_app(api_token=TOKEN)) as c:
        assert c.get("/health").status_code == 200
        raw, sig = _signed("sekret", _assign_payload())
        r = c.post("/webhook", content=raw, headers={"x-hub-signature": sig})
        assert r.status_code == 200 and r.json()["queued"] == "assigned"
        # Each webhook keeps its own fail-closed answer (no secret -> 503).
        assert c.post("/webhook/deploy", content=b"{}").status_code == 503
        assert c.post("/webhook/github", content=b"{}").status_code == 503


async def _sse_status(app, cookie: str | None) -> tuple[int, dict]:
    """Status + headers of GET /api/events; the endless stream is then ended
    by a client disconnect."""
    started, sent = asyncio.Event(), []

    async def receive():
        await started.wait()
        return {"type": "http.disconnect"}

    async def send(msg):
        sent.append(msg)
        if msg["type"] == "http.response.start":
            started.set()

    headers = [(b"cookie", cookie.encode())] if cookie else []
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET",
             "scheme": "http", "path": "/api/events", "raw_path": b"/api/events", "root_path": "",
             "query_string": b"", "headers": headers, "client": ("127.0.0.1", 50000),
             "server": ("127.0.0.1", 8787)}
    await asyncio.wait_for(app(scope, receive, send), timeout=10)
    return sent[0]["status"], dict(sent[0]["headers"])


async def test_the_sse_stream_is_guarded_and_takes_the_login_cookie():
    app = _app(api_token=TOKEN)
    with TestClient(app) as c:
        session = c.post("/api/login", json={"token": TOKEN}).cookies[auth.COOKIE]
    assert (await _sse_status(app, None))[0] == 401
    assert (await _sse_status(app, f"{auth.COOKIE}=forged"))[0] == 401
    status, headers = await _sse_status(app, f"{auth.COOKIE}={session}")
    assert status == 200 and headers[b"content-type"].startswith(b"text/event-stream")


def test_the_token_is_never_logged(caplog):
    caplog.set_level(logging.DEBUG)
    with TestClient(_app(api_token=TOKEN)) as c:
        c.post("/api/login", json={"token": "wrong-" + TOKEN})
        c.post("/api/login", json={"token": TOKEN})
        c.get("/api/session", headers=BEARER)
        c.get("/api/session", headers={"Authorization": "Bearer nope"})
    assert TOKEN not in caplog.text


def test_serve_host_override_reaches_the_bind_rule(monkeypatch):
    import uvicorn

    from archbot import server

    seen = {}
    monkeypatch.setattr(server, "create_app", lambda s: seen.setdefault("rule_host", s.host))
    monkeypatch.setattr(uvicorn, "run", lambda app, host, port, log_level, proxy_headers:
                        seen.update(bound=host, proxy_headers=proxy_headers))
    cli.get_settings.cache_clear()
    try:
        r = CliRunner().invoke(cli.app, ["serve", "--host", "0.0.0.0"])
    finally:
        cli.get_settings.cache_clear()
    assert r.exit_code == 0, r.output
    assert seen == {"rule_host": "0.0.0.0", "bound": "0.0.0.0", "proxy_headers": False}


def test_a_change_needs_a_json_body_or_the_client_header():
    """A page of another origin can post a form or an empty body without a
    CORS preflight — never a JSON body or a custom header: a call that
    changes something needs one of those, signed in or not (the API open
    included), so a browser cannot be made to approve or stop blindly."""
    with TestClient(_app(host="192.0.2.20", api_open=True)) as c:
        for r in (c.post("/api/factory/refresh"),
                  c.post("/api/factory/refresh", data={"x": "1"}),
                  c.post("/api/factory/refresh", content=b"x", headers={"Content-Type": "text/plain"})):
            assert r.status_code == 403 and "X-Archbot-Client" in r.json()["detail"]
        assert c.post("/api/factory/refresh", json={}).status_code == 200            # the dashboard
        assert c.post("/api/factory/refresh", headers={"X-Archbot-Client": "cli"}).status_code == 200
        assert c.get("/api/session").status_code == 200                            # reads stay as they are


def test_an_agents_network_never_reaches_the_api(monkeypatch):
    """A request from the sandboxes' docker network is an agent's: refused,
    whatever the sign-in — the API open included."""
    import ipaddress

    from archbot import server

    async def subnets(network):
        assert network == "archbot-sandbox"
        return [ipaddress.ip_network("198.51.100.0/24")]
    monkeypatch.setattr(server, "sandbox_subnets", subnets)
    app = _app(host="192.0.2.20", api_open=True, run_agent_in_container=True,
               agent_container_network="archbot-sandbox")
    with TestClient(app, client=("198.51.100.5", 4000)) as agent:
        r = agent.get("/api/session")
        assert r.status_code == 403 and "sandbox" in r.json()["detail"]
        assert agent.get("/health").status_code == 200                  # not /api
    with TestClient(app, client=("192.0.2.2", 4000)) as admin:
        assert admin.get("/api/session").status_code == 200


def test_a_session_is_the_servers_and_ends_at_sign_out_even_for_a_copy():
    """The cookie is a random session id the server keeps (hashed): a copy
    of it stops working once its browser signs out, and a new token ends
    every session."""
    app = _app(host="192.0.2.20", api_token=TOKEN)
    with TestClient(app) as c:
        session = c.post("/api/login", json={"token": TOKEN}).cookies[auth.COOKIE]
        assert TOKEN not in session and session not in str(app.state.engine.store.settings)
        with TestClient(app) as copy:
            copy.cookies.set(auth.COOKIE, session)
            assert copy.get("/api/session").status_code == 200
            assert c.post("/api/logout", json={}).status_code == 200
            assert copy.get("/api/session").status_code == 401
        second = c.post("/api/login", json={"token": TOKEN}).cookies[auth.COOKIE]
        app.state.settings.api_token = "a-rotated-token"
        c.cookies.set(auth.COOKIE, second)
        assert c.get("/api/session").status_code == 401


def test_a_session_older_than_its_days_is_over(monkeypatch):
    app = _app(host="192.0.2.20", api_token=TOKEN)
    with TestClient(app) as c:
        c.post("/api/login", json={"token": TOKEN})
        assert c.get("/api/session").status_code == 200
        later = auth.time.time() + auth.SESSION_DAYS * 86400 + 1
        monkeypatch.setattr(auth.time, "time", lambda: later)
        assert c.get("/api/session").status_code == 401


def test_a_failed_sign_in_is_logged_without_the_token(caplog):
    with TestClient(_app(host="192.0.2.20", api_token=TOKEN)) as c, caplog.at_level(logging.WARNING):
        c.post("/api/login", json={"token": "guess-" + TOKEN})
    assert "failed sign-in from" in caplog.text and TOKEN not in caplog.text


def test_mapped_and_link_local_addresses_never_pass_the_sandbox_check():
    import ipaddress
    from types import SimpleNamespace

    from archbot.api.auth import _from

    nets = [ipaddress.ip_network("198.51.100.0/24")]
    for host, refused in (("::ffff:198.51.100.5", True), ("fe80::1", True), ("169.254.1.2", True),
                          ("198.51.100.5", True), ("192.0.2.2", False), ("::ffff:192.0.2.2", False)):
        assert _from(SimpleNamespace(client=SimpleNamespace(host=host)), nets) is refused, host


def test_an_unreadable_sandbox_network_fails_closed(monkeypatch):
    from archbot import server

    async def unreadable(network):
        return []
    monkeypatch.setattr(server, "sandbox_subnets", unreadable)
    app = _app(host="192.0.2.20", api_token=TOKEN, run_agent_in_container=True)
    with TestClient(app) as c:
        assert app.state.sandbox_nets == list(server._DOCKER_POOLS)
        assert c.get("/api/session", headers=BEARER).status_code == 200      # testclient's address
