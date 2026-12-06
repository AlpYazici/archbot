"""The engine's lifecycle: start (worker pool or inline), recovery of jobs a crash left
mid-flight, the queue re-check, the window timer and the intake loop.
"""

from __future__ import annotations

import asyncio
import logging

from .. import intake, limits, project_scope
from ..models import Job, Phase, utcnow
from .github_events import GitHubEventsPart

log = logging.getLogger(__name__)


# Minutes between the intake passes (intake.py).
INTAKE_MINUTES = 15


class ServingPart(GitHubEventsPart):
    """Start, recovery and the background loops."""

    async def recover_stuck(self) -> None:
        """On startup, fix jobs a crash left mid-flight, each in
        its own project."""
        for job in await self.store.list_active():
            with project_scope.scope(job.project or None):
                await self._recover(job)

    async def _recover(self, job: Job) -> None:
        if job.phase in (Phase.PLANNING, Phase.IMPLEMENTING):
            job.phase = Phase.ERROR
            job.error = "interrupted by restart"
            await self.store.save(job)
            log.warning("recovered stuck job %s (%s -> error)", job.issue_identifier, job.phase)
            try:
                await self.comment(job.issue_id, f"⚠️ {self.profile.messages.restart_interrupted}")
            except Exception:
                log.exception("recovery comment failed for %s", job.issue_id)
        elif job.phase == Phase.PR_OPEN and job.pr_url:
            # The PR opened; the restart cut its announcement short (the
            # completion comment, the move to review): say so, and move the
            # issue once its repo jobs are all done.
            job.phase = Phase.DONE
            await self.store.save(job)
            log.warning("recovered %s with its PR open (%s)", job.issue_identifier, job.pr_url)
            try:
                m = self.profile.messages
                await self.comment(job.issue_id,
                                   f"✅ {m.pr_opened}: {job.pr_url}\n\n{m.restart_report}")
                siblings = await self.store.get_for_issue(job.issue_id)
                if all(j.phase == Phase.DONE for j in siblings):
                    async with self.tracker_factory() as tr:
                        issue = await tr.get_issue(job.issue_id)
                    await self._move_in_review(issue, siblings)
            except Exception:
                log.exception("recovery report failed for %s", job.issue_id)

    def start(self, submit) -> None:
        """Serving mode: dequeued starts go to the worker pool (`submit`), the
        window timer runs, and work queued before a restart resumes."""
        self.submit = submit
        self.spawn(self._window_timer())
        self.spawn(self._resubmit_github())
        self.spawn(self._intake_loop())
        self.kick()

    async def _intake_loop(self) -> None:
        """Every `INTAKE_MINUTES`, each project's intake pass (intake.py: a
        first look at the new issues its `[intake] jql` names)."""
        while True:
            for key in self.projects:
                with project_scope.scope(key):
                    try:
                        await intake.run(self)
                    except Exception:
                        log.exception("intake pass of %s failed", key)
            await asyncio.sleep(INTAKE_MINUTES * 60)

    def start_inline(self) -> None:
        """Without a worker pool (the simulation harness, tests): dequeued
        starts run in this process at the end of `drain`."""
        self.submit = lambda event: self._inline_starts.append(event) or True

    def kick(self) -> None:
        """Re-check both queues in the background."""
        self.spawn(self.drain())
        self.spawn(self.process_reviews())

    async def _window_timer(self) -> None:
        """Sleep until the next local midnight — the day and ISO-week caps
        roll over and the token ceiling resets — or until an agent account
        may come back (its cool-down or threshold window ends, or its state
        changed), then re-check the queues."""
        while True:
            now = utcnow()
            wake = limits.next_boundary(self.instance.tz, now)
            if (back := await self.accounts.next_change()) and back < wake:
                wake = back
            self.accounts.changed.clear()
            try:
                await asyncio.wait_for(self.accounts.changed.wait(), (wake - now).total_seconds() + 1)
            except TimeoutError:
                pass
            self.kick()
