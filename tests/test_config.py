"""ARCHBOT_* variables no setting reads fail closed: `config.unknown_env`
names them, `archbot serve` and `archbot scheduler` refuse to start,
`archbot doctor` fails the check. Every variable the project documents or sets passes."""

import os
import re
from pathlib import Path

import uvicorn
from typer.testing import CliRunner

from archbot import cli
from archbot.config import OTHER_ENV, Settings, unknown_env

ROOT = Path(__file__).resolve().parent.parent
# Read while pytest imports this module: conftest's state guard is in force by then.
_DB_PATH_AT_IMPORT = Settings().db_path
# A name, not a glob like `ARCHBOT_GIT_AUTHOR_*`.
_VAR = re.compile(r"ARCHBOT_[A-Z0-9_]+\b(?!\*)")


def test_no_test_reaches_the_real_state_directory():
    # Not even code that runs when a test module is imported, before any fixture.
    real = Path.home() / ".archbot"
    for path in (_DB_PATH_AT_IMPORT, Settings().db_path):
        assert real not in Path(path).parents, path


def _documented() -> set[str]:
    """The ARCHBOT_* names in the docs (CONFIG.md's tables among them), the
    deployment files (compose, env example, Dockerfiles, scripts), the CI
    workflows and the package — except config.py, which holds OTHER_ENV."""
    files = [*(ROOT / "docs").glob("*.md"), ROOT / "Dockerfile",
             *(p for p in (ROOT / "deploy").rglob("*") if p.is_file()),
             *(ROOT / ".github" / "workflows").glob("*.yml"),
             *(p for p in (ROOT / "archbot").rglob("*.py") if p != ROOT / "archbot" / "config.py")]
    return {m for f in files for m in _VAR.findall(f.read_text(errors="replace"))}


def test_an_unknown_variable_is_named_whatever_its_case():
    env = {"ARCHBOT_DRY_RUN": "false", "archbot_dry_run": "false", "PATH": "/bin",
           "ARCHBOT_JIRA_BOT_EMAIL": "x", "ARCHBOT_URL": "http://h",
           "ARCHBOT_CONTAINER_MODE": "true", "archbot_dry_runn": "false"}
    assert unknown_env(env) == ["ARCHBOT_CONTAINER_MODE", "archbot_dry_runn"]


def test_every_variable_the_project_documents_or_sets_is_accepted():
    names = _documented()
    assert {"ARCHBOT_DRY_RUN", "ARCHBOT_DATA", "ARCHBOT_GUARD_DENY", "ARCHBOT_URL"} <= names
    assert unknown_env(dict.fromkeys(names, "")) == []
    # And the list of the other variables holds only what the project documents or sets.
    assert OTHER_ENV <= names, sorted(OTHER_ENV - names)


def test_the_test_suites_own_environment_passes():
    assert unknown_env(os.environ) == []


def _serve(monkeypatch) -> tuple[str, int, list]:
    started = []
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: started.append(k))
    cli.get_settings.cache_clear()
    try:
        result = CliRunner().invoke(cli.app, ["serve"])
    finally:
        cli.get_settings.cache_clear()
    return result.output, result.exit_code, started


def test_serve_refuses_to_start_with_an_unknown_variable_and_never_prints_its_value(monkeypatch):
    monkeypatch.setenv("ARCHBOT_RUN_IN_CONTAINER", "value-never-printed")
    out, code, started = _serve(monkeypatch)
    assert code == 1 and not started
    assert "ARCHBOT_RUN_IN_CONTAINER" in out and "value-never-printed" not in out


def test_scheduler_refuses_to_start_with_an_unknown_variable(monkeypatch):
    steps = []
    monkeypatch.setattr(cli.service.subprocess, "run", lambda argv, **kw: steps.append(argv))
    monkeypatch.setenv("ARCHBOT_RUN_IN_CONTAINER", "true")
    result = CliRunner().invoke(cli.app, ["scheduler", "--once"])
    assert result.exit_code == 1 and not steps
    assert "ARCHBOT_RUN_IN_CONTAINER" in result.output


def test_serve_starts_with_known_variables_only(monkeypatch):
    out, code, started = _serve(monkeypatch)
    assert code == 0 and len(started) == 1, out


def test_doctor_fails_the_check_naming_the_unknown_variables(tmp_path, monkeypatch):
    monkeypatch.setenv("ARCHBOT_DB_PATH", str(tmp_path / "archbot.db"))
    monkeypatch.setenv("ARCHBOT_WORKSPACES_ROOT", str(tmp_path / "ws"))
    monkeypatch.setattr(cli.doctor, "_cmd", lambda args: (False, ""))
    cli.get_settings.cache_clear()
    try:
        clean = CliRunner().invoke(cli.app, ["doctor"]).output
        monkeypatch.setenv("ARCHBOT_POOL_PATH", "/x")
        out = CliRunner().invoke(cli.app, ["doctor"]).output
    finally:
        cli.get_settings.cache_clear()
    assert "✅ ARCHBOT_* variables" in clean
    assert "❌ ARCHBOT_* variables  — unknown: ARCHBOT_POOL_PATH" in out
