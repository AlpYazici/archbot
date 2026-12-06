"""`doctor` and `simulate` CLI commands.

`doctor` must never crash regardless of what is configured (it only reports),
and its live Jira checks must be exercised without a real network call.
"""

from typing import Self

from typer.testing import CliRunner

from archbot import cli
from archbot.config import Settings
from archbot.jira_client import JiraError

runner = CliRunner()


def test_doctor_skips_live_jira_check_without_credentials(tmp_path, monkeypatch):
    monkeypatch.setenv("ARCHBOT_DB_PATH", str(tmp_path / "archbot.db"))
    monkeypatch.setenv("ARCHBOT_WORKSPACES_ROOT", str(tmp_path / "ws"))
    monkeypatch.delenv("ARCHBOT_JIRA_BASE_URL", raising=False)
    monkeypatch.delenv("JIRA_BOT_EMAIL", raising=False)
    monkeypatch.delenv("JIRA_BOT_API_TOKEN", raising=False)
    monkeypatch.delenv("JIRA_WEBHOOK_SECRET", raising=False)
    cli.get_settings.cache_clear()

    result = runner.invoke(cli.app, ["doctor"])

    assert result.exit_code == 0, result.output
    assert "Jira bot email in env" in result.output
    assert "Jira webhook secret" in result.output
    assert "skipped — base URL/credentials missing above" in result.output
    assert "archbot.db not found" in result.output and not (tmp_path / "archbot.db").exists()


def test_doctor_lists_the_registered_repos(tmp_path, monkeypatch):
    from archbot.config import RepoConfig
    from archbot.repos import RepoRegistry

    db = Settings(db_path=str(tmp_path / "archbot.db"))
    RepoRegistry([]).upsert(RepoConfig(key="demo", remote="r", local_path="/x"), db)
    monkeypatch.setenv("ARCHBOT_DB_PATH", db.db_path)
    monkeypatch.setenv("ARCHBOT_WORKSPACES_ROOT", str(tmp_path / "ws"))
    cli.get_settings.cache_clear()
    try:
        out = runner.invoke(cli.app, ["doctor"]).output
    finally:
        cli.get_settings.cache_clear()
    assert "✅ repos  — 1 repo(s): demo" in out


def test_doctor_checks_each_repos_remote_and_base_branch(tmp_path, monkeypatch):
    import subprocess

    from archbot.config import RepoConfig
    from archbot.repos import RepoRegistry

    origin = tmp_path / "origin"
    subprocess.run(["git", "init", "-q", "-b", "test", str(origin)], check=True)
    subprocess.run(["git", "-C", str(origin), "commit", "-q", "--allow-empty", "-m", "base"],
                   check=True, env={"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                                    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
                                    "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin"})
    db = Settings(db_path=str(tmp_path / "archbot.db"))
    for key, remote, base in (("ok", str(origin), "test"), ("nobase", str(origin), "main"),
                              ("gone", str(tmp_path / "missing"), "test")):
        RepoRegistry([]).upsert(RepoConfig(key=key, remote=remote, local_path="/x",
                                           base_branch=base), db)
    monkeypatch.setenv("ARCHBOT_DB_PATH", db.db_path)
    monkeypatch.setenv("ARCHBOT_WORKSPACES_ROOT", str(tmp_path / "ws"))
    cli.get_settings.cache_clear()
    try:
        out = runner.invoke(cli.app, ["doctor"]).output
    finally:
        cli.get_settings.cache_clear()
    assert "✅ repo ok  — base `test` at " in out
    assert "❌ repo nobase  — base branch `main` not found on the remote" in out
    assert "❌ repo gone  — no access: " in out


async def test_jira_checks_reports_auth_and_project_access(monkeypatch, capsys):
    class FakeResponse:
        def __init__(self, data: dict) -> None:
            self._data = data

        def json(self) -> dict:
            return self._data

    class FakeJiraClient:
        def __init__(self, settings) -> None:
            self.settings = settings

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *exc: object) -> None:
            return None

        async def me(self) -> str:
            return "acc-1"

        async def _request(self, method: str, path: str, **kw):
            assert path == "/rest/api/3/project/search"
            return FakeResponse({"values": [{"key": "ACME"}]})

    monkeypatch.setattr("archbot.jira_client.JiraClient", FakeJiraClient)
    settings = Settings(
        jira_base_url="https://example.atlassian.net",
        jira_bot_email="bot@x.com",
        jira_bot_api_token="tok",
    )

    await cli.doctor._jira_checks(settings, ["ACME"])

    out = capsys.readouterr().out
    assert "accountId=acc-1" in out
    assert "project access (ACME)" in out
    assert "❌" not in out


async def test_jira_checks_flags_missing_project_access(monkeypatch, capsys):
    class FakeResponse:
        def json(self) -> dict:
            return {"values": []}  # bot has access to nothing

    class FakeJiraClient:
        def __init__(self, settings) -> None:
            pass

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *exc: object) -> None:
            return None

        async def me(self) -> str:
            return "acc-1"

        async def _request(self, method: str, path: str, **kw):
            return FakeResponse()

    monkeypatch.setattr("archbot.jira_client.JiraClient", FakeJiraClient)
    settings = Settings(
        jira_base_url="https://example.atlassian.net",
        jira_bot_email="bot@x.com",
        jira_bot_api_token="tok",
    )

    await cli.doctor._jira_checks(settings, ["ACME"])

    out = capsys.readouterr().out
    assert "no access to: ACME" in out
    assert "❌" in out


async def test_jira_checks_project_access_failure_does_not_relabel_auth(monkeypatch, capsys):
    """me() succeeds but the project-search call itself fails (e.g. a 403) —
    the auth line must stay reported as successful, and the failure must be
    labeled as project access, not re-reported as an auth failure."""

    class FakeJiraClient:
        def __init__(self, settings) -> None:
            pass

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *exc: object) -> None:
            return None

        async def me(self) -> str:
            return "acc-1"

        async def _request(self, method: str, path: str, **kw):
            raise JiraError(f"{method} {path} -> HTTP 403: no access")

    monkeypatch.setattr("archbot.jira_client.JiraClient", FakeJiraClient)
    settings = Settings(
        jira_base_url="https://example.atlassian.net",
        jira_bot_email="bot@x.com",
        jira_bot_api_token="tok",
    )

    await cli.doctor._jira_checks(settings, ["ACME"])

    out = capsys.readouterr().out
    assert "✅ Jira auth (GET /myself)" in out
    assert "accountId=acc-1" in out
    assert "❌ project access (ACME)" in out
    assert "HTTP 403" in out


def test_simulate_prints_jira_transcript():
    result = runner.invoke(cli.app, ["simulate"])

    assert result.exit_code == 0, result.output
    assert "Jira comment #1" in result.output
    assert "final phase: done" in result.output


def test_doctor_lists_claude_account_labels_never_values(tmp_path, monkeypatch):
    monkeypatch.setenv("ARCHBOT_DB_PATH", str(tmp_path / "archbot.db"))
    monkeypatch.setenv("ARCHBOT_WORKSPACES_ROOT", str(tmp_path / "ws"))
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "tok-secret-one")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN_2", "tok-secret-two")
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN_3", raising=False)
    cli.get_settings.cache_clear()

    out = runner.invoke(cli.app, ["doctor"]).output

    assert "Claude accounts  — a1 (oauth), a2 (oauth)" in out
    assert "tok-secret" not in out
