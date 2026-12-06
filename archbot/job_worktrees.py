"""The git worktrees of the jobs.

WorktreeSandbox gives the engine a working directory that is:
  - on a fresh task branch cut from the latest base (`test`), and
  - isolated from other tasks and from the operator's own checkouts.

A worktree is cut off a local clone, on the host. Git always runs on the host;
whether the agent itself runs on the host or inside a container is
AgentRunner's concern (settings.run_agent_in_container).

The engine drives a worktree as: prepare() -> (the agent runs) -> finalize() ->
cleanup().
"""

from __future__ import annotations

import asyncio
import logging
import re
import shutil
from pathlib import Path

from . import git_ops, github_auth
from .config import RepoConfig, Settings
from .models import SandboxResult
from .projects import Projects

log = logging.getLogger(__name__)

# An entry of the harness marker: one skill or rule under .claude — anything
# else (a path elsewhere, a traversal) is a forgery and ignored.
_HARNESS_ENTRY = re.compile(r"^\.claude/(?:skills|rules)/[A-Za-z0-9_][A-Za-z0-9_.-]*$")


# Serializes clone/worktree metadata operations per local clone so two issues
# mapped to the same repo cannot race a first-time clone or worktree add.
# Module-level so it is shared across sandbox instances.
_repo_locks: dict[str, asyncio.Lock] = {}


def _repo_lock(local_path: str) -> asyncio.Lock:
    lock = _repo_locks.get(local_path)
    if lock is None:
        lock = asyncio.Lock()
        _repo_locks[local_path] = lock
    return lock


def _is_local_remote(remote: str) -> bool:
    return remote.startswith(("/", "file:", "./"))


def workdir_for(settings: Settings, repo: RepoConfig, branch: str) -> str:
    safe = branch.replace("/", "__")
    return str(Path(settings.workspaces_root) / repo.key / safe)


def job_cache_dir(workdir: str) -> str:
    """The package cache of the runs in one worktree (its job's agent and
    verify on its code): next to the worktree, never inside it (it would
    land in the diff), and removed with it. Never shared with another job."""
    return f"{str(workdir).rstrip('/')}.cache"


async def _drop_cache(workdir: str) -> None:
    await asyncio.to_thread(shutil.rmtree, job_cache_dir(workdir), ignore_errors=True)


class WorktreeSandbox:
    def __init__(self, settings: Settings, projects: Projects | None = None):
        self.settings = settings
        self.projects = projects or Projects.open(settings)
        self.remote = "origin"
        # Per worktree: its repo's bases (the job's, the repo's, its PR base),
        # protected like `protected_branches` whatever their names.
        self._bases: dict[str, tuple[str, ...]] = {}

    def _protected(self, workdir: str, *bases: str | None) -> tuple[str, ...]:
        if bases:
            self._bases[workdir] = tuple(b for b in bases if b)
        return tuple(dict.fromkeys((*self.settings.protected_branches, *self._bases.get(workdir, ()))))

    async def _inject(self, repo: RepoConfig, workdir: str) -> None:
        await self._inject_guidance(repo, workdir)
        await self._inject_harness(workdir)

    async def _inject_harness(self, workdir: str) -> None:
        await self.apply_harness(workdir, None)

    async def apply_harness(self, workdir: str, role: str | None) -> list[str]:
        """Put the agent role's harness into the worktree: `.claude/skills/<n>`
        and `.claude/rules/<n>` from the active harness revision, per
        `[agents.<role>]` (None, or a role without lists = everything).
        Entries an earlier role got and this one does not are removed, so
        each agent sees only its own skills and rules. Locally git-excluded,
        never committed; an entry the repo tracks itself wins and is left
        alone. Returns the relative paths now in place (for the run's
        context manifest)."""
        if not (Path(workdir) / ".git").exists():
            return []  # not a checkout (e.g. an intelligence-loop scratch dir)
        harness = self.projects.current().active()
        agent = harness.agent(role) if role else None
        # The worktree is the agent's: the marker and the dirs it names are
        # never trusted to keep the host inside .claude/skills|rules.
        for rel in (".claude/skills", ".claude/rules"):
            if git_ops.symlinked(workdir, rel):
                raise RuntimeError(f"{rel} in {workdir} is (under) a symlink — harness not placed")
        marker = Path(workdir) / ".claude" / ".archbot-harness"
        if marker.is_symlink():
            marker.unlink()
        previous = ({rel for rel in marker.read_text().split() if _HARNESS_ENTRY.match(rel)}
                    if marker.is_file() else set())
        wanted: dict[str, list[str]] = {}
        for kind in ("skills", "rules"):
            for name, paths in harness.entries(kind).items():
                if agent is None or agent.sees(kind, name):
                    wanted[f".claude/{kind}/{name}"] = paths
        for rel in sorted(previous - set(wanted)):
            dest = Path(workdir) / rel
            if dest.is_symlink() or dest.is_file():
                dest.unlink()
            elif dest.is_dir():
                shutil.rmtree(dest, ignore_errors=True)
        placed = []
        for rel, paths in wanted.items():
            if await git_ops.is_tracked(workdir, rel):
                log.info("%s tracks its own %s — harness copy skipped", workdir, rel)
                continue
            dest = Path(workdir) / rel
            if dest.is_symlink() or dest.is_file():
                dest.unlink()
            elif dest.is_dir():
                shutil.rmtree(dest)
            await git_ops.ensure_local_exclude(workdir, rel)
            for path in paths:
                target = Path(workdir) / ".claude" / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(harness.files[path])
            placed.append(rel)
        await git_ops.ensure_local_exclude(workdir, ".claude/.archbot-harness")
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("\n".join(placed) + "\n")
        return placed

    async def _inject_guidance(self, repo: RepoConfig, workdir: str) -> None:
        """Copy the harness's repos/<key>.md into the worktree as CLAUDE.md,
        for the agent's own reads — the CLI, run with `--setting-sources
        user`, does not load it; the system prompt carries the host-side
        file (`agent_command._with_repo_guidance`). The file is added to the
        clone's LOCAL exclude (never .gitignore, never committed). If the repo
        itself tracks a CLAUDE.md, the repo's own file wins and we don't touch
        it — a local exclude cannot shield a tracked file from `git add -A`."""
        text = self.projects.current().active().repo_guidance(repo.key)
        if text is None:
            return
        if await git_ops.is_tracked(workdir, "CLAUDE.md"):
            log.info("%s tracks its own CLAUDE.md — central guidance skipped", repo.key)
            return
        await git_ops.ensure_local_exclude(workdir, "CLAUDE.md")
        dest = Path(workdir) / "CLAUDE.md"
        if dest.is_symlink():
            dest.unlink()             # never write through a link the agent planted
        dest.write_text(text)

    async def _remote_url(self, cwd: str) -> str:
        _, out, _ = await git_ops.run_git(
            ["remote", "get-url", self.remote], cwd=cwd, check=False
        )
        return out

    async def _ensure_clone(self, repo: RepoConfig) -> None:
        local = repo.local_path
        Path(local).parent.mkdir(parents=True, exist_ok=True)
        if await git_ops.is_git_repo(local):
            return
        if Path(local).exists() and any(Path(local).iterdir()):
            raise git_ops.GitError(f"{local} exists but is not a git repo")
        log.info("cloning %s -> %s", repo.remote, local)
        await git_ops.run_git(["clone", repo.remote, local], cwd=str(Path(local).parent),
                              owner=github_auth.owner_of(repo.remote))

    async def prepare(
        self, repo: RepoConfig, branch: str, base_branch: str | None = None, reuse: bool = False
    ) -> str:
        # Serialize clone + worktree add per clone dir.
        async with _repo_lock(repo.local_path):
            await self._ensure_clone(repo)
            workdir = workdir_for(self.settings, repo, branch)
            # Reuse the issue's existing worktree (same branch) so later phases /
            # comments keep the same working state and context.
            if reuse and (Path(workdir) / ".git").exists():
                git_ops.track_worktree(workdir, repo.local_path)
                try:
                    if await git_ops.current_branch(workdir) == branch:
                        # Refresh the guidance copy so central edits propagate.
                        await self._inject(repo, workdir)
                        return workdir
                except (git_ops.GitError, git_ops.UnsafeWorktreeError):
                    pass  # fall through and recreate (a forged .git is stale too)
            # Remove any stale worktree at this path first.
            if Path(workdir).exists():
                await git_ops.remove_worktree(repo.local_path, workdir)
                if Path(workdir).exists():
                    # rmtree can be slow (large node_modules) — keep it off the
                    # event loop.
                    await asyncio.to_thread(shutil.rmtree, workdir, ignore_errors=True)
            await _drop_cache(workdir)
            Path(workdir).parent.mkdir(parents=True, exist_ok=True)
            # Per-task base override (the job's recorded base_branch) beats the
            # repo default. We only ever branch FROM this and PR INTO it — never
            # push onto it.
            base = base_branch or repo.base_branch or self.settings.base_branch
            await git_ops.add_worktree_from_base(
                clone_dir=repo.local_path,
                workdir=workdir,
                remote=self.remote,
                base_branch=base,
                branch=branch,
                protected=self._protected(workdir, base, repo.base_branch, repo.pr_base),
            )
            await self._inject(repo, workdir)
            return workdir

    def worktree(self, repo: RepoConfig, branch: str) -> str | None:
        """The branch's worktree if it still exists (ask mode resumes a job's
        session in it); never creates one."""
        workdir = workdir_for(self.settings, repo, branch)
        if not (Path(workdir) / ".git").exists():
            return None
        git_ops.track_worktree(workdir, repo.local_path)
        return workdir

    async def prepare_existing(self, repo: RepoConfig, branch: str, detached: bool = False) -> str:
        """Prepare a fresh worktree on an existing, already-pushed branch (the
        open PR's branch), checked out at the remote tip so a revision's new
        commit fast-forwards. Rebuilt each time; the session carries the context.
        `detached` (ask mode, read-only): the same tip at the same path, but no
        local branch is created or moved — nothing there can be committed or
        pushed."""
        async with _repo_lock(repo.local_path):
            await self._ensure_clone(repo)
            workdir = workdir_for(self.settings, repo, branch)
            if Path(workdir).exists():
                await git_ops.remove_worktree(repo.local_path, workdir)
                if Path(workdir).exists():
                    await asyncio.to_thread(shutil.rmtree, workdir, ignore_errors=True)
            await _drop_cache(workdir)
            Path(workdir).parent.mkdir(parents=True, exist_ok=True)
            await git_ops.add_worktree_from_branch(
                clone_dir=repo.local_path,
                workdir=workdir,
                remote=self.remote,
                branch=branch,
                protected=self._protected(workdir, repo.base_branch, repo.pr_base),
                detached=detached,
            )
            await self._inject(repo, workdir)
            return workdir

    async def prepare_review(self, repo: RepoConfig, pr_number: int, base_branch: str) -> str:
        """Detached checkout of a PR's head for the mandatory reviewer
        (read-only: no branch, never finalized). Rebuilt on every review."""
        async with _repo_lock(repo.local_path):
            await self._ensure_clone(repo)
            workdir = str(Path(self.settings.workspaces_root) / repo.key / f"pr-{pr_number}")
            if Path(workdir).exists():
                await git_ops.remove_worktree(repo.local_path, workdir)
                if Path(workdir).exists():
                    await asyncio.to_thread(shutil.rmtree, workdir, ignore_errors=True)
            await _drop_cache(workdir)
            Path(workdir).parent.mkdir(parents=True, exist_ok=True)
            await git_ops.add_pr_worktree(repo.local_path, workdir, self.remote, pr_number, base_branch)
            await self._inject(repo, workdir)
            return workdir

    async def pr_head(self, workdir: str, pr_number: int) -> str | None:
        """The commit the PR's head is on the remote NOW (None when unknown):
        the review checked out in `workdir` may be older by then."""
        clone = git_ops.worktree_clone(workdir)
        return await git_ops.remote_pr_head(clone, self.remote, pr_number) if clone else None

    async def prepare_snapshot(self, repo: RepoConfig, name: str, ref: str | None = None) -> str:
        """Detached, read-only checkout of the repo's latest base (analysis
        agents) or of the commit `ref` (the baseline verify). `name` keeps
        concurrent snapshots apart."""
        async with _repo_lock(repo.local_path):
            await self._ensure_clone(repo)
            workdir = str(Path(self.settings.workspaces_root) / repo.key / f"snapshot-{name}")
            if Path(workdir).exists():
                await git_ops.remove_worktree(repo.local_path, workdir)
                if Path(workdir).exists():
                    await asyncio.to_thread(shutil.rmtree, workdir, ignore_errors=True)
            await _drop_cache(workdir)
            Path(workdir).parent.mkdir(parents=True, exist_ok=True)
            await git_ops.add_base_snapshot(
                repo.local_path, workdir, self.remote, repo.base_branch or self.settings.base_branch,
                ref=ref,
            )
            await self._inject(repo, workdir)
            return workdir

    async def finalize(self, workdir: str, base_ref: str, commit_message: str) -> SandboxResult:
        branch = await git_ops.current_branch(workdir)
        committed = await git_ops.commit_all(
            workdir,
            commit_message,
            self.settings.git_author_name,
            self.settings.git_author_email,
            protected=self._protected(workdir),
        )
        files = await git_ops.changed_files(workdir, base_ref)
        pushed = False
        # push_in_dry_run only ever applies to a local/file remote — it must not
        # push to a real remote while dry_run is on.
        remote_url = await self._remote_url(workdir)
        dry_push_ok = self.settings.push_in_dry_run and _is_local_remote(remote_url)
        if self.settings.push_in_dry_run and not dry_push_ok:
            log.warning("push_in_dry_run ignored: remote %s is not local", remote_url)
        should_push = committed and (not self.settings.dry_run or dry_push_ok)
        if committed and not should_push:
            log.info("[dry_run] committed but skipping push of %s", branch)
        if should_push:
            await git_ops.push(workdir, self.remote, branch, self._protected(workdir),
                               self.settings.branch_prefix)
            pushed = True
        return SandboxResult(
            ok=True,
            branch=branch,
            workdir=workdir,
            changed_files=files,
            committed=committed,
            pushed=pushed,
        )

    async def cleanup(self, workdir: str) -> None:
        self._bases.pop(workdir, None)
        # The clone it was added from — never one its (agent-writable) .git names.
        clone_dir = git_ops.worktree_clone(workdir)
        if clone_dir is None:
            # Not a tracked worktree: find the owning clone by walking up.
            _rc, out, _ = await git_ops.run_git(
                ["rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=workdir, check=False
            )
            clone_dir = str(Path(out).parent) if out else workdir
        await git_ops.remove_worktree(clone_dir, workdir)
        await _drop_cache(workdir)
