"""Where a job runs: its worktree, its agent home, and whether worktrees are kept.
"""

from __future__ import annotations

import re
from contextlib import asynccontextmanager
from pathlib import Path

from ..config import RepoConfig
from .core import EngineCore


def safe_id(job_id: str) -> str:
    """A job id as a directory name (its agent home, its hidden dir)."""
    return re.sub(r"[^A-Za-z0-9_-]", "_", job_id)


class WorkspacePart(EngineCore):
    """Worktree lifecycle and agent homes."""

    @property
    def _persist(self) -> bool:
        return self.settings.persist_issue_context

    def _keep_for_retry(self, workdir: str) -> None:
        """Keep `workdir` past its run when worktrees persist: a retry resumes in it."""
        if self._persist:
            self._keep_worktree.add(workdir)

    def agent_home(self, job_id: str, create: bool = True, suffix: str = "") -> str | None:
        """Per-JOB agent state dir (mounted into the container) so the session
        transcript survives across container runs — one per (issue, repo) so
        parallel sub-jobs never share a session. Only in container mode.
        `suffix` (outside the id's character set) names a role's own dir next
        to the job's: the test writer's (`.tester`), never mounted for the
        implementer."""
        if not (self._persist and self.settings.run_agent_in_container):
            return None
        path = Path(self.settings.agent_home_root) / f"{safe_id(job_id)}{suffix}"
        if create:
            path.mkdir(parents=True, exist_ok=True)
        return str(path)

    @asynccontextmanager
    async def _worktree(
        self,
        repo: RepoConfig,
        branch: str,
        base: str | None = None,
        *,
        existing: bool = False,
        detached: bool = False,
        reuse: bool = False,
        keep: bool = False,
    ):
        """Worktree lifecycle shared by every phase: prepare (or, with
        `existing`, rebuild on the branch's remote tip — `detached`: read-only,
        no local branch) up front, yield the workdir, and clean up on the way
        out unless `keep` (persisted worktrees carry context across phases).
        Exceptions propagate to the call site, which does its own
        phase-specific failure reporting."""
        if existing:
            workdir = await self.sandbox.prepare_existing(repo, branch, detached=detached)
        else:
            workdir = await self.sandbox.prepare(repo, branch, base_branch=base, reuse=reuse)
        try:
            yield workdir
        finally:
            # A failed verify loop may mark the worktree kept (see _verify_loop)
            # so a retry resumes with the fix attempts still on disk.
            if keep or workdir in self._keep_worktree:
                self._keep_worktree.discard(workdir)
            else:
                await self.sandbox.cleanup(workdir)
