"""The tracker as a job reads and writes it: the parent's context, components and repos,
images, comments, notifications and decision notes, transitions, comment dedup, and who
a question goes to.
"""

from __future__ import annotations

import logging
import re
import time

from .. import attachments
from ..adf import MENTION, mention_text
from ..config import RepoConfig
from ..jira_client import resolve_components
from ..models import IssueContext, Job, Person, TriggerEvent
from .records import RecordsPart

log = logging.getLogger(__name__)


def ask_whom(issue: IssueContext, parent: IssueContext | None) -> Person | None:
    """Who a question about a sub-task goes to: the reporter of its parent
    (whatever the parent's type), else — no parent, or a parent without a
    reporter — the sub-task's own reporter. Nobody else, and only ever
    mentioned: the bot never assigns."""
    return (parent.reporter if parent else None) or issue.reporter


def address(person: Person | None, text: str) -> str:
    """`text` addressed to `person` through the comment's mention — or, with
    nobody to address, as is (capitalized)."""
    return f"{MENTION} {text}" if person else text[:1].upper() + text[1:]


def repo_tag(job: Job, multi: bool) -> str:
    """Comment prefix naming the repo when an issue fans out to several."""
    return f"**{job.repo_key}** · " if multi and job.repo_key else ""


class TrackerPart(RecordsPart):
    """Tracker reads and writes of a job."""

    async def _ingest_images(self, issue: IssueContext, workdir: str) -> None:
        """Screenshots in the issue sit behind Jira auth the agent doesn't
        have: download them into the worktree (git-excluded) and localize the
        issue text so every phase can open them with Read. Best-effort — a
        broken picture never blocks a phase."""
        try:
            await attachments.ingest(self.tracker_factory, issue, workdir)
        except Exception:
            log.warning("image ingest failed for %s", issue.identifier, exc_info=True)

    async def parent_context(self, issue: IssueContext) -> IssueContext | None:
        """The sub-task's parent, fetched fresh when present — used for
        component inheritance, and (at PR time) the parent's Technical
        Analysis link. Read-only: the bot never writes to what this returns."""
        if not issue.parent:
            return None
        async with self.tracker_factory() as tr:
            return await tr.get_issue(issue.parent["id"])

    async def issue_components(self, issue: IssueContext) -> list[str]:
        """Jira components an issue maps to repos by: the sub-task's own, or —
        when it has none — its parent's (one extra read)."""
        if issue.components or not issue.parent:
            return issue.components
        parent = await self.parent_context(issue)
        return resolve_components(issue, parent.components if parent else None)

    async def _named_repos(self, issue: IssueContext) -> list[RepoConfig]:
        """The project's repos whose key the sub-task's title / description
        names as a word — else its parent's — for an issue without a
        component."""
        repos = self.project_repos()
        for it in (issue, await self.parent_context(issue)):
            text = f"{it.title}\n{it.description or ''}" if it else ""
            named = [r for r in repos if re.search(rf"(?<![\w-]){re.escape(r.key)}(?![\w-])", text)]
            if named:
                return named
        return []

    def _repo_for(self, job: Job | None, issue: IssueContext) -> RepoConfig | None:
        """Target repo for a job: its stored repo_key first, then the issue's
        OWN components (also the no-job path in _do_comment — a lightweight
        fallback that does not chase the parent's components)."""
        repo = self.registry.get(job.repo_key) if job and job.repo_key else None
        if repo is not None:
            return repo
        repo = self.registry.resolve(issue.components, self.project_key())
        if repo is not None and job is not None and job.repo_key:
            log.warning(
                "job %s repo_key %r no longer in the registry — falling back to %s",
                job.id, job.repo_key, repo.key,
            )
        return repo

    async def _decision_note(self, issue_id: str, event: TriggerEvent) -> None:
        """A platform message (dashboard / CLI) that decides something — plan
        feedback at the gate, a PR revision, a re-check of closed gates — is
        left on the issue like every decision; one that only talks to the
        agent stays in the platform."""
        if event.origin != "jira":
            m = self.profile.messages
            head = m.message_cli if event.origin == "cli" else m.message_dashboard
            await self.comment(issue_id, f"💬 {head}\n\n{event.comment_body}")

    async def _notify(
        self, issue_id: str, body: str, kind: str = "response", mirror: bool = True,
        mention: Person | None = None,
    ) -> None:
        """Deliver a user-visible message as a comment. Error notifications get
        the ⚠️ prefix."""
        await self.comment(issue_id, f"⚠️ {body}" if kind == "error" else body, mirror=mirror,
                           mention=mention)

    @staticmethod
    def _attach_package(issue: IssueContext, jobs: list[Job]) -> None:
        """Re-attach the plan-time work package to a freshly read issue (the
        tracker never carries it) so every later phase sees the same context."""
        src = next((j for j in jobs if j.work_package or j.criteria), None)
        if src:
            issue.work_package = src.work_package or ""
            issue.acceptance_criteria = src.criteria or ""

    async def _transition(self, issue: IssueContext, transition_name: str) -> bool:
        """Best-effort Jira workflow transition, found by NAME among those
        reachable from the issue's current status (never a direct state
        write). An unreachable transition or a screen-validator rejection is
        reported as a comment — status sync never blocks or fails the job.
        Returns False when it failed."""
        try:
            async with self.tracker_factory() as tr:
                await tr.transition(issue, transition_name)
        except Exception as exc:  # noqa: BLE001 — status sync is best-effort
            log.warning("transition '%s' failed for %s: %s", transition_name, issue.identifier, exc)
            await self._notify(issue.id, self.profile.messages.transition_failed.format(
                transition=transition_name, error=exc), kind="error")
            return False
        return True

    async def _move_in_review(self, issue: IssueContext, jobs: list[Job]) -> None:
        # "Review" (-> In Review) on the sub-task itself, once per issue,
        # however many sub-jobs pushed work. The bot never touches the
        # parent's status — see `_finish_pr` for its one-line pointer comment.
        # The workflow's Review transition requires time spent > 0, so the
        # agent runs' wall-clock (summed over the repo jobs) is logged first;
        # like the transition itself this is best-effort.
        seconds = sum(j.usage_total.duration_ms for j in jobs) // 1000
        try:
            async with self.tracker_factory() as tr:
                await tr.log_work(issue.id, seconds,
                                  self.profile.messages.worklog.format(name=self.instance.name))
        except Exception as exc:  # noqa: BLE001 — status sync is best-effort
            log.warning("worklog failed for %s: %s", issue.identifier, exc)
        await self._transition(issue, self.profile.tracker.transitions["review"])

    async def _seen_comment(self, jobs: list[Job], event: TriggerEvent) -> bool:
        """True if this comment was already handled — a redelivered webhook
        (same comment id) or the other channel's copy (same text
        within a short window). Persists last_seen_comment_id on every sub-job.
        Shared by the normal comment path and the mid-run steering path."""
        body = event.comment_body or ""
        if event.comment_id and any(j.last_seen_comment_id == event.comment_id for j in jobs):
            return True
        if event.comment_id:
            for job in jobs:
                job.last_seen_comment_id = event.comment_id
                await self.store.save(job)
        prev = self._recent_comment.get(event.issue_id)
        if prev and prev[0] == body and time.monotonic() - prev[1] < 90:
            return True
        self._recent_comment[event.issue_id] = (body, time.monotonic())
        return False

    async def comment(
        self, issue_id: str, body: str, mirror: bool = True, mention: Person | None = None,
    ) -> None:
        """Post a comment; `mention` is who the body's `adf.MENTION`
        placeholder addresses (the tracker mentions, never assigns)."""
        async with self.tracker_factory() as tr:
            await tr.post_comment(issue_id, body, mention=mention)
        if mirror:
            await self.slack.mirror(issue_id, mention_text(body, mention))

    async def _issue_label(self, issue_id: str) -> str:
        """`KEY title — url` of an issue the factory has jobs for (alerts)."""
        jobs = await self.store.get_for_issue(issue_id)
        if not jobs:
            return issue_id
        j = jobs[0]
        return f"*{j.issue_identifier}* {j.title}" + (f" — {j.issue_url}" if j.issue_url else "")
