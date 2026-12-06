"""The CLI's API client commands (client.py): text and --json output, exit
codes and one-line errors, issue-key resolution, the token only ever in the
bearer header — against a canned API (httpx MockTransport) and end to end
against the real app behind the token guard."""

import asyncio
import json
import logging

import httpx
import pytest
from fastapi.testclient import TestClient
from test_api import FakeEngine
from typer.testing import CliRunner

from archbot import cli, client
from archbot.config import Settings
from archbot.models import Job, Phase
from archbot.projects import Projects
from archbot.repos import RepoRegistry
from archbot.server import create_app
from archbot.store import JobStore

TOKEN = "cli-s3cret-token"
URL = "http://192.0.2.1:8787"
runner = CliRunner()


def _job(id="10001:api", key="DEMO-1", phase="awaiting_approval", repo="api", **kw) -> dict:
    return {"id": id, "issue_identifier": key, "title": f"Title of {key}", "repo_key": repo,
            "base_branch": "main", "branch": None, "phase": phase, "pr_url": None,
            "issue_url": f"https://tracker.example/{key}", "error": None, "summary": None,
            "plan_text": None, "questions": [], "steps": [], "verify_attempts": 0,
            "review_verdict": None, "risk_class": None, "gate_since": None, "queue_reason": None,
            "usage_total": {"cost_usd": 0.25, "runs": 2}, "updated_at": "2026-10-18T08:00:00+00:00",
            **kw}


@pytest.fixture
def api(monkeypatch):
    """A canned API: `routes["GET /api/x"] = body` or `(status, body)`;
    `seen` records every request."""
    routes, seen = {}, []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        out = routes.get(f"{req.method} {req.url.path}", (404, {"detail": "not found"}))
        status, body = out if isinstance(out, tuple) else (200, out)
        return httpx.Response(status, json=body)

    real = client.Client
    monkeypatch.setattr(client, "Client", lambda: real(transport=httpx.MockTransport(handler)))
    monkeypatch.setenv("ARCHBOT_API_TOKEN", TOKEN)
    monkeypatch.setenv("ARCHBOT_URL", URL)
    return routes, seen


def _run(*args):
    r = runner.invoke(cli.app, list(args))
    assert TOKEN not in r.output and TOKEN not in (r.stderr or "")
    return r


def test_status_text_and_json(api):
    routes, seen = api
    routes["GET /api/status"] = {"dry_run": True, "backend": "container", "repos": 3, "jobs": 4,
                                 "usage_today": {"cost_usd": 1.5, "runs": 3}}
    routes["GET /api/factory/health"] = {"paused": False, "observer_stale": True, "last_observer": None,
                                         "poll": {"jira": {"last_error": "HTTPError: 503", "last_error_at": None}}}
    routes["GET /api/jobs"] = [_job(phase=p) for p in ("planning", "awaiting_approval", "pr_open", "queued")]
    routes["GET /api/accounts"] = {"accounts": [
        {"label": "a1", "active": True, "state": "ok", "until": None,
         "five_hour": {"utilization": 0.42}, "seven_day": {"utilization": None}}]}
    r = _run("status")
    assert r.exit_code == 0, r.output
    for line in ("paused     no", "dry run    yes", "live runs  1", "waiting    1 at the approval gate",
                 "queued     1", "open PRs   1", "$1.50 in 3 run(s)", "observer   stale",
                 "poll jira  HTTPError: 503", f"archbot at {URL}"):
        assert line in r.output
    assert "a1  active  ok" in r.output and "5h  42%" in r.output and "7d    -" in r.output
    data = json.loads(_run("status", "--json").output)
    assert data["counts"] == {"live": 1, "waiting": 1, "queued": 1, "pr_open": 1}
    assert {req.headers["authorization"] for req in seen} == {f"Bearer {TOKEN}"}
    assert {req.headers["x-archbot-client"] for req in seen} == {"cli"}


def test_jobs_filters_repo_and_json(api):
    routes, _ = api
    routes["GET /api/jobs"] = [
        _job("1:api", "DEMO-1", "planning"), _job("2:web", "DEMO-2", "awaiting_approval", repo="web"),
        _job("3:api", "DEMO-3", "done"), _job("4:api", "DEMO-4", "queued"),
        _job("5:api", "DEMO-5", "error")]
    out = _run("jobs").output
    assert out.splitlines()[0].split() == ["ID", "ISSUE", "PHASE", "REPO", "UPDATED", "TITLE"]
    assert len(out.splitlines()) == 6
    ids = lambda *a: [j["id"] for j in json.loads(_run("jobs", "--json", *a).output)]
    assert ids("--filter", "active") == ["1:api"]
    assert ids("--filter", "waiting") == ["2:web"]
    assert ids("--filter", "queued") == ["4:api"]
    assert ids("--filter", "finished") == ["3:api", "5:api"]
    assert ids("--repo", "web") == ["2:web"]
    assert _run("jobs", "--filter", "waiting", "--repo", "api").output.strip() == "no jobs"
    bad = _run("jobs", "--filter", "bogus")
    assert bad.exit_code == 1 and "unknown filter" in bad.stderr


def test_job_by_id_or_issue_key(api):
    routes, _ = api
    full = _job(branch="arch-bot/DEMO-1-x", summary="Adds a check.", questions=["Which env?"],
                plan_text="## Plan\n1. edit a.py", gate_since="2026-10-18T07:00:00+00:00",
                steps=[{"kind": "tool", "tool": "Edit", "text": f"src/{i}.py", "phase": "planning"}
                       for i in range(12)])
    routes["GET /api/jobs/10001:api"] = full
    routes["GET /api/jobs"] = [full, _job("2:a", "DEMO-2"), _job("2:b", "DEMO-2")]
    by_id = _run("job", "10001:api").output
    assert by_id == _run("job", "demo-1").output      # issue key, case-insensitive
    assert by_id.startswith("DEMO-1  Title of DEMO-1")
    for part in ("awaiting_approval (gate opened", "main -> arch-bot/DEMO-1-x", "Adds a check.",
                 "  - Which env?", "## Plan\n1. edit a.py", "Last steps (10 of 12)", "[planning] Edit: src/11.py"):
        assert part in by_id
    assert "src/1.py" not in by_id
    assert json.loads(_run("job", "DEMO-1", "--json").output)["id"] == "10001:api"
    many = _run("job", "DEMO-2")
    assert many.exit_code == 1 and "2:a, 2:b" in many.stderr and "pass one id" in many.stderr
    none = _run("job", "DEMO-9")
    assert none.exit_code == 1 and "no job 'DEMO-9'" in none.stderr


def test_actions(api):
    routes, seen = api
    routes["GET /api/jobs/10001:api"] = _job()
    routes["GET /api/jobs/7:api"] = _job("7:api", "DEMO-7", "implementing")
    routes["POST /api/jobs/10001:api/approve"] = {"queued": True}
    routes["POST /api/jobs/10001:api/message"] = {"queued": True}
    routes["POST /api/jobs/7:api/message"] = {"queued": True}
    routes["POST /api/jobs/7:api/stop"] = {"result": "stopping"}
    routes["POST /api/jobs/7:api/approve"] = (409, {"detail": "job is implementing, not awaiting approval"})

    def last_post():
        req = [r for r in seen if r.method == "POST"][-1]
        return req.url.path, json.loads(req.content) if req.content else None

    assert _run("approve", "10001:api").output.strip() == "approval queued for DEMO-1 (10001:api)"
    assert last_post() == ("/api/jobs/10001:api/approve", None)
    assert "change request sent to DEMO-1" in _run("changes", "10001:api", "use the v2 API").output
    assert last_post() == ("/api/jobs/10001:api/message", {"message": "use the v2 API"})
    assert _run("say", "7:api", "keep it small").output.strip() == "message queued for DEMO-7 (7:api)"
    assert last_post() == ("/api/jobs/7:api/message", {"message": "keep it small"})
    assert _run("stop", "7:api").output.strip() == "DEMO-7 (7:api): stopping"
    n = len(seen)
    refused = _run("changes", "7:api", "x")
    assert refused.exit_code == 1 and "not awaiting approval" in refused.stderr
    assert all(r.method == "GET" for r in seen[n:])          # nothing sent
    conflict = _run("approve", "7:api")
    assert conflict.exit_code == 1
    assert conflict.stderr.strip() == "error: 409 job is implementing, not awaiting approval"


def test_prs_by_state(api):
    routes, _ = api
    gh = lambda state, draft=False: {"state": state, "draft": draft, "ci": "success", "review": None}
    routes["GET /api/prs"] = {"errors": ["owner/x: GitHub unreachable"], "prs": [
        {"job_id": "1:api", "issue_identifier": "DEMO-1", "title": "One", "repo_key": "api",
         "pr_url": "https://github.example/o/api/pull/1", "number": 1, "github": gh("open", True)},
        {"job_id": "2:api", "issue_identifier": "DEMO-2", "title": "Two", "repo_key": "api",
         "pr_url": "https://github.example/o/api/pull/2", "number": 2, "github": gh("merged")},
        {"job_id": "3:x", "issue_identifier": "DEMO-3", "title": "Three", "repo_key": "x",
         "pr_url": "https://github.example/o/x/pull/3", "number": 3, "github": None}]}
    out = _run("prs").output
    assert "#1" in out and "open draft" in out and "#2" not in out
    assert "note: owner/x: GitHub unreachable" in out
    assert "#3" in _run("prs", "--state", "all").output
    assert [p["number"] for p in json.loads(_run("prs", "--state", "merged", "--json").output)["prs"]] == [2]
    assert _run("prs", "--state", "closed").output.startswith("no closed PRs")


def test_http_errors_are_one_line_with_a_hint(api, monkeypatch):
    routes, _ = api
    routes["GET /api/jobs"] = (401, {"detail": "API token required"})
    r = _run("jobs")
    assert r.exit_code == 1 and "the server rejected ARCHBOT_API_TOKEN" in r.stderr
    monkeypatch.delenv("ARCHBOT_API_TOKEN")
    r = _run("jobs")
    assert r.exit_code == 1 and "set ARCHBOT_API_TOKEN in the environment" in r.stderr
    routes["GET /api/jobs"] = (500, {"detail": "boom\nsecond line"})
    r = _run("jobs")
    assert r.exit_code == 1 and r.stderr == "error: 500 boom second line\n"


def test_unreachable_server_hints_at_the_url(monkeypatch):
    def refuse(req):
        raise httpx.ConnectError("connection refused", request=req)

    real = client.Client
    monkeypatch.setattr(client, "Client", lambda: real(transport=httpx.MockTransport(refuse)))
    monkeypatch.setenv("ARCHBOT_API_TOKEN", TOKEN)
    monkeypatch.setenv("ARCHBOT_URL", URL + "/")
    r = _run("status")
    assert r.exit_code == 1 and r.stdout == ""
    assert r.stderr.strip() == (f"error: cannot reach {URL} (ConnectError) — "
                                "check ARCHBOT_URL and that the VPN is up")


def test_default_url():
    with client.Client() as c:
        assert c.url == "http://127.0.0.1:8787"


def _bridge(tc: TestClient) -> httpx.MockTransport:
    """Routes the CLI's requests into the real app (TestClient)."""
    def handler(req: httpx.Request) -> httpx.Response:
        headers = {k: v for k, v in req.headers.items()
                   if k in ("authorization", "content-type", "x-archbot-client")}
        r = tc.request(req.method, req.url.raw_path.decode(), headers=headers, content=req.content)
        return httpx.Response(r.status_code, headers={"content-type": r.headers["content-type"]},
                              content=r.content)
    return httpx.MockTransport(handler)


def test_end_to_end_against_the_guarded_app(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    store = JobStore(str(tmp_path / "s.db"))
    asyncio.run(store.save(Job(id="10001:api", issue_id="10001", issue_identifier="DEMO-1",
                               title="Guarded", repo_key="api", phase=Phase.AWAITING_APPROVAL)))
    settings = Settings(host="192.0.2.20", api_token=TOKEN, db_path=str(tmp_path / "s.db"))
    engine = FakeEngine(store, RepoRegistry([]))
    engine.projects = Projects.open(settings)
    app = create_app(settings, engine=engine)
    real = client.Client
    with TestClient(app) as tc:
        monkeypatch.setattr(client, "Client", lambda: real(transport=_bridge(tc)))
        monkeypatch.setenv("ARCHBOT_API_TOKEN", TOKEN)
        ok = _run("jobs", "--filter", "waiting")
        assert ok.exit_code == 0 and "DEMO-1" in ok.output and "Guarded" in ok.output
        assert _run("job", "DEMO-1").output.startswith("DEMO-1  Guarded")
        monkeypatch.setenv("ARCHBOT_API_TOKEN", "wrong")
        assert "rejected ARCHBOT_API_TOKEN" in _run("jobs").stderr
        monkeypatch.delenv("ARCHBOT_API_TOKEN")
        assert "set ARCHBOT_API_TOKEN" in _run("jobs").stderr
    assert TOKEN not in caplog.text
