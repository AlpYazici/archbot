"""The policy gate before a commit: the change's own files and lines against the
project's policy (size, forbidden paths, risk class). policy.py decides, the engine
acts.
"""

from __future__ import annotations

from collections.abc import Collection

from .. import git_ops, redact
from .. import policy as pol
from ..models import Job
from ..verifier import is_test_file
from .baseline import BaselinePart


class PolicyGatePart(BaselinePart):
    """The deterministic checks on the finished diff."""

    async def _policy_gate(
        self, job: Job, workdir: str, base_ref: str, held: Collection[str] = (),
    ) -> str | None:
        """Deterministic checks on the finished diff before anything is
        committed. Returns a failure message, "approval" when the change must
        wait for a human-approved plan, or None to proceed. Records the risk
        class and size (the whole diff) on the job either way; the size caps
        count the implementer's changes only (`_own_changes`; `held`: the
        test writer's held-back tests in the worktree)."""
        if job.id in self._stopped:
            # A run stopped mid-review reads as "no verdict";
            # it must still never reach a commit.
            return self._stopped[job.id]
        stats = await git_ops.diff_numstat(workdir, base_ref)
        paths = sorted(stats)
        # A credential in what the change adds never reaches a commit (an
        # agent can read its own credential): named, never shown.
        if refusal := redact.credential_refusal(
                await git_ops.added_lines(workdir, base_ref, paths)):
            return refusal
        job.risk_class = pol.risk_class(paths, self.policy)
        job.risk_reasons = pol.high_paths(paths, self.policy)
        ruled = [p for p in paths if any(pol.glob_match(p, g) for r in self.policy.risk.high_content
                                         for g in r.paths)]
        if hits := pol.content_risks(await git_ops.added_lines(workdir, base_ref, ruled), self.policy):
            job.risk_class, job.risk_reasons = "high", job.risk_reasons + hits
        if attrs := [p for p in paths if p.rsplit("/", 1)[-1] == ".gitattributes"]:
            # An attribute can hide a change from every diff: always high risk.
            job.risk_class = "high"
            job.risk_reasons = job.risk_reasons + [f"{p}: can hide changes from the diff" for p in attrs]
        job.diff_lines = sum(stats.values())
        job.test_files = [p for p in paths if is_test_file(p)]
        await self.store.save(job)
        bad = pol.forbidden_touched(paths, self.policy)
        if bad:
            return "the change touches paths the implementer may not modify: " + ", ".join(
                f"`{p}`" for p in bad
            )
        own = await self._own_changes(job, workdir, stats, held)
        scope = "" if own is stats else " outside the test writer's tests"
        caps, unlisted = self.policy.limits, ""
        if caps.size_ignore:
            own = pol.counted_lines(own, self.policy)
            unlisted = f", not counting {', '.join(caps.size_ignore)}"
        lines, limit, stretch = sum(own.values()), caps.max_diff_lines, caps.max_diff_lines_stretch
        job.oversize = None
        if limit and lines > limit:
            if stretch <= limit or lines > stretch:
                within = f"; {stretch} for a change that cannot be split" if stretch > limit else ""
                return (
                    f"the diff is {lines} changed lines{scope} (limit {limit}{within}){unlisted}. "
                    "Split the sub-task into smaller ones."
                )
            job.oversize = f"{lines} changed lines{scope} (limit {limit}){unlisted}"
        limit = caps.max_files
        if limit and len(own) > limit:
            return (
                f"the diff touches {len(own)} files{scope} (limit {limit}){unlisted}. Split the "
                "sub-task into smaller ones."
            )
        if pol.needs_approval(job.risk_class, self.policy) and not job.human_approved:
            return "approval"
        return None

    async def _own_changes(
        self, job: Job, workdir: str, stats: dict[str, int], held: Collection[str],
    ) -> dict[str, int]:
        """The changed lines per path the size caps count: the test writer's
        files (`tester_files`, `hidden_tests`) only by what changed in them
        since its commit, the held-back tests restored from its hidden dir
        (`held`) not at all — lines the implementer never wrote. Without the
        test writer's commit in the worktree: `stats` itself."""
        tester = {*job.tester_files, *job.hidden_tests}
        if not (job.tester_commit and tester and await self._has_commit(workdir, job.tester_commit)):
            return stats
        since = await git_ops.diff_numstat(workdir, job.tester_commit)
        own: dict[str, int] = {}
        for path, n in stats.items():
            if path in held or (path in tester and path not in since):
                continue
            own[path] = since[path] if path in tester else n
        return own
