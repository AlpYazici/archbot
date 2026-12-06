"""The work queues. A job the brakes or a work cap blocks is QUEUED (persisted, FIFO)
instead of refused; a mandatory review waits in the review queue. Both are re-checked
whenever capacity may have come back: a job finished or failed, an agent PR closed,
limits changed, the pause was lifted, a new day / week began (the window timer) - and on
startup.
"""

from __future__ import annotations

import logging

from .. import limits
from .. import policy as pol
from ..accounts import all_unavailable
from ..config import RepoConfig
from ..event_bus import bus
from ..git_ops import build_branch_name
from ..models import GitHubEvent, IssueContext, Job, Phase, TriggerEvent, TriggerKind, utcnow
from .capacity import CapacityPart
from .tiers import TIER_HOTFIX, resolve_tier, tier_name
from .tracker_io import TrackerPart

log = logging.getLogger(__name__)


class QueuesPart(TrackerPart, CapacityPart):
    """Admission, the job queue and the review queue."""

    async def _queued_jobs(self) -> list[Job]:
        """QUEUED jobs in the order they are considered (oldest first)."""
        jobs = await self.store.list_all(phase=Phase.QUEUED)
        return sorted(jobs, key=lambda j: (j.queued_at or j.created_at, j.id))

    async def _admit(
        self, issue: IssueContext, repos: list[RepoConfig], old: list[Job], picked: str | None = None,
    ) -> list[Job] | None:
        """Admission and reservation in one step under `_admit_lock`: queued
        work claims free capacity first (FIFO), then this issue's jobs are
        saved as PLANNING — a reservation every later check counts — or as
        QUEUED with the reason when the brakes or a work cap block. The hotfix
        tier is exempt from both. `picked`: the line of repos the bot picked
        itself (`_pick_repos`); a re-plan keeps a job's. Returns the PLANNING
        jobs, or None when queued (one comment says so)."""
        tier = resolve_tier(issue, self.profile.tracker)
        hotfix = tier is TIER_HOTFIX
        branch = build_branch_name(self.settings.branch_prefix, issue.identifier, issue.title)
        async with self._admit_lock:
            claimed = await self._claim_queued() if self.submit else []
            reason = None if hotfix else await self._job_blocked([r.key for r in repos])
            # Re-plan: drop stale rows (including the repo-less waiting
            # placeholder, whose id == issue_id would otherwise linger next to
            # the repo jobs).
            if old:
                await self.store.delete_for_issue(issue.id)
            now = utcnow()
            # The comment that triggered a re-check stays "seen": a
            # redelivered webhook of it must not run the issue again.
            seen = next((j.last_seen_comment_id for j in old if j.last_seen_comment_id), None)
            prior = {j.id: j for j in old}
            jobs = [
                Job(
                    id=f"{issue.id}:{repo.key}", issue_id=issue.id, project=repo.project,
                    issue_identifier=issue.identifier, title=issue.title, issue_url=issue.url,
                    repo_key=repo.key, base_branch=repo.base_branch,
                    pr_base=repo.effective_pr_base, branch=branch, tier=tier_name(tier),
                    phase=Phase.QUEUED if reason else Phase.PLANNING,
                    queued_at=now if reason else None, queue_reason=reason,
                    last_seen_comment_id=seen,
                )
                for repo in repos
            ]
            for job in jobs:
                o = prior.get(job.id)
                # A repo the bot picked holds the gate on every re-plan too.
                job.repo_picked = picked or (o.repo_picked if o else None)
                if o and o.tester_commit:
                    # A retry (a re-assign after a restart): the test writer's
                    # tests of a kept worktree are reused, never written
                    # again (`_test_writer` checks for its commit there).
                    job.tester_commit, job.tester_files = o.tester_commit, o.tester_files
                    job.hidden_tests, job.hidden_renamed = o.hidden_tests, o.hidden_renamed
                await self.store.save(job)
        await self._start_claimed(claimed)
        if reason is None:
            return jobs
        for job in jobs:
            await self.record(self.events.record_event(
                "archbot", "archbot.queued", origin="agent", issue=issue.identifier,
                repo=job.repo_key, job_id=job.id, payload={"reason": reason},
            ))
        position = next(i for i, j in enumerate(await self._queued_jobs(), 1) if j.issue_id == issue.id)
        await self._notify(issue.id, "⏳ " + self.profile.messages.queued.format(position=position,
                                                                                reason=reason))
        bus.publish({"type": "queue"})
        return None

    async def _claim_queued(self) -> list[list[Job]]:
        """Under `_admit_lock`: turn the jobs of every queued issue that may
        start now into reservations (PLANNING), oldest first — an issue still
        blocked (e.g. by its own repository's cap) keeps its place without
        holding back the others — and refresh the waiting ones' reasons.
        Returns the claimed issues' jobs."""
        groups: dict[str, list[Job]] = {}
        for job in await self._queued_jobs():
            groups.setdefault(job.issue_id, []).append(job)
        claimed, changed = [], False
        for jobs in groups.values():
            reason = await self._job_blocked([j.repo_key for j in jobs])
            for job in jobs:
                if reason is None:
                    job.phase, job.queue_reason = Phase.PLANNING, None
                elif job.queue_reason == reason:
                    continue
                else:
                    job.queue_reason = reason
                await self.store.save(job)
                changed = True
            if reason is None:
                claimed.append(jobs)
        if changed:
            bus.publish({"type": "queue"})
        return claimed

    async def _start_claimed(self, claimed: list[list[Job]]) -> None:
        """Record the wait and hand each claimed issue's start on: to the
        worker pool, or (inline) to the end of `drain` — never under the
        caller's issue lock."""
        now = utcnow()
        for jobs in claimed:
            for job in jobs:
                await self.record(self.events.record_event(
                    "archbot", "archbot.dequeued", origin="agent", issue=job.issue_identifier,
                    repo=job.repo_key, job_id=job.id,
                    payload={"waited_seconds": round((now - (job.queued_at or now)).total_seconds())},
                ))
            event = TriggerEvent(kind=TriggerKind.DEQUEUED, issue_id=jobs[0].issue_id)
            bus.publish({"type": "jobs", "issue": event.issue_id})
            if not self.submit(event):  # worker queue full: back in line
                for job in jobs:
                    job.phase = Phase.QUEUED
                    await self.store.save(job)

    def _reviewable_repo(self, event: GitHubEvent) -> RepoConfig | None:
        """The registered repo of a PR whose mandatory review is on."""
        repo = self.repo_by_slug(event.repo)
        if repo is None:
            log.info("review skipped: %s is not a registered repo", event.repo)
        elif not repo.review:
            log.info("review skipped: mandatory review is off for %s", repo.key)
            return None
        return repo

    def _review_skipped(self, base: str | None, head: str | None) -> str | None:
        """Why the factory review leaves a person's PR alone (logged, nothing
        posted): its base is not one of the policy's `[review] bases`, or its
        head is a protected branch — a sync PR between two bases touches
        everything."""
        if not pol.review_base(base or "", self.policy):
            return f"its base {base} is not one of [review] bases"
        if head in self.settings.protected_branches:
            return f"its head {head} is a protected branch (a sync PR)"
        return None

    async def _enqueue_review(self, event: GitHubEvent) -> bool:
        """Queue a PR's mandatory review — one entry per PR: a newer event
        replaces the queued one (the latest head is reviewed)."""
        repo = self._reviewable_repo(event)
        if repo is None:
            return False
        if why := self._review_skipped(event.base_ref, event.head_ref):
            log.info("review of %s#%s skipped: %s", event.repo, event.pr_number, why)
            return False
        await self.store.queue_review(f"{event.repo}#{event.pr_number}", repo.key, event)
        bus.publish({"type": "queue"})
        return True

    async def _drop_review(self, event: GitHubEvent) -> None:
        """A PR closed or turned draft before its turn leaves the queue."""
        if await self.store.drop_review(f"{event.repo}#{event.pr_number}"):
            log.info("queued review of %s#%s dropped (%s)", event.repo, event.pr_number, event.kind)
            bus.publish({"type": "queue"})

    async def _next_review(self) -> dict | None:
        """Take the oldest queued review its caps allow off the queue (None
        when nothing may run); the waiting entries get their reason."""
        entries = await self.store.review_queue()
        if not entries:
            return None
        braked = await self.brakes()
        if not braked:
            glob, repos = await self._caps()
            use = await self._usage()
        picked, changed = None, False
        for e in entries:
            reason = braked or limits.review_blocked(glob, repos, use, e["repo_key"])
            if reason is None and picked is None:
                picked = e
            elif reason != e["reason"]:
                await self.store.set_review_reason(e["pr"], reason)
                changed = True
        if picked:
            await self.store.drop_review(picked["pr"])
            changed = True
        if changed:
            bus.publish({"type": "queue"})
        return picked

    async def queue_view(self, project: str | None = None) -> dict:
        """`GET /api/queue`: queued jobs and reviews in the order they are
        considered — all, or `project`'s (positions stay the installation's:
        the queue is one). A null reason means the entry is next in line;
        `wait` says what it waits for and, where the clock decides, when it
        can start (limits.queue_wait)."""
        jobs = await self._queued_jobs()
        reviews = await self.store.review_queue()
        now, back = utcnow(), await self.accounts.next_change()

        def mine(j_project: str | None) -> bool:
            return project is None or j_project == project

        def wait(reason: str | None) -> dict:
            return limits.queue_wait(reason, self.instance.tz, now, back,
                                     all_unavailable(self.settings.runtime))

        return {
            "jobs": [
                {"job_id": j.id, "issue": j.issue_identifier, "title": j.title, "repo": j.repo_key,
                 "project": j.project,
                 "reason": j.queue_reason, "wait": wait(j.queue_reason),
                 "queued_at": j.queued_at.isoformat() if j.queued_at else None, "position": i}
                for i, j in enumerate(jobs, 1) if mine(j.project)
            ],
            "reviews": [
                {"repo": r["repo_key"], "project": self.registry.project_of(r["repo_key"]) or "",
                 "pr_number": r["event"].pr_number, "title": r["event"].title,
                 "url": r["event"].pr_url, "reason": r["reason"], "wait": wait(r["reason"]),
                 "queued_at": r["queued_at"], "position": i}
                for i, r in enumerate(reviews, 1) if mine(self.registry.project_of(r["repo_key"]))
            ],
        }
