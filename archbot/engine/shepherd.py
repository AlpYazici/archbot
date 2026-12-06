"""The shepherd of the bot's own PRs: red CI gets a fix turn, a human review becomes a
revision, a green and clean PR is proposed for merge.
"""

from __future__ import annotations

import logging

from .. import project_scope, redact
from ..event_bus import bus
from ..models import GitHubEvent, IssueContext, Job
from .capacity import CapacityPart
from .revise import RevisePart

log = logging.getLogger(__name__)


# Only these GitHub author associations may turn a review into bot work.
_TRUSTED_REVIEWERS = {"OWNER", "MEMBER", "COLLABORATOR"}


class ShepherdPart(RevisePart, CapacityPart):
    """CI fixes, review revisions and merge proposals for bot PRs."""

    async def _job_for_pr(self, event: GitHubEvent) -> Job | None:
        """The bot job behind a PR: the PR URL when the event has one, else
        branch AND repository (a multi-repo issue shares one branch name)."""
        repo = self.repo_by_slug(event.repo)
        for job in await self.store.list_all():
            if not job.pr_url or job.id.startswith("pr:"):
                continue
            if event.pr_url and job.pr_url == event.pr_url:
                return job
            if (not event.pr_url and job.branch and job.branch == event.head_ref
                    and repo is not None and job.repo_key == repo.key):
                return job
        return None

    async def _shepherd(self, event: GitHubEvent) -> None:
        job = await self._job_for_pr(event)
        if job is None:
            return
        with project_scope.scope(job.project or None):
            await self._shepherd_job(job, event)

    async def _shepherd_job(self, job: Job, event: GitHubEvent) -> None:
        ci_done = event.kind in ("check_suite.completed", "workflow_run.completed")
        async with self._lock(job.issue_id):
            # Re-read under the lock: two CI events for one head can race.
            job = await self.store.get(job.id) or job
            async with self.tracker_factory() as tr:
                issue = self.mask_issue(await tr.get_issue(job.issue_id))
            self._attach_package(issue, [job])
            braked = None if (ci_done and event.conclusion == "success") else await self.brakes()
            if braked:
                log.info("shepherd on %s skipped: %s", job.pr_url, braked)
            elif ci_done and event.conclusion == "failure":
                await self._ci_fix(issue, job, event)
            elif ci_done and event.conclusion == "success":
                await self._propose_merge(issue, job, event)
            elif (event.kind == "pull_request_review.submitted"
                  and event.review_state in ("changes_requested", "commented")
                  and event.actor and event.actor.lower() not in
                  {a.lower() for a in self.instance.origins.tool_authors}
                  and (event.actor_association or "").upper() in _TRUSTED_REVIEWERS):
                await self._review_to_revision(issue, job, event)
        bus.publish({"type": "jobs", "issue": job.issue_id})

    async def _ci_fix(self, issue: IssueContext, job: Job, event: GitHubEvent) -> None:
        """Red CI on a bot PR: one fix turn per failing head, at most
        `ci_fix_max_attempts` per job, through the normal revision path (same
        session, local verify, review, policy gate, then push)."""
        sha = event.head_sha or ""
        if sha and sha in job.ci_seen_shas:
            return
        job.ci_seen_shas.append(sha)
        if job.ci_fix_attempts >= self.settings.ci_fix_max_attempts:
            await self.store.save(job)
            msg = "❌ " + self.profile.messages.ci_gave_up.format(pr=job.pr_url,
                                                                 attempts=job.ci_fix_attempts)
            await self.slack.alert("ci_red", f"{await self._issue_label(issue.id)}\n{msg}", issue.id)
            await self.comment(issue.id, msg, mirror=False)
            await self.github.pr_comment(event.repo, event.pr_number, msg)
            return
        job.ci_fix_attempts += 1
        await self.store.save(job)
        try:
            log_text = await self.github.failed_ci_log(event.repo, sha, self.settings.ci_log_max_bytes)
        except Exception as exc:  # noqa: BLE001
            log_text = f"(CI log unavailable: {exc})"
        body = ("The pull request's CI FAILED. Fix the root cause. You must NOT weaken, skip "
                "or delete tests to make CI pass.\n\n<ci_log>\n" + log_text + "\n</ci_log>")
        ok, changed, _ = await self._revise_one(issue, job, body, multi=False)
        await self.record(self.events.record_event(
            "archbot", "archbot.ci_fix", origin="agent", issue=job.issue_identifier,
            repo=job.repo_key, pr=job.pr_url, job_id=job.id,
            payload={"ok": bool(ok and changed), "attempt": job.ci_fix_attempts, "sha": sha},
        ))

    async def _propose_merge(self, issue: IssueContext, job: Job, event: GitHubEvent) -> None:
        """Green CI: when the self-review left nothing open and every
        acceptance criterion it judged (if any) was met, PROPOSE the merge to
        the module owner. Never merges."""
        sha = event.head_sha or ""
        if job.merge_proposed_sha == sha:
            return
        # A change the reviewer never judged (not_reviewed) has no clean review.
        if job.review_findings or job.not_reviewed or (
                job.criteria_verdict and job.criteria_verdict != "pass"):
            return
        # One suite finishing green says nothing about the others on the head.
        try:
            if await self.github.checks_state(event.repo, sha) != "success":
                return
        except Exception as exc:  # noqa: BLE001
            log.warning("combined checks for %s@%s unavailable: %s", event.repo, sha[:8], exc)
            return
        job.merge_proposed_sha = sha
        await self.store.save(job)
        m = self.profile.messages
        msg = "✅ " + m.merge_proposed.format(criteria=m.merge_proposed_criteria if job.criteria_verdict else "")
        await self.github.pr_comment(event.repo, event.pr_number, msg)
        await self.comment(issue.id, f"{msg} {job.pr_url}")
        await self.record(self.events.record_event(
            "archbot", "archbot.merge_proposed", origin="agent", issue=job.issue_identifier,
            repo=job.repo_key, pr=job.pr_url, job_id=job.id, payload={"sha": sha},
        ))

    async def _review_to_revision(self, issue: IssueContext, job: Job, event: GitHubEvent) -> None:
        """A human review on a bot PR becomes a revision on its branch."""
        try:
            inline = await self.github.review_comments(event.repo, event.pr_number, event.review_id or 0)
        except Exception as exc:  # noqa: BLE001
            log.warning("review comments unavailable: %s", exc)
            inline = []
        parts = [event.review_body or ""] + [
            f"{c['path']}:{c['line']}: {c['body']}" for c in inline if c.get("body")
        ]
        body = redact.mask("\n".join(p for p in parts if p.strip()), self.privacy)[0]
        if not body:
            return
        await self._revise_one(issue, job, f"PR review by {event.actor}:\n{body}", multi=False)
