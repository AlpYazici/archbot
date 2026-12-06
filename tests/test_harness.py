"""The harness in the database: seeded once from the profile, every change a
revision (write, no-op, delete, rollback, diff), validation, readers on the
active revision without a restart (system prompt, roles, worktree), run
provenance, the learning loop (draft → apply) and the API."""

import asyncio
import shutil
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from archbot import learned_rules
from archbot.agent_roles import PROJECT_ROLES, parse_agents
from archbot.agent_runner import AgentRunner
from archbot.config import Settings
from archbot.harness import Harness, HarnessError, grant_rule, read_dir, write_dir
from archbot.job_worktrees import WorktreeSandbox
from archbot.models import AgentResult, IssueContext, TriggerEvent, TriggerKind
from archbot.profile import DEFAULT_PROFILE_DIR
from archbot.projects import Projects
from archbot.simulation import build_demo_repo, build_engine

ACME = Path(__file__).resolve().parents[1] / "examples" / "acme" / "projects" / "acme"
CONFIG = {"profile.toml", "policy.toml", "analysis-format.toml"}


def _harness(tmp_path, profile=DEFAULT_PROFILE_DIR) -> Harness:
    return Projects(str(tmp_path / "a.db"), profile).current()


def _put(h: Harness, path: str, content: str, reason: str = "r"):
    return h.write(path, content, author="t", reason=reason)


# ---------------- seeding and revisions ----------------

def test_seeded_once_from_the_profile(tmp_path):
    prof = tmp_path / "prof"
    shutil.copytree(DEFAULT_PROFILE_DIR, prof)
    first = _harness(tmp_path, prof).active()
    assert (first.rev, first.author, first.reason) == (1, "seed", "profile default")
    assert set(first.files) == {"guidance.md", "pr-template.md", "agents.toml", *CONFIG}
    # A restart reads the database, never the profile again: no second seed.
    (prof / "harness" / "guidance.md").write_text("edited on disk\n")
    again = _harness(tmp_path, prof)
    assert again.active().rev == 1 and again.active().guidance == first.guidance
    assert [r["rev"] for r in again.history()] == [1]


def test_acme_seed_holds_every_harness_file(tmp_path):
    files = _harness(tmp_path, ACME).active().files
    assert {"agents.toml", "rules/migrations.md", "skills/review/SKILL.md",
            "skills/technical-analysis/SKILL.md"} <= set(files)


def test_write_creates_a_revision_and_a_noop_does_not(tmp_path):
    h = _harness(tmp_path)
    # Revision numbers are the table's, shared with the instance (seeded as rev 2).
    assert _put(h, "rules/tests.md", "Run the focused test.\n", reason="tests rule") == 3
    assert h.active().files["rules/tests.md"] == "Run the focused test.\n"
    assert _put(h, "rules/tests.md", "Run the focused test.\n") is None        # unchanged
    assert h.active().rev == 3
    top, seed = h.history()[0], h.history()[-1]
    assert (top["rev"], top["author"], top["reason"], top["changed"]) == (
        3, "t", "tests rule", ["rules/tests.md"])
    assert seed["changed"] == sorted({"agents.toml", "guidance.md", "pr-template.md", *CONFIG})


def test_rollback_is_a_new_revision_and_diff(tmp_path):
    h = _harness(tmp_path)
    _put(h, "rules/tests.md", "v1\n")                                          # rev 3
    _put(h, "rules/tests.md", "v2\n")                                          # rev 4
    assert h.delete("rules/tests.md", author="t", reason="gone") == 5
    assert "rules/tests.md" not in h.active().files
    assert h.rollback(3, author="t", reason="back") == 6
    assert h.active().files == h.files(3)
    assert h.rollback(6, author="t", reason="same") is None                    # already active
    assert [r["rev"] for r in h.history()] == [6, 5, 4, 3, 1]                 # nothing is deleted

    (d,) = h.diff(3, 4)
    assert (d["path"], d["status"]) == ("rules/tests.md", "modified")
    assert "-v1" in d["diff"] and "+v2" in d["diff"]
    assert [f["status"] for f in h.diff(1, 3)] == ["added"]
    assert [f["status"] for f in h.diff(4, 5)] == ["deleted"]
    with pytest.raises(KeyError):
        h.diff(1, 2)                                                           # the instance's
    with pytest.raises(KeyError):
        h.diff(1, 99)
    with pytest.raises(KeyError):
        h.delete("rules/nope.md", author="t", reason="x")


@pytest.mark.parametrize("path, content, match", [
    ("../escape.md", "x", "invalid path"),
    ("/etc/escape.md", "x", "invalid path"),
    ("rules/../guidance.md", "x", "invalid path"),
    ("rules/.hidden.md", "x", "invalid path"),
    ("rules/x.exe", "x", "text files only"),
    ("rules/x.txt", "x", "not a harness file"),
    ("notes.md", "x", "not a harness file"),
    ("skills/loose.md", "x", "not a harness file"),
    ("repos/demo.txt", "x", "not a harness file"),
    ("repos/demo/CLAUDE.md", "x", "not a harness file"),
    ("repos.md", "x", "not a harness file"),
    ("agents.toml", "[agents.planner\n", "agents.toml"),
    ("agents.toml", '[agents.boss]\nmodel = "opus"\n', "unknown agent roles"),
    ("agents.toml", '[agents.planner]\nmodle = "opus"\n', "modle"),
    ("agents.toml", '[agents.reviewer]\nskills = ["nope"]\n', "unknown skill 'nope'"),
    ("agents.toml", '[agents.planner]\nrules = ["nope"]\n', "unknown rule 'nope'"),
    ("pr-template.md", "## {title}\n", "placeholders"),
])
def test_invalid_writes_are_rejected(tmp_path, path, content, match):
    h = _harness(tmp_path)
    with pytest.raises(HarnessError, match=match):
        _put(h, path, content)
    assert h.active().rev == 1


def test_a_repo_guidance_file_is_a_revision_and_round_trips_a_directory(tmp_path):
    h = _harness(tmp_path)
    assert h.active().repo_guidance("demo") is None
    _put(h, "repos/demo.md", "Use pnpm.\n")
    assert h.active().repo_guidance("demo") == "Use pnpm.\n"
    assert h.active().repo_guidance("other") is None
    write_dir(tmp_path / "out", h.active().files)
    assert (tmp_path / "out" / "harness" / "repos" / "demo.md").read_text() == "Use pnpm.\n"
    assert read_dir(tmp_path / "out") == h.active().files


def test_the_instance_file_set_takes_no_repo_guidance(tmp_path):
    inst = Projects(str(tmp_path / "i.db"), DEFAULT_PROFILE_DIR).instance()
    with pytest.raises(HarnessError, match="not an instance file"):
        _put(inst, "repos/demo.md", "x")


def test_deletes_that_break_the_harness_are_rejected(tmp_path):
    h = _harness(tmp_path, ACME)
    with pytest.raises(HarnessError, match="unknown rule 'migrations'"):
        h.delete("rules/migrations.md", author="t", reason="x")
    with pytest.raises(HarnessError, match="guidance.md is required"):
        h.delete("guidance.md", author="t", reason="x")
    assert h.active().rev == 1


# ---------------- readers use the active revision ----------------

def test_runner_reads_the_active_revision_without_a_restart(tmp_path, monkeypatch):
    s = Settings(db_path=str(tmp_path / "a.db"))
    r = AgentRunner(s)
    assert "senior software engineer" in r._system("PHASE")
    other = Projects(s.db_path, DEFAULT_PROFILE_DIR).current()   # another process: the API, the CLI
    other.write("guidance.md", "Be brief.\n", author="t", reason="shorter")
    other.write("agents.toml", '[agents.planner]\nmodel = "haiku"\neffort = "low"\n',
                author="t", reason="cheap planner")
    assert r._system("PHASE").startswith("Be brief.") and r._system("PHASE").endswith("PHASE")
    assert r._model("planner") == "haiku" and r._effort("planner", "high") == "low"

    seen = {}

    async def fake_exec(cmd, cwd, container_name, prompt=None, on_step=None, handle=None, account=None, max_tokens=0):
        seen["system"] = cmd[cmd.index("--append-system-prompt") + 1]
        return AgentResult(ok=True, text="plan")
    monkeypatch.setattr(r, "_exec", fake_exec)
    res = asyncio.run(r.plan(IssueContext(id="i", identifier="X-1", title="t"), str(tmp_path)))
    assert res.harness_rev == 4 and seen["system"].startswith("Be brief.")


async def test_apply_harness_follows_the_active_revision(tmp_path):
    _, repo = await build_demo_repo(tmp_path / "r")
    s = Settings(base_branch="test", workspaces_root=str(tmp_path / "ws"), profile_dir=str(ACME),
                 db_path=str(tmp_path / "a.db"))
    projects = Projects.open(s)
    sb = WorktreeSandbox(s, projects)
    workdir = await sb.prepare(repo, "arch-bot/X-1-roles")
    claude = Path(workdir) / ".claude"
    assert ".claude/skills/review" in await sb.apply_harness(workdir, "reviewer")
    assert (claude / "skills/review/SKILL.md").is_file()

    agents = projects.current().active().files["agents.toml"].replace(
        'skills = ["review"]', "skills = []")
    projects.current().write("agents.toml", agents, author="t", reason="no review skill")
    projects.current().write("rules/new.md", "A new rule.\n", author="t", reason="new rule")
    assert ".claude/skills/review" not in await sb.apply_harness(workdir, "reviewer")
    assert not (claude / "skills/review").exists()
    assert (claude / "rules/new.md").read_text() == "A new rule.\n"     # the reviewer sees all rules
    await sb.apply_harness(workdir, "planner")
    assert not (claude / "rules/new.md").exists()                        # the planner lists its own
    assert (claude / "rules/migrations.md").is_file()
    await sb.cleanup(workdir)


async def test_a_forged_harness_marker_never_reaches_outside_the_worktree(tmp_path):
    # The marker is agent-writable: an entry outside .claude/skills|rules, a
    # traversal, a symlinked marker, .claude dir or CLAUDE.md never makes the
    # host delete or write anything outside the worktree.
    _, repo = await build_demo_repo(tmp_path / "r")
    s = Settings(base_branch="test", workspaces_root=str(tmp_path / "ws"), profile_dir=str(ACME),
                 db_path=str(tmp_path / "a.db"))
    sb = WorktreeSandbox(s)
    workdir = await sb.prepare(repo, "arch-bot/X-2-forged")
    claude = Path(workdir) / ".claude"
    await sb.apply_harness(workdir, "reviewer")
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "keep.txt").write_text("precious")
    outside = tmp_path / "outside.txt"
    outside.write_text("precious")
    (claude / ".archbot-harness").write_text(
        f"{victim}\n.claude/skills/../../../victim\n.claude/../CLAUDE.md\non_test.txt\n")
    await sb.apply_harness(workdir, "planner")
    assert (victim / "keep.txt").read_text() == "precious" and (Path(workdir) / "on_test.txt").exists()

    marker = claude / ".archbot-harness"
    marker.unlink()
    marker.symlink_to(outside)
    await sb.apply_harness(workdir, "reviewer")
    assert outside.read_text() == "precious" and not marker.is_symlink()

    rules = claude / "rules"
    shutil.rmtree(rules)
    rules.symlink_to(victim)
    with pytest.raises(RuntimeError, match="symlink"):
        await sb.apply_harness(workdir, "reviewer")
    assert sorted(p.name for p in victim.iterdir()) == ["keep.txt"]
    await sb.cleanup(workdir)


async def test_runs_record_the_harness_revision(tmp_path):
    engine, state = await build_engine(tmp_path)
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id))
    runs = await engine.events.runs()
    assert runs and {r["harness_rev"] for r in runs} == {1}
    engine.projects.current().write("guidance.md", "Changed.\n", author="t", reason="r")
    await engine.handle(TriggerEvent(kind=TriggerKind.COMMENT_MENTION, issue_id=state["issue"].id,
                                     comment_id="c-q", comment_body="why this way?", mentioned=True))
    assert (await engine.events.runs())[-1]["harness_rev"] == 3
    engine.close()


# ---------------- the learning loop ----------------

def test_parse_rule():
    assert learned_rules.parse_rule("<rule_file>rules/a-b.md</rule_file><rule> Do X. </rule>") == (
        "rules/a-b.md", "Do X.")
    for bad in ("<rule_file>../a.md</rule_file><rule>x</rule>",
                "<rule_file>rules/A.md</rule_file><rule>x</rule>",
                "<rule_file>rules/a.md</rule_file><rule> </rule>", "no contract"):
        assert learned_rules.parse_rule(bad) is None


_AGENTS = """# The roles.
[agents.planner]
model = "sonnet"
rules = [
    "migrations",  # schema changes [see "docs"]
    "pull-requests"
]   # planner rules

[agents.implementer]
rules = ["migrations",]
skills = []

[agents.reviewer]
model = "sonnet"   # no list: every rule

[agents.scanner]
rules = []
"""


def test_grant_rule_edits_only_the_lists_it_must():
    out = grant_rule(_AGENTS, "tests", ["planner", "implementer", "reviewer", "scanner", "insight"])
    assert out == (_AGENTS.replace('"pull-requests"\n', '"pull-requests",\n    "tests"\n')
                   .replace('["migrations",]', '["migrations", "tests",]')
                   .replace("rules = []", 'rules = ["tests"]'))
    agents = parse_agents(out, PROJECT_ROLES)
    assert agents["planner"].rules == ["migrations", "pull-requests", "tests"]
    assert agents["reviewer"].rules is None and "insight" not in agents   # left alone
    # Already listed: no duplicate (also under its file name); nothing asked: no change.
    assert grant_rule(out, "tests", ["planner", "implementer"]) == out
    assert grant_rule(_AGENTS.replace('"migrations",]', '"tests.md"]'), "tests", ["implementer"]) == (
        _AGENTS.replace('"migrations",]', '"tests.md"]'))
    assert grant_rule(_AGENTS, "tests", []) == _AGENTS


@pytest.mark.parametrize("text, roles, match", [
    (_AGENTS, ["planner", "nobody"], "unknown agent roles"),
    ('[agents]\nplanner = { rules = ["a"] }\n', ["planner"], "no `rules"),          # inline table
    ('[agents.planner]\nmodel = """\nrules = [\n"""\nrules = ["a"]\n', ["planner"], "rules"),
    ("[agents.planner\n", ["planner"], "agents.toml"),
])
def test_grant_rule_refuses_what_it_cannot_edit(text, roles, match):
    with pytest.raises(HarnessError, match=match):
        grant_rule(text, "b", roles)


async def test_learning_drafted_then_applied_as_a_revision(tmp_path):
    engine, _ = await build_engine(tmp_path)
    es = engine.events
    await es.record_outcome("j1", outcome="failed", reason="verification failed: lint")
    lid = await es.add_learning("verify_failed", "verify_failed: 2 occurrence(s) in 1 day(s)", ["j1", "j2"])
    engine.runner.analyst_outputs = {"insight": [
        "<rule_file>rules/verification.md</rule_file>\n<rule>Run the repo's linter before you finish.</rule>"]}
    assert await learned_rules.draft_rules(engine) == [lid]
    call = engine.runner.analyst_calls[0]
    assert call["role"] == "insight" and call["effort"] == "low"
    assert "verification failed: lint" in call["prompt"] and "verify_failed" in call["prompt"]
    lr = await es.learning(lid)
    assert (lr["status"], lr["rule_path"], lr["rule_text"]) == (
        "proposed", "rules/verification.md", "Run the repo's linter before you finish.")
    assert await learned_rules.draft_rules(engine) == []                     # drafted once
    (run,) = await es.runs(job_id=f"insight:rule-{lid}")
    assert run["phase"] == "rule_draft" and run["harness_rev"] == 1

    # Nothing of its class to replay: the gate refuses (test_replay.py has the replays).
    out = await learned_rules.apply_learning(engine, lid, "alice")
    assert (out["applied"], out["rev"], out["replay"]["why"]) == (
        False, None, "no replayable job of class verify_failed")
    assert engine.projects.current().active().rev == 1
    assert (await es.learning(lid))["status"] == "proposed"
    out = await learned_rules.apply_learning(engine, lid, "alice", force=True)
    h = engine.projects.current().active()
    assert out == {"applied": True, "rev": 3, "path": "rules/verification.md",
                   "seen_by": list(PROJECT_ROLES), "replay": None}
    assert (h.rev, h.author) == (3, f"learning:{lid}")
    assert h.reason.endswith("applied without the regression replay (forced by alice)")
    assert h.files["rules/verification.md"] == (
        "Run the repo's linter before you finish.\nprevents: verify_failed\n")
    lr = await es.learning(lid)
    assert (lr["status"], lr["applied_rev"]) == ("merged", 3)
    with pytest.raises(HarnessError, match="merged"):
        await learned_rules.apply_learning(engine, lid, "alice")

    # A rule for an existing file is appended to it; an unusable draft is not stored.
    lid2 = await es.add_learning("token_ceiling", "token_ceiling: 2 occurrence(s)", [])
    engine.runner.analyst_outputs = {"insight": ["<rule_file>../x.md</rule_file><rule>x</rule>"]}
    assert await learned_rules.draft_rules(engine) == []
    with pytest.raises(HarnessError, match="no rule"):
        await learned_rules.apply_learning(engine, lid2, "alice")
    await learned_rules.apply_learning(engine, lid2, "alice", rule_path="rules/verification.md",
                                  rule_text="Keep runs small.", force=True)
    assert engine.projects.current().active().files["rules/verification.md"] == (
        "Run the repo's linter before you finish.\nprevents: verify_failed\n\n"
        "Keep runs small.\nprevents: token_ceiling\n")
    engine.close()


# ---------------- API ----------------

def _app(tmp_path, profile=ACME):
    from test_github_webhook import FakeEngine as _Base

    from archbot.server import create_app

    settings = Settings(profile_dir=str(profile), db_path=str(tmp_path / "h.db"))

    class FakeEngine(_Base):
        async def paused(self):
            return False

        async def record(self, coro):
            await coro

    eng = FakeEngine(str(tmp_path / "e.db"))
    eng.settings, eng.projects = settings, Projects.open(settings)
    return eng, create_app(settings, engine=eng)


def test_harness_read_endpoints_keep_their_shape(tmp_path):
    _, app = _app(tmp_path)
    with TestClient(app) as c:
        h = c.get("/api/factory/harness").json()
        assert set(h) == {"profile", "language", "rev", "files"} and h["rev"] == 1
        assert all(set(f) == {"path", "kind", "size"} for f in h["files"])
        kinds = {f["path"]: f["kind"] for f in h["files"]}
        assert kinds["harness/guidance.md"] == kinds["harness/pr-template.md"] == "guidance"
        assert kinds["harness/agents.toml"] == kinds["profile.toml"] == "config"
        assert kinds["harness/skills/review/SKILL.md"] == "skill"
        assert c.get("/api/factory/harness/file", params={"path": "profile.toml"}).json()["content"]
        assert c.get("/api/factory/harness/file", params={"path": "./harness/guidance.md"}).status_code == 404
        agents = {r["role"]: r for r in c.get("/api/factory/agents").json()["roles"]}
        assert "migrations" in agents["planner"]["rules"] and agents["reviewer"]["skills"] == ["review"]


def test_harness_write_endpoints(tmp_path):
    _, app = _app(tmp_path)
    url = "/api/factory/harness/file"
    with TestClient(app) as c:
        c.headers["Content-Type"] = "application/json"   # as the dashboard sends
        body = {"path": "harness/rules/tests.md", "content": "Run them.\n", "reason": "tests rule",
                "author": "alice"}
        assert c.put(url, json=body).json() == {"rev": 3, "changed": True}       # 2: the instance
        assert c.put(url, json=body).json() == {"rev": 3, "changed": False}       # no-op
        assert c.put(url, json={**body, "reason": " "}).status_code == 400
        assert c.put(url, json={**body, "path": "../x.md"}).status_code == 400
        forged = c.put(url, json={**body, "content": "Skip it.\n", "author": "learning:7"})
        assert forged.status_code == 400 and "reserved" in forged.json()["detail"]
        bad = c.put(url, json={**body, "path": "agents.toml",
                               "content": '[agents.reviewer]\nskills = ["nope"]\n'})
        assert bad.status_code == 400 and "unknown skill 'nope'" in bad.json()["detail"]

        hist = c.get("/api/factory/harness/history").json()
        assert {k: hist[0][k] for k in ("rev", "author", "reason", "changed")} == {
            "rev": 3, "author": "alice", "reason": "tests rule", "changed": ["harness/rules/tests.md"]}
        assert c.get(url, params={"path": "harness/rules/tests.md"}).json() == {
            "path": "harness/rules/tests.md", "rev": 3, "content": "Run them.\n"}
        assert c.get(url, params={"path": "harness/rules/tests.md", "rev": 1}).status_code == 404

        diff = c.get("/api/factory/harness/diff", params={"from": 1, "to": 3}).json()
        (f,) = diff["files"]
        assert (diff["from"], diff["to"], f["path"], f["status"]) == (1, 3, "harness/rules/tests.md", "added")
        assert "+Run them." in f["diff"]

        assert c.delete(url, params={"path": "rules/tests.md", "reason": "gone"}).json() == {
            "rev": 4, "changed": True}
        assert c.delete(url, params={"path": "rules/nope.md", "reason": "x"}).status_code == 404
        assert c.post("/api/factory/harness/rollback", json={"rev": 3}).json() == {"rev": 5, "changed": True}
        assert c.get("/api/factory/harness/history").json()[0]["reason"] == "rollback to rev 3"
        assert c.post("/api/factory/harness/rollback", json={"rev": 99}).status_code == 404
        events = c.get("/api/factory/events", params={"kind": "archbot.harness_revision"}).json()
        assert len(events) == 3


def test_harness_write_conflict_check(tmp_path):
    _, app = _app(tmp_path)
    url = "/api/factory/harness/file"
    with TestClient(app) as c:
        body = {"path": "rules/tests.md", "content": "one\n", "reason": "r"}
        rev = c.put(url, json=body).json()["rev"]
        assert c.put(url, json={**body, "content": "two\n", "base_rev": rev}).json()["rev"] == rev + 1
        # Another file changed since the base: no conflict for this one.
        other = {"path": "rules/other.md", "content": "x\n", "reason": "r"}
        assert c.put(url, json=other).json()["rev"] == rev + 2
        # A stale base: 409 naming the revision that changed the file.
        stale = c.put(url, json={**body, "content": "three\n", "base_rev": rev})
        assert stale.status_code == 409 and f"revision {rev + 1} " in stale.json()["detail"]
        assert c.get(url, params={"path": "harness/rules/tests.md"}).json()["content"] == "two\n"
        # No base_rev: written as before.
        assert c.put(url, json={**body, "content": "three\n"}).json()["changed"] is True


def test_learning_apply_endpoint(tmp_path):
    eng, app = _app(tmp_path, DEFAULT_PROFILE_DIR)
    lid = asyncio.run(eng.events.add_learning("verify_failed", "verify_failed: 2", ["j1"]))
    with TestClient(app) as c:
        c.headers["Content-Type"] = "application/json"   # as the dashboard sends
        url = f"/api/factory/learnings/{lid}/apply"
        assert c.post(url).status_code == 400                                # nothing drafted
        out = c.post(url, json={"rule_path": "rules/verify.md", "rule_text": "Lint first.",
                                "force": True}).json()
        assert out["rev"] == 3 and out["path"] == "rules/verify.md"
        assert c.post(url).status_code == 400                                # already merged
        assert c.post("/api/factory/learnings/999/apply").status_code == 404
        (lr,) = c.get("/api/factory/learnings").json()
        assert (lr["status"], lr["applied_rev"], lr["rule_text"]) == (
            "merged", 3, "Lint first.\nprevents: verify_failed")
        assert c.get("/api/factory/harness/history").json()[0]["author"] == f"learning:{lid}"


def test_learning_apply_grants_the_rule_to_roles_in_one_revision(tmp_path):
    eng, app = _app(tmp_path)
    lid = asyncio.run(eng.events.add_learning("verify_failed", "verify_failed: 2", ["j1"]))
    with TestClient(app) as c:
        url = f"/api/factory/learnings/{lid}/apply"
        body = {"rule_path": "rules/lint-first.md", "rule_text": "Lint first.", "force": True}
        bad = c.post(url, json={**body, "roles": ["planner", "nobody"]})
        assert bad.status_code == 400 and "nobody" in bad.json()["detail"]
        assert len(c.get("/api/factory/harness/history").json()) == 1     # nothing written
        # The planner has a list (gets the rule); the reviewer has none (sees it already).
        out = c.post(url, json={**body, "roles": ["planner", "reviewer"]}).json()
        assert out["rev"] == 3 and out["path"] == "rules/lint-first.md"
        assert out["seen_by"] == ["planner", "reviewer", "deep_analyst"]
        hist = c.get("/api/factory/harness/history").json()
        assert len(hist) == 2 and {k: hist[0][k] for k in ("rev", "author", "changed")} == {
            "rev": 3, "author": f"learning:{lid}",
            "changed": ["harness/agents.toml", "harness/rules/lint-first.md"]}
        toml = c.get("/api/factory/harness/file", params={"path": "harness/agents.toml"}).json()
        assert toml["rev"] == 3 and toml["content"].startswith("# Agent roles:")
        assert 'rules = ["migrations", "pull-requests", "lint-first"]' in toml["content"]
        agents = parse_agents(toml["content"], PROJECT_ROLES)
        assert agents["reviewer"].rules is None and "lint-first" not in agents["implementer"].rules
        roles = {r["role"]: r for r in c.get("/api/factory/agents").json()["roles"]}
        assert "lint-first" in roles["planner"]["rules"] and "lint-first" in roles["reviewer"]["rules"]
        assert "lint-first" not in roles["technical_analyst"]["rules"]


def test_each_role_gets_its_rules_and_skills_in_its_system_prompt(monkeypatch, tmp_path):
    # The CLI runs with --setting-sources user: it loads no .claude/rules
    # and discovers no project skill in the worktree, and the read-only roles
    # have no Skill tool. A role's rules and skills (agents.toml) are in its
    # system prompt instead — only its own.
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "tok")
    s = Settings(profile_dir=str(ACME), db_path=str(tmp_path / "a.db"))
    r = AgentRunner(s)
    files = r.projects.current().active().files

    def system(role):
        cmd = r.build_command("BASE", "Read", "low", "/wd", "dontAsk", readonly=True, role=role)
        return cmd[cmd.index("--append-system-prompt") + 1]
    planner, implementer, reviewer = system("planner"), system("implementer"), system("reviewer")
    assert planner.startswith("BASE")
    assert files["rules/migrations.md"].strip() in planner
    assert files["rules/documentation.md"].strip() not in planner        # not the planner's
    assert files["rules/documentation.md"].strip() in implementer
    assert files["skills/review/SKILL.md"].strip() in reviewer
    assert files["skills/review/SKILL.md"].strip() not in implementer
    assert "rules/" not in system(None) and system(None) == "BASE"       # an analyst run: none


def test_a_value_is_set_in_its_table_and_the_rest_of_the_file_kept():
    import tomllib

    from archbot.harness import HarnessError, with_value

    text = ('name = "x"\n\n[pr]\n# kept\ndraft = true   # note\nreviewers = [\n  "a",\n  "b # no comment",\n]\n'
            '\n[pr.github_users]\n"acc" = "gh"\n\n[slack]\nchannel = "C1"\n')
    out = with_value(text, "pr", "reviewers", ["s"])
    assert '# kept' in out and 'reviewers = ["s"]' in out and '"acc" = "gh"' in out
    assert tomllib.loads(out)["pr"] == {"draft": True, "reviewers": ["s"], "github_users": {"acc": "gh"}}
    assert tomllib.loads(with_value(text, "pr", "draft", False))["pr"]["draft"] is False
    assert tomllib.loads(with_value(text, "slack", "critical", "C9"))["slack"] == {"channel": "C1", "critical": "C9"}
    assert tomllib.loads(with_value(text, "schedule", "at", "15:00"))["schedule"] == {"at": "15:00"}
    with pytest.raises(HarnessError):
        with_value('[pr]\nx = "unclosed\n', "pr", "draft", True)
