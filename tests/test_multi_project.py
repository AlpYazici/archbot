"""Several projects at runtime (projects.py, the engine package): two projects built
here from the package's default profile - ACME (tracker key ACME, approval
word "go", repo `demo`) and BETA (BETA, "ship", repos `beta-web` and
`beta-api`) - each working with its own revision, transitions and forbidden
paths, no component matching another project's repo, GitHub events in their
repo's project, one work queue under the global caps, the gate sweep and
the recovery per project, separate knowledge folders, no scope failing
closed, the API's project filters and `POST /api/projects`, an issue of no
project ignored, tracker and repo keys unique across the installation."""

import asyncio
import itertools
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from archbot import cli, client, insights, knowledge, learned_rules, project_scope
from archbot.agent_runner import AgentRunner
from archbot.assistant import _job_file
from archbot.config import Settings
from archbot.engine.phases import REPO_WAIT
from archbot.harness import HarnessError, read_dir, write_dir
from archbot.models import GitHubEvent, IssueContext, Job, Phase, TriggerEvent, TriggerKind
from archbot.observer import observe
from archbot.profile import DEFAULT_PROFILE_DIR
from archbot.project_scope import INSTANCE, ProjectScopeError
from archbot.server import create_app
from archbot.simulation import build_engine


def _profile(text: str, name: str, key: str, word: str, start: str, review: str) -> str:
    """The package's default profile.toml as project `name`: tracker key
    `key`, the one approval word `word`, the transitions."""
    out = (text.replace('name = "default"', f'name = "{name}"')
           .replace("project_keys = []", f'project_keys = ["{key}"]')
           .replace('transitions = { start = "Start", review = "Review" }',
                    f'transitions = {{ start = "{start}", review = "{review}" }}')
           .replace('approval_words = ["go", "approve", "approved", "proceed", "continue", "implement"]',
                    f'approval_words = ["{word}"]')
           .replace('approval_prefixes = ["start"]', "approval_prefixes = []"))
    assert out.count(f'"{key}"') == 1 and f'["{word}"]' in out
    return out


def _issue(id_: str, key: str, components=()) -> IssueContext:
    return IssueContext(id=id_, identifier=key, title=f"Change {key}", components=list(components),
                        url=f"https://tracker.example/browse/{key}")


ACME_1, BETA_1 = _issue("a1", "ACME-1", ["demo"]), _issue("b1", "BETA-1", ["beta-web"])


async def _two(tmp_path, approval: bool = False):
    """An engine over ACME (seeded) and BETA (created at runtime), each with
    its repos; ACME-1 and BETA-1 in the tracker."""
    seed = tmp_path / "acme-profile"
    files = read_dir(DEFAULT_PROFILE_DIR)
    files["profile.toml"] = _profile(files["profile.toml"], "acme", "ACME", "go", "Begin", "Check")
    write_dir(seed, files)
    engine, state = await build_engine(tmp_path / "e", extra_repos=("beta-web", "beta-api"),
                                       profile_dir=str(seed))
    p = engine.projects
    p.create("beta", "Beta", author="t")
    beta = p.get("beta")
    beta.write("profile.toml", _profile(beta.active().files["profile.toml"], "Beta", "BETA", "ship",
                                        "Kickoff", "Inspect"), author="t", reason="beta")
    assert p.keys() == ["acme", "beta"]
    for key in ("beta-web", "beta-api"):           # the in-memory registry: the first project's
        engine.registry.get(key).project = "beta"
    engine.settings.require_approval = approval
    state["issues"] = {i.id: i for i in (ACME_1, BETA_1)}
    return engine, state


async def _assign(engine, issue):
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue.id,
                                     issue_key=issue.identifier))
    return await engine.store.get_for_issue(issue.id)


_COMMENT_IDS = itertools.count(1)


async def _say(engine, issue, body):
    await engine.handle(TriggerEvent(kind=TriggerKind.COMMENT_MENTION, issue_id=issue.id,
                                     issue_key=issue.identifier, comment_id=f"c{next(_COMMENT_IDS)}",
                                     comment_body=body, mentioned=False))
    return await engine.store.get_for_issue(issue.id)


# ---------------- routing and the projects' own configuration ----------------

async def test_each_project_works_with_its_own_revision_and_transitions(tmp_path):
    engine, state = await _two(tmp_path, approval=True)
    (a,), (b,) = await _assign(engine, ACME_1), await _assign(engine, BETA_1)
    assert (a.project, a.repo_key, a.phase) == ("acme", "demo", Phase.AWAITING_APPROVAL)
    assert (b.project, b.repo_key, b.phase) == ("beta", "beta-web", Phase.AWAITING_APPROVAL)
    assert any("reply `go`" in c for c in state["comments"])
    assert any("reply `ship`" in c for c in state["comments"])

    (b,) = await _say(engine, BETA_1, "go")             # ACME's word: plan feedback here
    assert b.phase == Phase.AWAITING_APPROVAL
    (a,) = await _say(engine, ACME_1, "go")
    (b,) = await _say(engine, BETA_1, "ship")
    assert a.phase == b.phase == Phase.DONE and a.pr_url and b.pr_url
    moves = {(s["issue"], s["state"]) for s in state["state_changes"]}
    assert {("a1", "Begin"), ("a1", "Check"), ("b1", "Kickoff"), ("b1", "Inspect")} <= moves
    assert not moves & {("a1", "Kickoff"), ("b1", "Begin")}

    revs = {key: engine.projects.get(key).active().rev for key in ("acme", "beta")}
    for job, key in ((a, "acme"), (b, "beta")):
        runs = await engine.events.runs(job_id=job.id)
        assert runs and {r["harness_rev"] for r in runs} == {revs[key]}, key
    engine.close()


async def test_no_component_matches_another_projects_repo(tmp_path):
    engine, state = await _two(tmp_path)
    stray = _issue("b2", "BETA-2", ["demo"])            # ACME's repo, BETA's issue
    state["issues"]["b2"] = stray
    (job,) = await _assign(engine, stray)
    assert (job.project, job.repo_key, job.error) == ("beta", None, REPO_WAIT)
    assert "could not determine which repo" in state["comments"][-1]
    # ACME's sole repo is still its fallback: an ACME issue without components.
    plain = _issue("a2", "ACME-2")
    state["issues"]["a2"] = plain
    (job,) = await _assign(engine, plain)
    assert (job.project, job.repo_key) == ("acme", "demo")
    engine.close()


async def test_forbidden_paths_are_each_projects(tmp_path):
    engine, _ = await _two(tmp_path)
    engine.projects.get("acme").write(
        "policy.toml", '[implementer]\nforbidden_paths = ["feature.txt"]\n', author="t", reason="r")
    (a,), (b,) = await _assign(engine, ACME_1), await _assign(engine, BETA_1)
    assert a.phase == Phase.ERROR and "may not modify" in a.error and not a.pr_url
    assert b.phase == Phase.DONE and b.pr_url
    engine.close()


async def test_github_events_run_in_their_repos_project(tmp_path):
    engine, _ = await _two(tmp_path)
    (a,) = await _assign(engine, ACME_1)
    engine.registry.get("demo").remote = "git@github.com:org/demo.git"
    engine.registry.get("beta-web").remote = "git@github.com:org/beta-web.git"
    seen = []

    async def review(event):
        seen.append(("review", event.repo, engine.project_key()))

    async def shepherd(job, event):
        seen.append(("shepherd", event.repo, engine.project_key()))
    engine._review_pr, engine._shepherd_job = review, shepherd

    await engine.handle_github(GitHubEvent(delivery_id="g1", kind="pull_request.opened",
                                           repo="org/beta-web", origin="human", pr_number=5))
    await engine.handle_github(GitHubEvent(delivery_id="g2", kind="check_suite.completed",
                                           repo="org/demo", origin="agent", pr_number=1,
                                           pr_url=a.pr_url, conclusion="success"))
    assert seen == [("review", "org/beta-web", "beta"), ("shepherd", "org/demo", "acme")]
    engine.close()


async def test_an_issue_of_no_project_is_ignored(tmp_path):
    engine, state = await _two(tmp_path)
    state["issues"]["z1"] = _issue("z1", "ZZZ-1", ["demo"])
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id="z1", issue_key="ZZZ-1",
                                     delivery_id="jira:created:z1"))
    assert await engine.store.get_for_issue("z1") == [] and state["comments"] == []
    (ev,) = await engine.events.events(kind_prefix="tracker.")
    assert (ev["kind"], ev["issue"]) == ("tracker.unrouted", "ZZZ-1")
    p = engine.projects
    assert (p.for_issue("ACME-12"), p.for_issue("BETA-3"), p.for_issue("ZZZ-1"),
            p.for_issue(None)) == ("acme", "beta", None, None)
    engine.close()


# ---------------- one queue, per-project sweeps ----------------

async def test_drain_under_the_global_cap_starts_the_other_projects_work(tmp_path):
    engine, state = await _two(tmp_path, approval=True)
    engine.instance.limits.max_pending_agent_prs = 1
    (a,) = await _assign(engine, ACME_1)
    (b,) = await _assign(engine, BETA_1)
    assert a.phase == Phase.AWAITING_APPROVAL and b.phase == Phase.QUEUED
    assert [j["project"] for j in (await engine.queue_view("beta"))["jobs"]] == ["beta"]
    assert (await engine.queue_view("acme"))["jobs"] == []

    assert await engine.ui_stop(a.id, "dashboard") == "stopped"       # its slot is free
    (b,) = await engine.store.get_for_issue("b1")
    assert b.phase == Phase.AWAITING_APPROVAL and b.project == "beta"
    assert "reply `ship`" in state["comments"][-1]                    # BETA's profile
    engine.close()


async def test_sweep_and_recovery_work_in_each_jobs_project(tmp_path):
    engine, state = await _two(tmp_path, approval=True)
    acme = engine.projects.get("acme")
    acme.write("profile.toml", acme.active().files["profile.toml"].replace(
        'review = "Check" }', 'review = "Check", stop = "Shelve" }').replace(
        "gate_expire_days = 5", "gate_expire_days = 3"), author="t", reason="short gate")
    (a,), (b,) = await _assign(engine, ACME_1), await _assign(engine, BETA_1)
    monday = datetime(2026, 10, 5, 9, tzinfo=UTC)
    for job in (a, b):
        job.gate_since = monday
        await engine.store.save(job)
    # Four working days later: past ACME's expiry (3), BETA's reminder (2) but not its expiry (5).
    assert await engine.sweep_gates(now=monday + timedelta(days=4, hours=1)) == {
        "reminded": 1, "expired": 1}
    (a,), (b,) = await engine.store.get_for_issue("a1"), await engine.store.get_for_issue("b1")
    assert (a.phase, a.error) == (Phase.ERROR, "approval expired") and b.gate_reminded
    assert {"issue": "a1", "state": "Shelve"} in state["state_changes"]
    assert not any(s["state"] == "Shelve" and s["issue"] == "b1" for s in state["state_changes"])

    b.phase = Phase.IMPLEMENTING
    await engine.store.save(b)
    await engine.recover_stuck()
    (b,) = await engine.store.get_for_issue("b1")
    assert (b.phase, b.error, b.project) == (Phase.ERROR, "interrupted by restart", "beta")
    engine.close()


# ---------------- knowledge, scope ----------------

async def test_each_project_has_its_knowledge_folder_the_assistant_the_root(tmp_path):
    engine, _ = await _two(tmp_path)
    kdir = tmp_path / "knowledge"
    engine.settings.knowledge_dir = str(kdir)
    for key in ("demo", "beta-web"):
        await engine.events.put_knowledge("repo", key, title=key, url="", version="a" * 40,
                                          content=f"## Purpose\n{key} service.",
                                          meta={"purpose": f"{key} service.", "base": "test"})
    knowledge.render_all(engine, await engine.events.knowledge_items(content=True))
    assert (kdir / "acme" / "repos" / "demo.md").is_file()
    assert not (kdir / "acme" / "repos" / "beta-web.md").exists()
    assert (kdir / "beta" / "repos" / "beta-web.md").is_file()
    root = (kdir / "INDEX.md").read_text()
    assert "`acme/INDEX.md`" in root and "`beta/INDEX.md`" in root
    assert "beta-web" not in (kdir / "acme" / "INDEX.md").read_text()

    runner = AgentRunner(engine.settings)
    with project_scope.scope("acme"):
        assert runner._knowledge_dir() == str((kdir / "acme").resolve())
    with project_scope.scope("beta"):
        assert runner._knowledge_dir() == str((kdir / "beta").resolve())
    with project_scope.scope(INSTANCE):                       # the Assistant, the Slack role
        assert runner._knowledge_dir() == str(kdir.resolve())
    status = await knowledge.status(engine, "beta")
    assert sorted(r["key"] for r in status["repos"]) == ["beta-api", "beta-web"]
    assert status["dir"] == str(kdir / "beta") and status["rendered"]
    engine.close()


async def test_without_a_scope_two_projects_fail_closed(tmp_path):
    engine, _ = await _two(tmp_path)
    p = engine.projects
    for read in (lambda: p.profile, lambda: p.policy, p.current, engine.project_key):
        with pytest.raises(ProjectScopeError, match="`project` is required"):
            read()
    with project_scope.scope(INSTANCE), pytest.raises(ProjectScopeError):
        _ = p.profile                                    # the instance is no project
    with project_scope.scope("beta"):
        assert p.profile.tracker.approval_words == ["ship"] and p.current().project == "beta"
    assert p.instance_config.name == "archbot"           # the installation's: no scope needed
    assert len(engine.all_privacy()) == 2 * len(p.get("acme").active()
                                                 .profile.privacy.compiled())

    # The installation's own runs work without a project.
    engine.settings.slack_bot_token, engine.settings.slack_app_token = "xoxb-t", "xapp-t"

    class Quiet:
        async def post(self, *a, **kw):
            return None
    engine.slack.client = Quiet()
    prompts, original = [], engine.runner.analyst

    async def analyst(role, system, prompt, *a, **kw):
        prompts.append(prompt)
        return await original(role, system, prompt, *a, **kw)
    engine.runner.analyst = analyst
    await engine.slack._reply("q", "system", "a prompt to alice@example.com", "C1", "1.0")
    (run,) = [r for r in await engine.events.runs() if r["phase"] == "slack_answer"]
    assert run["ok"] and len(prompts) == 1 and "alice@example.com" not in prompts[0]
    assert engine.assistant._mask("mail alice@example.com") != "mail alice@example.com"
    engine.close()


# ---------------- unique keys ----------------

async def test_tracker_and_project_keys_are_unique(tmp_path):
    engine, _ = await _two(tmp_path)
    p = engine.projects
    beta = p.get("beta")
    taken = beta.active().files["profile.toml"].replace('["BETA"]', '["BETA", "ACME"]')
    with pytest.raises(HarnessError, match="ACME already belong to project 'acme'"):
        beta.write("profile.toml", taken, author="t", reason="r")
    for key, match in (("acme", "exists"), ("Bad Key", "invalid"), ("instance", "reserved")):
        with pytest.raises(HarnessError, match=match):
            p.create(key, "x", author="t")
    engine.close()


# ---------------- the API and the CLI ----------------

@pytest.fixture
def app(tmp_path):
    async def setup():
        engine, _ = await _two(tmp_path)
        for repo in engine.registry.repos:            # in the database, as the API reloads it
            engine.registry.upsert(repo, engine.settings)
        await _assign(engine, ACME_1)
        await _assign(engine, BETA_1)

        async def pr_states(urls):
            return {}, []
        engine.github.pr_states = pr_states
        await engine.events.add_suggestion("scanner", "risk", "A", project="acme")
        await engine.events.add_suggestion("slack", "slack", "B")       # the installation's
        await engine.events.add_learning("verify_failed", "v", ["a1:demo"], project="beta")
        return engine
    engine = asyncio.run(setup())
    with TestClient(create_app(engine.settings, engine=engine)) as c:
        yield c


def test_api_filters_by_project(app):
    c = app
    jobs = c.get("/api/jobs").json()
    assert {(j["id"], j["project"]) for j in jobs} == {("a1:demo", "acme"), ("b1:beta-web", "beta")}
    assert [j["project"] for j in c.get("/api/jobs", params={"project": "beta"}).json()] == ["beta"]
    assert c.get("/api/jobs/a1:demo").json()["project"] == "acme"
    for path in ("/api/jobs", "/api/status", "/api/queue", "/api/prs", "/api/repos", "/api/usage",
                 "/api/limits", "/api/factory/suggestions", "/api/factory/learnings",
                 "/api/factory/knowledge", "/api/connections"):
        assert c.get(path, params={"project": "nope"}).status_code == 404, path
        assert c.get(path, params={"project": "acme"}).status_code == 200, path
    assert c.get("/api/status", params={"project": "beta"}).json()["repos"] == 2
    assert c.get("/api/status").json()["jobs"] == 2
    assert sorted((r["key"], r["project"]) for r in c.get("/api/repos", params={"project": "beta"})
                  .json()) == [("beta-api", "beta"), ("beta-web", "beta")]
    assert [p["job_id"] for p in c.get("/api/prs", params={"project": "acme"}).json()["prs"]
            ] == ["a1:demo"]
    assert c.get("/api/usage", params={"project": "acme"}).json()["totals"]["runs"] > 0
    assert set(c.get("/api/limits", params={"project": "acme"}).json()["repos"]) == {"demo"}
    assert [s["title"] for s in c.get("/api/factory/suggestions", params={"project": "acme"}).json()
            ] == ["A"]
    assert len(c.get("/api/factory/suggestions").json()) == 2
    assert [lr["project"] for lr in c.get("/api/factory/learnings",
                                          params={"project": "beta"}).json()] == ["beta"]
    assert c.get("/api/factory/learnings", params={"project": "acme"}).json() == []
    jira = c.get("/api/connections", params={"project": "beta"}).json()["services"][0]
    assert jira["details"]["projects"] == ["BETA"]
    assert c.get("/api/connections").json()["services"][0]["details"]["projects"] == ["ACME", "BETA"]


def test_file_endpoints_need_the_project_and_projects_are_created(app):
    c = app
    r = c.get("/api/factory/harness")
    assert r.status_code == 400 and "`project` is required" in r.json()["detail"]
    assert c.get("/api/factory/agents").status_code == 400
    assert c.get("/api/factory/harness", params={"project": "instance"}).status_code == 200
    assert c.get("/api/factory/harness", params={"project": "beta"}).json()["profile"] == "Beta"
    assert [p["key"] for p in c.get("/api/projects").json()] == ["acme", "beta"]   # projects only

    made = c.post("/api/projects", json={"key": "gamma", "name": "Gamma"})
    assert made.status_code == 201 and made.json() == {"key": "gamma", "name": "Gamma", "rev": made.json()["rev"]}
    assert c.post("/api/projects", json={"key": "gamma", "name": "G"}).status_code == 409
    for key in ("Gamma", "instance", "", "9x"):
        assert c.post("/api/projects", json={"key": key, "name": "G"}).status_code == 422, key
    assert c.get("/api/factory/harness", params={"project": "gamma"}).json()["profile"] == "Gamma"


def test_repos_belong_to_one_project(app, tmp_path):
    c = app
    c.app.state.settings.repo_clones_root = str(tmp_path / "projects")
    body = {"key": "svc", "remote": "https://github.com/org/svc.git", "clone": False}
    r = c.post("/api/repos", json=body)
    assert r.status_code == 400 and "`project` is required" in r.json()["detail"]
    assert c.post("/api/repos", json={**body, "project": "nope"}).status_code == 404
    assert c.post("/api/repos", json={**body, "project": "beta"}).json()["project"] == "beta"
    assert c.post("/api/repos", json={**body, "project": "acme"}).status_code == 409   # BETA's key
    assert c.patch("/api/repos/svc", json={"project": "acme"}).json()["project"] == "acme"
    assert [r["key"] for r in c.get("/api/repos", params={"project": "acme"}).json()] == ["demo", "svc"]


def test_project_create_command(app, monkeypatch):
    from test_cli_client import _bridge

    monkeypatch.setattr(client, "project", None)
    real = client.Client
    monkeypatch.setattr(client, "Client", lambda: real(transport=_bridge(app)))
    r = CliRunner().invoke(cli.app, ["project", "create", "delta", "--name", "Delta"])
    assert r.exit_code == 0 and r.stdout.startswith("project delta (Delta) created: rev "), r.output
    r = CliRunner().invoke(cli.app, ["project", "create", "delta", "--name", "Delta"])
    assert r.exit_code == 1 and "409" in r.stderr
    assert "delta" in [p["key"] for p in app.get("/api/projects").json()]


def test_per_repo_caps_are_each_projects_for_its_own_repos(app):
    from archbot.policy import RepoLimits

    engine = app.app.state.engine
    p = engine.projects
    p.get("acme").active().policy.limits.repo.update(
        {"demo": RepoLimits(max_agent_prs_per_day=1), "beta-web": RepoLimits(max_agent_prs_per_day=9)})
    p.get("beta").active().policy.limits.repo["beta-web"] = RepoLimits(max_agent_prs_per_day=2)
    caps = engine._repo_limits()
    assert caps["demo"].max_agent_prs_per_day == 1
    assert caps["beta-web"].max_agent_prs_per_day == 2       # ACME may not cap BETA's repo
    repos = app.get("/api/limits", params={"project": "beta"}).json()["repos"]
    assert repos["beta-web"]["max_agent_prs_per_day"]["value"] == 2 and "demo" not in repos


# ---------------- the learning side ----------------

async def test_a_learning_belongs_to_the_project_of_most_of_its_jobs(tmp_path):
    engine, _ = await _two(tmp_path)
    for jid, project in (("a1:demo", "acme"), ("a2:demo", "acme"), ("b1:beta-web", "beta")):
        await engine.store.save(Job(id=jid, issue_id=jid.split(":")[0], issue_identifier=jid,
                                    project=project, phase=Phase.ERROR))
        await engine.events.record_outcome(jid, outcome="failed", reason="verification failed (3)")
    report = await observe(engine.events, engine.store, engine.instance)
    assert report.learnings_added == ["verify_failed"]
    (lr,) = await engine.events.learnings()
    assert lr["project"] == "acme"
    engine.close()


async def test_the_assistant_masks_each_job_by_its_projects_privacy(tmp_path):
    engine, _ = await _two(tmp_path)
    beta = engine.projects.get("beta")
    beta.write("profile.toml", beta.active().files["profile.toml"].replace(
        'mask = ["secret", "email", "phone", "iban"]', "mask = []"), author="t", reason="no mask")
    for jid, project in (("a9:demo", "acme"), ("b9:beta-web", "beta")):
        await engine.store.save(Job(id=jid, issue_id=jid.split(":")[0], issue_identifier=jid,
                                    title="Write to bob@example.com", project=project,
                                    phase=Phase.DONE))
    await engine.assistant.render()
    root = Path(engine.settings.assistant_dir)
    assert "bob@example.com" not in (root / _job_file("a9:demo")).read_text()
    assert "bob@example.com" in (root / _job_file("b9:beta-web")).read_text()
    engine.close()


def test_the_nightly_steps_run_once_per_project(tmp_path, monkeypatch):
    async def two_projects():
        engine, _ = await _two(tmp_path)
        engine.close()
        return engine.settings.db_path
    settings = Settings(db_path=asyncio.run(two_projects()), workspaces_root=str(tmp_path / "ws"))
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(cli.common, "get_settings", lambda: settings)
    seen = []

    async def step(engine, *a):
        seen.append(project_scope.scoped())
        return []
    for module, name in ((insights, "scan"), (learned_rules, "retire_rules"), (insights, "weekly")):
        monkeypatch.setattr(module, name, step)
    assert CliRunner().invoke(cli.app, ["scan"]).exit_code == 0
    assert CliRunner().invoke(cli.app, ["insights"]).exit_code == 0
    assert seen == ["acme", "beta"] + ["acme", "acme", "beta", "beta"]
