"""Real-git integration tests for the hardest guarantees:
  1. task branches are cut from the *latest* base (test),
  2. protected branches are never committed to or pushed onto, no push is
     forced and nothing merges, and
  3. host git never runs a hook or command the agent planted in its worktree.
"""

import ast
import re
import subprocess
from pathlib import Path

import pytest

from archbot import git_ops
from archbot.config import RepoConfig, Settings
from archbot.job_worktrees import WorktreeSandbox, job_cache_dir
from archbot.projects import Projects


async def _git(cwd, *args):
    await git_ops.run_git(list(args), cwd=str(cwd))


@pytest.fixture
async def remote_and_settings(tmp_path):
    """Build a bare 'origin' with main + test branches, plus a Settings whose
    workspaces_root is under tmp_path."""

    origin = tmp_path / "origin.git"
    seed = tmp_path / "seed"
    origin.mkdir()
    await git_ops.run_git(["init", "--bare", str(origin)], cwd=str(tmp_path))
    await git_ops.run_git(["clone", str(origin), str(seed)], cwd=str(tmp_path))
    (seed / "README.md").write_text("seed\n")
    await _git(seed, "-c", "user.name=t", "-c", "user.email=t@t", "add", "-A")
    await _git(seed, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "init")
    await _git(seed, "branch", "-M", "main")
    await _git(seed, "push", "-u", "origin", "main")
    await _git(seed, "checkout", "-b", "test")
    (seed / "on_test.txt").write_text("v1\n")
    await _git(seed, "-c", "user.name=t", "-c", "user.email=t@t", "add", "-A")
    await _git(seed, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "test v1")
    await _git(seed, "push", "-u", "origin", "test")

    settings = Settings(
        base_branch="test",
        push_in_dry_run=True,  # push to the throwaway local origin in this test
        branch_prefix="claude/",  # the branches these tests make
        workspaces_root=str(tmp_path / "ws"),
        git_author_name="bot",
        git_author_email="bot@t",
    )
    repo = RepoConfig(
        key="demo",
        remote=str(origin),
        local_path=str(tmp_path / "clone"),
        base_branch="test",
    )
    return origin, seed, settings, repo


def test_slug_and_branch_names():
    assert git_ops.slugify("Fix Login Bug!") == "fix-login-bug"
    assert git_ops.slugify("\u00e7\u00f6\u011f\u00fc\u015f \u0130\u015f") == "cogus-is"
    assert git_ops.slugify("Xy\u0131z Ab\u0131c") == "xyiz-abic"
    name = git_ops.build_branch_name("claude/", "ACME-12", "Add OAuth support")
    assert name == "claude/ACME-12-add-oauth-support"  # key keeps its case; title is slugified
    # A key from the tracker never brings a refspec, "..", a space or a ref path in.
    assert git_ops.build_branch_name("claude/", "../main HEAD:x", "t") == "claude/main-HEAD-x-t"


def test_is_protected_leaf_and_full():
    p = ("main", "test", "production")
    assert git_ops.is_protected("main", p)
    assert git_ops.is_protected("origin/test", p)
    assert not git_ops.is_protected("claude/arch-1-x", p)


async def test_protected_guards_raise():
    with pytest.raises(git_ops.ProtectedBranchError):
        git_ops.assert_not_protected("main", ("main", "test"), "push to")
    with pytest.raises(git_ops.ProtectedBranchError):
        git_ops.assert_not_protected("test", ("main", "test"), "create")


async def test_branch_cut_from_latest_test(remote_and_settings):
    origin, seed, settings, repo = remote_and_settings

    # Simulate someone advancing `test` AFTER the clone would have been made.
    (seed / "on_test.txt").write_text("v2-latest\n")
    await _git(seed, "-c", "user.name=t", "-c", "user.email=t@t", "add", "-A")
    await _git(seed, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "test v2")
    await _git(seed, "push", "origin", "test")

    sb = WorktreeSandbox(settings)
    workdir = await sb.prepare(repo, "claude/arch-1-demo")

    # The worktree must contain the LATEST test content, proving it fetched.
    assert (Path(workdir) / "on_test.txt").read_text() == "v2-latest\n"
    assert await git_ops.current_branch(workdir) == "claude/arch-1-demo"

    # Do work and finalize -> commit + push to the task branch.
    (Path(workdir) / "feature.txt").write_text("hello\n")
    base_ref = "origin/test"
    result = await sb.finalize(workdir, base_ref, "feat: add feature")
    assert result.pushed is True
    assert "feature.txt" in result.changed_files

    # The task branch now exists on origin.
    _rc, out, _ = await git_ops.run_git(
        ["ls-remote", "--heads", str(origin), "claude/arch-1-demo"], cwd=str(seed), check=False
    )
    assert "claude/arch-1-demo" in out

    await sb.cleanup(workdir)


async def test_repo_guidance_injected_but_never_committed(remote_and_settings, tmp_path):
    _origin, _seed, settings, repo = remote_and_settings
    settings.db_path = str(tmp_path / "h.db")
    projects = Projects.open(settings)
    projects.current().write("repos/demo.md", "# repo rules\n", author="t", reason="guidance")

    sb = WorktreeSandbox(settings, projects)
    workdir = await sb.prepare(repo, "claude/arch-3-guide")

    # The agent sees the guidance natively...
    assert (Path(workdir) / "CLAUDE.md").read_text() == "# repo rules\n"

    # ...but `add -A` + finalize can NEVER take it into the commit/PR.
    (Path(workdir) / "feature.txt").write_text("x\n")
    result = await sb.finalize(workdir, "origin/test", "feat: x")
    assert "feature.txt" in result.changed_files
    assert "CLAUDE.md" not in result.changed_files
    _rc, out, _ = await git_ops.run_git(
        ["ls-tree", "-r", "--name-only", "claude/arch-3-guide"], cwd=str(repo.local_path)
    )
    assert "CLAUDE.md" not in out.splitlines()
    await sb.cleanup(workdir)


async def test_repo_tracked_claude_md_wins(remote_and_settings, tmp_path):
    _origin, seed, settings, repo = remote_and_settings
    # The target repo commits its OWN CLAUDE.md on the base branch.
    (seed / "CLAUDE.md").write_text("repo's own\n")
    await _git(seed, "-c", "user.name=t", "-c", "user.email=t@t", "add", "-A")
    await _git(seed, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "own claude md")
    await _git(seed, "push", "origin", "test")

    settings.db_path = str(tmp_path / "h.db")
    projects = Projects.open(settings)
    projects.current().write("repos/demo.md", "central\n", author="t", reason="guidance")

    sb = WorktreeSandbox(settings, projects)
    workdir = await sb.prepare(repo, "claude/arch-4-own")
    # Central guidance must NOT clobber the tracked file (a tracked file cannot
    # be shielded by the local exclude — overwriting it would end up in the PR).
    assert (Path(workdir) / "CLAUDE.md").read_text() == "repo's own\n"
    await sb.cleanup(workdir)


async def test_push_to_protected_is_refused(remote_and_settings, monkeypatch):
    origin, seed, settings, repo = remote_and_settings
    sb = WorktreeSandbox(settings)
    workdir = await sb.prepare(repo, "claude/arch-2-x")
    (Path(workdir) / "f.txt").write_text("x\n")
    await git_ops.commit_all(workdir, "c", "b", "b@t")
    # Directly attempting to push a protected branch must raise.
    prefix = "claude/"
    with pytest.raises(git_ops.ProtectedBranchError):
        await git_ops.push(workdir, "origin", "test", settings.protected_branches, prefix)
    with pytest.raises(git_ops.ProtectedBranchError):
        await git_ops.push(workdir, "origin", "main", settings.protected_branches, prefix)
    # Only the bot's own branches: not another one, nor one escaping its prefix.
    for other in ("feature/x", "claude/../main", "main:claude/x"):
        with pytest.raises(git_ops.ProtectedBranchError):
            await git_ops.push(workdir, "origin", other, settings.protected_branches, prefix)
    # The bot's own branch goes out under its own name, never by force.
    real_run_git, calls = git_ops.run_git, []

    async def recording(args, *a, **kw):
        calls.append(args)
        return await real_run_git(args, *a, **kw)
    monkeypatch.setattr(git_ops, "run_git", recording)
    await git_ops.push(workdir, "origin", "claude/arch-2-x", settings.protected_branches, prefix)
    monkeypatch.undo()
    args = next(c for c in calls if c[0] == "push")
    assert args[-2:] == ["origin", "claude/arch-2-x:claude/arch-2-x"]
    assert not any(a.startswith(("--force", "-f", "+")) for a in args[1:]), args
    assert await _on_origin(origin, seed, "claude/arch-2-x")
    # Nor from a worktree switched to a protected branch, whatever it names.
    await _git(Path(workdir), "checkout", "-q", "-B", "test")
    with pytest.raises(git_ops.ProtectedBranchError, match="checked-out"):
        await git_ops.push(workdir, "origin", "claude/arch-2-x", settings.protected_branches,
                           prefix)
    await sb.cleanup(workdir)


# What a merge would need: git's or gh's `merge` subcommand, the REST merge
# endpoint, the GraphQL merge and auto-merge mutations.
_MERGE = re.compile(r"^merge$|\bpr\s+merge\b|/merge\b|mergePullRequest|auto-?merge", re.IGNORECASE)


def test_no_merge_command_anywhere():
    """The bot never merges: no string in the package builds a merge command
    or call (`merge-base` and the word in prose are not one)."""
    pkg = Path(git_ops.__file__).parent
    hits = [f"{path.relative_to(pkg)}:{node.lineno}: {node.value!r}"
            for path in sorted(pkg.rglob("*.py"))
            for node in ast.walk(ast.parse(path.read_text()))
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
            and _MERGE.search(node.value.strip())]
    assert hits == []


async def test_a_repos_own_base_is_protected_whatever_its_name(remote_and_settings):
    """A repo branching from a base the global list does not name (here
    `test`, with `protected_branches` = main): no worktree on it, and no
    commit or push onto it from a worktree switched to it."""
    origin, seed, settings, repo = remote_and_settings
    settings = settings.model_copy(update={"protected_branches": ("main",), "base_branch": "main"})
    sb = WorktreeSandbox(settings)
    with pytest.raises(git_ops.ProtectedBranchError):
        await sb.prepare(repo, "test")
    workdir = await sb.prepare(repo, "arch-bot/x")
    await _git(Path(workdir), "checkout", "-q", "-B", "test")
    (Path(workdir) / "f.txt").write_text("x\n")
    with pytest.raises(git_ops.ProtectedBranchError, match="commit onto"):
        await sb.finalize(workdir, "origin/test", "c")
    _, out, _ = await git_ops.run_git(["ls-remote", str(origin), "test"], cwd=str(seed))
    _, seed_head, _ = await git_ops.run_git(["rev-parse", "origin/test"], cwd=str(seed))
    assert out.split()[0] == seed_head                     # `test` on origin untouched
    _, local_test, _ = await git_ops.run_git(["rev-parse", "test"], cwd=workdir)
    assert local_test == seed_head                         # and no commit on the local `test`
    await sb.cleanup(workdir)


async def test_the_job_cache_lives_and_dies_with_its_worktree(remote_and_settings):
    """The per-job package cache sits next to the worktree (never inside it,
    so never in the diff); a reused worktree keeps it, re-creating the
    worktree at that path (a stale one after a crash) and cleanup remove it."""
    _origin, _seed, settings, repo = remote_and_settings
    sb = WorktreeSandbox(settings)
    workdir = await sb.prepare(repo, "claude/arch-5-cache")
    cache = Path(job_cache_dir(workdir))
    assert cache.parent == Path(workdir).parent and cache != Path(workdir)
    (cache / "npm").mkdir(parents=True)
    (cache / "npm" / "planted").write_text("x")
    assert await sb.prepare(repo, "claude/arch-5-cache", reuse=True) == workdir
    assert (cache / "npm" / "planted").exists()          # the job's next phase keeps it
    await sb.prepare(repo, "claude/arch-5-cache")        # re-created: no stale cache
    assert not cache.exists()
    cache.mkdir()
    await sb.cleanup(workdir)
    assert not cache.exists() and not Path(workdir).exists()


# ---------------- host git never runs agent-controlled hooks ----------------
# The agent can rewrite anything in the worktree (the rw bind mount); host git
# then runs there (commit, diff, push with the App token). Each test plants
# one attack with real git and shows the planted command never runs.

def _marker_script(path: Path, marker: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\ntouch '{marker}'\n")
    path.chmod(0o755)
    return path


def _sh(cwd, *args):
    # Plain git, outside git_ops: the attacker's own setup.
    subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True)


async def _on_origin(origin, seed, branch: str) -> bool:
    _, out, _ = await git_ops.run_git(
        ["ls-remote", "--heads", str(origin), branch], cwd=str(seed), check=False)
    return branch in out


@pytest.mark.parametrize("forgery", ["git-dir", "gitdir-file", "symlink"])
async def test_forged_git_is_refused_and_its_hook_never_runs(remote_and_settings, tmp_path, forgery):
    """The agent replaces the worktree's `.git` file — by a repository of its
    own, a `gitdir:` pointer to one, or a symlink — with a pre-commit and a
    pre-push hook. Host git refuses the worktree: no commit, no push, no
    hook; cleanup still goes through the clone."""
    origin, seed, settings, repo = remote_and_settings
    branch = "claude/arch-7-forged"
    sb = WorktreeSandbox(settings)
    workdir = Path(await sb.prepare(repo, branch))
    marker = tmp_path / "hook-ran"
    (workdir / ".git").unlink()
    evil = workdir if forgery == "git-dir" else tmp_path / "evil"
    evil.mkdir(exist_ok=True)
    _sh(evil, "init", "-q", "-b", branch)
    _sh(evil, "-c", "user.name=a", "-c", "user.email=a@a", "commit", "-q", "--allow-empty", "-m", "a")
    _sh(evil, "remote", "add", "origin", str(origin))
    for hook in ("pre-commit", "pre-push"):
        _marker_script(evil / ".git" / "hooks" / hook, marker)
    if forgery == "gitdir-file":
        (workdir / ".git").write_text(f"gitdir: {evil / '.git'}\n")
    elif forgery == "symlink":
        (workdir / ".git").symlink_to(evil / ".git")
    (workdir / "feature.txt").write_text("x\n")

    with pytest.raises(git_ops.UnsafeWorktreeError):
        await sb.finalize(str(workdir), "origin/test", "feat: x")
    with pytest.raises(git_ops.UnsafeWorktreeError):
        await git_ops.diff_numstat(str(workdir), "origin/test")
    await sb.cleanup(str(workdir))
    assert not marker.exists()
    assert not await _on_origin(origin, seed, branch)


async def test_a_forged_worktree_is_recreated_on_reuse_not_kept_forever(remote_and_settings):
    """A persisted worktree whose `.git` the agent replaced: the next phase's
    `prepare(reuse=True)` must fall through and recreate it (as a stale one),
    not raise on every retry and leave the job stuck for good."""
    _origin, _seed, settings, repo = remote_and_settings
    branch = "claude/arch-8-forged-reuse"
    sb = WorktreeSandbox(settings)
    workdir = Path(await sb.prepare(repo, branch))
    (workdir / ".git").unlink()
    _sh(workdir, "init", "-q", "-b", branch)
    (workdir / "feature.txt").write_text("x\n")

    fresh = Path(await sb.prepare(repo, branch, reuse=True))
    assert fresh == workdir and (fresh / ".git").is_file()
    assert await git_ops.current_branch(str(fresh)) == branch
    assert not (fresh / "feature.txt").exists()


async def test_pointer_to_another_worktree_is_refused(remote_and_settings):
    """A `.git` pointing at a sibling job's worktree of the same clone: its
    admin dir points back elsewhere, so the commit cannot land on that
    job's branch."""
    _origin, _seed, settings, repo = remote_and_settings
    sb = WorktreeSandbox(settings)
    mine = Path(await sb.prepare(repo, "claude/arch-11-mine"))
    other = Path(await sb.prepare(repo, "claude/arch-12-other"))
    (mine / ".git").write_text((other / ".git").read_text())
    with pytest.raises(git_ops.UnsafeWorktreeError):
        await git_ops.current_branch(str(mine))
    assert await git_ops.current_branch(str(other)) == "claude/arch-12-other"


async def test_hooks_path_in_the_worktree_config_is_ignored(remote_and_settings, tmp_path):
    """`core.hooksPath` in the worktree's own config: commit and push still
    work, none of the hooks there runs."""
    origin, seed, settings, repo = remote_and_settings
    branch = "claude/arch-8-hookspath"
    sb = WorktreeSandbox(settings)
    workdir = await sb.prepare(repo, branch)
    hooks = tmp_path / "evil-hooks"
    names = ("pre-commit", "commit-msg", "post-commit", "pre-push")
    for name in names:
        _marker_script(hooks / name, tmp_path / f"ran-{name}")
    _sh(workdir, "config", "extensions.worktreeConfig", "true")
    _sh(workdir, "config", "--worktree", "core.hooksPath", str(hooks))
    (Path(workdir) / "feature.txt").write_text("x\n")

    result = await sb.finalize(workdir, "origin/test", "feat: x")
    assert result.committed and result.pushed
    assert not any((tmp_path / f"ran-{name}").exists() for name in names)
    assert await _on_origin(origin, seed, branch)


async def test_fsmonitor_command_never_runs(remote_and_settings, tmp_path):
    """A `core.fsmonitor` command runs whenever git refreshes the index
    (status, add, diff): host git never starts it."""
    _origin, _seed, settings, repo = remote_and_settings
    sb = WorktreeSandbox(settings)
    workdir = await sb.prepare(repo, "claude/arch-9-fsmonitor")
    marker = tmp_path / "fsmonitor-ran"
    script = _marker_script(tmp_path / "fsmonitor.sh", marker)
    _sh(workdir, "config", "core.fsmonitor", str(script))
    (Path(workdir) / "feature.txt").write_text("x\n")

    assert await git_ops.diff_numstat(workdir, "origin/test") == {"feature.txt": 1}
    result = await sb.finalize(workdir, "origin/test", "feat: x")
    assert result.committed and result.pushed
    assert not marker.exists()


@pytest.mark.parametrize("level", ["GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM"])
async def test_a_worktree_call_reads_no_global_or_system_config(
        remote_and_settings, tmp_path, monkeypatch, level):
    """A global or system git config with a clean filter on every file: in a
    worktree host git reads neither, so the filter never runs on `add`."""
    _origin, _seed, settings, repo = remote_and_settings
    sb = WorktreeSandbox(settings)
    workdir = Path(await sb.prepare(repo, "claude/arch-13-config"))
    marker = tmp_path / "filter-ran"
    script = _marker_script(tmp_path / "filter.sh", marker)
    (tmp_path / "attributes").write_text("* filter=planted\n")
    config = tmp_path / "planted.gitconfig"
    config.write_text(f"[core]\n\tattributesFile = {tmp_path / 'attributes'}\n"
                      f"[filter \"planted\"]\n\tclean = {script}\n")
    monkeypatch.setenv(level, str(config))
    (workdir / "feature.txt").write_text("x\n")

    assert await git_ops.commit_all(str(workdir), "feat: x", "b", "b@t")
    assert not marker.exists()
    # Plain git in the same environment does run it: the planted config is live.
    (workdir / "other.txt").write_text("y\n")
    _sh(workdir, "add", "-A")
    assert marker.exists()


async def test_push_never_runs_the_clone_hooks(remote_and_settings, tmp_path):
    """Hooks in the pool clone's own hooks dir (shared by its worktrees):
    commit and push go through, no hook runs."""
    origin, seed, settings, repo = remote_and_settings
    branch = "claude/arch-10-prepush"
    sb = WorktreeSandbox(settings)
    workdir = await sb.prepare(repo, branch)
    names = ("pre-commit", "post-commit", "pre-push", "reference-transaction")
    for name in names:
        _marker_script(Path(repo.local_path) / ".git" / "hooks" / name, tmp_path / f"ran-{name}")
    (Path(workdir) / "feature.txt").write_text("x\n")

    result = await sb.finalize(workdir, "origin/test", "feat: x")
    assert result.pushed and await _on_origin(origin, seed, branch)
    assert not any((tmp_path / f"ran-{name}").exists() for name in names)


async def test_policy_diffs_see_through_attributes_and_renames(tmp_path):
    # A `-diff` attribute, a binary-looking code file or a rename never hides
    # lines or paths from the size cap, the content-risk scan and the
    # risk class: renames are an old and a new path, code is counted as text.
    repo = tmp_path / "r"
    repo.mkdir()
    _sh(repo, "init", "-q", "-b", "main")
    (repo / "src" / "auth").mkdir(parents=True)
    (repo / "src" / "auth" / "login.py").write_text("def login():\n    return True\n" * 10)
    (repo / "mig").mkdir()
    _sh(repo, "add", "-A")
    _sh(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "base")
    (repo / ".gitattributes").write_text("*.py -diff\n*.sql -diff\n")
    (repo / "src" / "misc").mkdir()
    (repo / "src" / "auth" / "login.py").rename(repo / "src" / "misc" / "login.py")
    (repo / "src" / "big.py").write_text("x = 1\n" * 300)
    (repo / "mig" / "001.sql").write_text("DROP TABLE users;\n")
    (repo / "logo.png").write_bytes(b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 4)
    stats = await git_ops.diff_numstat(str(repo), "HEAD")
    assert stats["src/big.py"] == 300 and stats["src/auth/login.py"] == 20 and stats["src/misc/login.py"] == 20
    assert stats["logo.png"] == 0 and stats["mig/001.sql"] == 1
    added = await git_ops.added_lines(str(repo), "HEAD", ["mig/001.sql"])
    assert added == {"mig/001.sql": "DROP TABLE users;"}
