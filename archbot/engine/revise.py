"""A revision of an open PR: a comment applied on the PR's own branch and session,
through the same gates as the implementation.
"""

from __future__ import annotations

import asyncio
import logging

from ..git_ops import run_git
from ..models import AgentResult, IssueContext, Job, Phase, SandboxResult
from .contracts import blocked_reason
from .policy_gate import PolicyGatePart
from .review import ReviewPart, WriteRun
from .screenshots import ScreenshotsPart
from .tiers import resolve_tier
from .tracker_io import repo_tag

log = logging.getLogger(__name__)


class RevisePart(ReviewPart, ScreenshotsPart, PolicyGatePart):
    """Revisions of the bot's open PRs."""

    async def _do_revise(self, issue: IssueContext, pr_jobs: list[Job], body: str) -> None:
        """A comment on an issue that already has PR(s): apply the requested
        change on each PR's OWN branch and session, in parallel, so every open
        PR updates. If no repo needed a change, answer once instead of posting
        N "no change" duplicates."""
        multi = len(pr_jobs) > 1
        for job in pr_jobs:
            await self.record_message(job, "system", "status", "Applying the comment to the PR…")
        results = await asyncio.gather(
            *(self._revise_one(issue, job, body, multi) for job in pr_jobs)
        )
        if any(msg for _, msg, _ in results):
            return  # each pushed repo already announced its own PR update
        summaries = [summary for ok, _, summary in results if ok]
        if not summaries:
            return  # every repo failed; per-repo errors already reported
        # No code change anywhere — treat it as a plain answer (one, combined).
        await self._notify(issue.id, summaries[0] or self.profile.messages.no_change)

    async def _revise_one(
        self, issue: IssueContext, job: Job, body: str, multi: bool
    ) -> tuple[bool, str, str]:
        """Revise one sub-job's PR branch. Returns (ok, changed_msg, summary);
        changed_msg is empty when no file changed. Never raises."""
        tag = repo_tag(job, multi)
        m = self.profile.messages
        repo = self._repo_for(job, issue)
        if repo is None:
            await self.comment(issue.id, f"{tag}{m.revision_no_repo}")
            return False, "", ""

        base = job.base_branch or repo.base_branch
        branch = job.branch
        run = WriteRun(issue, job, repo, branch, multi, m)
        sb = None
        test_edits: list[str] = []
        review_findings = None
        try:
            # Rebuild a worktree on the PR's existing branch (at the remote tip)
            # so a new commit builds on the prior work and fast-forwards on
            # push; keep=False — it is always removed afterwards.
            async with self._worktree(repo, branch, existing=True) as workdir:
                # The PR branch's fork point: its diff, review and integrity
                # never include what was merged into the base since.
                job.base_sha = await self._merge_base(job, repo, workdir) or job.base_sha
                await self._ingest_images(issue, workdir)
                result = await self._run_revision(run, body, workdir)
                if result is None:
                    return False, "", ""
                # VERIFY and REVIEW gates — same rules as implement: a failure
                # means nothing is committed or pushed (the open PR stays as it
                # was); a revision has no PR body to stamp (findings_in_pr=False),
                # so unresolved findings ride the completion message (high
                # severity is notified inside the review loop).
                gates = await self._verify_and_review(run, workdir, findings_in_pr=False)
                if gates is None:
                    return False, "", ""
                review_findings, test_edits = gates
                # A revision of a UI change gets its screenshots afresh, as
                # the PR's first push did (never a gate).
                await self._screenshots(issue, job, repo, workdir, multi)
                if not await self._policy_allows_revision(run, workdir,
                                                          job.base_sha or f"origin/{base}"):
                    return False, "", ""
                sb = await self.sandbox.finalize(
                    workdir, job.base_sha or f"origin/{base}", f"{issue.identifier}: revision"
                )
                # Committed or not, HEAD now holds what the review saw.
                _, job.review_sha, _ = await run_git(["rev-parse", "HEAD"], cwd=workdir,
                                                     check=False)
                await self.store.save(job)
        except Exception as exc:
            log.exception("revising %s (%s) failed", issue.identifier, job.repo_key)
            await self.comment(issue.id, f"{tag}{m.revision_failed.format(error=exc)}")
            return False, "", ""

        summary = result.text or ""
        if sb is None or not sb.committed:
            # This revision committed nothing new — a plain answer, not a PR
            # update. (changed_files diffs against BASE, so it would keep
            # counting the earlier implement commit forever.)
            return True, "", summary

        said = await self._announce_revision(run, sb, summary, test_edits, review_findings)
        return True, said, summary

    async def _run_revision(self, run: WriteRun, body: str, workdir: str) -> AgentResult | None:
        """The revise run on the PR's session; None when it failed or blocked the job."""
        issue, job, multi, m = run.issue, run.job, run.multi, run.messages
        tag = repo_tag(job, multi)
        # Steering resumes with the implement tool set — revise is the
        # same write-capable shape as implementing.
        result = await self.steered_run(
            issue, job, Phase.IMPLEMENTING, "revise", workdir,
            lambda h, on_step, home: self.runner.revise(
                issue, body, workdir,
                session_id=job.agent_session_id, agent_home=home,
                on_step=on_step, handle=h,
                effort_override=resolve_tier(issue, self.profile.tracker).effort_override,
            ),
            multi=multi,
        )
        if not result.ok:
            await self._notify(issue.id, tag + m.revision_run_failed.format(error=result.error),
                               kind="error")
            return None
        if reason := blocked_reason(result.text):
            await self._block(issue, job, reason, multi, workdir)
            return None
        return result

    async def _policy_allows_revision(self, run: WriteRun, workdir: str, base_ref: str) -> bool:
        """The policy gate on a revision: whether it may be committed; a verdict is said."""
        issue, job, m = run.issue, run.job, run.messages
        tag = repo_tag(job, run.multi)
        # Same policy gate as implement: size, forbidden paths, and a
        # high-risk change needs a human-approved plan. The held-back
        # tests are committed on the branch by now.
        verdict = await self._policy_gate(
            job, workdir, base_ref,
            [job.hidden_renamed.get(p, p) for p in job.hidden_tests])
        if verdict:
            said = (m.revision_risky if verdict == "approval"
                    else m.revision_refused.format(reason=verdict))
            await self._notify(issue.id, f"{tag}{said}", kind="error")
            return False
        return True

    async def _announce_revision(
        self, run: WriteRun, sb: SandboxResult, summary: str, test_edits: list[str],
        review_findings: str | None,
    ) -> str:
        """Record the committed revision's files and say once what changed: the comment."""
        issue, job, branch, m = run.issue, run.job, run.branch, run.messages
        tag = repo_tag(job, run.multi)
        job.changed_files = sorted(set(job.changed_files) | set(sb.changed_files))
        await self.store.save(job)
        warn = self._test_edit_warning(job, test_edits)
        warn_prefix = f"{warn}\n\n" if warn else ""
        if review_findings:
            warn_prefix += (
                f"🔍 {m.unresolved_findings}\n```\n{review_findings}\n```\n\n"
            )
        if job.not_reviewed:
            warn_prefix += f"🔍 {m.not_reviewed.format(reason=job.not_reviewed)}\n\n"
        if sb.pushed:
            await self._upload_screenshots(issue, job)
            shots = (f"\n📸 {m.screenshots.format(n=len(job.screenshots))}" if job.screenshots
                     else f"\n{m.screenshots_none.format(reason=job.screenshots_missing)}"
                     if job.screenshots_missing else "")
            msg = (
                f"{warn_prefix}✅ {m.pr_updated.format(n=len(sb.changed_files))}: "
                f"{job.pr_url}{shots}\n\n{summary}"
            ).strip()
        else:
            msg = (
                f"{warn_prefix}[dry_run] `{branch}`: {len(sb.changed_files)} files "
                f"changed but not pushed.\n\n{summary}"
            ).strip()
        await self.comment(issue.id, f"{tag}{msg}")
        return f"{tag}{msg}"
