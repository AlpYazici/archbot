"""Implementation of approved plans: one sub-job per repo from its worktree to the draft
PR (test writer, implementer, verify, review, screenshots, policy gate, commit, push,
PR).
"""

from __future__ import annotations

import asyncio
import logging
import shutil
from pathlib import Path

from ..config import RepoConfig
from ..event_bus import bus
from ..git_ops import build_branch_name, run_git
from ..models import AgentResult, IssueContext, Job, Phase, SandboxResult, utcnow
from ..profile_messages import MessagesProfile
from ..system_prompts import ESCALATE_RE
from ..verifier import copy_files, is_test_file
from ..workpackage import criteria_covered
from .approvals import open_gate
from .capacity import CapacityPart
from .contracts import blocked_reason
from .policy_gate import PolicyGatePart
from .pull_request import PullRequestPart, pr_reviewers
from .review import ReviewPart, WriteRun
from .tiers import Tier, resolve_tier
from .tracker_io import ask_whom, repo_tag

log = logging.getLogger(__name__)


def _added_test_lines(diff: str) -> str:
    """The `+` lines of a unified diff that belong to test files."""
    out, in_test = [], False
    for line in diff.splitlines():
        if line.startswith("+++ "):
            in_test = is_test_file(line[6:] if line.startswith("+++ b/") else line[4:])
        elif in_test and line.startswith("+"):
            out.append(line[1:])
    return "\n".join(out)


def _implement_facts(job: Job, repo: RepoConfig, test_edits: list[str]) -> dict:
    """The facts an implement run's outcome records."""
    facts = {
        "first_pass": (job.verify_attempts == 0) if repo.verify else None,
        "test_edits": len(test_edits),
        "risk_class": job.risk_class, "diff_lines": job.diff_lines,
    }
    if job.criteria_ids:
        facts["criteria_total"] = len(job.criteria_ids)
        facts["criteria_tested"] = len(job.criteria_covered)
    if job.criteria_verdict:
        facts["criteria_verdict"] = job.criteria_verdict
    if job.not_reviewed:
        facts["reason"] = f"not reviewed: {job.not_reviewed}"
    return facts


class ImplementPart(ReviewPart, PullRequestPart, PolicyGatePart, CapacityPart):
    """Approved plans to draft PRs."""

    async def _maybe_escalate_implement(self, issue, job, workdir, result, multi):
        """The implementer may answer <escalate>reason</escalate> when the task
        is beyond it: one rerun on the role's escalation model, same session."""
        m = ESCALATE_RE.search(result.text or "")
        model = self.projects.current().active().agent("implementer").escalate_model
        if not (m and model):
            return result
        await self.record(self.events.record_event(
            "archbot", "archbot.escalated", origin="agent", issue=issue.identifier, job_id=job.id,
            payload={"role": "implementer", "model": model, "reason": m.group(1)[:300]}))
        return await self.steered_run(
            issue, job, Phase.IMPLEMENTING, "implementing", workdir,
            lambda h, on_step, home: self.runner.implement(
                issue, job.plan_text, workdir, session_id=job.agent_session_id, agent_home=home,
                on_step=on_step, handle=h, model_override=model, tests=job.tester_files,
            ),
            multi=multi,
        )

    async def _retry_cut_short(self, issue: IssueContext, jobs: list[Job], failed: list[Job]) -> None:
        """Implement the repo jobs `cut_short` found again, with their
        approved plans — the brakes hold it as they hold an approval."""
        m = self.profile.messages
        if braked := await self.brakes():
            await self._notify(issue.id, m.retry_braked.format(reason=braked), mirror=False)
            return
        repos = ", ".join(f"`{j.repo_key}`" for j in failed)
        await self._notify(issue.id, m.retrying.format(repos=repos), mirror=False)
        await self._implement_all(issue, failed, siblings=jobs)

    async def _implement_all(self, issue: IssueContext, jobs: list[Job],
                             siblings: list[Job] | None = None) -> None:
        """Implement all approved sub-jobs in parallel; each announces its own
        outcome via comment. "Start" (-> In Progress) fires ONCE for the
        issue here, however many repo jobs run (Jira only has one status to
        move) — same one-per-issue shape as `_move_in_review` (tracker_io.py) — and
        only until it went through (`Job.started`): a re-approval or an
        ERROR retry finds the issue in progress already. The
        issue moves to In Review once, if any sub-job pushed work and none
        failed — `siblings`: all the issue's repo jobs when `jobs` retries
        some of them (the others opened their PRs)."""
        if not jobs:
            return
        siblings = siblings or jobs
        multi = len(siblings) > 1
        if not all(j.started for j in jobs) and await self._transition(
                issue, self.profile.tracker.transitions["start"]):
            for j in jobs:
                j.started = True  # saved as the job enters IMPLEMENTING
        outcomes = await asyncio.gather(
            *(self._implement_one(issue, job, multi) for job in jobs)
        )
        if not all(out == "done" for out, _ in outcomes):
            return  # a repo failed or was skipped (guards); no issue-level finish
        retried = {j.id for j in jobs}
        if any(j.phase == Phase.ERROR for j in siblings if j.id not in retried):
            return
        if any(pushed for _, pushed in outcomes):
            await self._move_in_review(issue, siblings)

    async def _implement_one(
        self, issue: IssueContext, job: Job, multi: bool
    ) -> tuple[str, bool]:
        """Implement one sub-job; announces its own outcome via comment.
        Returns (outcome, pushed) with outcome in {"done", "failed",
        "skipped"}. Never raises."""
        m = self.profile.messages
        if not await self._may_implement(issue, job, m):
            return "skipped", False

        repo = self._repo_for(job, issue)
        if repo is None:
            await self._fail_job(job, "repo_unresolved")
            return "failed", False

        # Effective bases decided at plan time (the repo's configured
        # base/pr_base): `base` is branched FROM, `pr_base` is only PRed
        # INTO — the bot never pushes onto either.
        base = job.base_branch or repo.base_branch
        pr_base = job.pr_base or base
        branch, tier = await self._start_implementing(issue, job, base)
        run = WriteRun(issue, job, repo, branch, multi, m)

        base_ref = f"origin/{base}"
        pr_url: str | None = None
        summary = ""
        sb = None
        test_edits: list[str] = []
        suffix = f" ({job.repo_key})" if multi else ""

        try:
            # keep=False: implement always removes its worktree (the branch
            # lives on the remote; revise rebuilds on demand).
            async with self._worktree(repo, branch, base, reuse=self._persist) as workdir:
                job.base_sha = await self._merge_base(job, repo, workdir)
                # The change is measured against its base commit: a merge into
                # the base branch meanwhile never enters its diff.
                base_ref = job.base_sha or base_ref
                await self._ingest_images(issue, workdir)
                # The separate test writer, when the policy turns it on: its
                # tests are committed before the implementer starts.
                if not await self._test_writer(issue, job, repo, workdir, multi):
                    return "failed", False
                result = await self._run_implementer(run, workdir, tier, suffix)
                if result is None:
                    return "failed", False
                summary = result.text
                # VERIFY and REVIEW gates; unresolved findings are stamped on the PR.
                gates = await self._verify_and_review(run, workdir)
                if gates is None:
                    return "failed", False
                review_findings, test_edits = gates
                # SCREENSHOTS of a UI change, in a scratch snapshot; never a
                # gate (a stop meanwhile is the policy gate's).
                await self._screenshots(issue, job, repo, workdir, multi)
                if not await self._policy_allows(run, workdir, base_ref):
                    return "failed", False
                commit_msg = f"{issue.identifier}: {issue.title}"
                sb = await self.sandbox.finalize(workdir, base_ref, commit_msg)
                job.changed_files = sb.changed_files       # the PR body reads them (migrations)
                _, job.review_sha, _ = await run_git(["rev-parse", "HEAD"], cwd=workdir,
                                                     check=False)
                if sb.pushed:
                    pr_url = await self._create_pr(run, workdir, pr_base, summary, test_edits,
                                                   review_findings)
        except Exception as exc:
            log.exception("implementing %s%s failed", issue.identifier, suffix)
            await self._fail_job(job, "implementation_failed", repo=suffix, error=exc)
            return "failed", False
        finally:
            # The held-back tests live as long as the worktree they belong to
            # (a kept one is retried with them; a new one gets a new test writer).
            if self.hidden_dir(job).exists() and self.sandbox.worktree(repo, branch) is None:
                await asyncio.to_thread(shutil.rmtree, self.hidden_dir(job), True)

        # Keep the per-job agent session (its transcript lives in agent_home
        # in container mode) so later comments/revisions on this issue
        # resume the SAME context. The worktree is rebuilt on demand for revise.
        return await self._report_implemented(run, sb, pr_url, summary, test_edits,
                                              review_findings)

    async def _may_implement(self, issue: IssueContext, job: Job, m: MessagesProfile) -> bool:
        """Whether the job may be implemented now; why not is said or logged."""
        # Already finished / has a PR -> never re-run (idempotency).
        if job.pr_url:
            await self.comment(issue.id, m.pr_already_open.format(pr=job.pr_url))
            return False
        if job.phase == Phase.IMPLEMENTING:
            log.info("%s already implementing — ignoring", issue.identifier)
            return False
        # Proceed only from a workable state; ERROR is retryable, DONE is not.
        if job.phase not in (Phase.AWAITING_APPROVAL, Phase.ERROR):
            await self.comment(issue.id, m.not_implementable)
            return False
        return True

    async def _start_implementing(
        self, issue: IssueContext, job: Job, base: str,
    ) -> tuple[str, Tier]:
        """Mark the job implementing and say so on its page: its branch and tier."""
        job.phase, job.blocked = Phase.IMPLEMENTING, None
        job.updated_at = utcnow()
        await self.store.save(job)
        bus.publish({"type": "jobs", "issue": issue.id})  # live: show "implementing"
        branch = job.branch or build_branch_name(
            self.settings.branch_prefix, issue.identifier, issue.title
        )
        tier = resolve_tier(issue, self.profile.tracker)
        rush = "🚨 " if tier.urgent else ""
        # "Start" already fired once for the issue in `_implement_all`; the
        # progress is the dashboard's, not the issue's.
        await self.record_message(job, "system", "status",
                                  f"{rush}Implementing the plan (`{base}` → `{branch}`)…")
        return branch, tier

    async def _run_implementer(
        self, run: WriteRun, workdir: str, tier: Tier, suffix: str,
    ) -> AgentResult | None:
        """The implementer's run, escalated on request; None when it failed or blocked the job."""
        issue, job, multi = run.issue, run.job, run.multi
        result = await self.steered_run(
            issue, job, Phase.IMPLEMENTING, "implementing", workdir,
            lambda h, on_step, home: self.runner.implement(
                issue, job.plan_text, workdir,
                session_id=job.agent_session_id, agent_home=home,
                on_step=on_step, handle=h,
                effort_override=tier.effort_override, tests=job.tester_files,
            ),
            multi=multi,
        )
        if not result.ok:
            await self._fail_job(job, "implementation_failed", repo=suffix, error=result.error)
            return None
        result = await self._maybe_escalate_implement(issue, job, workdir, result, multi)
        if not result.ok:
            await self._fail_job(job, "implementation_failed", repo=suffix, error=result.error)
            return None
        if reason := blocked_reason(result.text):
            await self._block(issue, job, reason, multi, workdir)
            return None
        return result

    async def _policy_allows(self, run: WriteRun, workdir: str, base_ref: str) -> bool:
        """The policy gate on the change with its held-back tests: whether it may be committed."""
        issue, job, m = run.issue, run.job, run.messages
        tag = repo_tag(job, run.multi)
        # The held-back tests join the change now, so the policy gate,
        # the criterion coverage and the commit see every test. One
        # whose path the implementer wrote a file at goes next to it.
        restored = await asyncio.to_thread(
            copy_files, job.hidden_tests, str(self.hidden_dir(job)), workdir,
            replace=False)
        held = list(restored.values())
        job.hidden_renamed = {p: d for p, d in restored.items() if p != d}
        verdict = await self._policy_gate(job, workdir, base_ref, held)
        if job.criteria_ids:
            # Criterion coverage, measured in code: ids named in the
            # lines this change adds to test files.
            _, staged, _ = await run_git(["diff", "--cached", base_ref], cwd=workdir, check=False)
            job.criteria_covered = criteria_covered(job.criteria_ids, _added_test_lines(staged))
        if verdict and held:
            # Not committed: out of the worktree again, which a retry's
            # implementer works in.
            for path in held:
                (Path(workdir) / path).unlink(missing_ok=True)
            await run_git(["add", "-A"], cwd=workdir, check=False)
        if verdict == "approval":
            self._keep_for_retry(workdir)
            job.phase = Phase.AWAITING_APPROVAL
            open_gate(job, ask_whom(issue, await self.parent_context(issue)))
            job.error = "high-risk change awaiting approval"
            await self.store.save(job)
            await self._outcome(job, issue, "blocked", reason=job.error,
                                risk_class=job.risk_class, diff_lines=job.diff_lines)
            await self.comment(issue.id,
                               f"{tag}⏸️ {m.risky_change.format(risk=job.risk_class)}")
            return False
        if verdict:
            self._keep_for_retry(workdir)
            await self._fail_job(job, "policy_refused", reason=verdict)
            return False
        return True

    async def _create_pr(
        self, run: WriteRun, workdir: str, pr_base: str, summary: str, test_edits: list[str],
        review_findings: str | None,
    ) -> str | None:
        """Open the PR of the pushed change: its URL."""
        issue, job = run.issue, run.job
        parent = await self.parent_context(issue)
        return await self.github.create_pr(
            cwd=workdir,
            base=pr_base,
            head=run.branch,
            title=f"{issue.identifier}: {issue.title}",
            body=self._pr_body(
                issue, job, summary,
                warning=self._test_edit_warning(job, test_edits),
                review_findings=review_findings,
                parent=parent,
            ),
            reviewers=pr_reviewers(self.profile.pr, ask_whom(issue, parent)),
            draft=self.profile.pr.draft,
        )

    async def _report_implemented(
        self, run: WriteRun, sb: SandboxResult | None, pr_url: str | None, summary: str,
        test_edits: list[str], review_findings: str | None,
    ) -> tuple[str, bool]:
        """Say once what the run produced (no change, dry run or the PR): ("done", pushed)."""
        issue, job, repo, branch, m = run.issue, run.job, run.repo, run.branch, run.messages
        tag = repo_tag(job, run.multi)
        # Record what the run produced for the dashboard detail view.
        job.summary = summary
        # The completion message carries the same ⚠️ test-integrity section
        # the PR body got (never blocks the flow; collapsed under a PR).
        warn = self._test_edit_warning(job, test_edits)
        warn_prefix = f"{warn}\n\n" if warn else ""
        # Unresolved review findings: the no-change and dry-run outcomes have
        # no PR body to carry them, so they ride the completion message (the
        # PR's collapsed, next to the PR body's).
        findings_note = (
            f"\n\n🔍 {m.unresolved_findings}\n```\n{review_findings[:1500]}\n```"
            if review_findings else ""
        )
        # A reviewer run that gave no review: every completion message says so.
        review_note = (f"\n\n🔍 {m.not_reviewed.format(reason=job.not_reviewed)}"
                       if job.not_reviewed else "")

        # Each terminal message below is delivered via comment, once, here.
        facts = _implement_facts(job, repo, test_edits)

        # No changes at all -> nothing to do.
        if sb is None or not sb.changed_files:
            job.phase = Phase.DONE
            await self.store.save(job)
            msg = (f"{warn_prefix}{m.no_change}\n\n{summary}".strip() + findings_note
                   + review_note)
            await self._outcome(job, issue, "no_change", **facts)
            await self.comment(issue.id, f"{tag}{msg}")
            return "done", False

        # Changes were made but push was skipped (dry_run).
        if not sb.pushed:
            job.phase = Phase.DONE
            await self.store.save(job)
            msg = (
                f"{warn_prefix}[dry_run] `{branch}`: {len(sb.changed_files)} files changed "
                f"but not pushed. Changed files: {', '.join(sb.changed_files)}\n\n{summary}"
            ).strip() + findings_note + review_note
            await self._outcome(job, issue, "dry_run", **facts)
            await self.comment(issue.id, f"{tag}{msg}")
            return "done", False

        job.pr_url = pr_url
        job.phase = Phase.PR_OPEN
        await self.store.save(job)
        await self._outcome(job, issue, "pr_opened", **facts)
        await self.record(self.events.record_event(
            "archbot", "archbot.pr_opened", origin="agent", issue=issue.identifier,
            repo=job.repo_key, pr=pr_url, job_id=job.id,
        ))
        await self._upload_screenshots(issue, job)
        pr_line = (f"✅ {m.pr_opened}: {pr_url}" if pr_url
                   else f"✅ {m.pushed_branch.format(branch=branch)}")
        details = "\n\n".join(p for p in (summary.strip(), warn, findings_note.strip()) if p)
        comment = self._completion_comment(job, repo, pr_line, details, test_edits)
        await self._finish_pr(issue, branch, pr_url, f"{tag}{comment}")
        job.phase = Phase.DONE
        await self.store.save(job)
        return "done", True
