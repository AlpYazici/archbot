"""The GitHub entry point: PR, review and CI events routed to the review queue, the
explanations and the shepherd; finding resolution recorded at merge.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

from .. import project_scope
from ..models import GitHubEvent, utcnow
from .entry import EntryPart
from .explanations import ExplanationsPart
from .findings import resolve_findings
from .shepherd import ShepherdPart

log = logging.getLogger(__name__)


class GitHubEventsPart(EntryPart, ExplanationsPart, ShepherdPart):
    """GitHub events and their routing."""

    async def handle_github(self, event: GitHubEvent) -> None:
        """A recorded GitHub event (server already wrote it to the event
        store), in the project of its repo. Acts only where a package needs
        it; recording is the default. Handled to the end, its delivery is
        marked so; one a restart cut short is resubmitted (`start`)."""
        with project_scope.scope(self.registry.project_of(event.repo)):
            await self._handle_github(event)
        await self.record(self.events.mark_delivery_handled(event.delivery_id))

    async def _resubmit_github(self) -> None:
        """GitHub events recorded but never handled to the end — a restart cut
        them short, and the poller's snapshot has moved past them — go back to
        the worker pool: the last day's, never one recorded before the first
        start (`github.durable_since`)."""
        start = await self.store.get_setting("github.durable_since")
        if start is None:
            await self.store.set_setting("github.durable_since", utcnow().isoformat())
            return
        since = max(datetime.fromisoformat(start), utcnow() - timedelta(days=1))
        for row in await self.events.unhandled_github(since):
            try:
                event = GitHubEvent.model_validate_json(row["payload"] or "")
            except ValueError:   # a payload cut at the store's cap
                continue
            log.info("resubmitting the unhandled GitHub event %s", event.delivery_id)
            self.submit(event)

    async def _handle_github(self, event: GitHubEvent) -> None:
        log.info("github %s %s#%s (%s)", event.kind, event.repo, event.pr_number, event.origin)
        if event.pr_number and event.kind in ("pull_request.closed", "pull_request.converted_to_draft"):
            await self._drop_review(event)
            if event.kind == "pull_request.closed" and event.origin == "agent":
                await self.drain()  # an agent PR slot is free
            if event.merged:
                await self._record_resolution(event)
        review_on = {"pull_request.opened", "pull_request.reopened", "pull_request.ready_for_review",
                     "pull_request.synchronize"}
        if (
            event.kind in review_on
            and event.origin != "agent" and not event.draft and event.pr_number
        ):
            if await self._enqueue_review(event):
                await self.process_reviews()
        elif event.kind == "pull_request_review.submitted" and event.origin != "agent" and event.pr_number:
            await self._explanations(event)
        elif self.settings.pr_shepherd_enabled and event.origin == "agent" and event.pr_number:
            await self._shepherd(event)

    async def _record_resolution(self, event: GitHubEvent) -> None:
        """A merged PR: which findings of its last review were acted on — the
        mandatory review's on a human / tool PR, the self-review's left
        unresolved on a bot PR (refuted ones already left them) — from ONE
        compare of the reviewed commit with the merged head
        (`resolve_findings`). Recorded once per PR
        (`archbot.finding_resolution`); a rebased branch or a GitHub failure
        records nothing."""
        job = (await self._job_for_pr(event) if event.origin == "agent"
               else await self.store.get(f"pr:{event.repo}#{event.pr_number}"))
        if not (job and job.review_findings and job.review_sha and event.head_sha and event.pr_url):
            return
        kind = "archbot.finding_resolution"
        if await self.events.events(kind_prefix=kind, pr=event.pr_url, limit=1):
            return  # the same merge again (webhook and poller)
        try:
            diff = await self.github.compare(event.repo, job.review_sha, event.head_sha)
        except Exception as exc:  # noqa: BLE001 — a measurement never fails anything
            log.warning("finding resolution of %s not measured: %s", event.pr_url, exc)
            return
        if diff.get("status") not in ("ahead", "identical"):
            log.info("finding resolution of %s not measured: compare status %s (branch rebased "
                     "or reset)", event.pr_url, diff.get("status"))
            return
        found = resolve_findings(job.review_findings, job.criteria_verdicts,
                                 diff.get("files") or [])
        if not found:
            return
        await self.record(self.events.record_event(
            "archbot", kind, origin=event.origin,
            delivery_id=f"finding_resolution:{event.pr_url}", issue=job.issue_identifier,
            repo=job.repo_key, pr=event.pr_url, job_id=job.id,
            payload={"reviewed": job.review_sha, "head": event.head_sha, "findings": found},
        ))
