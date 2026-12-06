"""A human comment on an issue the bot works on: an approval, plan feedback, a revision
request, or a question answered read-only.
"""

from __future__ import annotations

import logging

from ..agent_process import RunHandle
from ..agent_stream import AnswerSink
from ..config import RepoConfig
from ..git_ops import build_branch_name
from ..models import IssueContext, Job, Phase, TriggerEvent
from .approvals import bare_approval, from_slack, sole_approval
from .phases import REPO_WAIT, STOPPED, cut_short
from .planning import PlanningPart
from .revise import RevisePart
from .roles import PHASE_ROLES

log = logging.getLogger(__name__)


class CommentsPart(PlanningPart, RevisePart):
    """What a comment means for the issue's jobs."""

    async def _do_comment(self, issue: IssueContext, jobs: list[Job], event: TriggerEvent) -> None:
        body = event.comment_body or ""
        lead = jobs[0] if jobs else None
        if not event.deduped and await self._seen_comment(jobs, event):
            log.info("duplicate comment on %s — ignoring", issue.identifier)
            return
        await self._human_message(jobs, event, "text", body)

        # "I added the repo, start": a job that waited for a component re-plans
        # as soon as resolution succeeds — or, still without one, once the
        # task's text names repos (`_do_plan` picks them, at the gate).
        if (lead and lead.phase == Phase.ERROR and lead.error == REPO_WAIT
                and self._approves(event)
                and (self.registry.resolve(await self.issue_components(issue),
                                           self.project_key())
                     or await self._named_repos(issue))):
            if await self._approval_refused(issue, event):
                return
            await self._do_plan(issue, jobs, auto_approve=self._auto_approve(issue))
            return

        # Any human comment with an approval word — or a 👍/✅ emoji — approves
        # an awaiting plan; no @mention needed ("approve and continue" or a
        # bare 👍 is enough). ONE approval releases ALL awaiting sub-jobs
        # (retrying errored siblings too).
        awaiting = [j for j in jobs if j.phase == Phase.AWAITING_APPROVAL]
        approving = bool(awaiting) and self._approves(event) and (
            event.approval is not None or not any(j.questions for j in awaiting)
            or sole_approval(body, self._approve_re))
        if approving:
            await self._approve_at_gate(issue, jobs, awaiting, event)
            return

        # An approval after some repos of a multi-repo issue opened their PRs
        # and others failed: it retries those, never a revision of the PRs.
        if self._approves(event) and (failed := cut_short(jobs)):
            if await self._approval_refused(issue, event):
                return
            await self._decision_note(issue.id, event)
            await self._retry_cut_short(issue, jobs, failed)
            return

        # A body that is ONLY approval emoji (a stray 👍 on a done/implementing
        # job) means nothing outside the gate above — ignore it silently rather
        # than firing a pointless reply/revision run.
        if bare_approval(body):
            log.info(
                "bare approval emoji on %s with nothing awaiting — ignored",
                issue.identifier,
            )
            return

        # The analysis gates stopped this sub-task and asked for a fix: the
        # next human comment ("analysis updated", the answers) re-runs
        # admission and the gates. Only gate-closed jobs qualify — a comment
        # on a failed or finished job never restarts work.
        if jobs and all(j.phase == Phase.ERROR and j.analysis_gate_closed for j in jobs):
            await self._decision_note(issue.id, event)
            await self._do_plan(issue, jobs, auto_approve=self._auto_approve(issue))
            return

        # On an issue the bot owns (there are jobs), every human comment is
        # addressed to it — questions get answers, feedback becomes a revision,
        # no mention needed. On issues WITHOUT a job, only a mention starts a
        # conversation; other chatter is ignored.
        if not event.mentioned and not jobs:
            return

        # A non-approval comment while plans await approval is PLAN FEEDBACK:
        # fold it into the plan on the same session and re-arm the gate. A
        # generic Q&A reply here would leave the plan of record stale — the
        # user could never tell whether their feedback landed.
        if awaiting:
            await self._decision_note(issue.id, event)
            await self._do_replan(issue, awaiting, event)
            return

        # If this issue already produced PRs, a comment is a revision request:
        # edit each PR's branch (same session/context) and update the PRs.
        pr_jobs = [j for j in jobs if j.pr_url and j.branch]
        if pr_jobs:
            await self._decision_note(issue.id, event)
            await self._do_revise(issue, pr_jobs, body)
            return

        repo = self._repo_for(lead, issue)
        if repo is None:
            await self.comment(issue.id, self.profile.messages.need_repo)
            return

        # Otherwise: read-only reply grounded in the code.
        await self._reply_to_comment(issue, lead, repo, event, body)

    async def _approve_at_gate(
        self, issue: IssueContext, jobs: list[Job], awaiting: list[Job], event: TriggerEvent,
    ) -> None:
        """Implement the plans at the gate an approval covers, unless it may not approve them."""
        if (event.created_at
                and any(j.gate_since and event.created_at < j.gate_since for j in awaiting)):
            # Written (or clicked) while the plan was still being made — the
            # comment waited for the issue: it cannot approve a plan its
            # author never saw.
            await self._notify(issue.id, self.profile.messages.approval_stale,
                               mirror=from_slack(event))
            self._recent_comment.pop(issue.id, None)   # the same words again are the real one
            return
        if await self._approval_refused(issue, event):
            return
        # The brakes hold an approval as they hold admission: the plan
        # stays at the gate until they lift (approve again then).
        if braked := await self.brakes():
            await self._notify(issue.id, self.profile.messages.approval_braked.format(why=braked),
                               mirror=False)
            return
        # The approval covers the plans shown at the gate: a sibling that
        # failed after its plan is retried with it; one with no plan, or
        # stopped, is never implemented by it.
        eligible = [
            j for j in jobs
            if j.phase == Phase.AWAITING_APPROVAL
            or (j.phase == Phase.ERROR and j.error != REPO_WAIT and j.plan_text
                and not (j.error or "").startswith(STOPPED))
        ]
        for j in eligible:
            j.human_approved = True
            await self.store.save(j)
            # Who approved, for the job page: where (jira | dashboard |
            # cli) and, for a tracker comment, which one.
            await self.record(self.events.record_event(
                "archbot", "archbot.approved", origin="human", issue=issue.identifier,
                repo=j.repo_key, job_id=j.id,
                payload={"origin": event.origin, "comment_id": event.comment_id},
            ))
        await self._implement_all(issue, eligible)

    async def _reply_to_comment(
        self, issue: IssueContext, lead: Job | None, repo: RepoConfig, event: TriggerEvent,
        body: str,
    ) -> None:
        """Answer the comment read-only from the code, billed to a job, posted for a tracker."""
        # With active jobs, reuse the FIRST sub-job's worktree + agent
        # session (the primary repo) so the reply has the full prior context —
        # one answer, not one per repo. Otherwise a throwaway reply branch.
        job = lead
        if job and job.branch and job.repo_key == repo.key:
            branch, base = job.branch, job.base_branch
            reuse, session = self._persist, job.agent_session_id
            agent_home = self.agent_home(job.id)
        else:
            branch = build_branch_name(self.settings.branch_prefix, issue.identifier, "reply")
            base, reuse, session, agent_home = repo.base_branch, False, None, None

        handle = RunHandle()
        if job:
            # The final text only as the `reply` below, not once more as a step.
            handle.on_message = steps = AnswerSink(
                self._message_sink(job, "reply", PHASE_ROLES["reply"], handle.run_id))
        # keep=reuse: a reply on the persisted job worktree leaves it in place;
        # a throwaway reply branch is removed.
        async with self._worktree(repo, branch, base, reuse=reuse, keep=reuse) as workdir:
            await self._ingest_images(issue, workdir)
            result = await self.runner.reply(
                issue, body, workdir, session_id=session, agent_home=agent_home,
                on_step=(self._step_cb(issue.id, job, "reply") if job else None), handle=handle,
            )
        result.run_id = handle.run_id

        if job:
            self._capture_session(job, result)
            await self._account(job, "reply", result)
            await self.store.save(job)
        else:  # no job to bill: keep the spend on a per-issue reply job
            billed = await self.store.get(f"reply:{issue.id}") or Job(
                id=f"reply:{issue.id}", issue_id=issue.id, issue_identifier=issue.identifier,
                project=repo.project, repo_key=repo.key, title=issue.title, phase=Phase.DONE)
            await self._account(billed, "reply", result)
            await self.store.save(billed)
        text = (result.text if result.ok
                else self.profile.messages.answer_failed.format(error=result.error))
        if job:
            await steps.finish(result.text if result.ok else None)
            await self.record_message(job, "agent", "reply", text, run_id=result.run_id,
                                      data={"phase": "reply", "origin": event.origin})
        # The answer to a platform message stays in the conversation.
        if event.origin == "jira":
            await self._notify(issue.id, text)
