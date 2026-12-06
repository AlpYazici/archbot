"""Factory policy (P): glob semantics, risk classes, plan-path prediction,
and the engine's brakes — pause switch, daily token ceiling and a nearly
full disk (new work queues; the caps themselves are in test_queue), job token ceiling,
high-risk approval override, diff-size (lines, files) and forbidden-path
gates, the planner's split rule."""

import asyncio
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from archbot.config import Settings
from archbot.models import RunUsage, TriggerEvent, TriggerKind
from archbot.observer import classify
from archbot.policy import (
    Policy,
    ProjectLimits,
    RiskRules,
    content_risks,
    counted_lines,
    glob_match,
    high_paths,
    human_review_reasons,
    parse_policy,
    paths_in_text,
    review_base,
    reviewers_to_ask,
    risk_class,
    security_needs_human,
)
from archbot.profile_messages import MessagesProfile
from archbot.simulation import build_engine
from archbot.store import JobStore
from archbot.system_prompts import system_plan
from tests.profile_dirs import load_policy

ROOT = Path(__file__).resolve().parents[1]
ACME = load_policy(ROOT / "examples" / "acme" / "projects" / "acme")
HOTFIX_PARENT = {"id": "p", "identifier": "X-1", "title": "p", "issue_type": "Hotfix"}


# ---------------- pure functions ----------------

def test_glob_semantics():
    assert glob_match("db/migrations/1.sql", "**/migrations/**")
    assert glob_match("migrations/1.sql", "**/migrations/**")      # **/ may be empty
    assert not glob_match("a/b.md", "*.md")                       # * stays in a segment
    assert glob_match("a/b.md", "**/*.md")
    assert glob_match("./docs/x.md", "docs/**")
    assert not glob_match("src/migrationsx/1.sql", "**/migrations/**")


def test_acme_risk_classes():
    assert risk_class(["backend/src/migrations/1700-x.ts"], ACME) == "high"
    assert risk_class(["backend/scripts/nightly-cleanup-cron.cjs"], ACME) == "high"
    assert risk_class(["backend/src/middleware/auth.ts"], ACME) == "high"
    assert risk_class(["docs/a.md", "backend/tests/x.spec.ts"], ACME) == "low"
    assert risk_class(["frontend/components/x.tsx", "docs/a.md"], ACME) == "medium"
    assert risk_class([], ACME) == "low"


def test_missing_policy_file_is_defaults(tmp_path):
    assert load_policy(tmp_path) == Policy()


def test_the_review_rules_decide_in_code_and_default_to_no_rule():
    """`[review]`: missing = every base, no size gate, no score needed,
    nothing important, nobody to ask; an unknown key is refused."""
    off = parse_policy("")
    assert review_base("anything", off) and not security_needs_human(None, off)
    assert human_review_reasons(["a.py"], {"a.py": 10_000}, "demo", off) == []
    assert reviewers_to_ask("demo", "alice", [], off) == ([], [])
    with pytest.raises(ValueError):
        parse_policy("[review]\nmax_line = 3\n")
    with pytest.raises(ValueError):
        parse_policy("[review.repo.demo]\nagent = false\n")

    p = parse_policy(
        '[limits]\nsize_ignore = ["**/*.md"]\n'
        '[review]\nbases = ["test"]\nmax_lines = 100\nsecurity_threshold = 8\nimportant = [".github/**"]\n'
        '[review.repo.demo]\nimportant = ["src/auth/**"]\nreviewers = ["alice", "bob"]\n')
    assert review_base("test", p) and not review_base("main", p)
    # Lines are counted like the agent's diff caps: size_ignore is left out.
    assert counted_lines({"README.md": 900, "a.py": 50}, p) == {"a.py": 50}
    assert human_review_reasons(["README.md", "a.py"], {"README.md": 900, "a.py": 50}, "demo", p) == []
    [size] = human_review_reasons(["a.py"], {"a.py": 101}, "demo", p)
    assert (size.kind, size.lines) == ("size", 101)
    [imp] = human_review_reasons([".github/ci.yml", "src/auth/x.py", "src/b.py"], {}, "demo", p)
    assert imp.kind == "important" and imp.paths == [".github/ci.yml", "src/auth/x.py"]
    assert human_review_reasons(["src/auth/x.py"], {}, "other", p) == []    # another repo's glob
    assert [security_needs_human(s, p) for s in (None, 7, 8, 9)] == [True, False, True, True]
    # In order, without the author; nobody new while one of them is requested.
    assert reviewers_to_ask("demo", "Alice", [], p) == (["bob"], ["bob"])
    assert reviewers_to_ask("demo", "carol", [], p) == (["alice", "bob"], ["alice"])
    assert reviewers_to_ask("demo", "carol", ["bob"], p) == (["alice", "bob"], [])
    assert reviewers_to_ask("demo", "carol", ["dave"], p) == (["alice", "bob"], ["alice"])
    assert reviewers_to_ask("demo", "bob", [], parse_policy(
        '[review.repo.demo]\nreviewers = ["bob"]\n')) == ([], [])


def test_paths_in_text():
    plan = "1. Edit `src/migrations/17-add.ts` and app/page.tsx (see https://x.io/a/b).\n2. README.md"
    assert paths_in_text(plan) == ["src/migrations/17-add.ts", "app/page.tsx", "README.md"]


def test_a_directory_named_in_a_plan_predicts_what_goes_inside_it():
    # A plan that names a new file by its directory (its name is not known
    # yet) or a directory itself still predicts the directory's risk class.
    policy = Policy(risk=RiskRules(high=["**/migrations/**", "**/auth/**", "**/Dockerfile*"]))
    plan = ("- `backend/src/migrations/<generator timestamp>-AddX.ts` (new)\n"
            "- only `src/auth/` changes\n- `deploy/Dockerfile`")
    paths = paths_in_text(plan)
    assert paths[:2] == ["backend/src/migrations", "backend/src/migrations/…"]
    assert high_paths(paths, policy) == [
        "backend/src/migrations/…", "src/auth/…", "deploy/Dockerfile"]
    assert risk_class(paths_in_text("- `backend/src/general/x.ts`, and/or"), policy) == "medium"
    # Prose with a slash is no directory, even when it reads like one.
    assert paths_in_text("the endpoint/auth check stays") == ["endpoint/auth"]
    assert paths_in_text("all of src/auth/ moves") == ["src/auth", "src/auth/…"]


# ---------------- engine brakes ----------------

async def _assign(engine, state):
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id))
    return await engine.store.get_for_issue(state["issue"].id)


async def test_pause_queues_new_work_but_not_hotfix(tmp_path):
    engine, state = await build_engine(tmp_path)
    await engine.store.set_setting("paused", True)
    jobs = await _assign(engine, state)
    assert [j.phase.value for j in jobs] == ["queued"]
    assert jobs[0].queue_reason == "the factory is paused."
    assert any("Queued (position 1) — the factory is paused." in c for c in state["comments"])
    assert not engine.github.calls
    assert any(e["kind"] == "archbot.queued" for e in await engine.events.events())

    await engine.store.delete_for_issue(state["issue"].id)
    state["issue"].parent = HOTFIX_PARENT
    jobs = await _assign(engine, state)
    assert jobs and jobs[0].pr_url


async def test_daily_token_ceiling_queues(tmp_path):
    engine, state = await build_engine(tmp_path)
    engine.instance.limits.max_tokens_per_day = 100
    await engine.events.record_run(phase="planning", ok=True,
                                   usage=RunUsage(input_tokens=80, output_tokens=40))
    jobs = await _assign(engine, state)
    assert jobs[0].phase.value == "queued" and "daily token ceiling" in jobs[0].queue_reason
    assert any("daily token ceiling" in c for c in state["comments"])


async def test_job_token_ceiling_stops_runs(tmp_path):
    engine, state = await build_engine(tmp_path)
    engine.policy.limits.max_tokens_per_job = 1  # the stub plan run alone exceeds it
    jobs = await _assign(engine, state)
    assert jobs[0].phase.value == "error"
    assert "token ceiling per job" in jobs[0].error


async def test_plan_with_high_risk_path_forces_gate(tmp_path):
    engine, state = await build_engine(tmp_path)  # approval off (straight through)
    orig = engine.runner.plan

    async def plan(*a, **kw):
        r = await orig(*a, **kw)
        r.text += "\n3. Add `db/migrations/0001_init.sql`."
        return r
    engine.runner.plan = plan
    jobs = await _assign(engine, state)
    assert jobs[0].phase.value == "awaiting_approval" and not jobs[0].pr_url
    assert any("high-risk paths" in c for c in state["comments"])


async def test_high_risk_diff_parks_until_human_approval(tmp_path):
    engine, state = await build_engine(tmp_path)
    engine.policy.risk.high = ["feature.txt"]  # the stub implement writes feature.txt
    orig = engine.runner.plan

    async def vague_plan(*a, **kw):  # names no path: the prediction cannot see it
        r = await orig(*a, **kw)
        r.text = "Add the flag."
        return r
    engine.runner.plan = vague_plan
    jobs = await _assign(engine, state)
    job = jobs[0]
    assert job.phase.value == "awaiting_approval" and job.risk_class == "high"
    assert not job.pr_url and state["state_changes"][-1]["state"] != "Review"
    out = await engine.events.outcomes()
    assert out[0]["outcome"] == "blocked"

    await engine.handle(TriggerEvent(
        kind=TriggerKind.COMMENT_MENTION, issue_id=state["issue"].id,
        comment_body="approve", mentioned=False,
    ))
    job = (await engine.store.get_for_issue(state["issue"].id))[0]
    assert job.human_approved and job.pr_url and job.phase.value == "done"
    assert "Risk class: **high**" in engine.github.calls[-1]["body"]


async def test_a_high_risk_change_is_reviewed_by_the_reviewers_escalation_model(tmp_path):
    """Eyes other than the builder's model where a miss costs most: the
    reviewer role's escalate_model reviews a change the policy classes high
    (here by the path it touches); any other keeps the role's model."""
    engine, state = await build_engine(tmp_path)
    engine.projects.current().write("agents.toml", '[agents.reviewer]\nmodel = "sonnet"\n'
                                    'escalate_model = "opus"\n', author="t", reason="review model")
    await _assign(engine, state)
    assert engine.runner.review_calls[-1]["model"] is None             # not high: the role's model

    engine2, state2 = await build_engine(tmp_path / "b")
    engine2.projects.current().write("agents.toml", '[agents.reviewer]\nmodel = "sonnet"\n'
                                     'escalate_model = "opus"\n', author="t", reason="review model")
    engine2.policy.risk.high = ["feature.txt"]                           # the stub implement writes it
    orig = engine2.runner.plan

    async def vague_plan(*a, **kw):   # names no path: no gate before the change exists
        r = await orig(*a, **kw)
        r.text = "Add the flag."
        return r
    engine2.runner.plan = vague_plan
    await _assign(engine2, state2)
    assert engine2.runner.review_calls[0]["model"] == "opus"


async def test_diff_size_gate(tmp_path):
    engine, state = await build_engine(tmp_path)
    engine.policy.limits.max_diff_lines = 0  # off
    jobs = await _assign(engine, state)
    assert jobs[0].pr_url and jobs[0].diff_lines >= 1

    engine2, state2 = await build_engine(tmp_path / "b")
    engine2.policy.limits.max_diff_lines = 0
    engine2.policy.limits.max_diff_lines = 1
    orig = engine2.runner.implement

    async def big(issue, plan_text, workdir, **kw):
        r = await orig(issue, plan_text, workdir, **kw)
        Path(workdir, "big.txt").write_text("x\n" * 5)
        return r
    engine2.runner.implement = big
    jobs = await _assign(engine2, state2)
    assert jobs[0].phase.value == "error" and "changed lines" in jobs[0].error
    assert not engine2.github.calls


async def test_file_count_gate(tmp_path):
    def two_files(engine):
        orig = engine.runner.implement

        async def implement(issue, plan_text, workdir, **kw):
            r = await orig(issue, plan_text, workdir, **kw)
            Path(workdir, "other.txt").write_text("x\n")
            return r
        engine.runner.implement = implement

    engine, state = await build_engine(tmp_path)
    engine.policy.limits.max_files = 0  # off
    two_files(engine)
    jobs = await _assign(engine, state)
    assert jobs[0].pr_url and len(jobs[0].changed_files) >= 2

    engine2, state2 = await build_engine(tmp_path / "b")
    engine2.policy.limits.max_files = 1
    two_files(engine2)
    jobs = await _assign(engine2, state2)
    assert jobs[0].phase.value == "error" and "files (limit 1)" in jobs[0].error
    assert not engine2.github.calls
    assert classify(jobs[0].error) == "diff_too_large"      # the observer's class for both caps


async def test_the_size_cap_counts_code_and_stretches_for_a_change_that_cannot_be_split(tmp_path):
    # `size_ignore` paths (documentation) are not counted; over the cap but
    # within the stretch the PR still opens, marked over the limit; past the
    # stretch there is no PR.
    def writes(engine, files):
        orig = engine.runner.implement

        async def implement(issue, plan_text, workdir, **kw):
            r = await orig(issue, plan_text, workdir, **kw)
            for name, n in files.items():
                Path(workdir, name).parent.mkdir(parents=True, exist_ok=True)
                Path(workdir, name).write_text("x\n" * n)
            return r
        engine.runner.implement = implement

    async def run(path, files):
        engine, state = await build_engine(path)
        limits = engine.policy.limits
        limits.max_diff_lines, limits.max_diff_lines_stretch, limits.max_files = 30, 60, 3
        limits.size_ignore = ["**/*.md", "docs/**"]
        writes(engine, files)
        return engine, (await _assign(engine, state))[0]

    engine, job = await run(tmp_path / "a", {"README.md": 200, "docs/x/notes.txt": 200, "docs/y.txt": 9})
    assert job.pr_url and job.oversize is None and job.diff_lines >= 400   # the size stays the whole diff
    engine, job = await run(tmp_path / "b", {"src/big.py": 40})
    assert job.pr_url and job.oversize.startswith("4") and "(limit 30)" in job.oversize
    assert "## 📏 Over the size limit" in engine.github.calls[-1]["body"]
    engine, job = await run(tmp_path / "c", {"src/big.py": 80})
    assert job.phase.value == "error" and not engine.github.calls
    assert "(limit 30; 60 for a change that cannot be split)" in job.error
    assert classify(job.error) == "diff_too_large"


def test_default_caps_and_the_planners_split_rule():
    assert (Policy().limits.max_diff_lines, Policy().limits.max_files) == (400, 15)
    assert (ACME.limits.max_diff_lines, ACME.limits.max_files) == (400, 15)
    text = system_plan(Policy().limits)
    assert "at most 400 changed lines and 15 files" in text
    assert "propose a split into smaller sub-tasks" in text and "questions block" in text
    assert "at most 400 changed lines;" in system_plan(ProjectLimits(max_files=0))
    assert "SIZE" not in system_plan(ProjectLimits(max_diff_lines=0, max_files=0))
    text = system_plan(ProjectLimits(max_diff_lines=1000, max_diff_lines_stretch=1500, max_files=0,
                                     size_ignore=["**/*.md"]))
    assert "at most 1000 changed lines (not counted: **/*.md)" in text
    assert "up to 1500 only when the change cannot be split" in text


def test_the_planner_gets_the_projects_caps(monkeypatch, tmp_path):
    from test_knowledge import _cmds, _system

    from archbot.agent_runner import AgentRunner

    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "tok")
    r = AgentRunner(Settings(db_path=str(tmp_path / "a.db")))
    assert "at most 400 changed lines and 15 files" in _system(_cmds(r, monkeypatch)["planner"])


async def test_forbidden_path_fails_job(tmp_path):
    engine, state = await build_engine(tmp_path)
    engine.policy.implementer.forbidden_paths = ["feature.txt"]
    jobs = await _assign(engine, state)
    assert jobs[0].phase.value == "error" and "may not modify" in jobs[0].error


def test_pause_api(tmp_path):
    from test_github_webhook import FakeEngine as _Base

    from archbot.server import create_app

    class FakeEngine(_Base):
        def __init__(self, path):
            super().__init__(path)
            self.store = JobStore(path)

        async def paused(self):
            return bool(await self.store.get_setting("paused"))

    eng = FakeEngine(str(tmp_path / "archbot.db"))
    with TestClient(create_app(Settings(), engine=eng)) as c:
        assert c.get("/api/factory/pause").json() == {"paused": False}
        assert c.post("/api/factory/pause", json={"paused": True}).json() == {"paused": True}
        assert c.get("/api/factory/pause").json() == {"paused": True}


async def test_revision_goes_through_the_policy_gate(tmp_path):
    engine, state = await build_engine(tmp_path)
    jobs = await _assign(engine, state)
    assert jobs[0].pr_url
    calls_before = len(engine.github.calls)
    engine.policy.limits.max_diff_lines = 1   # the revision diff is now too big
    await engine.handle(TriggerEvent(
        kind=TriggerKind.COMMENT_MENTION, issue_id=state["issue"].id,
        comment_body="@arch-bot also handle the null case",
    ))
    assert any("Revision not pushed" in c and "changed lines" in c for c in state["comments"])
    assert len(engine.github.calls) == calls_before


MIGRATION_RULE = {"paths": ["**/migrations/**"], "ignore_after": r"\bdown\s*\(",
                  "patterns": [r"\bDROP\s+(TABLE|COLUMN)\b", r"\bUPDATE\s+\S+\s+SET\b"]}
WIDEN = ('export class X { async up(q) { await q.query(`ALTER TABLE "t" DROP CONSTRAINT "c"`);\n'
         'await q.query(`ALTER TABLE "t" ADD CONSTRAINT "c" CHECK (s IN (\'a\', \'b\'))`); }\n'
         'async down(q) { await q.query(`ALTER TABLE "t" DROP COLUMN "x"`); } }')


def test_a_migration_is_high_risk_only_by_what_its_up_does():
    policy = Policy(risk=RiskRules(high_content=[MIGRATION_RULE]))
    path = "backend/src/migrations/17-x.ts"
    # Widening a CHECK (drop + add the constraint) is not destructive; the
    # down() that drops a column undoes the change and is not read.
    assert content_risks({path: WIDEN}, policy) == []
    dropping = WIDEN.replace("ADD CONSTRAINT", "DROP COLUMN \"old\"; ADD CONSTRAINT")
    assert content_risks({path: dropping}, policy) == [f"{path}: DROP COLUMN"]
    assert content_risks({path: "await q.query(`update orders set status = 1`)"}, policy) == [
        f"{path}: update orders set"]
    # Only the rule's paths are read.
    assert content_risks({"src/app.ts": "DROP TABLE x"}, policy) == []
    with pytest.raises(ValueError):
        RiskRules(high_content=[{**MIGRATION_RULE, "patterns": ["(unclosed"]}])


@pytest.mark.parametrize("up, risk", [
    ('await q.query(`ALTER TABLE "t" ADD CONSTRAINT "c" CHECK (s IN (1))`);', "medium"),
    ('await q.query(`ALTER TABLE "t" DROP COLUMN "x"`);', "high"),
])
async def test_the_gate_classifies_a_migration_by_its_content(tmp_path, up, risk):
    engine, state = await build_engine(tmp_path)
    engine.policy.risk.high = []
    engine.policy.risk.high_content = RiskRules(high_content=[MIGRATION_RULE]).high_content
    engine.runner.implement_writes = {"db/migrations/17-x.ts": f"async up(q) {{ {up} }}\nasync down(q) {{ DROP TABLE t }}\n"}
    job = (await _assign(engine, state))[0]
    assert job.risk_class == risk
    if risk == "high":
        assert job.risk_reasons == ["db/migrations/17-x.ts: DROP COLUMN"]
        assert not job.pr_url                       # a high-risk change waits for a person
    else:
        assert job.risk_reasons == [] and job.pr_url


def test_dot_paths_match_their_patterns():
    # A leading "./" is dropped, a leading dot is part of the name: the
    # forbidden `.github/` / `.claude/` paths and dot risk patterns match.
    from archbot.policy import forbidden_touched, glob_match
    assert glob_match(".github/workflows/ci.yml", ".github/workflows/**")
    assert glob_match(".claude/settings.json", ".claude/**")
    assert glob_match("./src/a.py", "src/**") and glob_match("././src/a.py", "src/*.py")
    assert not glob_match("github/workflows/ci.yml", ".github/workflows/**")
    assert not glob_match(".github/workflows/ci.yml", "github/**")
    policy = Policy()
    policy.implementer.forbidden_paths = [".github/workflows/**", ".claude/**"]
    assert forbidden_touched([".github/workflows/ci.yml", "src/a.py", ".claude/rules/x.md"], policy) == [
        ".github/workflows/ci.yml", ".claude/rules/x.md"]


async def test_the_change_is_measured_against_its_base_commit(tmp_path):
    # A teammate's merge into the base branch during the job never enters the
    # job's diff: the policy gate and the review diff use the merge base.
    from archbot import git_ops
    engine, state = await build_engine(tmp_path)
    remote = engine.registry.repos[0].remote
    orig = engine.runner.implement

    async def implement(issue, plan_text, workdir, **kw):
        r = await orig(issue, plan_text, workdir, **kw)
        mate, who = tmp_path / "mate", ["-c", "user.name=m", "-c", "user.email=m@m"]
        await git_ops.run_git(["clone", "-b", "test", remote, str(mate)], cwd=str(tmp_path))
        (mate / "teammate.py").write_text("x = 1\n" * 50)
        await git_ops.run_git([*who, "add", "-A"], cwd=str(mate))
        await git_ops.run_git([*who, "commit", "-m", "mate"], cwd=str(mate))
        await git_ops.run_git(["push", "origin", "test"], cwd=str(mate))
        await git_ops.run_git(["fetch", "origin"], cwd=workdir)       # origin/test moved on
        return r
    engine.runner.implement = implement
    reviewed = []
    orig_review = engine.runner.review_diff

    async def review_diff(issue, plan_text, diff_text, workdir, **kw):
        reviewed.append(diff_text)
        return await orig_review(issue, plan_text, diff_text, workdir, **kw)
    engine.runner.review_diff = review_diff
    job = (await _assign(engine, state))[0]
    assert job.pr_url and "teammate.py" not in job.changed_files and job.diff_lines < 50
    assert all("teammate.py" not in d for d in reviewed)


async def test_editing_gitattributes_is_high_risk(tmp_path):
    # .gitattributes can hide a change from a diff: always a high-risk path.
    engine, state = await build_engine(tmp_path)
    orig = engine.runner.implement

    async def implement(issue, plan_text, workdir, **kw):
        r = await orig(issue, plan_text, workdir, **kw)
        Path(workdir, ".gitattributes").write_text("*.py -diff\n")
        return r
    engine.runner.implement = implement
    job = (await _assign(engine, state))[0]
    assert job.risk_class == "high"
    assert any(r.startswith(".gitattributes: ") for r in job.risk_reasons)


async def test_a_change_carrying_a_credential_is_never_committed(tmp_path, monkeypatch):
    # The value of a credential of the process, or a well-known token shape,
    # in the lines a change adds: the job fails before commit; the reason
    # names the file and the kind, never the value.
    secret = "sk-ant-oat01-" + "Q" * 40
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", secret)
    for name, text in (("leak.txt", f"token {secret}\n"),
                       ("cfg.py", "GH = 'ghp_" + "a" * 36 + "'\n")):
        engine, state = await build_engine(tmp_path / name)
        orig = engine.runner.implement

        async def implement(issue, plan_text, workdir, _o=orig, _n=name, _t=text, **kw):
            r = await _o(issue, plan_text, workdir, **kw)
            Path(workdir, _n).write_text(_t)
            return r
        engine.runner.implement = implement
        job = (await _assign(engine, state))[0]
        assert job.phase.value == "error" and not engine.github.calls, name
        assert f"{name}: " in job.error and "credential" in job.error
        assert secret not in job.error and "ghp_" + "a" * 36 not in job.error


async def test_a_nearly_full_disk_queues_new_work_and_alerts_once(tmp_path, monkeypatch):
    """Under 1 GB free on the data or the root disk, new work waits (QUEUED,
    the reason said) instead of failing on the full disk; one `disk_low`
    alert per shortage."""
    import collections

    from archbot.engine import capacity as engine_mod

    engine, state = await build_engine(tmp_path)
    alerts = []

    async def installation_alert(kind, text):
        alerts.append((kind, text(MessagesProfile())))
    engine.installation_alert = installation_alert
    usage = collections.namedtuple("usage", "total used free")
    monkeypatch.setattr(engine_mod.shutil, "disk_usage",
                        lambda p: usage(100 * 2**30, 100 * 2**30 - 75 * 2**20, 75 * 2**20)
                        if str(p) == "/" else usage(100 * 2**30, 10 * 2**30, 90 * 2**30))
    jobs = await _assign(engine, state)
    assert jobs[0].phase.value == "queued" and "75 MB free on the root disk" in jobs[0].queue_reason
    assert await engine.brakes() and await engine.brakes()
    await asyncio.sleep(0)
    assert alerts == [("disk_low", "💾 75 MB free on the root disk: new agent work waits until there is room.")]
