"""Deploy verification: the signed deploy webhook is recorded once; on
success the repo's smoke commands run against DEPLOY_URL and the shipped
issues hear the verdict."""

import asyncio
import hashlib
import hmac
import json
from typing import ClassVar

from fastapi.testclient import TestClient

from archbot.config import Settings
from archbot.models import DeployEvent, IssueContext
from archbot.server import create_app
from archbot.simulation import build_engine


async def test_smoke_pass_and_fail(tmp_path):
    engine, state = await build_engine(tmp_path)
    repo = engine.registry.repos[0]
    state["issues"] = {"X-9": IssueContext(id="x9", identifier="X-9", title="t")}
    repo.smoke = ['test "$DEPLOY_URL" = "https://test.example"', "true"]
    await engine.handle_deploy(DeployEvent(delivery_id="1", repo=repo.key, status="success",
                                           url="https://test.example", issues=["X-9"]))
    assert "smoke checks passed" in state["comments"][-1]
    repo.smoke = ["exit 3"]
    await engine.handle_deploy(DeployEvent(delivery_id="2", repo=repo.key, status="success",
                                           url="https://test.example", issues=["X-9"]))
    assert "smoke checks failed" in state["comments"][-1] and "rc 3" in state["comments"][-1]
    kinds = [e["kind"] for e in await engine.events.events()]
    assert "deploy.verified" in kinds and "deploy.smoke_failed" in kinds


async def test_smoke_commands_get_a_scrubbed_environment(tmp_path, monkeypatch):
    # The smoke commands run on the host: no tracker, GitHub or agent token.
    for var in ("JIRA_BOT_API_TOKEN", "GITHUB_APP_PRIVATE_KEY", "CLAUDE_CODE_OAUTH_TOKEN"):
        monkeypatch.setenv(var, f"{var}-secret-value")
    engine, _ = await build_engine(tmp_path)
    repo = engine.registry.repos[0]
    seen = tmp_path / "smoke-env.txt"
    repo.smoke = [f"env > '{seen}'"]
    await engine.handle_deploy(DeployEvent(delivery_id="1", repo=repo.key, status="success",
                                           url="https://test.example"))
    env = seen.read_text()
    assert "DEPLOY_URL=https://test.example" in env and "PATH=" in env
    assert "secret-value" not in env


async def test_repo_without_smoke_is_ignored(tmp_path):
    engine, state = await build_engine(tmp_path)
    await engine.handle_deploy(DeployEvent(delivery_id="1", repo="demo", status="success"))
    assert state["comments"] == []


def test_deploy_webhook_records_once_and_queues_success(tmp_path):
    from test_github_webhook import FakeEngine as _Base

    class FakeEngine(_Base):
        deploys: ClassVar[list] = []

        async def handle_deploy(self, ev):
            self.deploys.append(ev)

    eng = FakeEngine(str(tmp_path / "e.db"))
    app = create_app(Settings(deploy_webhook_secret="s"), engine=eng)
    body = json.dumps({"delivery_id": "d1", "repo": "demo", "status": "success",
                       "url": "https://t"}).encode()
    sig = "sha256=" + hmac.new(b"s", body, hashlib.sha256).hexdigest()
    with TestClient(app) as c:
        assert c.post("/webhook/deploy", content=body, headers={"x-signature-256": "sha256=x"}).status_code == 401
        assert c.post("/webhook/deploy", content=body, headers={"x-signature-256": sig}).json() == {"ok": True}
        assert c.post("/webhook/deploy", content=body, headers={"x-signature-256": sig}).json()["duplicate"]
    assert len(eng.deploys) == 1


def test_deploy_webhook_fails_closed_without_its_secret(tmp_path):
    from test_github_webhook import FakeEngine

    eng = FakeEngine(str(tmp_path / "e.db"))
    app = create_app(Settings(deploy_webhook_secret=None), engine=eng)
    body = json.dumps({"delivery_id": "d1", "repo": "demo", "status": "success"}).encode()
    # Signed with an empty key: without a secret nothing authenticates.
    sig = "sha256=" + hmac.new(b"", body, hashlib.sha256).hexdigest()
    with TestClient(app) as c:
        assert c.post("/webhook/deploy", content=body,
                      headers={"x-signature-256": sig}).status_code == 503
        assert asyncio.run(eng.events.events(kind_prefix="deploy")) == []
