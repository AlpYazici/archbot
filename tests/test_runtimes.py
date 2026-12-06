"""The agent runtime table (runtimes.py) and the `agent_runtime` setting: the
claude entry carries exactly the Claude CLI's credential variables, session
layout and executable; the openai entry is wired through the pool, the
runner, the container and the doctor."""

import asyncio
import dataclasses
import json
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError
from test_agent_cli import AGENT, FakeApi, reply
from typer.testing import CliRunner

from archbot import accounts, cli, runtimes
from archbot.accounts import AccountPool
from archbot.agent_execution import session_exists
from archbot.agent_runner import AgentRunner
from archbot.config import Settings
from archbot.container import scrubbed_env
from archbot.instance import InstanceConfig
from archbot.models import AgentResult, IssueContext, Job, Phase
from archbot.policy import Accounts
from archbot.server import create_app
from archbot.simulation import build_engine
from archbot.store import JobStore

SID = "0b7e2c1a-5d3f-4c2e-9a10-3f2b1c0d9e8f"


def _credential_vars() -> list[str]:
    """Every runtime's credential variables, all labels."""
    return [var for r in runtimes.RUNTIMES.values() for kind in r.credentials
            for var in r.label_vars(kind).values()]


def test_the_claude_entry_holds_the_claude_cli_credential_variables():
    claude = runtimes.get("claude")
    assert claude is runtimes.CLAUDE and list(runtimes.RUNTIMES) == ["claude", "openai"]
    assert claude.exe == "claude" and claude.title == "Claude"
    assert not claude.container_only and not claude.model_required
    # oauth first: a label with both kinds set uses its OAuth token
    assert list(claude.credentials.items()) == [("oauth", "CLAUDE_CODE_OAUTH_TOKEN"),
                                                ("api-key", "ANTHROPIC_API_KEY")]
    assert claude.label_vars("oauth") == {"a1": "CLAUDE_CODE_OAUTH_TOKEN",
                                          "a2": "CLAUDE_CODE_OAUTH_TOKEN_2",
                                          "a3": "CLAUDE_CODE_OAUTH_TOKEN_3"}
    assert claude.label_vars("api-key") == {"a1": "ANTHROPIC_API_KEY", "a2": "ANTHROPIC_API_KEY_2",
                                            "a3": "ANTHROPIC_API_KEY_3"}
    assert claude.env == () and Settings().runtime_env == {}
    assert claude.models == ("fable", "opus", "sonnet")


def test_an_unknown_runtime_names_the_known_ones():
    with pytest.raises(ValueError, match=r"unknown agent runtime 'codex'; known: claude"):
        runtimes.get("codex")


def test_the_setting_defaults_to_claude_and_rejects_an_unknown_name(monkeypatch):
    monkeypatch.delenv("ARCHBOT_AGENT_RUNTIME", raising=False)
    s = Settings()
    assert s.agent_runtime == "claude" and s.runtime is runtimes.CLAUDE
    monkeypatch.setenv("ARCHBOT_AGENT_RUNTIME", "claude")
    assert Settings().runtime is runtimes.CLAUDE
    monkeypatch.setenv("ARCHBOT_AGENT_RUNTIME", "codex")
    with pytest.raises(ValidationError, match=r"unknown agent runtime 'codex'; known: claude"):
        Settings()
    with pytest.raises(ValidationError, match="known: claude"):
        Settings(agent_runtime="")


def _claude_transcript(agent_home: str, session_id: str) -> bool:
    """A Claude CLI session transcript: `projects/<dir>/<id>.jsonl`."""
    return any(Path(agent_home, "projects").glob(f"*/{session_id}.jsonl"))


@pytest.mark.parametrize("rel, found", [
    (f"projects/-workspace/{SID}.jsonl", True),
    (f"projects/p/{SID}.jsonl", True),
    (f"projects/{SID}.jsonl", False),
    (f"projects/p/q/{SID}.jsonl", False),
    (f"projects/p/{SID}.json", False),
    (f"projects/p/{SID}.jsonl.bak", False),
    ("projects/p/another-session.jsonl", False),
    (f"{SID}.jsonl", False),
    (f"other/p/{SID}.jsonl", False),
    (f"agent-sessions/{SID}.jsonl", False),
    (None, False),
])
def test_the_session_pattern_accepts_exactly_the_claude_transcript(tmp_path, rel, found):
    home = tmp_path / "home"
    if rel:
        (home / rel).parent.mkdir(parents=True)
        (home / rel).write_text("{}\n")
    assert session_exists(str(home), SID, runtimes.CLAUDE) is found
    assert _claude_transcript(str(home), SID) is found


def test_container_wrap_runs_the_runtimes_executable_and_names_its_variables(monkeypatch, tmp_path):
    for var in _credential_vars():
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "tok")
    r = AgentRunner(Settings(run_agent_in_container=True, docker_image="img:1",
                             sandbox_cache_dir=str(tmp_path / "c")))
    cmd = r.build_command("S", "Read", "low", "/workspace", "dontAsk")
    argv = r._container_wrap(cmd, str(tmp_path / "wd"), "n")
    assert argv[argv.index("img:1") + 1] == "claude"
    with pytest.raises(RuntimeError,
                       match="account a3: CLAUDE_CODE_OAUTH_TOKEN_3 or ANTHROPIC_API_KEY_3,"):
        r._container_wrap(cmd, str(tmp_path / "wd"), "n", account="a3")
    # the executable is the active runtime's, not a literal
    monkeypatch.setitem(runtimes.RUNTIMES, "claude",
                        dataclasses.replace(runtimes.CLAUDE, exe="other-agent"))
    argv = r._container_wrap(cmd, str(tmp_path / "wd"), "n")
    assert argv[argv.index("img:1") + 1] == "other-agent"


def test_doctor_names_the_runtimes_credential_variables_without_an_account(tmp_path, monkeypatch):
    for var in _credential_vars():
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("ARCHBOT_DB_PATH", str(tmp_path / "archbot.db"))
    monkeypatch.setenv("ARCHBOT_WORKSPACES_ROOT", str(tmp_path / "ws"))
    cli.get_settings.cache_clear()
    out = CliRunner().invoke(cli.app, ["doctor"]).output
    assert ("none — set CLAUDE_CODE_OAUTH_TOKEN or ANTHROPIC_API_KEY (and _2 / _3)"
            " in the environment") in out


# ---------------- the openai runtime ----------------

OPENAI_KEYS = {"OPENAI_API_KEY": "fake-openai-key-one-0123456789",
               "OPENAI_API_KEY_2": "fake-openai-key-two-0123456789",
               "OPENAI_API_KEY_3": "fake-openai-key-three-0123456789"}
CLAUDE_SECRETS = {"CLAUDE_CODE_OAUTH_TOKEN": "claude-token-secret-0123456789",
                  "ANTHROPIC_API_KEY": "anthropic-key-secret-0123456789"}
# The names of every credential and runtime variable (the host's other
# CLAUDE_* variables are no credential and pass).
CREDENTIAL_PREFIXES = ("OPENAI", "ANTHROPIC", "CLAUDE_CODE_OAUTH")


def _issue() -> IssueContext:
    return IssueContext(id="i", identifier="ACME-1", title="t", description="", labels=[])


def _openai(tmp_path, **kw) -> Settings:
    base = {"agent_runtime": "openai", "openai_base_url": "https://llm.example.com/v1",
            "openai_model": "model-x", "run_agent_in_container": True, "docker_image": "img:1",
            "sandbox_cache_dir": str(tmp_path / "c")}
    return Settings(**{**base, **kw})


@pytest.fixture
def keys(monkeypatch):
    """Every runtime's credentials set: the openai one on a1 / a2 / a3,
    the claude ones on a1."""
    for var in _credential_vars():
        monkeypatch.delenv(var, raising=False)
    for var, value in {**OPENAI_KEYS, **CLAUDE_SECRETS}.items():
        monkeypatch.setenv(var, value)


def test_the_openai_entry_and_its_settings(tmp_path):
    openai = runtimes.get("openai")
    assert openai is runtimes.OPENAI and openai.exe == "archbot-agent"
    assert openai.label_vars("openai") == {"a1": "OPENAI_API_KEY", "a2": "OPENAI_API_KEY_2",
                                           "a3": "OPENAI_API_KEY_3"}
    assert list(openai.credentials) == ["openai"] and openai.models == ()
    assert openai.sessions == "agent-sessions/{sid}.jsonl"
    assert openai.container_only and openai.model_required
    s = _openai(tmp_path)
    assert s.runtime is openai and s.agent_model == "model-x"
    assert s.runtime_env == {"OPENAI_BASE_URL": "https://llm.example.com/v1",
                             "OPENAI_MODEL": "model-x"}
    # the default base URL; an unset model is left out (and refused at run time)
    s = Settings(agent_runtime="openai", claude_model="opus")
    assert s.runtime_env == {"OPENAI_BASE_URL": "https://api.openai.com/v1"}
    assert s.agent_model is None                          # claude_model is the claude runtime's
    assert Settings(claude_model="opus").agent_model == "opus"
    # compose's empty value: the agent's own default applies
    assert Settings(agent_runtime="openai", openai_base_url="").runtime_env == {}


def test_the_default_base_url_is_written_once():
    # archbot-agent's DEFAULT_BASE_URL is the one place: the settings import
    # it and the deploy files leave the variable empty.
    root = Path(__file__).resolve().parent.parent
    files = [*(root / "archbot").rglob("*.py"), *(root / "deploy" / "compose").glob("*")]
    holders = [f.name for f in files if f.is_file() and "api.openai.com" in f.read_text()]
    assert holders == ["agent_cli.py"]


def test_the_pool_holds_the_active_runtimes_credentials_only(keys, monkeypatch):
    assert accounts.configured(runtimes.OPENAI) == ["a1", "a2", "a3"]
    assert [accounts.kind(label, runtimes.OPENAI) for label in runtimes.LABELS] == ["openai"] * 3
    assert accounts.credential("a2", runtimes.OPENAI) == ("openai", OPENAI_KEYS["OPENAI_API_KEY_2"])
    assert accounts.configured(runtimes.CLAUDE) == ["a1"]
    s = Settings(agent_runtime="openai", openai_model="model-x")
    assert AgentRunner(s).accounts.labels == ["a1", "a2", "a3"]
    assert accounts.all_unavailable(runtimes.OPENAI) == (
        "all OpenAI-compatible accounts are at their limit")
    assert accounts.all_unavailable(runtimes.CLAUDE) == "all Claude accounts are at their limit"
    monkeypatch.delenv("OPENAI_API_KEY")
    assert AgentRunner(s).accounts.labels == ["a2", "a3"]


async def test_a_runtime_switch_inherits_no_account_state(keys, tmp_path):
    # Cool-downs and utilization are saved per runtime: a Claude account
    # resting for days or over its 7-day switch point keeps no openai
    # account out on the same database, and an openai 429 rests no Claude
    # account.
    path = str(tmp_path / "archbot.db")
    instance = InstanceConfig(accounts=Accounts(switch_at_7d=0.9))
    days = int(time.time()) + 4 * 86400
    claude = AccountPool(lambda: instance, runtimes.CLAUDE, JobStore(path))
    await claude.cool("a1", f"Claude AI usage limit reached|{days}")
    await claude.observe("a1", {"unifiedWindows": {"seven_day": {"utilization": 0.97,
                                                                 "resetsAt": days}}})
    assert await claude.pick() is None
    openai = AccountPool(lambda: instance, runtimes.OPENAI, JobStore(path))
    assert await openai.pick() == "a1" and await openai.blocked() is None
    a1 = (await openai.snapshot())[0]
    assert a1["state"] == "ok" and a1["seven_day"]["utilization"] is None

    await openai.cool("a1", "API Error: 429 rate limit")
    store = JobStore(path)
    assert (await store.get_setting("account:openai:a1:cooling"))["until"]
    until = datetime.fromtimestamp(days, tz=UTC).isoformat()
    assert (await store.get_setting("account:a1:cooling"))["until"] == until    # Claude's, kept
    other = str(tmp_path / "other.db")
    await AccountPool(lambda: instance, runtimes.OPENAI, JobStore(other)).cool("a1", "429")
    assert await AccountPool(lambda: instance, runtimes.CLAUDE, JobStore(other)).pick() == "a1"


async def test_the_engine_pool_status_and_ask_follow_the_active_runtime(keys, tmp_path,
                                                                        monkeypatch):
    # The engine's own pool (the one the runner draws from), /api/status
    # and the ask path's session check all use the installation's runtime.
    monkeypatch.setenv("ARCHBOT_AGENT_RUNTIME", "openai")
    monkeypatch.delenv("OPENAI_API_KEY_2")
    engine, _ = await build_engine(tmp_path / "e")
    assert engine.accounts.labels == ["a1", "a3"] and engine.runner.accounts is engine.accounts
    app = create_app(engine.settings, engine=engine)
    app.state.engine, app.state.settings = engine, engine.settings   # no lifespan here
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://archbot") as web:
        status = (await web.get("/api/status")).json()
    assert status["runtime"] == "openai"
    assert status["accounts"] == [{"label": "a1", "kind": "openai"},
                                  {"label": "a3", "kind": "openai"}]
    engine.settings.run_agent_in_container = True
    repo = engine.registry.repos[0]
    job = Job(id=f"i:{repo.key}", issue_id="i", issue_identifier="ACME-1", repo_key=repo.key,
              branch="arch-bot/ACME-1-x", agent_session_id=SID, phase=Phase.DONE)
    home = Path(engine.agent_home(job.id))
    (home / "agent-sessions").mkdir()
    (home / "agent-sessions" / f"{SID}.jsonl").write_text("{}\n")
    assert engine._ask_target(job) == (repo, str(home))


def test_an_openai_account_gets_exactly_its_key_as_openai_api_key(keys, monkeypatch, tmp_path):
    monkeypatch.setenv("OPENAI_BASE_URL", "https://elsewhere.example.com")   # never the host's
    monkeypatch.setenv("OPENAI_ORG_SECRET", "org-secret-0123456789")
    s = _openai(tmp_path)
    env = scrubbed_env("a2", s)
    assert env["OPENAI_API_KEY"] == OPENAI_KEYS["OPENAI_API_KEY_2"]
    assert env["OPENAI_BASE_URL"] == "https://llm.example.com/v1"
    assert env["OPENAI_MODEL"] == "model-x"
    assert sorted(k for k in env if k.startswith(CREDENTIAL_PREFIXES)) == [
        "OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_MODEL"]
    others = {*CLAUDE_SECRETS.values(), OPENAI_KEYS["OPENAI_API_KEY"],
              OPENAI_KEYS["OPENAI_API_KEY_3"], "org-secret-0123456789"}
    assert not others & set(env.values())
    # verify commands: no credential and no runtime variable
    assert not [k for k in scrubbed_env(None, s) if k.startswith(CREDENTIAL_PREFIXES)]
    # the claude runtime: its one credential, no runtime variable
    env = scrubbed_env("a1", Settings())
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == CLAUDE_SECRETS["CLAUDE_CODE_OAUTH_TOKEN"]
    assert [k for k in env if k.startswith(CREDENTIAL_PREFIXES)] == ["CLAUDE_CODE_OAUTH_TOKEN"]
    # an account's variable comes from the installation's runtime, never a default
    with pytest.raises(TypeError):
        scrubbed_env("a1")
    with pytest.raises(TypeError):
        accounts.credential("a1")


def _without_names(argv: list[str], names: set[str]) -> list[str]:
    out, i = [], 0
    while i < len(argv):
        if argv[i] == "-e" and argv[i + 1] in names:
            i += 2
            continue
        out.append(argv[i])
        i += 1
    return out


def test_the_container_gets_the_key_url_and_model_by_name_only(keys, monkeypatch, tmp_path):
    s = _openai(tmp_path)
    r = AgentRunner(s)
    cmd = r.build_command("S", "Read", "low", "/workspace", "dontAsk")
    argv = r._container_wrap(cmd, str(tmp_path / "wd"), "n", account="a2")
    names = {"OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_MODEL"}
    assert {argv[i + 1] for i, a in enumerate(argv) if a == "-e"} >= names
    assert argv[argv.index("img:1") + 1] == "archbot-agent"
    joined = " ".join(argv)
    assert not [v for v in (*OPENAI_KEYS.values(), *CLAUDE_SECRETS.values()) if v in joined]
    assert "llm.example.com" not in joined and "CLAUDE_CODE_OAUTH_TOKEN" not in argv
    # The same container as the claude runtime's, its variables and executable aside.
    claude = AgentRunner(Settings(run_agent_in_container=True, docker_image="img:1",
                                  sandbox_cache_dir=str(tmp_path / "c")))
    claude_argv = claude._container_wrap(cmd, str(tmp_path / "wd"), "n")
    cut = argv.index("img:1")
    claude_cut = claude_argv.index("img:1")
    assert (_without_names(argv[:cut], names)
            == _without_names(claude_argv[:claude_cut], {"CLAUDE_CODE_OAUTH_TOKEN"}))
    monkeypatch.delenv("OPENAI_API_KEY_3")
    with pytest.raises(RuntimeError,
                       match=r"account a3: OPENAI_API_KEY_3, set it in the environment"):
        r._container_wrap(cmd, str(tmp_path / "wd"), "n", account="a3")


def _capture_exec(r, monkeypatch) -> list:
    seen = []

    async def fake_exec(cmd, cwd, container_name, prompt=None, on_step=None, handle=None,
                        account=None, max_tokens=0):
        seen.append(cmd)
        return AgentResult(ok=True, text="ok")
    monkeypatch.setattr(r, "_exec", fake_exec)
    return seen


def test_openai_runs_get_no_spend_cap(keys, monkeypatch, tmp_path):
    # a1 is an api-key account on the claude runtime: only the active
    # runtime's kinds keep the cap off.
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN")
    r = AgentRunner(_openai(tmp_path, claude_max_budget_usd=2.5))
    seen = _capture_exec(r, monkeypatch)
    cmd = r.build_command("S", "Read", "low", "/workspace", "dontAsk")
    assert asyncio.run(r._run(cmd, str(tmp_path / "wd"), "p")).ok
    assert seen[0][0] == "docker" and "--max-budget-usd" not in seen[0]


def test_the_model_is_always_passed_and_a_missing_one_refuses_the_run(keys, monkeypatch, tmp_path):
    r = AgentRunner(_openai(tmp_path))
    cmd = r.build_command("S", "Read", "low", "/workspace", "dontAsk")
    assert cmd[cmd.index("--model") + 1] == "model-x"
    cmd = r.build_command("S", "Read", "low", "/workspace", "dontAsk", model="role-model")
    assert cmd[cmd.index("--model") + 1] == "role-model"            # the role's model wins
    r = AgentRunner(_openai(tmp_path, openai_model=None, claude_model="opus"))
    seen = _capture_exec(r, monkeypatch)
    cmd = r.build_command("S", "Read", "low", "/workspace", "dontAsk")
    assert "--model" not in cmd
    res = asyncio.run(r._run(cmd, str(tmp_path / "wd"), "p"))
    assert not res.ok and seen == []
    assert res.error == ("no model for this run: the openai runtime has no default model; set "
                         "ARCHBOT_OPENAI_MODEL or the role's `model` in agents.toml")


@pytest.mark.parametrize("call", [
    lambda r, wd: r.plan(_issue(), wd),
    lambda r, wd: r.analyst("scanner", "SYS", "look", wd),
])
def test_the_openai_runtime_is_refused_outside_a_container(keys, monkeypatch, tmp_path, call):
    r = AgentRunner(_openai(tmp_path, run_agent_in_container=False))
    seen = _capture_exec(r, monkeypatch)
    res = asyncio.run(call(r, str(tmp_path)))
    assert not res.ok and seen == []
    assert res.error == "the openai runtime requires run_agent_in_container=true"


@pytest.mark.parametrize("rel, claude, openai", [
    (f"projects/-workspace/{SID}.jsonl", True, False),
    (f"agent-sessions/{SID}.jsonl", False, True),
    (f"agent-sessions/p/{SID}.jsonl", False, False),
    (f"agent-sessions/{SID}.json", False, False),
    ("agent-sessions/another-session.jsonl", False, False),
])
def test_a_session_is_found_only_for_its_own_runtime(tmp_path, rel, claude, openai):
    (tmp_path / rel).parent.mkdir(parents=True)
    (tmp_path / rel).write_text("{}\n")
    assert session_exists(str(tmp_path), SID, runtimes.CLAUDE) is claude
    assert session_exists(str(tmp_path), SID, runtimes.OPENAI) is openai


# ---------------- the doctor per runtime ----------------

def _doctor(tmp_path, monkeypatch, **env) -> tuple[str, list[list[str]]]:
    """`archbot doctor` with `env` (None deletes a variable) and no command
    run for real: every one answers ok with a version line."""
    monkeypatch.setenv("ARCHBOT_DB_PATH", str(tmp_path / "archbot.db"))
    monkeypatch.setenv("ARCHBOT_WORKSPACES_ROOT", str(tmp_path / "ws"))
    for var, value in env.items():
        if value is None:
            monkeypatch.delenv(var, raising=False)
        else:
            monkeypatch.setenv(var, value)
    ran = []

    def fake_cmd(args):
        ran.append(list(args))
        return True, f"{args[-2] if args[-1] == '--version' else args[0]} 1.0.0"
    monkeypatch.setattr(cli.doctor, "_cmd", fake_cmd)
    cli.get_settings.cache_clear()
    try:
        return CliRunner().invoke(cli.app, ["doctor"]).output, ran
    finally:
        cli.get_settings.cache_clear()


OPENAI_ENV = {"ARCHBOT_AGENT_RUNTIME": "openai", "ARCHBOT_RUN_AGENT_IN_CONTAINER": "true",
              "ARCHBOT_DOCKER_IMAGE": "img:1", "ARCHBOT_OPENAI_MODEL": "model-x"}


def test_doctor_checks_the_openai_runtime(keys, tmp_path, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY_2")
    out, ran = _doctor(tmp_path, monkeypatch, **OPENAI_ENV)
    assert "✅ agent runtime openai  — archbot-agent (ARCHBOT_AGENT_RUNTIME)" in out
    assert "✅ openai runtime in the sandbox container" in out
    assert "✅ sandbox image archbot-agent  — archbot-agent 1.0.0" in out
    assert "✅ agent model  — model-x" in out
    assert "✅ OpenAI-compatible accounts  — a1 (openai), a3 (openai)" in out
    assert "claude CLI (host)" not in out and "credentials of another runtime" not in out
    assert ["img:1", "archbot-agent", "--version"] == ran[0][-3:]
    assert not [a for a in ran if a[0] == "claude"]                  # no host claude check
    assert not [v for v in (*OPENAI_KEYS.values(), *CLAUDE_SECRETS.values()) if v in out]


def test_doctor_reports_a_missing_model_a_host_run_and_another_runtimes_credentials(
        tmp_path, monkeypatch):
    for var in _credential_vars():
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", CLAUDE_SECRETS["CLAUDE_CODE_OAUTH_TOKEN"])
    env = {**OPENAI_ENV, "ARCHBOT_RUN_AGENT_IN_CONTAINER": "false", "ARCHBOT_OPENAI_MODEL": None}
    out, ran = _doctor(tmp_path, monkeypatch, **env)
    assert ("❌ openai runtime in the sandbox container  — MISSING: it never runs on the host, "
            "every run is refused — set ARCHBOT_RUN_AGENT_IN_CONTAINER=true") in out
    assert "❌ agent model  — none: every run is refused unless its role names one" in out
    assert "ARCHBOT_OPENAI_MODEL" in out
    assert ("❌ OpenAI-compatible accounts  — none — set OPENAI_API_KEY (and _2 / _3) in the "
            "environment") in out
    assert ("❌ credentials of another runtime  — set for claude, none for openai: "
            "is ARCHBOT_AGENT_RUNTIME=openai intended?") in out
    assert "sandbox image" not in out and not [a for a in ran if a[0] == "docker"]
    assert CLAUDE_SECRETS["CLAUDE_CODE_OAUTH_TOKEN"] not in out
    # and the other way round: the claude runtime with only an OpenAI key
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN")
    monkeypatch.setenv("OPENAI_API_KEY", OPENAI_KEYS["OPENAI_API_KEY"])
    out, ran = _doctor(tmp_path, monkeypatch, ARCHBOT_AGENT_RUNTIME=None,
                       ARCHBOT_RUN_AGENT_IN_CONTAINER=None, ARCHBOT_OPENAI_MODEL=None)
    assert "✅ agent runtime claude  — claude (ARCHBOT_AGENT_RUNTIME)" in out
    assert "✅ claude CLI (host)" in out and "agent model" not in out
    assert "❌ credentials of another runtime  — set for openai, none for claude" in out
    assert OPENAI_KEYS["OPENAI_API_KEY"] not in out


# ---------------- end to end ----------------

def _in_place_of_docker(r: AgentRunner, monkeypatch) -> list:
    """The container wrap's command run with this checkout's archbot-agent
    locally (its home the mounted agent home); the argv it would have
    given docker, per run."""
    wrapped, real = [], r._container_wrap

    def local(cmd, host_workdir, name, agent_home=None, *args, **kw):
        argv = real(cmd, host_workdir, name, agent_home, *args, **kw)
        wrapped.append(argv)
        return ["/usr/bin/env", f"CLAUDE_CONFIG_DIR={agent_home}", sys.executable, "-I", AGENT,
                *argv[argv.index("img:1") + 2:]]
    monkeypatch.setattr(r, "_container_wrap", local)
    return wrapped


async def test_a_phase_runs_end_to_end_on_the_openai_runtime(tmp_path, monkeypatch):
    # The real runner on the openai runtime, as in production but for docker:
    # the container wrap's command runs this checkout's archbot-agent locally
    # (its home the mounted agent home, its workdir the worktree) against
    # the scripted endpoint.
    api = FakeApi()
    try:
        for var in _credential_vars():
            monkeypatch.delenv(var, raising=False)
        monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", CLAUDE_SECRETS["CLAUDE_CODE_OAUTH_TOKEN"])
        monkeypatch.setenv("OPENAI_API_KEY_2", OPENAI_KEYS["OPENAI_API_KEY_2"])  # a2 only
        work, home = tmp_path / "work", tmp_path / "home"
        work.mkdir()
        home.mkdir()
        (work / "notes.txt").write_text("alpha\n")
        r = AgentRunner(_openai(tmp_path, openai_base_url=api.url, openai_model="test-model"))
        wrapped = _in_place_of_docker(r, monkeypatch)
        monkeypatch.chdir(work)
        api.script = [reply("Looking.", ("Read", {"file_path": "notes.txt"})), reply("The plan.")]

        res = await r.plan(_issue(), str(work), agent_home=str(home))

        argv = wrapped[0]
        sid = argv[argv.index("--session-id") + 1]
        assert res.ok and res.error is None and res.text == "The plan."
        assert res.session_id == sid and res.account == "a2" and res.model == "test-model"
        u = res.usage
        assert (u.input_tokens, u.output_tokens, u.num_turns) == (20, 4, 2) and u.cost_usd is None
        assert argv[argv.index("img:1") + 1] == "archbot-agent"
        assert argv[argv.index("--model") + 1] == "test-model"
        assert OPENAI_KEYS["OPENAI_API_KEY_2"] not in argv and api.url not in " ".join(argv)
        first = api.requests[0]
        assert first["path"] == "/v1/chat/completions"
        assert first["auth"] == f"Bearer {OPENAI_KEYS['OPENAI_API_KEY_2']}"
        assert first["body"]["model"] == "test-model" and api.tools() == ["Read", "Glob", "Grep"]
        assert "alpha" in api.requests[1]["body"]["messages"][-1]["content"]
        assert session_exists(str(home), sid, runtimes.OPENAI)
        assert not session_exists(str(home), sid, runtimes.CLAUDE)
    finally:
        api.server.shutdown()
        api.server.server_close()


async def test_a_429_repeats_the_run_on_the_next_account_resuming_its_session(tmp_path,
                                                                             monkeypatch):
    # A 429 with no Retry-After rests a1; the run is repeated once on a2,
    # resuming the session the first attempt wrote, and the prompt is asked
    # once.
    api = FakeApi()
    try:
        for var in _credential_vars():
            monkeypatch.delenv(var, raising=False)
        for var in ("OPENAI_API_KEY", "OPENAI_API_KEY_2"):
            monkeypatch.setenv(var, OPENAI_KEYS[var])
        work, home = tmp_path / "work", tmp_path / "home"
        work.mkdir()
        home.mkdir()
        r = AgentRunner(_openai(tmp_path, openai_base_url=api.url, openai_model="test-model"))
        wrapped = _in_place_of_docker(r, monkeypatch)
        monkeypatch.chdir(work)
        api.script = [(429, {"error": {"message": "Rate limit reached"}}, {}), reply("The plan.")]

        res = await r.plan(_issue(), str(work), agent_home=str(home))

        first, second = wrapped
        sid = first[first.index("--session-id") + 1]
        assert res.ok and res.text == "The plan." and res.account == "a2" and res.session_id == sid
        assert second[second.index("--resume") + 1] == sid and "--session-id" not in second
        assert [q["auth"] for q in api.requests] == [
            f"Bearer {OPENAI_KEYS[v]}" for v in ("OPENAI_API_KEY", "OPENAI_API_KEY_2")]
        assert [m["role"] for m in api.requests[1]["body"]["messages"]] == ["system", "user"]
        assert [a["state"] for a in await r.accounts.snapshot()] == ["cooling", "ok"]
    finally:
        api.server.shutdown()
        api.server.server_close()


async def test_the_agents_own_words_never_carry_its_key(keys, tmp_path):
    # What an executable prints in place of a stream (a crash quoting its
    # key) is the run's error, so the job's error and a tracker comment:
    # the key is masked in it.
    r = AgentRunner(_openai(tmp_path))
    crash = ("import os, sys; sys.stderr.write(\"ValueError: Invalid header value b'Bearer \" "
             "+ os.environ['OPENAI_API_KEY'] + \"\\\\n'\"); sys.exit(1)")
    res = await r._exec([sys.executable, "-c", crash, "--effort", "low"], cwd=str(tmp_path),
                        container_name=None, prompt="p", account="a2")
    assert not res.ok and res.error.startswith("ValueError: Invalid header value b'Bearer ")
    assert OPENAI_KEYS["OPENAI_API_KEY_2"] not in res.error and "[secret masked]" in res.error
    assert json.dumps(OPENAI_KEYS["OPENAI_API_KEY_2"])[1:-1] not in res.error
