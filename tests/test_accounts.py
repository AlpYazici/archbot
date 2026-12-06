"""The agent account pool: credentials from the environment, selection by
label order / cool-down / utilization switch points, the reactive switch on a
usage limit, persisted cool-downs and snapshots, the all-unavailable brake and
the `/api/accounts` view."""

import asyncio
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from test_github_webhook import FakeEngine as _Base

from archbot import accounts, runtimes
from archbot.accounts import AccountPool, is_limit_error, parse_rate_limit, reset_time
from archbot.agent_runner import AgentRunner
from archbot.config import Settings
from archbot.container import scrubbed_env
from archbot.eventstore import EventStore
from archbot.instance import InstanceConfig, parse_instance
from archbot.models import AgentResult, IssueContext, Phase, TriggerEvent, TriggerKind, utcnow
from archbot.policy import Accounts
from archbot.server import create_app
from archbot.simulation import STUB_USAGE, build_engine
from archbot.store import JobStore

LIMIT_MSG = "Claude AI usage limit reached|1999999999"
ALL_UNAVAILABLE = accounts.all_unavailable(runtimes.CLAUDE)


@pytest.fixture(autouse=True)
def _tokens(monkeypatch):
    """Two accounts a1 / a2 unless a test says otherwise."""
    for var in runtimes.CLAUDE.label_vars("oauth").values():
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "tok-one")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN_2", "tok-two")


def _pool(rules=None, store=None, events=None) -> AccountPool:
    instance = InstanceConfig(accounts=rules or Accounts())
    return AccountPool(lambda: instance, runtimes.CLAUDE, store, events)


def _info(h5=0.02, d7=0.37, status="allowed", h5_in=5 * 3600, d7_in=3 * 86400, rejected_in=None):
    """A CLI `rate_limit_info` (the verified sample's shape) relative to now."""
    now = utcnow().timestamp()
    info = {
        "status": status, "resetsAt": int(now + (rejected_in or h5_in)), "rateLimitType": "five_hour",
        "unifiedWindows": {
            "five_hour": {"utilization": h5, "resetsAt": int(now + h5_in)},
            "seven_day": {"utilization": d7, "resetsAt": int(now + d7_in)},
        },
    }
    return info


RULES = Accounts(switch_at_5h=0.9, switch_at_7d=0.9)


# ---------------- pool from the environment ----------------

def test_pool_from_env(monkeypatch):
    assert _pool().labels == ["a1", "a2"]
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN_3", "tok-three")
    assert _pool().labels == ["a1", "a2", "a3"]
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN_2")
    assert _pool().labels == ["a1", "a3"]            # only the variables that are set exist
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN_3")
    assert _pool().labels == ["a1"]
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN")
    assert _pool().labels == ["a1"]                   # host login: one tokenless a1


def test_acme_instance_switches_at_ninety_percent():
    rules = parse_instance(Path("examples/acme/instance/instance.toml").read_text()).accounts
    assert (rules.switch_at_5h, rules.switch_at_7d, rules.cooldown_minutes) == (0.9, 0.9, 60)
    assert (Accounts().switch_at_5h, Accounts().switch_at_7d) == (0, 0)       # off by default


# ---------------- scrubbed env / container ----------------

def test_scrubbed_env_holds_exactly_the_chosen_token(monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN_3", "tok-three")
    env = scrubbed_env("a2", Settings())
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "tok-two"
    assert not [k for k in env if k.startswith("CLAUDE_CODE_OAUTH_TOKEN_")]
    assert "tok-one" not in env.values() and "tok-three" not in env.values()
    assert scrubbed_env("a1", Settings())["CLAUDE_CODE_OAUTH_TOKEN"] == "tok-one"


def test_container_wrap_passes_the_token_by_name_and_needs_its_variable(monkeypatch, tmp_path):
    r = AgentRunner(Settings(run_agent_in_container=True, sandbox_cache_dir=str(tmp_path / "c")))
    cmd = r.build_command("S", "Read", "low", "/workspace", "dontAsk")
    argv = r._container_wrap(cmd, str(tmp_path / "wd"), "n", account="a2")
    assert "CLAUDE_CODE_OAUTH_TOKEN" in argv and "tok-two" not in argv
    with pytest.raises(RuntimeError, match="a3"):
        r._container_wrap(cmd, str(tmp_path / "wd"), "n", account="a3")


# ---------------- API-key accounts ----------------

def test_pool_takes_api_keys_alongside_oauth_tokens(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY_3", "sk-ant-api-three")
    assert _pool().labels == ["a1", "a2", "a3"]
    assert [accounts.kind(label, runtimes.CLAUDE) for label in ("a1", "a2", "a3")] == [
        "oauth", "oauth", "api-key"]
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api-one")      # a1 has both: its OAuth token
    assert accounts.credential("a1", runtimes.CLAUDE) == ("oauth", "tok-one")
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN")
    assert accounts.credential("a1", runtimes.CLAUDE) == ("api-key", "sk-ant-api-one")
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    assert _pool().labels == ["a2", "a3"] and accounts.kind("a1", runtimes.CLAUDE) is None


def test_an_api_key_account_gets_exactly_its_key_as_anthropic_api_key(monkeypatch):
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN_2")
    monkeypatch.setenv("ANTHROPIC_API_KEY_2", "sk-ant-api-two")
    monkeypatch.setenv("ANTHROPIC_API_KEY_3", "sk-ant-api-three")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_REFRESH_TOKEN", "refresh-secret")   # any credential-named CLAUDE_ var
    env = scrubbed_env("a2", Settings())
    assert env["ANTHROPIC_API_KEY"] == "sk-ant-api-two"
    assert not [k for k in env if "OAUTH" in k or k.startswith("ANTHROPIC_API_KEY_")]
    assert not {"tok-one", "sk-ant-api-three", "refresh-secret"} & set(env.values())


def test_an_oauth_account_never_gets_an_api_key(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api-one")      # a1 has both kinds
    monkeypatch.setenv("ANTHROPIC_API_KEY_3", "sk-ant-api-three")
    for label, tok in (("a1", "tok-one"), ("a2", "tok-two")):
        env = scrubbed_env(label, Settings())
        assert env["CLAUDE_CODE_OAUTH_TOKEN"] == tok
        assert not [k for k in env if k.startswith("ANTHROPIC")]
    assert not [k for k in scrubbed_env(None) if k.startswith(("ANTHROPIC", "CLAUDE_CODE_OAUTH"))]


async def test_the_claude_process_sees_one_credential_of_its_kind(monkeypatch):
    # A real subprocess reports the credential variables it was given.
    monkeypatch.setenv("ANTHROPIC_API_KEY_3", "sk-ant-api-three")
    code = ("import json, os; print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False,"
            " 'result': ','.join(sorted(k + '=' + v for k, v in os.environ.items()"
            " if k.startswith(('ANTHROPIC', 'CLAUDE_CODE_OAUTH'))))}))")
    cmd = [sys.executable, "-c", code, "--effort", "low", "--allowedTools", "Read"]
    r = AgentRunner(Settings())
    seen = {label: (await r._exec(cmd, cwd=None, container_name=None, prompt="", account=label)).text
            for label in ("a1", "a3")}
    assert seen == {"a1": "CLAUDE_CODE_OAUTH_TOKEN=tok-one", "a3": "ANTHROPIC_API_KEY=sk-ant-api-three"}


def test_container_wrap_passes_an_api_key_by_name(monkeypatch, tmp_path):
    monkeypatch.setenv("ANTHROPIC_API_KEY_3", "sk-ant-api-three")
    r = AgentRunner(Settings(run_agent_in_container=True, sandbox_cache_dir=str(tmp_path / "c")))
    cmd = r.build_command("S", "Read", "low", "/workspace", "dontAsk")
    argv = r._container_wrap(cmd, str(tmp_path / "wd"), "n", account="a3")
    assert argv[argv.index("ANTHROPIC_API_KEY") - 1] == "-e"
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in argv and "sk-ant-api-three" not in " ".join(argv)
    oauth = r._container_wrap(cmd, str(tmp_path / "wd"), "n", account="a1")
    assert "CLAUDE_CODE_OAUTH_TOKEN" in oauth and "ANTHROPIC_API_KEY" not in oauth


def test_status_and_doctor_show_each_account_kind_by_label(tmp_path, monkeypatch):
    from test_api import _app
    from typer.testing import CliRunner

    from archbot import cli

    monkeypatch.setenv("ANTHROPIC_API_KEY_3", "sk-ant-api-three")
    monkeypatch.setenv("ARCHBOT_DB_PATH", str(tmp_path / "archbot.db"))
    monkeypatch.setenv("ARCHBOT_WORKSPACES_ROOT", str(tmp_path / "ws"))
    cli.get_settings.cache_clear()
    out = CliRunner().invoke(cli.app, ["doctor"]).output
    assert "Claude accounts  — a1 (oauth), a2 (oauth), a3 (api-key)" in out
    with TestClient(_app(tmp_path)) as c:
        raw = c.get("/api/status").text
    assert json.loads(raw)["accounts"] == [{"label": "a1", "kind": "oauth"}, {"label": "a2", "kind": "oauth"},
                                           {"label": "a3", "kind": "api-key"}]
    assert "tok-" not in out + raw and "sk-ant" not in out + raw


# ---------------- limit detection ----------------

@pytest.mark.parametrize("text", [
    "Claude AI usage limit reached|1760000000",
    "You've hit your limit · resets 3pm (Africa/Nairobi)",
    "5-hour limit reached ∙ resets 2pm",
    "Weekly limit reached",
    "API Error: 429 {\"type\":\"error\",\"error\":{\"type\":\"rate_limit_error\"}}",
    "You have exceeded your current quota",
])
def test_limit_errors_are_detected(text):
    assert is_limit_error(text)
    assert is_limit_error(None, text)


@pytest.mark.parametrize("text", [
    None, "", "error_max_turns", "timeout", "write phase requires run_agent_in_container=true",
    "API Error: 529 overloaded_error", "API Error: 500 internal server error",
    "tests failed: expected status 200 got 404",
    # the agent's own long prose about rate limiting is never a reason to switch
    "I added a rate limit middleware that returns 429 once the quota is exceeded. " * 10,
])
def test_other_failures_are_not_limit_errors(text):
    assert not is_limit_error(text)


def test_reset_time_parsing():
    now = datetime(2026, 10, 13, 10, 0, tzinfo=UTC)
    assert reset_time("limit|1800000000", now, UTC) is None                      # > 8 days away
    soon = int((now + timedelta(hours=2)).timestamp())
    assert reset_time(f"Claude AI usage limit reached|{soon}", now, UTC) == now + timedelta(hours=2)
    nairobi = ZoneInfo("Africa/Nairobi")                                         # UTC+3: 10:00 UTC = 13:00
    assert reset_time("resets 3pm (Africa/Nairobi)", now, nairobi) == datetime(2026, 10, 13, 12, 0, tzinfo=UTC)
    assert reset_time("resets 1pm", now, nairobi) == datetime(2026, 10, 14, 10, 0, tzinfo=UTC)  # passed: tomorrow
    assert reset_time("resets 3:30am (UTC)", now, UTC) == datetime(2026, 10, 14, 3, 30, tzinfo=UTC)
    assert reset_time("usage limit reached", now, UTC) is None


# ---------------- selection ----------------

async def test_label_order_and_cooling_selection():
    pool = _pool()
    assert await pool.pick() == "a1"
    await pool.cool("a1", "limit")
    assert await pool.pick() == "a2"
    snap = await pool.snapshot()
    assert [(a["label"], a["state"], a["active"]) for a in snap] == [("a1", "cooling", False), ("a2", "ok", True)]
    await pool.cool("a2", "limit")
    assert await pool.pick() is None
    assert await pool.blocked() == ALL_UNAVAILABLE + "."


async def test_cooldown_ends_at_the_reset_time_else_after_the_configured_minutes():
    pool = _pool(Accounts(cooldown_minutes=30))
    await pool.cool("a1", "limit reached")                                   # no reset in the text
    until = datetime.fromisoformat((await pool.snapshot())[0]["until"])
    assert timedelta(minutes=29) < until - utcnow() <= timedelta(minutes=30)
    soon = int((utcnow() + timedelta(hours=2)).timestamp())
    await pool.cool("a2", f"Claude AI usage limit reached|{soon}")
    until = datetime.fromisoformat((await pool.snapshot())[1]["until"])
    assert abs(until.timestamp() - soon) < 1


def test_parse_the_verified_event_and_survive_garbage():
    event = json.loads(
        '{"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "resetsAt": 1792013400,'
        ' "rateLimitType": "five_hour", "overageStatus": "rejected", "isUsingOverage": false,'
        ' "unifiedWindows": {"five_hour": {"utilization": 0.02, "resetsAt": 1792013400},'
        ' "seven_day": {"utilization": 0.37, "resetsAt": 1792504800}}}}'
    )
    got = parse_rate_limit(event["rate_limit_info"])
    assert (got["status"], got["h5"], got["d7"]) == ("allowed", 0.02, 0.37)
    assert datetime.fromisoformat(got["d7_reset"]).timestamp() == 1792504800
    for junk in (None, "x", [], {}, {"status": 3}, {"unifiedWindows": "x"},
                 {"unifiedWindows": {"five_hour": {"utilization": "high", "resetsAt": "soon"}}},
                 {"unifiedWindows": {"five_hour": {"utilization": True}}}):
        assert parse_rate_limit(junk) == {}
    assert parse_rate_limit({"unifiedWindows": {"five_hour": {"utilization": 0.5, "resetsAt": 1e30}}}) == {
        "h5": 0.5, "h5_reset": None}


async def test_utilization_switch_stays_on_one_account_until_it_crosses():
    events = EventStore(":memory:")
    pool = _pool(RULES, events=events)
    assert await pool.pick() == "a1"                          # never observed = available
    await pool.observe("a1", _info(h5=0.89))
    assert await pool.pick() == "a1"
    await pool.observe("a2", _info(h5=0.1))
    assert await pool.pick() == "a1"                          # no hopping while a1 is below the point
    await pool.observe("a1", _info(h5=0.9))
    assert await pool.pick() == "a2"
    a1 = (await pool.snapshot())[0]
    assert a1["state"] == "over_threshold" and "5-hour" in a1["reason"] and a1["until"] == a1["five_hour"]["resets_at"]
    await pool.observe("a2", _info(d7=0.95))
    assert await pool.pick() is None and (await pool.snapshot())[1]["reason"].startswith("7-day")
    kinds = [(e["kind"], e["payload"]) for e in await events.events(kind_prefix="archbot.account_threshold")]
    assert len(kinds) == 2 and {w for w in ("5-hour", "7-day") if any(f'"window": "{w}"' in p for _, p in kinds)} == {"5-hour", "7-day"}
    assert not any("tok-" in p for _, p in kinds)


async def test_switch_points_off_never_switch():
    pool = _pool(Accounts())
    await pool.observe("a1", _info(h5=0.99, d7=0.99))
    assert await pool.pick() == "a1"


async def test_a_window_past_its_reset_counts_as_zero():
    pool = _pool(RULES)
    await pool.observe("a1", _info(h5=0.95, h5_in=-60))
    assert await pool.pick() == "a1"
    a1 = (await pool.snapshot())[0]
    assert a1["state"] == "ok" and a1["five_hour"]["utilization"] == 0.0 and a1["five_hour"]["resets_at"] is None


async def test_rejected_status_rests_the_account_until_its_reset():
    pool = _pool(Accounts())                                  # no switch points: status alone decides
    await pool.observe("a1", _info(status="rejected", rejected_in=3600))
    assert await pool.pick() == "a2"
    a1 = (await pool.snapshot())[0]
    assert a1["state"] == "over_threshold" and a1["status"] == "rejected"
    assert 3500 < (datetime.fromisoformat(a1["until"]) - utcnow()).total_seconds() <= 3600
    await pool.observe("a1", _info(status="rejected", rejected_in=-5))
    assert await pool.pick() == "a1"


async def test_a_partial_event_keeps_the_other_window(tmp_path):
    pool = _pool(RULES)
    await pool.observe("a1", _info(d7=0.5))
    await pool.observe("a1", {"unifiedWindows": {"five_hour": {"utilization": 0.4, "resetsAt": int(utcnow().timestamp()) + 60}}})
    a1 = (await pool.snapshot())[0]
    assert (a1["five_hour"]["utilization"], a1["seven_day"]["utilization"]) == (0.4, 0.5)


async def test_snapshots_survive_a_restart(tmp_path):
    path = str(tmp_path / "archbot.db")
    await _pool(RULES, store=JobStore(path)).observe("a1", _info(h5=0.95))
    again = _pool(RULES, store=JobStore(path))
    snap = await again.snapshot()
    assert snap[0]["state"] == "over_threshold" and snap[0]["observed_at"] and snap[1]["active"]
    assert (await JobStore(path).get_setting("account:a1:limits"))["h5"] == 0.95


async def test_account_events_carry_labels_only():
    events = EventStore(":memory:")
    pool = _pool(events=events)
    assert await pool.pick() == "a1"
    await pool.cool("a1", "limit")
    assert await pool.pick() == "a2"
    rows = {e["kind"]: e["payload"] for e in await events.events(kind_prefix="archbot.account")}
    assert '"account": "a1"' in rows["archbot.account_cooling"]
    assert '"from": "a1"' in rows["archbot.account_switched"] and '"to": "a2"' in rows["archbot.account_switched"]
    assert not any("tok-" in (p or "") for p in rows.values())


async def test_concurrent_runs_hitting_one_limit_rest_it_once(tmp_path):
    events, alerts = EventStore(":memory:"), []
    pool = _pool(events=events, store=JobStore(str(tmp_path / "archbot.db")))

    async def alert(kind, payload):
        alerts.append(kind)
    pool.on_event = alert
    await asyncio.gather(*(pool.cool("a1", "limit") for _ in range(3)))
    assert alerts == ["archbot.account_cooling"]
    assert len(await events.events(kind_prefix="archbot.account_cooling")) == 1


async def test_cooling_survives_a_restart(tmp_path):
    path = str(tmp_path / "archbot.db")
    await _pool(store=JobStore(path)).cool("a1", "limit")
    again = _pool(store=JobStore(path))
    snap = await again.snapshot()
    assert snap[0]["state"] == "cooling" and snap[1]["active"]
    row = await JobStore(path).get_setting("account:a1:cooling")
    assert row == {"until": snap[0]["until"], "reason": "usage limit reached"}


async def test_an_expired_cooling_row_no_longer_rests_the_account(tmp_path):
    path = str(tmp_path / "archbot.db")
    store = JobStore(path)
    past = (utcnow() - timedelta(minutes=1)).isoformat()
    await store.set_setting("account:a1:cooling", {"until": past, "reason": "usage limit reached"})
    await store.set_setting("account:a1:limits", {"h5": 0.1, "observed_at": past})
    pool = _pool(RULES, store=JobStore(path))
    assert await pool.pick() == "a1"
    assert (await pool.snapshot())[0]["five_hour"]["utilization"] == 0.1


# ---------------- reactive switch in the runner ----------------

def _runner(results):
    r = AgentRunner(Settings())
    r.calls = []

    async def fake_exec(cmd, cwd, container_name, prompt=None, on_step=None, handle=None, account=None, max_tokens=0):
        r.calls.append((account, cmd))
        return results.pop(0)

    r._exec = fake_exec
    return r


def _cmd(r):
    return r.build_command("S", "Read", "low", "/wd", "dontAsk")


async def test_limit_error_retries_once_on_the_next_account_with_the_same_session():
    r = _runner([AgentResult(ok=False, text=LIMIT_MSG, error="success"), AgentResult(ok=True, text="done")])
    cmd = _cmd(r)
    res = await r._run(cmd, "/wd", "p")
    assert res.ok and res.account == "a2"
    assert [a for a, _ in r.calls] == ["a1", "a2"]
    assert all(c[c.index("--session-id") + 1] == cmd[cmd.index("--session-id") + 1] for _, c in r.calls)
    assert (await r.accounts.snapshot())[0]["state"] == "cooling"
    # the next run goes straight to a2
    r._exec = _runner([AgentResult(ok=True)])._exec
    assert (await r._run(cmd, "/wd", "p")).account == "a2"


async def test_repeat_resumes_a_session_the_failed_attempt_already_wrote(tmp_path):
    r = _runner([AgentResult(ok=False, text=LIMIT_MSG), AgentResult(ok=True)])
    cmd = _cmd(r)
    sid = cmd[cmd.index("--session-id") + 1]
    (tmp_path / "projects" / "p").mkdir(parents=True)
    (tmp_path / "projects" / "p" / f"{sid}.jsonl").write_text("{}")
    await r._run(cmd, "/wd", "p", agent_home=str(tmp_path))
    first, second = r.calls[0][1], r.calls[1][1]
    assert "--session-id" in first and "--resume" not in first
    assert second[second.index("--resume") + 1] == sid and "--session-id" not in second


@pytest.mark.parametrize("failure", [
    AgentResult(ok=False, text="API Error: 500 internal server error"),
    AgentResult(ok=False, error="timeout"),
    AgentResult(ok=False, error="steered"),
    AgentResult(ok=False, text="I added a rate limit and 429 handling. " * 20),
])
async def test_other_errors_are_never_retried(failure):
    r = _runner([failure])
    res = await r._run(_cmd(r), "/wd", "p")
    assert res is failure and len(r.calls) == 1
    assert (await r.accounts.snapshot())[0]["state"] == "ok"


async def test_a_second_limit_error_is_final_and_cools_both():
    r = _runner([AgentResult(ok=False, text=LIMIT_MSG), AgentResult(ok=False, text=LIMIT_MSG)])
    res = await r._run(_cmd(r), "/wd", "p")
    assert not res.ok and len(r.calls) == 2
    assert await r.accounts.pick() is None


async def test_no_account_left_fails_the_run_with_a_clear_reason():
    r = _runner([AgentResult(ok=False, text=LIMIT_MSG)])
    r.accounts.labels = ["a1"]
    res = await r._run(_cmd(r), "/wd", "p")
    assert not res.ok and res.error == ALL_UNAVAILABLE and len(r.calls) == 1
    again = await r._run(_cmd(r), "/wd", "p")
    assert again.error == ALL_UNAVAILABLE and len(r.calls) == 1               # not even started


# ---------------- engine: the brake, the queue ----------------

def _issue():
    return IssueContext(id="i1", identifier="DEMO-1", title="Change",
                        url="https://example.atlassian.net/browse/DEMO-1")


async def test_all_unavailable_queues_new_work_and_dequeues_when_a_cooldown_ends(tmp_path):
    engine, state = await build_engine(tmp_path)
    state["issues"] = {"i1": _issue()}
    await engine.accounts.cool("a1", "limit")
    await engine.accounts.cool("a2", "limit")
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id="i1"))
    job = (await engine.store.get_for_issue("i1"))[0]
    assert job.phase == Phase.QUEUED and job.queue_reason == ALL_UNAVAILABLE + "."
    until = await engine.accounts.next_change()
    assert until and until > utcnow()

    # a1's rest is over (what the window timer wakes up for)
    engine.accounts._cooling["a1"] = (utcnow() - timedelta(seconds=1), None)
    engine.kick()
    while engine._tasks:
        await asyncio.gather(*list(engine._tasks))
    job = (await engine.store.get_for_issue("i1"))[0]
    assert job.phase == Phase.DONE and job.pr_url
    runs = await engine.events.runs()
    assert runs and {r["account"] for r in runs} == {"a1"}                   # recorded on the run row
    engine.close()


async def test_window_timer_wakes_when_an_account_state_changes(tmp_path, monkeypatch):
    engine, _ = await build_engine(tmp_path)
    kicks = []
    monkeypatch.setattr(engine, "kick", lambda: kicks.append(1))
    engine.start(lambda event: True)
    await asyncio.sleep(0.05)
    before = len(kicks)
    await engine.accounts.cool("a1", "limit")
    for _ in range(300):
        if len(kicks) > before:
            break
        await asyncio.sleep(0.01)
    engine.close()
    assert len(kicks) > before


# ---------------- API ----------------

class _Engine(_Base):
    def __init__(self, path, pool):
        super().__init__(path)
        self.accounts = pool

    async def paused(self):
        return False


async def test_api_accounts_shape(tmp_path):
    pool = _pool(RULES, events=EventStore(":memory:"))
    await pool.observe("a1", _info(h5=0.5, d7=0.37))
    await pool.cool("a1", "limit")
    engine = _Engine(str(tmp_path / "e.db"), pool)
    # The bot's own tokens in each window (input + output + new cache; the
    # utilization is the whole subscription's): a1's run counts, a2's has none.
    await engine.events.record_run(phase="implementing", ok=True, account="a1", usage=STUB_USAGE)
    await engine.events.record_run(phase="review", ok=True, account="a1", usage=STUB_USAGE)
    app = create_app(Settings(), engine=engine)
    with TestClient(app) as c:
        body = c.get("/api/accounts").json()
    assert list(body) == ["accounts", "runtime"] and body["runtime"] == "claude"
    a1, a2 = body["accounts"]
    assert set(a1) == {"label", "kind", "active", "state", "until", "reason", "status", "five_hour", "seven_day",
                       "observed_at"}
    assert (a1["kind"], a2["kind"]) == ("oauth", "oauth")
    assert (a1["label"], a1["state"], a1["active"], a1["reason"]) == ("a1", "cooling", False, "usage limit reached")
    assert (a1["status"], a1["five_hour"]["utilization"], a1["five_hour"]["switch_at"]) == ("allowed", 0.5, 0.9)
    assert set(a1["seven_day"]) == {"utilization", "resets_at", "switch_at", "own_tokens"}
    assert a1["seven_day"]["utilization"] == 0.37
    assert a1["five_hour"]["own_tokens"] == a1["seven_day"]["own_tokens"] == 2 * 1300
    datetime.fromisoformat(a1["until"])
    datetime.fromisoformat(a1["observed_at"])
    assert (a2["label"], a2["state"], a2["active"], a2["until"], a2["status"], a2["observed_at"]) == (
        "a2", "ok", True, None, None, None)
    assert a2["five_hour"] == {"utilization": None, "resets_at": None, "switch_at": 0.9, "own_tokens": 0}
    assert "tok-" not in str(body)


async def test_runner_reports_rate_limit_events_from_the_stream():
    r = AgentRunner(Settings())
    r.accounts = _pool(RULES)
    lines = [
        {"type": "rate_limit_event", "rate_limit_info": _info(h5=0.2)},
        {"type": "rate_limit_event", "rate_limit_info": _info(h5=0.93)},       # the last one wins
        {"type": "rate_limit_event", "rate_limit_info": "garbage"},
        {"type": "result", "subtype": "success", "result": "ok", "is_error": False},
    ]
    code = "\n".join(f"print({json.dumps(ln)!r})" for ln in lines)
    cmd = [sys.executable, "-c", code, "--effort", "low", "--allowedTools", "Read"]
    await r._exec(cmd, cwd=None, container_name=None, prompt="", account="a2")
    snap = await r.accounts.snapshot()
    assert snap[0]["five_hour"]["utilization"] is None
    assert snap[1]["five_hour"]["utilization"] == 0.93 and snap[1]["state"] == "over_threshold"


async def test_state_change_publishes_an_sse_event():
    from archbot.event_bus import bus
    sse = bus.subscribe()
    await _pool().cool("a1", "limit")
    published = [sse.get_nowait() for _ in range(sse.qsize())]
    bus.unsubscribe(sse)
    assert {"type": "accounts"} in published
