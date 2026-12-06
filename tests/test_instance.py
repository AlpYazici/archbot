"""The installation's file set `instance` (projects.py, harness.py,
instance.InstanceConfig): seeded with safe defaults or from
ARCHBOT_INSTANCE_DIR, keys that belong there refused in a project's files
naming where they belong, live edits read without a restart (account pool,
timezone, caps, display name, scheduler), the role split between the two
agents.toml files and the scope, the union of the projects' tracker keys,
and the instance through the API and `archbot project`."""

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from archbot import cli, client, project_scope, redact, slack
from archbot.config import Settings
from archbot.harness import HarnessError, read_dir, write_dir
from archbot.instance import AGENT_STEPS, DEFAULT_INSTANCE_DIR, InstanceConfig, parse_instance
from archbot.project_scope import INSTANCE
from archbot.projects import Projects
from archbot.simulation import build_engine

ROOT = Path(__file__).resolve().parents[1]
ACME, ACME_INSTANCE = ROOT / "examples" / "acme" / "projects" / "acme", ROOT / "examples" / "acme" / "instance"


def _settings(tmp_path, **kw) -> Settings:
    return Settings(db_path=str(tmp_path / "a.db"), **kw)


# ---------------- the seed and its defaults ----------------

def test_seeded_after_the_project_with_safe_defaults(tmp_path):
    s = _settings(tmp_path)
    p = Projects.open(s)
    inst = p.instance().active()
    assert (inst.rev, inst.author, inst.reason) == (2, "seed", "instance")
    assert set(inst.files) == {"instance.toml", "guidance.md", "agents.toml"}
    assert p.keys() == ["default"]                    # the instance is no project
    assert (inst.profile, inst.policy, inst.template, inst.roles) == (
        None, None, None, ("assistant", "slack"))
    i = p.instance_config
    assert (i.name, i.timezone, i.slack.digest_channel, i.schedule.refresh_hours) == (
        "archbot", "UTC", "", 0)
    assert i.slack.mask == list(redact.BUILTIN) == InstanceConfig().slack.mask   # strict
    assert (i.limits.max_pending_agent_prs, i.limits.max_tokens_per_day,
            i.accounts.switch_at_5h) == (5, 0, 0)
    # A restart reads the database: no second seed.
    assert Projects(s.db_path, ACME).instance().active().rev == 2


def test_seeded_from_the_instance_dir(tmp_path):
    p = Projects.open(_settings(tmp_path, profile_dir=str(ACME), instance_dir=str(ACME_INSTANCE)))
    i = p.instance_config
    assert (i.name, i.timezone, i.schedule.refresh_hours) == ("Acme Factory", "UTC", 4)
    assert i.slack.mask == ["secret", "email", "phone"] and i.accounts.switch_at_7d == 0.9
    assert p.tracker_keys() == ["ACME"]                        # the projects' tracker keys
    with pytest.raises(HarnessError, match="instance.toml is required"):
        Projects(str(tmp_path / "b.db"), ACME, tmp_path / "nowhere").instance()


def test_the_name_instance_is_reserved_for_the_installation(tmp_path):
    prof = tmp_path / "prof"
    write_dir(prof, read_dir(ACME))
    toml = prof / "profile.toml"
    toml.write_text(toml.read_text().replace('name = "acme"', 'name = "instance"'))
    with pytest.raises(HarnessError, match="reserved"):
        Projects(str(tmp_path / "a.db"), prof).keys()


# ---------------- a key in the wrong file is refused ----------------

def _into(table: str, line: str):
    """The file with `line` added under its existing `[table]`."""
    return lambda t: t.replace(f"[{table}]\n", f"[{table}]\n{line}\n", 1)


def _append(text: str):
    return lambda t: t + "\n" + text


@pytest.mark.parametrize("path, change, match", [
    ("profile.toml", lambda t: 'timezone = "UTC"\n' + t, r"`timezone` belongs in instance.toml"),
    ("profile.toml", _append('[origins]\ntool_authors = ["x"]\n'),
     r"`origins` belongs in instance.toml \[origins\]"),
    ("profile.toml", _append('[slack]\nmask = ["email"]\n'), r"`slack.mask` belongs in instance.toml \[slack\]"),
    ("profile.toml", _append("[slack]\ndigest = true\n"),
     r"`slack.digest` belongs in instance.toml \[slack\] digest_channel"),
    ("profile.toml", _into("knowledge", "refresh_hours = 4"),
     r"`knowledge.refresh_hours` belongs in instance.toml \[schedule\]"),
    ("policy.toml", _append("[accounts]\nswitch_at_5h = 0.9\n"),
     r"`accounts` belongs in instance.toml \[accounts\]"),
    ("policy.toml", _into("limits", "max_pending_agent_prs = 2"),
     r"`limits.max_pending_agent_prs` belongs in instance.toml \[limits\]"),
    ("policy.toml", _into("limits", "max_tokens_per_day = 9"), r"`limits.max_tokens_per_day` belongs in"),
    ("agents.toml", _append('[agents.assistant]\nmodel = "opus"\n'),
     r"\[agents.assistant\] belongs in the instance's agents.toml"),
])
def test_a_misplaced_key_is_refused_naming_where_it_belongs(tmp_path, path, change, match):
    h = Projects(str(tmp_path / "a.db"), ROOT / "archbot" / "default_profile").current()
    with pytest.raises(HarnessError, match=match):
        h.write(path, change(h.active().files[path]), author="t", reason="r")
    assert h.active().rev == 1


@pytest.mark.parametrize("path, content, match", [
    ("agents.toml", '[agents.planner]\nmodel = "opus"\n', "is a project role"),
    ("agents.toml", '[agents.assistant]\nrules = ["x"]\n', "unknown rule 'x'"),
    ("instance.toml", '[tracker]\nproject_keys = ["X"]\n', "tracker"),
    ("instance.toml", '[slack]\nmask = ["ssn"]\n', "unknown privacy class"),
    ("instance.toml", '[schedule]\nnightly_at = "25:00"\n', "nightly_at"),
    ("rules/x.md", "A rule.\n", "not an instance file"),
    ("pr-template.md", "{title}\n", "not an instance file"),
])
def test_the_instance_holds_only_its_own(tmp_path, path, content, match):
    h = Projects(str(tmp_path / "a.db"), ACME).instance()
    with pytest.raises(HarnessError, match=match):
        h.write(path, content, author="t", reason="r")
    with pytest.raises(HarnessError, match="instance.toml is required"):
        h.delete("instance.toml", author="t", reason="r")
    assert h.active().rev == 2


# ---------------- live edits, no restart ----------------

async def test_instance_edits_apply_without_a_restart(tmp_path):
    engine, _ = await build_engine(tmp_path)
    assert engine.accounts.rules.switch_at_5h == 0 and str(engine.accounts.tz) == "UTC"
    other = Projects(engine.settings.db_path, ACME).instance()     # the API, the CLI
    toml = other.active().files["instance.toml"]
    other.write("instance.toml", toml.replace('name = "archbot"', 'name = "Acme Factory"')
                .replace('timezone = "UTC"', 'timezone = "Africa/Nairobi"')
                .replace("switch_at_5h = 0.0", "switch_at_5h = 0.5")
                .replace("max_tokens_per_day = 0 ", "max_tokens_per_day = 10 "),
                author="t", reason="the installation")
    assert engine.accounts.rules.switch_at_5h == 0.5 and str(engine.accounts.tz) == "Africa/Nairobi"
    assert (await engine.global_caps())["max_tokens_per_day"] == 10
    assert (await engine.limits_view())["timezone"] == "Africa/Nairobi"
    assert (await slack.digest_markdown(engine)).startswith("# Acme Factory digest")
    assert engine.profile.name == "default"                     # the project is untouched
    engine.close()


def test_status_carries_the_display_name(tmp_path):
    from archbot.server import create_app

    engine, _ = asyncio.run(build_engine(tmp_path))
    with TestClient(create_app(engine.settings, engine=engine)) as c:
        assert c.get("/api/status").json()["name"] == "archbot"


def test_the_scheduler_reads_the_schedule_while_it_runs(tmp_path, monkeypatch):
    s = _settings(tmp_path)
    monkeypatch.setattr(cli, "get_settings", lambda: s)
    monkeypatch.setattr(cli.service, "get_settings", lambda: s)
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 1:      # an edit while the scheduler waits
            h = Projects.open(s).instance()
            h.write("instance.toml", h.active().files["instance.toml"].replace(
                'nightly_at = "00:15"', 'nightly_at = "03:30"'), author="t", reason="later")
        else:
            raise KeyboardInterrupt
    monkeypatch.setattr(cli.service.time, "sleep", sleep)
    r = CliRunner().invoke(cli.app, ["scheduler", "--at", ""])
    lines = [ln for ln in r.stdout.splitlines() if ln.startswith("next ")]
    assert lines[0].endswith("00:15 UTC") and lines[1].endswith("03:30 UTC"), r.output
    sleeps.clear()
    r = CliRunner().invoke(cli.app, ["scheduler", "--at", "05:00"])      # the override wins
    assert next(ln for ln in r.stdout.splitlines() if ln.startswith("next ")).endswith("05:00 UTC")


@pytest.mark.parametrize("agents, ran_agents, maps", [
    ("false", set(), False),
    ('["draft-rules", "insights"]', {"draft-rules"}, False),   # insights is Monday's
    ("true", {"draft-rules", "scan", "slack-notes", "oversee"}, True),
])
def test_schedule_agents_choose_the_routines_agent_steps(tmp_path, monkeypatch, agents, ran_agents, maps):
    s = _settings(tmp_path)
    h = Projects.open(s).instance()
    h.write("instance.toml", h.active().files["instance.toml"].replace(
        'agents = true', f'agents = {agents}'), author="t", reason="agent steps")
    monkeypatch.setattr(cli, "get_settings", lambda: s)
    monkeypatch.setattr(cli.service, "get_settings", lambda: s)
    monkeypatch.setattr(cli.service, "utcnow",
                        lambda: datetime(2026, 10, 20, tzinfo=UTC))  # a Tuesday
    runs = []

    class Done:
        returncode = 0

    envs = []
    monkeypatch.setattr(cli.service.subprocess, "run",
                        lambda argv, **kw: runs.append(argv[3:]) or envs.append(kw.get("env")) or Done())
    posts = []
    monkeypatch.setattr("httpx.post", lambda url, **kw: posts.append(url))
    r = CliRunner().invoke(cli.app, ["scheduler", "--once"])
    assert r.exit_code == 0, r.output
    assert all(e["ARCHBOT_SANDBOX_OWNER"] == "scheduler" for e in envs)   # the steps' sandboxes
    # After each step the server's dashboards refetch (the bus is per process).
    assert posts == [f"http://127.0.0.1:{s.port}/api/factory/refresh"] * len(runs)
    ran = {a[0] for a in runs}
    assert ran & set(AGENT_STEPS) == ran_agents
    assert (["knowledge-sync"] in runs) == maps and (["knowledge-sync", "--no-repos"] in runs) != maps
    assert {"backup", "housekeeping", "sweep"} <= ran


def test_schedule_agents_refuses_an_unknown_step():
    from archbot.instance import ScheduleConfig
    assert ScheduleConfig(agents=["scan"]).runs("scan") and not ScheduleConfig(agents=["scan"]).runs("insights")
    with pytest.raises(ValueError, match="unknown step"):
        ScheduleConfig(agents=["drift"])


# ---------------- the role split and the scope ----------------

def test_the_scope_selects_the_file_set(tmp_path):
    p = Projects.open(_settings(tmp_path))
    project = p.current()
    with project_scope.scope(INSTANCE):
        assert p.current() is p.instance() and p.current().active().guidance.startswith(
            "You work for the people of")
        assert p.profile.name == "default"                       # profile reads: the project's
        with project_scope.scope("default"):
            assert p.current() is project
        assert p.current() is p.instance()
    assert p.current() is project and "assistant" not in project.active().agents
    with project_scope.scope("nope"), pytest.raises(KeyError):
        _ = p.current()


async def test_slack_answers_run_in_the_instance(tmp_path):
    engine, _ = await build_engine(tmp_path)
    engine.settings.slack_bot_token, engine.settings.slack_app_token = "xoxb-t", "xapp-t"
    seen = {}
    original = engine.runner.analyst

    async def analyst(role, *a, **kw):
        seen[role] = engine.projects.current().project
        return await original(role, *a, **kw)
    engine.runner.analyst = analyst

    class Quiet:
        async def post(self, *a, **kw):
            return None
    engine.slack.client = Quiet()
    await engine.slack._reply("q", "system", "prompt", "C1", "1.0")
    assert seen == {"slack": INSTANCE}
    (run,) = [r for r in await engine.events.runs() if r["phase"] == "slack_answer"]
    assert run["harness_rev"] == engine.projects.instance().active().rev
    engine.close()


# ---------------- API and CLI ----------------

def test_instance_files_through_the_api_and_the_event_names_the_file_set(tmp_path):
    from test_harness import _app

    eng, app = _app(tmp_path)
    url = "/api/factory/harness/file"
    with TestClient(app) as c:
        h = c.get("/api/factory/harness", params={"project": "instance"}).json()
        assert h["rev"] == 2 and h["profile"] == "instance"
        assert {f["path"] for f in h["files"]} == {"instance.toml", "guidance.md", "agents.toml"}
        assert c.get(url, params={"path": "guidance.md", "project": "instance"}).status_code == 200
        r = c.put(url, params={"project": "instance"}, json={
            "path": "guidance.md", "content": "Be brief.\n", "reason": "shorter"})
        assert r.json() == {"rev": 3, "changed": True}
        assert c.get("/api/factory/harness").json()["rev"] == 1         # the project's untouched
        bad = c.put(url, params={"project": "instance"},
                    json={"path": "instance.toml", "content": "timezone = 3\n", "reason": "r"})
        assert bad.status_code == 400 and "instance.toml" in bad.json()["detail"]
        doc = c.get("/api/projects/instance/files").json()
        assert doc["pool"] == "" and doc["files"]["guidance.md"] == "Be brief.\n"
        assert [p["key"] for p in c.get("/api/projects").json()] == ["acme"]
        (ev,) = asyncio.run(eng.events.events(kind_prefix="archbot.harness_revision"))
        assert json.loads(ev["payload"])["project"] == "instance"


def test_instance_export_then_import(tmp_path, monkeypatch):
    from test_cli_client import TOKEN, _bridge
    from test_harness import _app

    _, app = _app(tmp_path)
    monkeypatch.setenv("ARCHBOT_API_TOKEN", TOKEN)
    monkeypatch.setattr(client, "project", None)
    real = client.Client
    out = tmp_path / "out"
    with TestClient(app) as tc:
        monkeypatch.setattr(client, "Client", lambda: real(transport=_bridge(tc)))
        r = CliRunner().invoke(cli.app, ["project", "export", str(out), "--key", "instance"])
        assert r.exit_code == 0, r.output
        assert sorted(p.name for p in out.iterdir()) == ["agents.toml", "guidance.md", "instance.toml"]
        assert read_dir(out) == read_dir(DEFAULT_INSTANCE_DIR)
        toml = out / "instance.toml"
        toml.write_text(toml.read_text().replace('name = "archbot"', 'name = "Acme"'))
        r = CliRunner().invoke(cli.app, ["project", "import", str(out), "--key", "instance"])
        assert r.stdout.strip() == "project instance: rev 3; newly registered repos: none", r.output
        assert tc.app.state.projects.instance_config.name == "Acme"
    assert parse_instance(toml.read_text()).name == "Acme"


def test_a_reminders_time_takes_the_reminders_out_of_the_nightly_sweep(tmp_path, monkeypatch):
    """`[schedule] reminders_at`: `archbot sweep` leaves the reminder of
    approved, unmerged PRs to `archbot remind` at that time."""
    from archbot import engine, intake

    s = _settings(tmp_path)
    p = Projects.open(s)
    h = p.instance()
    toml = h.active().files["instance.toml"]
    h.write("instance.toml", toml.replace("[schedule]\n", '[schedule]\nreminders_at = "15:00"\n', 1),
            author="t", reason="reminders at their own time")
    assert p.instance_config.schedule.reminders_at == "15:00"
    monkeypatch.setattr(cli, "get_settings", lambda: s)
    monkeypatch.setattr(cli.notices, "get_settings", lambda: s)
    calls = []

    async def remind(self):
        calls.append("remind")
        return 1

    async def gates(self):
        return {}

    async def none(*a, **kw):
        return []
    monkeypatch.setattr(engine.Engine, "remind_merges", remind)
    monkeypatch.setattr(engine.Engine, "sweep_gates", gates)
    monkeypatch.setattr(intake, "post_candidates", none)
    assert CliRunner().invoke(cli.app, ["sweep"]).exit_code == 0 and calls == []
    r = CliRunner().invoke(cli.app, ["remind"])
    assert r.exit_code == 0 and calls == ["remind"] and "reminded of: 1" in r.output
