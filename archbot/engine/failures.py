"""How a job ends without a PR: failed (reported once, sibling repos keep running) or
blocked by the agent's own `<blocked>` exit (parked at the approval gate with its
reason).
"""

from __future__ import annotations

import logging

from ..models import TERMINAL_PHASES, IssueContext, Job, Phase
from ..profile_messages import english
from .approvals import open_gate
from .tracker_io import TrackerPart, address, ask_whom, repo_tag
from .workspace import WorkspacePart

log = logging.getLogger(__name__)


class FailuresPart(TrackerPart, WorkspacePart):
    """Failed and blocked jobs."""

    async def _report_failure(self, issue_id: str, message: str) -> None:
        """Failure report shared by _fail_job and _fail: one ⚠️-prefixed
        comment, never raising."""
        try:
            await self.slack.alert("job_failed", f"⚠️ {await self._issue_label(issue_id)}\n{message[:1500]}",
                                   issue_id)
            await self._notify(issue_id, message, kind="error", mirror=False)
        except Exception:
            log.exception("could not post failure comment for %s", issue_id)

    async def _block(self, issue: IssueContext, job: Job, reason: str, multi: bool, workdir: str) -> None:
        """A write run answered `<blocked>`: the task, its criteria or its
        tests contradict each other. Nothing is committed or pushed; the
        reason goes into the conversation and one comment to the parent's
        reporter. A job without a PR parks at the approval gate with the
        reason as its open question (outcome `agent_blocked`, neither a
        success nor a failure): an answer re-plans the same session, an
        approval implements again — on a fresh worktree when a test writer
        ran, so its tests are written afresh. An open PR stays as it is; the
        next comment is a revision again."""
        tag = repo_tag(job, multi)
        person = ask_whom(issue, await self.parent_context(issue))
        await self.record_message(job, "system", "status", f"Blocked: {reason}")
        await self.record(self.events.record_event(
            "archbot", "archbot.blocked", origin="agent", issue=issue.identifier,
            repo=job.repo_key, job_id=job.id, payload={"reason": reason[:500]},
        ))
        m = self.profile.messages
        if job.pr_url:
            ask = address(person, m.blocked_revision_ask)
            await self.comment(issue.id, f"{tag}⛔ {m.blocked_revision}\n\n{reason}\n\n{ask}",
                               mention=person)
            return
        # With a test writer's tests the worktree goes: the answer may say a
        # test is wrong, so the next approval writes them afresh.
        if not job.tester_commit:
            self._keep_for_retry(workdir)
        job.phase, job.questions, job.blocked = Phase.AWAITING_APPROVAL, [reason], reason
        open_gate(job, person)
        await self.store.save(job)
        await self._outcome(job, issue, "agent_blocked", reason=reason[:500])
        ask = address(person, m.blocked_ask.format(word=self.profile.tracker.approval_words[0]))
        await self.comment(issue.id, f"{tag}⛔ {m.blocked}\n\n{reason}\n\n{ask}", mention=person)

    async def _fail_job(self, job: Job, key: str, output: str | None = None, **fields) -> None:
        """Mark ONE sub-job failed and report it; sibling repos keep running.
        The failure is `[messages]` `key` with `fields` (and a command's
        `output` below it): the job's error and the outcome's reason are its
        English default, which code reads; the report is the project's.
        A stopped one (`_stopped`) keeps the stop as its error — never
        retried by an approval — and is neither reported again (the stop
        was) nor an agent failure."""
        block = f"\n\n```\n{output}\n```" if output is not None else ""
        message = english(key, **fields) + block
        stopped = self._stopped.pop(job.id, None)
        job.phase = Phase.ERROR
        job.error = stopped or message
        await self.store.save(job)
        if stopped:
            return
        await self._outcome(job, None, "failed", reason=message[:500])
        said = getattr(self.profile.messages, key).format(**fields)
        await self._report_failure(job.issue_id, said + block)

    async def _fail(self, issue_id: str, key: str, **fields) -> None:
        """Issue-level failure (top-level guard): every non-terminal sub-job
        becomes ERROR, reported once (`key` and `fields` as in `_fail_job`)."""
        message = english(key, **fields)
        for job in await self.store.get_for_issue(issue_id):
            if job.phase not in TERMINAL_PHASES:
                job.phase = Phase.ERROR
                job.error = message
                await self.store.save(job)
        await self._report_failure(issue_id, getattr(self.profile.messages, key).format(**fields))
