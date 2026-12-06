"""Instance profile: loading/validation, profile-driven behavior (approval
words, tiers, PR template, analysis fields), harness injection into the
worktree, and the guard that keeps organization data out of the package."""

import os
import re
import shutil
import subprocess
import unicodedata
from pathlib import Path

import pytest

from archbot import git_ops
from archbot.agent_roles import ROLE_FACTS, ROLES
from archbot.config import Settings
from archbot.engine.approvals import _is_approval
from archbot.engine.tiers import TIER_CHORE, TIER_HOTFIX, resolve_review_effort, resolve_tier
from archbot.harness import HarnessError, read_dir, validate
from archbot.job_worktrees import WorktreeSandbox
from archbot.models import IssueContext, Job, Phase, TriggerEvent, TriggerKind
from archbot.profile import DEFAULT_PROFILE_DIR
from archbot.profile_messages import MessagesProfile
from archbot.projects import Projects
from archbot.repos import parse_pool
from archbot.simulation import build_demo_repo, build_engine
from archbot.workpackage import _ROLE_STAGES
from tests.profile_dirs import load_profile

ROOT = Path(__file__).resolve().parents[1]
ACME = ROOT / "examples" / "acme" / "projects" / "acme"


def _copy_default(tmp_path) -> Path:
    dst = tmp_path / "prof"
    shutil.copytree(DEFAULT_PROFILE_DIR, dst)
    return dst


# ---------------- loading / validation ----------------

def test_default_profile_loads_and_is_neutral(tmp_path):
    projects = Projects.open(Settings(db_path=str(tmp_path / "a.db")))
    p = projects.profile
    assert p.name == "default" and p.language == "English"
    assert p.tracker.transitions == {"start": "Start", "review": "Review"}
    assert p.tracker.fields == {}
    assert "senior software engineer" in projects.current().active().guidance
    assert projects.current().active().agents == {}


def test_example_profile_loads(tmp_path):
    projects = Projects.open(Settings(profile_dir=str(ACME), db_path=str(tmp_path / "a.db")))
    p, h = projects.profile, projects.current().active()
    assert p.name == "acme" and p.language == "English"
    assert p.tracker.fields == {
        "business_analysis": "customfield_10100",
        "technical_analysis": "customfield_10101",
    }
    assert {"technical-analysis", "review"} <= set(h.entries("skills"))
    assert h.agent("implementer").model == "sonnet" and h.agent("implementer").escalate_model == "opus"
    assert h.agent("reviewer").skills == ["review"]


def test_every_role_has_its_facts():
    assert set(ROLE_FACTS) == set(ROLES)
    sees = {"guidance", "rules", "skills", "repo_docs", "work_package", "knowledge", "related_repos",
            "factory", "repo_pool"}
    for f in ROLE_FACTS.values():
        assert f.summary and f.memory in ("new", "build", "fresh", "thread")
        assert f.access in ("read", "write")
        assert set(f.sees) <= sees and "guidance" in f.sees
        assert f.in_repo == ("rules" in f.sees) == ("skills" in f.sees)
    # The roles in a checkout are exactly the ones with a job stage.
    assert {r for r, f in ROLE_FACTS.items() if f.in_repo} == set(_ROLE_STAGES)
    # The screenshotter writes only in its scratch snapshot and /shots.
    assert [r for r, f in ROLE_FACTS.items() if f.access == "write"] == [
        "tester", "implementer", "screenshotter"]
    # Only the Assistant reads the factory folder, on one session per thread.
    assert [r for r, f in ROLE_FACTS.items() if "factory" in f.sees] == ["assistant"]
    assert ROLE_FACTS["assistant"].memory == "thread"


def test_missing_profile_toml_fails(tmp_path):
    with pytest.raises(FileNotFoundError):
        load_profile(tmp_path)


def test_agent_roles_in_profile_toml_fail(tmp_path):
    prof = _copy_default(tmp_path)
    toml = prof / "profile.toml"
    toml.write_text(toml.read_text() + '\n[agents.planner]\nmodel = "haiku"\n')
    with pytest.raises(ValueError, match="harness/agents.toml"):
        load_profile(prof)


def test_the_intake_table_is_read(tmp_path):
    prof = _copy_default(tmp_path)
    toml = prof / "profile.toml"
    toml.write_text(toml.read_text() + '\n[intake]\njql = "project = DEMO"\nper_day = 3\n')
    intake = load_profile(prof).intake
    assert (intake.jql, intake.per_day) == ("project = DEMO", 3)


def test_missing_guidance_fails_the_seed(tmp_path):
    prof = _copy_default(tmp_path)
    (prof / "harness" / "guidance.md").unlink()
    settings = Settings(profile_dir=str(prof), db_path=str(tmp_path / "a.db"))
    with pytest.raises(HarnessError, match="guidance.md is required"):
        Projects.open(settings).current().active()


def test_template_without_placeholders_fails_the_seed(tmp_path):
    prof = _copy_default(tmp_path)
    (prof / "harness" / "pr-template.md").write_text("## Problem\n\n{title}\n")
    settings = Settings(profile_dir=str(prof), db_path=str(tmp_path / "a.db"))
    with pytest.raises(HarnessError, match="placeholders"):
        Projects.open(settings).current().active()


def test_empty_approval_words_fail(tmp_path):
    prof = _copy_default(tmp_path)
    toml = prof / "profile.toml"
    toml.write_text(re.sub(r"approval_words = \[.*?\]", "approval_words = []", toml.read_text()))
    with pytest.raises(ValueError, match="approval_words"):
        load_profile(prof)


# ---------------- profile-driven behavior ----------------

def test_example_approval_words():
    words = load_profile(ACME).tracker.approval_regex()
    for body in ("lgtm, continue please", "@arch-bot implement", "approved",
                 "repo added, you can start now", "go"):
        assert _is_approval(body, words), body
    # Words take no suffix: "approving" is not "approve"; prefixes do ("start*").
    assert not _is_approval("not approving yet, wait", words)


def test_default_profile_has_only_its_own_words():
    words = Projects.open(Settings()).profile.tracker.approval_regex()
    assert not _is_approval("lgtm", words) and _is_approval("go", words)


def _with_messages(tmp_path, table: str) -> Path:
    prof = _copy_default(tmp_path)
    toml = prof / "profile.toml"
    toml.write_text(toml.read_text() + f"\n[messages]\n{table}\n")
    return prof


def test_messages_are_english_unless_the_profile_says_otherwise(tmp_path):
    projects = Projects.open(Settings(db_path=str(tmp_path / "a.db")))
    assert projects.profile.messages == MessagesProfile()
    m = load_profile(_with_messages(tmp_path, 'plan = "Planung"\nplan_files = "Dateien: {n}"')).messages
    assert m.plan == "Planung" and m.plan_files.format(n=3) == "Dateien: 3"
    assert m.details == "Details" and m.approval_hint == MessagesProfile().approval_hint   # left out


@pytest.mark.parametrize("table, error", [
    ('plan_files = "{count} files"', r"messages.plan_files: unknown placeholders \['count'\]"),
    ('plan_files = "{n files"', "messages.plan_files"),
    ('approval_hint = "reply {}"', "messages.approval_hint: unknown placeholders"),
    ('plans = "Plan"', "plans"),
])
def test_a_bad_message_fails_the_profile(tmp_path, table, error):
    with pytest.raises(ValueError, match=error):
        load_profile(_with_messages(tmp_path, table))


def test_example_tiers_and_review_effort():
    tracker = load_profile(ACME).tracker
    hotfix_parent = {"id": "p", "identifier": "X-1", "title": "p", "issue_type": "Hotfix"}
    issue = IssueContext(id="i", identifier="X-2", title="t", labels=["chore"])
    assert resolve_tier(issue, tracker) is TIER_CHORE
    assert resolve_tier(issue.model_copy(update={"parent": hotfix_parent}), tracker) is TIER_HOTFIX
    sec = IssueContext(id="i", identifier="X-2", title="t", labels=["security"])
    assert resolve_review_effort(sec, tracker) == "xhigh"


async def test_example_pr_body_uses_profile_template(tmp_path):
    engine, state = await build_engine(tmp_path, profile_dir=str(ACME))
    issue = state["issue"]
    issue.parent = {"id": "p", "identifier": "X-1", "title": "p", "url": "https://t/browse/X-1"}
    parent = IssueContext(id="p", identifier="X-1", title="p",
                          business_analysis_url="https://wiki/ba",
                          technical_analysis_url="https://wiki/ta")
    job = Job(id="j", issue_id=issue.id, issue_identifier=issue.identifier, phase=Phase.IMPLEMENTING,
              changed_files=["db/migrations/001.sql"], plan_text="the plan")
    body = engine._pr_body(issue, job, "did it", parent=parent)
    assert body.startswith("**CONTAINS A MIGRATION**")
    for heading in ("## Problem", "## Issue", "## Solution", "## Data schema"):
        assert heading in body
    assert "Parent: X-1 · https://t/browse/X-1" in body
    assert "Business analysis: https://wiki/ba" in body and "Technical analysis: https://wiki/ta" in body
    assert "`db/migrations/001.sql`" in body


async def test_default_pr_body_has_no_extras_section_when_empty(tmp_path):
    engine, state = await build_engine(tmp_path)
    issue = state["issue"]
    job = Job(id="j", issue_id=issue.id, issue_identifier=issue.identifier, phase=Phase.IMPLEMENTING)
    body = engine._pr_body(issue, job, "did it")
    assert "## Problem" in body and "## Solution" in body
    assert "## Data schema\n\nNone" in body
    assert "Additional notes" not in body and "{" not in body


async def test_example_transitions_drive_the_engine(tmp_path):
    prof = tmp_path / "prof"
    shutil.copytree(ACME, prof)
    toml = prof / "profile.toml"
    toml.write_text(toml.read_text().replace(
        'transitions = { start = "Start", review = "Review", stop = "Stop" }',
        'transitions = { start = "Begin work", review = "Send to review" }',
    ))
    engine, state = await build_engine(tmp_path / "run", profile_dir=str(prof))
    engine.policy.flow.require_business_analysis = False
    engine.policy.flow.technical_analysis = "off"
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id))
    assert [c["state"] for c in state["state_changes"]] == ["Begin work", "Send to review"]


# ---------------- harness injection ----------------

async def test_harness_injected_but_never_committed(tmp_path):
    prof = _copy_default(tmp_path)
    skill = prof / "harness" / "skills" / "demo-skill"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: demo-skill\n---\nbody\n")
    (prof / "harness" / "rules").mkdir()
    (prof / "harness" / "rules" / "pr.md").write_text("small PRs\n")

    _, repo = await build_demo_repo(tmp_path / "r")
    settings = Settings(
        base_branch="test", push_in_dry_run=True, workspaces_root=str(tmp_path / "ws"),
        git_author_name="bot", git_author_email="bot@t", profile_dir=str(prof),
        db_path=str(tmp_path / "a.db"),
    )
    projects = Projects.open(settings)
    sb = WorktreeSandbox(settings, projects)
    workdir = await sb.prepare(repo, "arch-bot/X-1-harness")

    assert (Path(workdir) / ".claude/skills/demo-skill/SKILL.md").read_text().endswith("body\n")
    assert (Path(workdir) / ".claude/rules/pr.md").read_text() == "small PRs\n"

    # Re-prepare (reuse) refreshes the copy from the active harness revision;
    # the profile's files only seeded it.
    projects.current().write("skills/demo-skill/SKILL.md", "---\nname: demo-skill\n---\nv2\n",
                             author="t", reason="v2")
    (skill / "SKILL.md").write_text("---\nname: demo-skill\n---\non disk only\n")
    assert await sb.prepare(repo, "arch-bot/X-1-harness", reuse=True) == workdir
    assert (Path(workdir) / ".claude/skills/demo-skill/SKILL.md").read_text().endswith("v2\n")

    (Path(workdir) / "feature.txt").write_text("x\n")
    result = await sb.finalize(workdir, "origin/test", "feat: x")
    assert result.changed_files == ["feature.txt"]
    _, out, _ = await git_ops.run_git(
        ["ls-tree", "-r", "--name-only", "arch-bot/X-1-harness"], cwd=repo.local_path
    )
    assert not any(line.startswith(".claude/") for line in out.splitlines())
    await sb.cleanup(workdir)


async def test_repo_tracked_skill_wins_over_harness(tmp_path):
    prof = _copy_default(tmp_path)
    skill = prof / "harness" / "skills" / "review"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("central\n")

    _origin, repo = await build_demo_repo(tmp_path / "r")
    seed = tmp_path / "r" / "seed"
    own = seed / ".claude" / "skills" / "review"
    own.mkdir(parents=True)
    (own / "SKILL.md").write_text("repo's own\n")
    for args in (["add", "-A"], ["commit", "-m", "own skill"], ["push", "origin", "HEAD:test"]):
        await git_ops.run_git(["-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=str(seed))

    settings = Settings(
        base_branch="test", workspaces_root=str(tmp_path / "ws"), profile_dir=str(prof),
        db_path=str(tmp_path / "a.db"),
    )
    sb = WorktreeSandbox(settings)
    workdir = await sb.prepare(repo, "arch-bot/X-2-own")
    assert (Path(workdir) / ".claude/skills/review/SKILL.md").read_text() == "repo's own\n"
    await sb.cleanup(workdir)


# ---------------- the repository stays English and organization-free ----------------

def test_every_profile_directory_loads_and_validates(tmp_path):
    """The example loads and validates the way `archbot project import` does."""
    for d in [ACME]:
        files = read_dir(d)
        validate(files, "project")
        parse_pool((d / "pool.toml").read_text(), "/pool")
    validate(read_dir(ROOT / "examples" / "acme" / "instance"), "instance")


_TEXT_ROOTS = ("archbot", "tests", "examples", "ui", "docs", "deploy", ".github", "README.md", "CLAUDE.md",
               "CONTRIBUTING.md", "SECURITY.md", "CODE_OF_CONDUCT.md")


def _tracked_text_files(roots=_TEXT_ROOTS, locales=False):
    out = subprocess.run(["git", "ls-files", *roots], cwd=ROOT, capture_output=True,
                         text=True, check=True).stdout.split("\n")
    for name in filter(None, out):
        path = Path(name)
        if {"node_modules", "out"} & set(path.parts):
            continue
        if not locales and path.parts[:2] == ("ui", "locales") and path.name != "en.ts":
            continue
        try:
            yield name, (ROOT / path).read_text()
        except (UnicodeDecodeError, FileNotFoundError):
            continue  # binary or deleted


# Organization-shaped values that must not appear in ANY tracked text file.
# A CIDR block ("172.16.0.0/12") names a network, not a host: not matched.
_RFC1918 = re.compile(r"(?<![\d.])(?:10(?:\.\d{1,3}){3}|192\.168(?:\.\d{1,3}){2}"
                      r"|172\.(?:1[6-9]|2\d|3[01])(?:\.\d{1,3}){2})(?![\d.]*\d)(?!/\d)")
_ATLASSIAN_HOST = re.compile(r"([A-Za-z0-9-]+)\.atlassian\.net")
_PLACEHOLDER_SITES = {"example"}          # https://example.atlassian.net
_SLACK_ID = re.compile(r"\b[UCW]0[A-Z0-9]{8,}\b")
_ACCOUNT_ID = re.compile(r"\b\d+:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b")
_LOCKFILES = ("uv.lock", "ui/package-lock.json")   # hashes: the id shapes are not checked there


def _organization_shape(line: str, ids: bool = True) -> str | None:
    if _RFC1918.search(line):
        return "private IPv4 address"
    if any(m.group(1) not in _PLACEHOLDER_SITES for m in _ATLASSIAN_HOST.finditer(line)):
        return "atlassian.net host"
    if ids and _SLACK_ID.search(line):
        return "Slack id"
    if ids and _ACCOUNT_ID.search(line):
        return "Atlassian account id"
    return None


def test_repo_is_english_and_organization_free():
    """No non-ASCII letters in the code, tests, examples, UI and top-level docs
    (Turkish UI text lives only in ui/locales/tr.ts); no custom field ids in the
    package (examples and tests use fake ones). Over EVERY tracked text file:
    no private (RFC 1918) IPv4 addresses - use 192.0.2.x -, no atlassian.net
    host but the placeholder example.atlassian.net, no Slack ids, no Atlassian
    account ids (the two id shapes not in the lockfiles); and no organization names - those
    come from a private regex in ARCHBOT_GUARD_DENY (unset: that part is skipped)."""
    deny = os.environ.get("ARCHBOT_GUARD_DENY")
    deny_re = re.compile(deny) if deny else None
    offenders = []
    for name, text in _tracked_text_files():
        for n, line in enumerate(text.splitlines(), 1):
            reason = None
            if any(ord(ch) > 127 and unicodedata.category(ch).startswith("L") for ch in line):
                reason = "non-ASCII letter"
            elif name.startswith("archbot/") and re.search(r"customfield_\d+", line):
                reason = "custom field id"
            if reason:
                offenders.append(f"{name}:{n}: {reason}: {line.strip()[:100]}")
    for name, text in _tracked_text_files(roots=(".",), locales=True):
        for n, line in enumerate(text.splitlines(), 1):
            reason = _organization_shape(line, ids=name not in _LOCKFILES)
            if (not reason and deny_re and deny_re.search(line)
                    and not (name.startswith("ui/locales/") and not name.endswith("en.ts"))):
                reason = "organization name"
            if reason:
                offenders.append(f"{name}:{n}: {reason}: {line.strip()[:100]}")
    assert not offenders, "guard violations:\n" + "\n".join(offenders)


def test_the_organization_shape_checks_catch_what_they_name():
    for line in ("host 10" + ".1.2.3", "http://172" + ".20.0.9:80", "x 192" + ".168.1.1 y", "at 10" + ".20.30.40"):
        assert _organization_shape(line) == "private IPv4 address", line
    for line in ("192.0.2.20", "172.32.0.1", "network 172.16.0.0/12", "version 110.1.2.3"):
        assert _organization_shape(line) is None, line
    assert _organization_shape("https://acme." + "atlassian.net/browse/X-1") == "atlassian.net host"
    assert _organization_shape("https://example.atlassian.net/browse/X-1") is None
    assert _organization_shape("user U0" + "ABCDEFGH1") == "Slack id"
    assert _organization_shape("C0" + "123456789") == "Slack id"
    assert _organization_shape("U12AB and C1") is None
    assert _organization_shape("712020:" + "0123abcd-0123-4567-89ab-0123456789ab") == "Atlassian account id"


async def test_the_pr_opened_with_a_migration_carries_the_banner(tmp_path):
    # The PR body is rendered after the change's files are recorded: a
    # migration gets the banner and its file listed.
    engine, state = await build_engine(tmp_path)
    engine.runner.implement_writes = {"db/migrations/0042_roles.sql": "ALTER TABLE x;\n",
                                      "web/Badge.tsx": "export const B = 1;\n"}
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id))
    # A migration is a high-risk path: approved at the gate, then the PR opens.
    await engine.handle(TriggerEvent(kind=TriggerKind.COMMENT_MENTION, issue_id=state["issue"].id,
                                     comment_id="c-go", comment_body="go", mentioned=False))
    (pr,) = [c for c in engine.github.calls if "body" in c]
    assert pr["body"].startswith(engine.profile.pr.migration_banner)
    assert "`db/migrations/0042_roles.sql`" in pr["body"]


async def test_pr_body_follows_the_projects_template(tmp_path):
    engine, state = await build_engine(tmp_path, profile_dir=str(ACME))
    issue, pr = state["issue"], engine.profile.pr
    job = Job(id="j", issue_id=issue.id, issue_identifier=issue.identifier, phase=Phase.IMPLEMENTING,
              changed_files=["backend/src/migrations/17-x.ts", "frontend/components/Tab.tsx"],
              user_story="As an expert I want to see the error")
    body = engine._pr_body(issue, job, "did it")
    # The project's pr-template.md order: the banner, then the template's
    # sections in order (read from the template, not spelled here).
    template = (ACME / "harness" / "pr-template.md").read_text()
    headings = [ln for ln in template.replace("{migration_banner}", "").splitlines()
                if ln.startswith("## ")]
    assert len(headings) == 5 and body.startswith(pr.migration_banner)
    assert [body.index(h) for h in headings] == sorted(body.index(h) for h in headings)
    assert "As an expert I want to see the error" in body.split(headings[2])[1]
    assert "`backend/src/migrations/17-x.ts`" in body.split(headings[4])[1]
    no_migration = job.model_copy(update={"changed_files": ["backend/src/a.ts"]})
    plain = engine._pr_body(issue, no_migration, "did it")
    assert not plain.startswith(pr.migration_banner) and f"{headings[4]}\n\n{pr.none}" in plain
