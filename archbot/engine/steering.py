"""An agent run with a human in the loop: `steered_run` (the role's harness, the token
ceiling, comments that interrupt a live run and resume the same session), its replies,
and a read-only run's live tools.
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from .. import project_scope
from ..agent_process import RunHandle
from ..assistant_tools import ToolServer
from ..event_bus import bus
from ..models import AgentResult, IssueContext, Job, Phase, TriggerEvent
from ..project_scope import INSTANCE
from .contracts import split_reply
from .privacy import PrivacyPart
from .roles import PHASE_ROLES, ROLE_HOMES
from .tiers import TIER_HOTFIX, resolve_tier
from .tracker_io import TrackerPart, repo_tag
from .workspace import WorkspacePart

log = logging.getLogger(__name__)


class _ReplySink:
    """The conversation sink of a steering run: the first `<reply>` block in
    a streamed agent text goes to `deliver` at once — the human has the
    answer while the agent works on — and leaves the step (no text left: no
    step). `replied` tells `_steer_loop` not to deliver it again."""

    def __init__(self, sink, deliver) -> None:
        self._sink, self._deliver = sink, deliver
        self.replied = False

    async def __call__(self, msg: dict) -> None:
        if not self.replied and msg["role"] == "agent" and msg["kind"] == "text":
            reply, rest = split_reply(msg["text"])
            if reply:
                self.replied = True               # before delivering: never twice
                await self._deliver(reply)
                if not rest:
                    return
                msg = {**msg, "text": rest}
        await self._sink(msg)


class SteeringPart(PrivacyPart, TrackerPart, WorkspacePart):
    """Agent runs with mid-run steering."""

    @asynccontextmanager
    async def live_tools(self):
        """One run's read-only live tools (assistant_tools.ToolServer): the
        host socket the runner gives the technical analyst, the planner, the
        plan critic and the reviewer."""
        async with ToolServer.for_run(self, read_only=True) as srv:
            yield str(srv.path)

    async def steered_run(
        self, issue: IssueContext, job: Job, phase: Phase, phase_name: str,
        workdir: str, start, multi: bool = False,
    ) -> AgentResult:
        """Run a phase's agent call with mid-run steering.

        `start(handle, on_step, agent_home)` awaits the phase's normal runner
        call. While a run is live it is registered in `self._running` under the
        JOB id (an issue fans out to one run per repo, all interruptible), so a
        user comment interrupts it (error == "steered"); the queued comment(s)
        are then fed into the SAME session via `runner.steer`, whose `<reply>`
        block goes into the job's conversation — and, for tracker comments,
        is posted as a Jira comment (repo-tagged when fanned out) — as soon
        as it streams (`_ReplySink`; once), and is stripped from the streamed
        step and from the result text. Every run gets a fresh RunHandle whose
        conversation sink records its stream. Loops until a run completes un-steered
        (a steering run can itself be steered by a second comment) and drains
        any comment that slipped in between runs before letting the phase
        finish."""
        role = PHASE_ROLES.get(phase_name)
        # The roles in a fresh session get agent homes of their own: the test
        # writer's transcript holds its held-back tests (the implementer's
        # container never mounts it), and nothing the implementer writes into
        # its Claude config (settings, hooks, CLAUDE.md) reaches the reviewer,
        # the plan critic, the refute check or the screenshotter.
        agent_home = self.agent_home(job.id, suffix=ROLE_HOMES.get(role, ""))
        on_step = self._step_cb(issue.id, job, phase_name)
        if job.id in self._stopped:
            return AgentResult(ok=False, error=self._stopped[job.id])
        if role:
            try:
                harness = await self.sandbox.apply_harness(workdir, role)
                job.context_manifest = {**job.context_manifest, "role": role, "harness": harness}
            except Exception:
                log.exception("harness for %s (%s) not applied", job.id, role)
        # The per-job token ceiling is a project's; the installation's own
        # runs (the Slack role, in the instance's scope) have none.
        ceiling = 0 if project_scope.scoped() == INSTANCE else self.policy.limits.max_tokens_per_job
        u = job.usage_total
        if (ceiling and u.input_tokens + u.output_tokens + u.cache_creation_tokens >= ceiling
                and resolve_tier(issue, self.profile.tracker) is not TIER_HOTFIX):
            return AgentResult(ok=False, error=f"token ceiling per job reached ({ceiling})")

        async def attempt(fn, run_phase: str = phase_name, origin: str | None = None):
            """One run → (its result, for a recorded steering run — `origin`:
            where its <reply> goes — the _ReplySink that delivers the reply
            as it streams, else None)."""
            handle = RunHandle()
            sink = self._message_sink(job, run_phase, role, handle.run_id)
            steps = (_ReplySink(sink, lambda reply: self._steer_reply(
                issue, job, multi, origin, handle.run_id, reply)) if sink and origin else None)
            handle.on_message = steps or sink
            self._running[job.id] = handle
            try:
                result = await fn(handle)
            finally:
                self._running.pop(job.id, None)
            result.run_id = handle.run_id
            return result, steps

        # The test writer is never steered: a resume would run its session
        # under the implementer's prompt, and its reply could reach the issue
        # the implementer reads. Nor is the screenshotter (a resume would run
        # without its shots dir and cache), nor the reviewer / plan critic (a
        # resume runs under the planner's prompt and loses the verdict). A
        # comment meanwhile takes the locked path.
        if role not in ("tester", "screenshotter", "reviewer"):
            self._steerable.add(job.id)
        try:
            result = await self._steer_loop(
                issue, job, phase, phase_name, workdir, start, multi,
                attempt, on_step, agent_home,
            )
        finally:
            # No await between the loop's final `_steer` check and this
            # discard: a comment is either drained by the loop or finds the
            # job no longer steerable and takes the locked path.
            self._steerable.discard(job.id)
            # Comments a run that failed (stuck, a timeout) left queued: dropped.
            dropped = self._steer.pop(job.id, None)
        if dropped:
            await self.record_message(job, "system", "status",
                                      "Not answered: the run failed before the message reached it")
        return result

    async def _steer_loop(
        self, issue, job, phase, phase_name, workdir, start, multi, attempt, on_step, agent_home,
    ) -> AgentResult:
        result, _ = await attempt(lambda h: start(h, on_step, agent_home))
        self._capture_session(job, result)
        await self._account(job, phase_name, result)
        # A run that failed for another reason (stuck, a timeout) is not
        # resumed with a comment queued at the same instant: the failure
        # stands, never replaced by the steering run's result.
        while (not result.ok and result.error == "steered") or (result.ok and self._steer.get(job.id)):
            if job.id in self._stopped:
                self._steer.pop(job.id, None)
                return AgentResult(ok=False, error=self._stopped[job.id])
            # One steering run per origin: the answer to platform messages
            # (dashboard / CLI) stays in the conversation, the one to tracker
            # comments is posted on the issue.
            queued = self._steer.pop(job.id, [])
            origin = queued[0][1] if queued else "jira"
            comments = [body for body, o in queued if o == origin]
            if later := [q for q in queued if q[1] != origin]:
                self._steer[job.id] = later
            result, steps = await attempt(
                lambda h, comments=comments, origin=origin: self.runner.steer(
                    issue, phase, comments, workdir, job.agent_session_id,
                    agent_home=agent_home, on_step=on_step, handle=h, origin=origin,
                ), "steer", origin,
            )
            self._capture_session(job, result)
            await self._account(job, "steer", result)
            if not result.ok:
                continue
            reply, rest = split_reply(result.text)
            if reply:
                result.text = rest
                if not (steps and steps.replied):     # not delivered while streaming
                    await self._steer_reply(issue, job, multi, origin, result.run_id, reply)
        return result

    async def _steer_reply(self, issue: IssueContext, job: Job, multi: bool, origin: str,
                           run_id: str | None, reply: str) -> None:
        """A steering run's <reply>: into the job's conversation and, for
        tracker comments, onto the issue (repo-tagged when fanned out)."""
        await self.record_message(job, "agent", "reply", reply, run_id=run_id,
                                  data={"phase": "steer", "origin": origin})
        if origin == "jira":
            await self.comment(issue.id, f"{repo_tag(job, multi)}{reply}")

    def steerable(self, job_id: str) -> bool:
        """Whether a message to the job steers a live run right now (the job
        is inside a steerable phase)."""
        return job_id in self._steerable

    def _steerable_jobs(self, issue_id: str) -> list[str]:
        return [j for j in self._steerable if j == issue_id or j.startswith(f"{issue_id}:")]

    async def _steer_interrupt(self, event: TriggerEvent) -> bool:
        """A user comment landed while the issue's job(s) are inside a
        steerable phase: queue it for EVERY such sub-job and kill the runs
        that are live — each phase resumes its own session with the comment
        (see steered_run). Never touches the per-issue lock. Returns False
        when the phases ended meanwhile; the caller then takes the normal
        locked path."""
        jobs = await self.store.get_for_issue(event.issue_id)
        if await self._seen_comment(jobs, event):
            log.info("duplicate mid-run comment on %s — ignoring", event.issue_id)
            return True
        targets = self._steerable_jobs(event.issue_id)  # re-read after the awaits
        if not targets:
            return False
        body, _ = self.mask(event.comment_body, jobs[0].issue_identifier, "steering message")
        for jid in targets:
            self._steer.setdefault(jid, []).append((body, event.origin))
        # Queued first (no await since the target check): a phase ending
        # meanwhile still drains it.
        await self._human_message(jobs, event, "steer", body)
        # "After this step" leaves the runs alone: the queue is drained when
        # each finishes (_steer_loop).
        for jid in [] if event.after_step else targets:
            handle = self._running.get(jid)
            if handle is not None:
                await handle.interrupt()
        bus.publish({"type": "steer", "issue": event.issue_id})
        return True
