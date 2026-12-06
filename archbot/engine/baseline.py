"""A change against its base: the merge base, the changed paths, the diff per file, and
the verify commands failing on the base commit already - so only new failures count.
"""

from __future__ import annotations

import hashlib
import logging

from .. import git_ops
from ..config import RepoConfig
from ..git_ops import run_git
from ..models import Job
from ..verifier import FULL_CONTEXT, DiffFile, diff_files, failure_ids
from .core import EngineCore

log = logging.getLogger(__name__)


def new_failure(result, known: dict[str, frozenset]) -> bool:
    """A failing verify command that is the change's: one passing on the
    base commit, or failing there with other tests / errors (`failure_ids`)
    than it names now."""
    if result.rc == 0:
        return False
    if result.cmd not in known:
        return True
    return bool(failure_ids(result.tail) - known[result.cmd])


def failing_before(job: Job, cmd: str) -> bool:
    """Whether the verify command fails on the job's base commit too."""
    return f"$ {cmd}\n" in (job.verify_preexisting or "")


class BaselinePart(EngineCore):
    """The job's base commit, its diff and the failures before the change."""

    async def _base_failures(self, job: Job, repo: RepoConfig, workdir: str) -> dict[str, frozenset]:
        """The verify commands that fail on the job's base commit (the merge
        base of the worktree with origin/<base>), each with the failing tests
        / errors its output names (`verifier.failure_ids`). Run once per repo
        × sha in a detached snapshot — the same runner and sandbox mode as
        verify, no fail-fast — and cached in `settings` as
        `verify.base:<repo>:<sha>:<digest>` (the digest of the change's paths
        the commands see) → {cmd: {rc, ids}}, so every job on that base
        reuses it (a verify command the cache lacks re-runs it). No merge
        base, or the run breaks ⇒ empty: every failure is the change's, as
        without a baseline."""
        sha = await self._merge_base(job, repo, workdir)
        if not sha:
            log.warning("baseline verify skipped for %s: no merge base with origin/%s", job.id,
                        job.base_branch or repo.base_branch)
            return {}
        # The commands see the change's paths (they may test only those), so
        # the base commit's result is one per set of paths.
        changed = await git_ops.worktree_changes(workdir, sha)
        digest = hashlib.sha1("\n".join(changed).encode()).hexdigest()[:12]
        key = f"verify.base:{repo.key}:{sha}:{digest}"
        # One baseline run per repo at a time: a concurrent job on the same
        # base waits and reads the cache.
        async with self._lock(f"verify.base:{repo.key}"):
            rcs = await self.store.get_setting(key) or {}
            if not all(cmd in rcs for cmd in repo.verify):
                snap = None
                try:
                    snap = await self.sandbox.prepare_snapshot(repo, f"base-{sha[:12]}", ref=sha)
                    # The only run that writes the shared package cache: the
                    # base commit's code, no agent (the base-tests and hidden
                    # runs carry the agent's source and get the job's cache).
                    results = await self.verify_runner(self.settings, repo, snap, keep_going=True,
                                                       shared_cache=True, changed=changed)
                except Exception:
                    log.warning("baseline verify failed for %s @ %s", repo.key, sha[:8], exc_info=True)
                    return {}
                finally:
                    if snap:
                        await self.sandbox.cleanup(snap)
                rcs = {r.cmd: {"rc": r.rc, "ids": sorted(failure_ids(r.tail)) if r.rc else []}
                       for r in results}
                # A timeout is infrastructure, not the base commit's: it
                # counts for this job but is never cached (the next job runs
                # the baseline again instead of inheriting the timeout).
                await self.store.set_setting(key, {r.cmd: rcs[r.cmd] for r in results if not r.timed_out})
                log.info("baseline verify %s @ %s: %s", repo.key, sha[:8],
                         {c: v["rc"] for c, v in rcs.items()})
        return {cmd: frozenset(rcs[cmd]["ids"])
                for cmd in repo.verify if rcs.get(cmd, {"rc": 0})["rc"] != 0}

    async def _changed(self, job: Job, repo: RepoConfig, workdir: str) -> list[str] | None:
        """The paths the job's worktree changes against its base commit — what
        the verify commands get to test (`ARCHBOT_CHANGED_FILES`); None
        without a merge base (the commands then test everything)."""
        sha = await self._merge_base(job, repo, workdir)
        return await git_ops.worktree_changes(workdir, sha) if sha else None

    @staticmethod
    async def _merge_base(job: Job, repo: RepoConfig, workdir: str) -> str | None:
        """The job's base commit: the merge base of the worktree with
        origin/<base> (None without one)."""
        base = job.base_branch or repo.base_branch
        rc, sha, _ = await run_git(["merge-base", "HEAD", f"origin/{base}"], cwd=workdir,
                                   check=False)
        return sha if rc == 0 and sha else None

    @staticmethod
    async def _diff_files(workdir: str, sha: str) -> list[DiffFile]:
        """The worktree's whole change against the commit `sha`, per file.
        Everything is staged first, as the review diff and finalize do, so
        files the agent created count; --text so .gitattributes cannot hide a
        file's lines."""
        await run_git(["add", "-A"], cwd=workdir, check=False)
        _, diff, _ = await run_git(
            ["-c", "core.quotePath=false", "diff", "--no-color", "--no-ext-diff", "--text",
             "-M", f"-U{FULL_CONTEXT}", sha], cwd=workdir, check=False, errors="replace")
        return diff_files(diff)

    @staticmethod
    async def _has_commit(workdir: str, sha: str) -> bool:
        rc, _, _ = await run_git(["merge-base", "--is-ancestor", sha, "HEAD"], cwd=workdir,
                                 check=False)
        return rc == 0
