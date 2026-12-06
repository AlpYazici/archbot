"""Planning: the repos of an issue, the analysis gates and the work package, one plan
per repo with the plan critic, re-planning on feedback, then the approval gate or
straight on to implementation.
"""

from __future__ import annotations

import asyncio
import logging

from .. import intake, redact
from .. import policy as pol
from .. import technical_analysis as ta
from ..config import RepoConfig
from ..event_bus import bus
from ..jira_client import JiraError
from ..models import (
    ACTIVE_PHASES,
    AgentResult,
    IssueContext,
    Job,
    Person,
    Phase,
    TriggerEvent,
    utcnow,
)
from ..profile_messages import english
from ..system_prompts import PLAN_MAX_LINES
from ..workpackage import compile_package
from .approvals import open_gate
from .contracts import plan_gaps, split_plan, split_questions
from .findings import nonempty_lines
from .implement import ImplementPart
from .phases import REPO_WAIT, cut_short
from .plan_comment import PlanCommentPart, questions_section
from .queues import QueuesPart
from .tiers import resolve_tier
from .tracker_io import address, ask_whom, repo_tag

log = logging.getLogger(__name__)


# A closed gate lists at most this many problems in its comment.
_MAX_PROBLEMS = 10


def _gate_closed_comment(reason: str, problems: list[str], person: Person | None, m) -> str:
    """The "Not starting" comment of a closed analysis gate: the reason, the
    concrete problems, and who should fix them — the job resumes on the next
    comment (see `_do_comment`) —, in the profile's `[messages]` (`m`)."""
    shown = problems[:_MAX_PROBLEMS]
    if len(problems) > _MAX_PROBLEMS:
        shown.append(m.gate_more.format(n=len(problems) - _MAX_PROBLEMS))
    head = m.slack_not_starting.format(reason=reason)
    if not shown:
        return f"{head}\n\n" + address(person, m.gate_recheck)
    ask = address(person, m.gate_fix)
    return f"{head}\n\n{ask}\n" + "\n".join(f"- {p}" for p in shown)


class PlanningPart(ImplementPart, PlanCommentPart, QueuesPart):
    """From an admitted issue to its plans at the gate."""

    async def _start_dequeued(self, issue: IssueContext, jobs: list[Job]) -> None:
        """A queued issue got its slot: plan the jobs reserved for it."""
        admitted = [j for j in jobs if j.phase == Phase.PLANNING]
        repos = [self.registry.get(j.repo_key) for j in admitted]
        for job, repo in zip(admitted, repos):
            if repo is None:
                await self._fail_job(job, "repo_gone", repo=job.repo_key)
        pairs = [(j, r) for j, r in zip(admitted, repos) if r is not None]
        if pairs:
            await self._plan_admitted(issue, [j for j, _ in pairs], [r for _, r in pairs],
                                      auto_approve=self._auto_approve(issue))

    def _snapshot(self, issue: IssueContext, parent: IssueContext | None) -> dict:
        """The issue and its parent as the plan read them, masked, for a
        replay of the job (`Job.snapshot`, replay.py): no work package (the
        replay compiles its own), no worktree-local image paths, and of the
        parent only what the flow reads (no description, no comments)."""
        drop = {"work_package", "acceptance_criteria", "image_map", "local_images"}
        if parent is not None:
            parent = self.mask_issue(parent.model_copy(update={"description": "", "comments": []}))
        return {"issue": issue.model_dump(mode="json", exclude=drop),
                "parent": parent.model_dump(mode="json", exclude=drop | {"description", "comments"})
                if parent else None}

    async def _do_plan(
        self, issue: IssueContext, jobs: list[Job], auto_approve: bool = False,
    ) -> None:
        active = [j for j in jobs if j.phase in ACTIVE_PHASES]
        if active:
            log.info(
                "%s already active (%s) — ignoring re-trigger",
                issue.identifier, active[0].phase,
            )
            return
        if failed := cut_short(jobs):
            await self._retry_cut_short(issue, jobs, failed)
            return
        # Don't clobber finished jobs that already produced a PR.
        pr_jobs = [j for j in jobs if j.pr_url]
        if pr_jobs:
            m = self.profile.messages
            if len(pr_jobs) == 1:
                msg = m.pr_exists.format(pr=pr_jobs[0].pr_url)
            else:
                msg = m.pr_exists_many.format(prs="\n".join(f"- {j.pr_url}" for j in pr_jobs))
            await self._notify(issue.id, msg)
            return

        repos = self.registry.resolve_all(await self.issue_components(issue), self.project_key())
        already_warned = any(j.error == REPO_WAIT for j in jobs)
        picked = None
        if not repos:
            # No component places it: the bot picks the repo — never with
            # the agent again for an issue already waiting for its component.
            repos, picked = await self._pick_repos(issue, agent=not already_warned)
        if not repos:
            # Record a minimal job so the SAME protections as normal jobs apply
            # (re-trigger dedup, comment dedup) — without it a redelivered
            # trigger would warn repeatedly.
            if not jobs:
                job = Job(
                    id=issue.id, issue_id=issue.id, issue_identifier=issue.identifier,
                    project=self.project_key(), title=issue.title, issue_url=issue.url,
                    phase=Phase.ERROR, error=REPO_WAIT,
                )
                await self.store.save(job)
            else:
                for job in jobs:
                    job.phase, job.error = Phase.ERROR, REPO_WAIT
                    await self.store.save(job)
            if already_warned:
                log.info("%s still without repo — not repeating the warning", issue.identifier)
                return
            names = ", ".join(f"`{r.key}`" for r in self.project_repos())
            await self._notify(issue.id, self.profile.messages.repo_wait.format(repos=names), kind="error")
            return

        new_jobs = await self._admit(issue, repos, jobs, picked)
        if new_jobs is not None:
            await self._plan_admitted(issue, new_jobs, repos, auto_approve)

    async def _pick_repos(self, issue: IssueContext, agent: bool) -> tuple[list[RepoConfig], str | None]:
        """The repos of a sub-task no component places: the ones its text
        names (`_named_repos`), else — `agent` — the repo picker's
        (intake.pick_repos: read-only, only the project's keys kept). They
        become the sub-task's components (best effort: a transient tracker
        error is raised, any other leaves the jobs their repos; components
        it had that place nothing stay) and an `archbot.repo_picked` event.
        Returns them and the plan comment's line saying so
        (`Job.repo_picked`), or ([], None)."""
        m = self.profile.messages
        repos, why, how = await self._named_repos(issue), m.repo_named, "named"
        if not repos and agent:
            (repos, why), how = await intake.pick_repos(self, issue), "agent"
        if not repos:
            return [], None
        keys = [r.key for r in repos]
        issue.components = list(dict.fromkeys([*issue.components, *keys]))
        try:
            async with self.tracker_factory() as tr:
                await tr.set_field(issue.id, "components", [{"name": k} for k in issue.components])
        except JiraError as exc:
            if exc.transient:
                raise
            # A component the tracker does not know: the jobs keep their repos.
            log.warning("%s: components %s not set: %s", issue.identifier, issue.components, exc)
        await self.record(self.events.record_event(
            "archbot", "archbot.repo_picked", origin="agent", issue=issue.identifier,
            payload={"repos": keys, "how": how, "why": why},
        ))
        return repos, m.repo_picked.format(repos=", ".join(f"`{k}`" for k in keys), why=why)

    async def _plan_admitted(
        self, issue: IssueContext, new_jobs: list[Job], repos: list[RepoConfig], auto_approve: bool,
    ) -> None:
        """Gates, work package and plans for admitted jobs (one per repo),
        then the approval gate or straight on to implementation."""
        multi = len(repos) > 1
        parent = await self.parent_context(issue)
        person = ask_whom(issue, parent)
        bus.publish({"type": "jobs", "issue": issue.id})
        # Analysis gates (policy [flow]): business analysis must exist; the
        # technical analysis is used, or written now by the technical analyst.
        try:
            found = await ta.gates(self, issue, parent, new_jobs, repos)
        except Exception as exc:  # noqa: BLE001 — GateClosed or a failed analyst run
            await self._stop_at_analysis(issue, new_jobs, person, exc)
            return
        ta_url = getattr(found.technical_page, "url", None)
        if ta_url:
            issue.technical_analysis_url = issue.technical_analysis_url or ta_url
        # The technical analysis written just now is linked in the plan comment.
        written = ta_url if found.written else None
        pkg = await compile_package(
            projects=self.projects, issue=issue, parent=parent,
            repos=repos, events=self.events, github=self.github,
            confluence_factory=self.confluence_factory,
            business_page=found.business_page, technical_page=found.technical_page,
            slack=self.slack,
        )
        # Wiki pages are tracker-adjacent text too: masked like the issue.
        pkg.text = redact.mask(pkg.text, self.privacy)[0]
        pkg.criteria = redact.mask(pkg.criteria, self.privacy)[0] if pkg.criteria else None
        issue.work_package, issue.acceptance_criteria = pkg.text, pkg.criteria or ""
        snapshot = self._snapshot(issue, parent)
        for job in new_jobs:
            job.work_package, job.criteria = pkg.text or None, pkg.criteria
            job.criteria_ids, job.user_story = pkg.criteria_ids, pkg.user_story
            job.context_manifest = {**pkg.manifest, **job.context_manifest}
            job.snapshot = snapshot
            await self.store.save(job)
        # Progress is the dashboard's, not the issue's.
        rush = "🚨 " if resolve_tier(issue, self.profile.tracker).urgent else ""
        for job in new_jobs:
            await self.record_message(job, "system", "status", f"{rush}Preparing the plan…")

        results = await asyncio.gather(*(
            self._plan_one(issue, job, repo, multi, person, auto_approve, written)
            for job, repo in zip(new_jobs, repos)
        ))
        ok_jobs = [job for job, ok in zip(new_jobs, results) if ok]
        if not ok_jobs:
            return

        risky = self._risky_paths(ok_jobs)
        if auto_approve and risky:
            paths = ", ".join(f"`{p}`" for p in risky[:10])
            await self.comment(issue.id,
                               "⚠️ " + self.profile.messages.risky_plan.format(paths=paths))
        if not self._gated(auto_approve, ok_jobs):
            # No approval gate: continue straight into implementation and PRs.
            await self._implement_all(issue, ok_jobs)
            return
        await self._announce_gate(issue, person, multi)

    async def _stop_at_analysis(
        self, issue: IssueContext, new_jobs: list[Job], person: Person | None, exc: Exception,
    ) -> None:
        """Stop the jobs at a closed analysis gate or a failed analyst run, and say why."""
        closed = isinstance(exc, ta.GateClosed)
        m = self.profile.messages
        # English on the job (code reads its error), the project's words on the issue.
        reason = str(exc) if closed else english("analysis_failed", error=exc)
        said = exc.said(m) if closed else m.analysis_failed.format(error=exc)
        for j in new_jobs:
            # A closed gate waits for a human: their next comment
            # re-checks (see _do_comment). A failed analyst run does not.
            j.phase, j.error, j.analysis_gate_closed = Phase.ERROR, reason, closed
            await self.store.save(j)
            await self._outcome(j, issue, "blocked" if closed else "failed", reason=reason[:500])
        await self.record(self.events.record_event(
            "archbot", "archbot.gate_closed" if closed else "archbot.analysis_failed",
            origin="agent", issue=issue.identifier, payload={"reason": reason[:500]},
        ))
        await self.slack.alert("gate_closed", f"⛔ *{issue.identifier}* {issue.title} — {issue.url}\n"
                               + m.slack_not_starting.format(reason=said), issue.id)
        if closed:
            await self._notify(issue.id, _gate_closed_comment(said, exc.problems, person, m),
                               kind="error", mirror=False, mention=person)
        else:
            await self._notify(issue.id, m.slack_not_starting.format(reason=said), kind="error",
                               mirror=False)

    async def _announce_gate(self, issue: IssueContext, person: Person | None, multi: bool) -> None:
        """Announce the plans waiting at the approval gate: on Slack, on the issue for several."""
        # ONE approval gate for all repos: a single plan's comment carries
        # it; several plans get one wait comment after the last.
        tracker = self.profile.tracker
        word = tracker.approval_words[0]
        # A thread reply approves only from someone the profile maps (when
        # approvers are limited): anyone else is pointed to the issue.
        in_slack = tracker.slack_approves and (
            not tracker.approvers or (person is not None and person.account_id in self.profile.slack.people))
        msgs = self.profile.messages
        where = msgs.slack_where_thread if in_slack else msgs.slack_where_issue
        await self.slack.alert(
            "decision", f"⏸️ *{issue.identifier}* {issue.title} — {issue.url}\n"
            + msgs.slack_plan_waits.format(who=self._slack_who(person), word=word, where=where), issue.id)
        if multi:
            await self.comment(issue.id, f"⏸️ {address(person, self._approval_hint())}",
                               mirror=False, mention=person)

    def _slack_who(self, person: Person | None) -> str:
        """The person for a Slack message: their Slack user tagged when
        `[slack] people` maps them, else their name; nobody: the profile's
        `slack_approver_any`."""
        if person is None:
            return self.profile.messages.slack_approver_any
        slack_user = self.profile.slack.people.get(person.account_id)
        return f"<@{slack_user}>" if slack_user else (person.name or self.profile.messages.approver_reporter)

    async def _plan_one(
        self, issue: IssueContext, job: Job, repo, multi: bool, person: Person | None,
        auto_approve: bool, ta_url: str | None,
    ) -> bool:
        """Plan one sub-job in its own worktree + agent session; its open
        questions go to `person`, the technical analysis written for it
        (`ta_url`) is linked. A single repo's plan comment is the approval
        gate when the plan waits at one (`_gated`). Returns ok."""
        suffix = f" ({repo.key})" if multi else ""
        try:
            # keep=persist: the persisted worktree carries context into implement.
            async with self._worktree(
                repo, job.branch, job.base_branch, reuse=self._persist, keep=self._persist
            ) as workdir:
                await self._ingest_images(issue, workdir)
                async with self.live_tools() as tools:
                    result = await self.steered_run(
                        issue, job, Phase.PLANNING, "planning", workdir,
                        lambda h, on_step, home: self.runner.plan(
                            issue, workdir, session_id=job.agent_session_id,
                            agent_home=home, on_step=on_step, handle=h,
                            effort_override=resolve_tier(issue, self.profile.tracker).effort_override,
                            tools=tools,
                        ),
                        multi=multi,
                    )
                # Over the length cap: asked once, on the same session, to
                # tighten it; a failed or empty answer keeps the long plan.
                lines = len(nonempty_lines(split_questions(result.text)[1])) if result.ok else 0
                if lines > PLAN_MAX_LINES:
                    async with self.live_tools() as tools:
                        tight = await self.steered_run(
                            issue, job, Phase.PLANNING, "planning", workdir,
                            lambda h, on_step, home: self.runner.tighten_plan(
                                issue, lines, workdir, job.agent_session_id,
                                agent_home=home, on_step=on_step, handle=h, tools=tools,
                            ),
                            multi=multi,
                        )
                    if tight.ok and split_questions(tight.text)[1]:
                        result = tight
                gaps, revised = None, False
                if result.ok and pol.needs_plan_critic(split_questions(result.text)[1],
                                                       self.policy):
                    result, gaps, revised = await self._plan_critic(issue, job, result, workdir, multi)
        except Exception as exc:
            log.exception("planning %s%s failed", issue.identifier, suffix)
            await self._fail_job(job, "planning_failed", repo=suffix, error=exc)
            return False

        if not result.ok:
            await self._fail_job(job, "planning_failed", repo=suffix, error=result.error)
            return False

        job.questions, job.plan_text = split_questions(result.text)
        job.phase = Phase.AWAITING_APPROVAL
        open_gate(job, person)
        job.human_approved = False   # an approval covers the plan it was given for
        await self.store.save(job)
        body = self._plan_comment(
            issue, job, self.profile.messages.plan, multi=multi, person=person,
            gate=not multi and self._gated(auto_approve, [job]), gaps=gaps, revised=revised,
            ta_url=ta_url, note=f"🧭 {job.repo_picked}" if job.repo_picked else "")
        await self._post_plan(issue, job, body, person)
        return True

    async def _plan_critic(
        self, issue: IssueContext, job: Job, result: AgentResult, workdir: str, multi: bool,
    ) -> tuple[AgentResult, list[str] | None, bool]:
        """The plan critic (policy `[flow] plan_critic`), before a human sees
        the plan: the reviewer role in a FRESH read-only session checks it
        against the task and the code (`runner.critique_plan`); the gaps,
        parsed in code (`plan_gaps`), go back to the planner's session once
        (`runner.revise_plan`). A failed or malformed check changes nothing;
        a failed or empty revision keeps the plan. Never a gate. Returns the
        plan run's result to post, the gaps (None: the check failed) and
        whether the plan was revised."""
        plan_session = job.agent_session_id
        async with self.live_tools() as tools:
            check = await self.steered_run(
                issue, job, Phase.PLANNING, "plan_critic", workdir,
                lambda h, on_step, home: self.runner.critique_plan(
                    issue, split_questions(result.text)[1], workdir,
                    agent_home=home, on_step=on_step, handle=h, tools=tools,
                ),
                multi=multi,
            )
        job.agent_session_id = plan_session
        gaps = plan_gaps(check.text) if check.ok else None
        revised = False
        if gaps:
            async with self.live_tools() as tools:
                new = await self.steered_run(
                    issue, job, Phase.PLANNING, "planning", workdir,
                    lambda h, on_step, home: self.runner.revise_plan(
                        issue, gaps, workdir, plan_session, agent_home=home, on_step=on_step,
                        handle=h, tools=tools,
                    ),
                    multi=multi,
                )
            if new.ok and split_questions(new.text)[1]:
                result, revised = new, True
        await self.record(self.events.record_event(
            "archbot", "archbot.plan_critic", origin="agent", issue=issue.identifier,
            repo=job.repo_key, job_id=job.id,
            payload={"verdict": ("gaps" if gaps else "ok") if check.ok else "failed",
                     "gaps": len(gaps or []), "revised": revised},
        ))
        return result, gaps, revised

    async def _do_replan(
        self, issue: IssueContext, awaiting: list[Job], event: TriggerEvent
    ) -> None:
        """A comment at the approval gate: update each awaiting plan on its own
        (resumed) session. An updated plan is posted and the gate re-arms (a
        single plan's comment carries the approval hint, several get one wait
        comment after the last); a pure question only gets an answer. The
        gate never falls here — approval still needs its own comment."""
        body = event.comment_body or ""
        multi = len(awaiting) > 1
        results = await asyncio.gather(
            *(self._replan_one(issue, job, body, multi) for job in awaiting)
        )
        if multi and any(results):
            note = self.profile.messages.updated_plan_note
            await self.comment(issue.id, f"⏸️ {note} {self._approval_hint()}")

    async def _replan_one(self, issue: IssueContext, job: Job, body: str, multi: bool) -> bool:
        """Re-plan one awaiting sub-job. Returns whether the plan changed.
        Failures keep the OLD plan awaiting — the gate never falls."""
        repo = self._repo_for(job, issue)
        suffix = f" ({job.repo_key})" if multi else ""
        m = self.profile.messages
        if repo is None:
            return False
        try:
            async with self._worktree(
                repo, job.branch, job.base_branch, reuse=self._persist, keep=self._persist
            ) as workdir:
                await self._ingest_images(issue, workdir)
                result = await self.steered_run(
                    issue, job, Phase.PLANNING, "replan", workdir,
                    lambda h, on_step, home: self.runner.replan(
                        issue, body, workdir, session_id=job.agent_session_id,
                        agent_home=home, on_step=on_step, handle=h,
                        effort_override=resolve_tier(issue, self.profile.tracker).effort_override,
                    ),
                    multi=multi,
                )
        except Exception as exc:
            log.exception("re-planning %s%s failed", issue.identifier, suffix)
            await self._notify(issue.id, m.replan_failed.format(repo=suffix, error=exc), kind="error")
            return False
        if not result.ok:
            if job.id in self._stopped:
                await self._fail_job(job, "replan_failed", repo=suffix, error=result.error)
                return False
            await self._notify(issue.id, m.replan_failed.format(repo=suffix, error=result.error),
                               kind="error")
            return False
        # The block holds the questions still open after this comment: the
        # answered ones drop out, follow-ups go to the reporter again.
        job.questions, text = split_questions(result.text)
        job.blocked = None
        person = ask_whom(issue, await self.parent_context(issue))
        plan, rest = split_plan(text)
        if plan:
            job.plan_text = plan
            # A new plan at the gate: its wait (the SLA's clock) starts now,
            # and an earlier approval does not cover it.
            job.updated_at = utcnow()
            open_gate(job, person)
            job.human_approved = False
            await self.store.save(job)
            await self._post_plan(issue, job, self._plan_comment(
                issue, job, self.profile.messages.updated_plan, multi=multi, person=person,
                gate=not multi, note=rest), person)
            return True
        await self.store.save(job)
        questions = (questions_section(job.questions, person, self.profile.messages)
                     if job.questions else "")
        await self._post_plan(issue, job, f"{repo_tag(job, multi)}{rest}{questions}", person)
        return False
