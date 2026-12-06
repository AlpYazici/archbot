"""The separate test writer: its run before the implementer, the tests held back from
the implementer and their run after verify, and the flags when the implementer changed
one of its visible tests.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
from pathlib import Path

from .. import git_ops, redact
from .. import policy as pol
from ..config import RepoConfig
from ..git_ops import run_git
from ..job_worktrees import job_cache_dir
from ..models import IntegrityFlag, IssueContext, Job, Phase
from ..prompts import plan_interfaces
from ..verifier import (
    DiffFile,
    copy_files,
    heldback_path,
    hidden_split,
    is_test_file,
    join_failures,
    overlay_source,
    snapshot_changes,
)
from .baseline import BaselinePart, new_failure
from .failures import FailuresPart
from .steering import SteeringPart
from .workspace import safe_id

log = logging.getLogger(__name__)


class TesterPart(FailuresPart, SteeringPart, BaselinePart):
    """The test writer and the held-back tests."""

    def hidden_dir(self, job: Job) -> Path:
        """The job's held-back tests: outside every worktree, and never
        mounted into a container (they get the worktree, the job's agent
        home, the package cache and the knowledge folder)."""
        return Path(self.settings.workspaces_root) / "_hidden-tests" / safe_id(job.id)

    @staticmethod
    def _guarded(job: Job) -> bool:
        """The test writer's tests are guarded while its job implements: its
        files read-only for the implementer, the held-back ones run in the
        hidden run. A later revision of the PR may change them like any test."""
        return bool(job.tester_commit) and job.phase == Phase.IMPLEMENTING

    async def _test_writer(
        self, issue: IssueContext, job: Job, repo: RepoConfig, workdir: str, multi: bool,
    ) -> bool:
        """The separate test writer, before the implementer, in a repo with
        verify commands when the policy turns it on for the approved plan
        (`policy.needs_test_writer`) and the worktree holds no work yet: a FRESH
        session in the job's worktree (its own agent home, see
        `steered_run`) writes the tests for the acceptance criteria from
        them, the plan's interfaces section and the code; it is never steered
        (see `steered_run`). Code then decides: a file outside the test
        paths fails the job, and so does a credential in the lines it adds;
        what it left that git ignores is removed; a deterministic share of
        its NEW test modules (`hidden_split`) moves to the job's hidden dir;
        the rest is committed in the worktree before the implementer starts
        (`Job.tester_commit`, `tester_files`, `hidden_tests`). A retry on a
        kept worktree that holds that commit runs nothing. Returns False when
        the job failed."""
        if job.tester_commit and await self._has_commit(workdir, job.tester_commit):
            return True
        job.tester_commit, job.tester_files, job.hidden_tests = None, [], []
        job.hidden_renamed = {}
        if not (repo.verify and pol.needs_test_writer(job.plan_text, self.policy)):
            return True
        _, head, _ = await run_git(["rev-parse", "HEAD"], cwd=workdir, check=False)
        if head != job.base_sha or await snapshot_changes(workdir):
            log.warning("%s: the worktree already holds work — no test writer", job.id)
            return True
        hidden = self.hidden_dir(job)
        await asyncio.to_thread(shutil.rmtree, hidden, True)
        ignored = await self._ignored(workdir)
        build_session = job.agent_session_id
        try:
            result = await self.steered_run(
                issue, job, Phase.IMPLEMENTING, "tester", workdir,
                lambda h, on_step, home: self.runner.write_tests(
                    issue, plan_interfaces(job.plan_text), workdir,
                    agent_home=home, on_step=on_step, handle=h,
                ),
                multi=multi,
            )
        finally:
            job.agent_session_id = build_session  # the implementer never resumes it
        await self.store.save(job)
        if not result.ok:
            await self._fail_job(job, "tester_failed", error=result.error)
            return False
        # What it left that git ignores (test caches, build output) can carry
        # the held-back tests' names or content: it goes — not the harness,
        # which every role's run replaces.
        for path in sorted(await self._ignored(workdir) - ignored):
            target = Path(workdir) / path
            if path == ".claude" or path.startswith(".claude/") or ".." in Path(path).parts:
                continue
            if target.is_dir() and not target.is_symlink():
                await asyncio.to_thread(shutil.rmtree, target, True)
            else:
                target.unlink(missing_ok=True)
        await run_git(["add", "-A"], cwd=workdir, check=False)
        changes = await self._name_status(workdir, "HEAD")
        stray = [p for _, p in changes if not is_test_file(p)]
        if stray:
            await self._fail_job(job, "tester_stray", files=", ".join(f"`{p}`" for p in stray))
            return False
        # Its commit is pushed with the branch whatever becomes of these files
        # later, and the policy gate reads only the finished diff: a credential
        # in what it adds stops the job here.
        if refusal := redact.credential_refusal(
                await git_ops.added_lines(workdir, "HEAD", [p for _, p in changes])):
            await self._fail_job(job, "policy_refused", reason=refusal)
            return False
        added = [p for st, p in changes if st == "A"]
        job.hidden_tests = list(await asyncio.to_thread(
            copy_files, hidden_split(job.id, added, self.settings.hidden_test_share),
            workdir, str(hidden), True))
        if await git_ops.commit_all(
            workdir, f"{issue.identifier}: tests for the acceptance criteria (test writer)",
            self.settings.git_author_name, self.settings.git_author_email,
            protected=self.settings.protected_branches,
        ):
            _, job.tester_commit, _ = await run_git(["rev-parse", "HEAD"], cwd=workdir)
            job.tester_files = [p for st, p in changes if st != "D" and p not in job.hidden_tests]
        await self.store.save(job)
        await self.record(self.events.record_event(
            "archbot", "archbot.tests_written", origin="agent", issue=issue.identifier,
            repo=job.repo_key, job_id=job.id,
            payload={"visible": len(job.tester_files), "held_back": len(job.hidden_tests)},
        ))
        return True

    @staticmethod
    async def _ignored(workdir: str) -> set[str]:
        """The untracked files and directories git ignores in the worktree."""
        _, out, _ = await run_git(["ls-files", "--others", "--ignored", "--exclude-standard",
                                   "--directory", "-z"], cwd=workdir, check=False)
        return {p.rstrip("/") for p in out.split("\0") if p}

    @staticmethod
    async def _name_status(workdir: str, rev: str) -> list[tuple[str, str]]:
        """(status, path) of the staged changes against `rev` (no renames)."""
        _, out, _ = await run_git(["diff", "--cached", "--name-status", "--no-renames", "-z", rev],
                                  cwd=workdir, check=False)
        fields = out.split("\0")
        return [(st, p) for st, p in zip(fields[0::2], fields[1::2]) if p]

    async def _tester_flags(self, job: Job, workdir: str) -> list[IntegrityFlag]:
        """The test writer's visible files the change modified or deleted
        since its commit (the worktree staged), and its held-back paths the
        implementer wrote a file at (that file stays; the held-back test is
        restored next to it, under `verifier.heldback_path`): `tester` flags,
        each a high finding (`integrity_findings`)."""
        mine = set(job.tester_files)
        flags = [IntegrityFlag(kind="tester", path=p,
                               detail=f"{'deleted' if st == 'D' else 'modified'} by the implementer")
                 for st, p in await self._name_status(workdir, job.tester_commit) if p in mine]
        return flags + [
            IntegrityFlag(kind="tester", path=p, detail="held back; the implementer wrote its own "
                          "file at its path, the test writer's version is restored as "
                          f"`{heldback_path(p, workdir)}`") for p in job.hidden_tests
            if (Path(workdir) / p).exists() or (Path(workdir) / p).is_symlink()]

    async def _hidden_run(
        self, job: Job, repo: RepoConfig, workdir: str, sha: str, files: list[DiffFile],
    ) -> None:
        """The held-back tests against the change, the way the base-tests run
        works: a detached snapshot of the base commit gets the whole change
        copied in, tests included (`overlay_source(tests=True)`), plus the
        held-back tests from the job's hidden dir, and the repo's verify
        commands run there with the same runner and sandbox mode, no
        fail-fast. This follows a verify pass in the worktree, so a command
        failing here — not on the base commit, not a timeout — is a
        visible-vs-hidden gap: a `hidden` flag (a high finding, never
        refuted) and its output on `Job.hidden_tests_failed`. A broken run
        reports nothing."""
        known = await self._base_failures(job, repo, workdir)
        changed = await self._changed(job, repo, workdir)
        snap = None
        try:
            snap = await self.sandbox.prepare_snapshot(repo, f"hidden-{Path(workdir).name}", ref=sha)
            await asyncio.to_thread(overlay_source, files, workdir, snap, True)
            await asyncio.to_thread(copy_files, job.hidden_tests, str(self.hidden_dir(job)), snap)
            # The job's code: the job's own warm cache, never the shared one.
            results = await self.verify_runner(
                self.settings, repo, snap, known_failing=known, keep_going=True,
                cache_dir=job_cache_dir(workdir),
                changed=None if changed is None else sorted({*changed, *job.hidden_tests}))
        except Exception:
            log.warning("hidden-tests run failed for %s", job.id, exc_info=True)
            return
        finally:
            if snap:
                await self.sandbox.cleanup(snap)
        gap = [r for r in results if new_failure(r, known) and not r.timed_out]
        job.test_integrity += [IntegrityFlag(kind="hidden", path=r.cmd) for r in gap]
        job.hidden_tests_failed = join_failures(gap, self.settings) or None
