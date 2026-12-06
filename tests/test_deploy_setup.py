"""Deployment pieces: GitHub App credentials (minted, cached,
env-only), pool-sync of the registered repos, the nightly scheduler's next
run, and the /api bind rule (non-loopback only with a token)."""

import base64
import time
from datetime import UTC, datetime

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from archbot import cli, git_ops, github_auth
from archbot.config import RepoConfig, Settings, get_settings
from archbot.repos import RepoRegistry


def _pem() -> tuple[str, object]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    return pem, key.public_key()


async def _noop() -> None:
    return None


def _app(pem, pub, *, orgs=("acme-org", "acme-labs"), expires="2099-01-01T00:00:00Z"):
    """Mock GitHub API: one installation (and token) per org; returns calls."""
    github_auth.configure(Settings(github_app_id="42", github_app_private_key=pem))
    calls = []
    ids = {o.lower(): 100 + i for i, o in enumerate(orgs)}

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append((req.method, req.url.path))
        claims = jwt.decode(req.headers["Authorization"].split()[1], pub, algorithms=["RS256"])
        assert claims["iss"] == "42"
        parts = req.url.path.strip("/").split("/")
        if parts[0] == "orgs":                              # /orgs/{org}/installation
            return httpx.Response(200, json={"id": ids[parts[1]]}) if parts[1] in ids \
                else httpx.Response(404)
        iid = int(parts[2])                                 # /app/installations/{id}/access_tokens
        return httpx.Response(201, json={"token": f"ghs_{iid}", "expires_at": expires})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client.aclose = _noop      # env() / token() close a client they created themselves
    return client, calls


async def test_token_per_owner_cached_and_env_only():
    pem, pub = _pem()
    client, calls = _app(pem, pub)
    assert await github_auth.token("acme-org", client) == "ghs_100"
    assert await github_auth.token("acme-labs", client) == "ghs_101"
    assert await github_auth.token("acme-org", client) == "ghs_100"          # cached, case-insensitive
    assert calls == [("GET", "/orgs/acme-org/installation"), ("POST", "/app/installations/100/access_tokens"),
                     ("GET", "/orgs/acme-labs/installation"), ("POST", "/app/installations/101/access_tokens")]


async def test_env_carries_the_owner_token_only(monkeypatch):
    pem, pub = _pem()
    client, _ = _app(pem, pub)
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client)
    a, b = await github_auth.env("acme-org"), await github_auth.env("acme-labs")
    assert a["GH_TOKEN"] == "ghs_100" and b["GH_TOKEN"] == "ghs_101"
    assert a["GIT_CONFIG_KEY_0"].endswith(".extraheader")
    assert base64.b64decode(a["GIT_CONFIG_VALUE_0"].split()[-1]) == b"x-access-token:ghs_100"
    assert await github_auth.env(None) == {}                                 # unknown owner: host creds
    monkeypatch.setattr(httpx, "AsyncClient", real)
    github_auth.configure(Settings())
    assert await github_auth.env("acme-org") == {}                           # no app: host credentials


async def test_token_refreshed_shortly_before_expiry():
    pem, pub = _pem()
    soon = datetime.fromtimestamp(time.time() + 120, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    client, calls = _app(pem, pub, expires=soon)
    await github_auth.token("acme-org", client)
    await github_auth.token("acme-org", client)                              # < 5 min left: re-minted
    posts = [c for c in calls if c[0] == "POST"]
    gets = [c for c in calls if c[0] == "GET"]
    assert len(posts) == 2 and len(gets) == 1                                # installation id cached


async def test_a_reinstalled_app_is_looked_up_again():
    """The app reinstalled on an org gets a new installation id: the cached
    one answers 404, and the next token comes from a fresh lookup (not only
    after a restart)."""
    pem, _pub = _pem()
    github_auth.configure(Settings(github_app_id="42", github_app_private_key=pem))
    current, calls = {"id": 100}, []

    def handler(req):
        calls.append((req.method, req.url.path))
        parts = req.url.path.strip("/").split("/")
        if parts[0] == "orgs":
            return httpx.Response(200, json={"id": current["id"]})
        if int(parts[2]) != current["id"]:
            return httpx.Response(404)
        return httpx.Response(201, json={"token": f"ghs_{parts[2]}", "expires_at": "2000-01-01T00:00:00Z"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    assert await github_auth.token("reinstall-org", client) == "ghs_100"
    current["id"] = 200
    assert await github_auth.token("reinstall-org", client) == "ghs_200"      # expired: re-minted
    assert calls[-3:] == [("POST", "/app/installations/100/access_tokens"),
                          ("GET", "/orgs/reinstall-org/installation"),
                          ("POST", "/app/installations/200/access_tokens")]


async def test_app_not_installed_on_owner():
    pem, _ = _pem()
    github_auth.configure(Settings(github_app_id="42", github_app_private_key=pem))

    def handler(req):
        return httpx.Response(404)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    with pytest.raises(github_auth.GitHubAuthError):
        await github_auth.token("other-org", client)


def test_owner_of_urls():
    assert github_auth.owner_of("https://github.com/acme-org/web-app.git") == "acme-org"
    assert github_auth.owner_of("git@github.com:acme-labs/x.git") == "acme-labs"
    assert github_auth.owner_of("https://github.com/acme-labs/x/pull/3") == "acme-labs"
    assert github_auth.owner_of("/tmp/origin.git") is None and github_auth.owner_of(None) is None


async def test_git_gets_the_remote_owners_token_via_env_not_argv(tmp_path, monkeypatch):
    pem, pub = _pem()
    client, _ = _app(pem, pub)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client)
    seen = []

    async def fake_exec(*args, **kw):
        seen.append((args, kw["env"]))
        raise RuntimeError("stop")

    monkeypatch.setattr(git_ops.asyncio, "create_subprocess_exec", fake_exec)
    for remote, tok in (("https://github.com/acme-org/a.git", "ghs_100"),
                        ("https://github.com/acme-labs/b.git", "ghs_101")):
        with pytest.raises(RuntimeError):
            await git_ops.run_git(["clone", remote, "x"], cwd=str(tmp_path),
                                  owner=github_auth.owner_of(remote))
        args, env = seen[-1]
        assert env["GH_TOKEN"] == tok and not any(tok in str(a) for a in args)
    github_auth.configure(Settings())


def test_pool_sync_clones_or_fetches_the_registered_repos(tmp_path, monkeypatch):
    import asyncio

    origin = tmp_path / "origin.git"
    asyncio.run(git_ops.run_git(["init", "--bare", "-b", "main", str(origin)], cwd=str(tmp_path)))
    db = Settings(db_path=str(tmp_path / "archbot.db"))
    for key, remote in (("demo", origin), ("kept", origin), ("gone", "/nonexistent/repo.git")):
        RepoRegistry([]).upsert(RepoConfig(key=key, remote=str(remote), base_branch="main",
                                           local_path=str(tmp_path / "pool" / key)), db)
    monkeypatch.setenv("ARCHBOT_DB_PATH", db.db_path)
    get_settings.cache_clear()
    try:
        r = CliRunner().invoke(cli.app, ["pool-sync"])
        again = CliRunner().invoke(cli.app, ["pool-sync"])            # fetches the clones
    finally:
        get_settings.cache_clear()
    assert r.exit_code == 1 and "!! gone" in r.output and "pool: 2/3 repos ready" in r.output
    assert "pool: 2/3 repos ready" in again.output
    assert (tmp_path / "pool" / "demo" / ".git").exists() and (tmp_path / "pool" / "kept" / ".git").exists()
    assert sorted(x.key for x in RepoRegistry.load(db).repos) == ["demo", "gone", "kept"]   # unchanged


def test_next_nightly():
    now = datetime(2026, 10, 10, 1, 0, tzinfo=UTC)
    assert cli.service.next_nightly(now, 0, 15) == datetime(2026, 10, 11, 0, 15, tzinfo=UTC)
    assert cli.service.next_nightly(now, 3, 0) == datetime(2026, 10, 10, 3, 0, tzinfo=UTC)


def test_non_loopback_bind_serves_api_only_with_a_token():
    from test_server import FakeEngine

    from archbot.server import create_app

    open_bind = create_app(Settings(host="192.0.2.20", jira_webhook_secret="x"), engine=FakeEngine())
    with TestClient(open_bind) as c:
        assert c.get("/api/does-not-exist").status_code == 403    # guard refuses first
    guarded = create_app(Settings(host="192.0.2.20", api_token="t0k",
                                  jira_webhook_secret="x"), engine=FakeEngine())
    with TestClient(guarded) as c:
        assert c.get("/api/does-not-exist").status_code == 401
        assert c.get("/api/does-not-exist", headers={"Authorization": "Bearer t0k"}).status_code == 404
        # Nothing describes /api past the guard.
        assert all(c.get(p).status_code == 404 for p in ("/docs", "/redoc", "/openapi.json"))
