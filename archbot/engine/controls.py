"""The dashboard and CLI controls: stop a job, speak to it, announce an action, ask it a
question, change the limits.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from contextlib import nullcontext

from .. import git_ops, limits, project_scope
from ..agent_execution import session_exists
from ..agent_process import RunHandle
from ..agent_stream import AnswerSink
from ..config import RepoConfig
from ..event_bus import bus
from ..models import AgentResult, IssueContext, Job, TriggerEvent, TriggerKind, utcnow
from .roles import PHASE_ROLES
from .serving import ServingPart

log = logging.getLogger(__name__)


class AskRefused(Exception):
    """An ask cannot run now: the job's session cannot be resumed, or the
    brakes are on. The message says why."""


class ControlsPart(ServingPart):
    """Job controls of the dashboard and the CLI."""

    async def ui_stop(self, job_id: str, actor: str) -> str:
        """Stop a job from the dashboard: kill its live run (the phase then
        fails with "stopped from the dashboard"), or release it at the gate."""
        job = await self.store.get(job_id)
        if job is None:
            return "unknown job"
        with project_scope.scope(job.project or None):
            return await self._stop_job(job, actor)

    def ui_message_event(
        self, job: Job, message: str, approve: bool = False, origin: str = "dashboard",
        after_step: bool = False,
    ) -> TriggerEvent:
        """The dashboard (or the CLI, `origin`) speaks like a tracker comment:
        steering while a run is live, re-plan / answer at the gate, revision
        after the PR — or an approval. The caller queues it; this keeps one
        code path. The message and the agent's answer stay in the job's
        conversation, only decisions reach the issue."""
        with project_scope.scope(job.project or None):
            body = self.profile.tracker.approval_words[0] if approve else message
        # Explicit intent: a message is feedback even when it reads like an
        # approval ("don't implement yet") — only the Approve button approves.
        return TriggerEvent(kind=TriggerKind.COMMENT_MENTION, issue_id=job.issue_id,
                            comment_id=f"ui-{uuid.uuid4().hex[:12]}", comment_body=body,
                            mentioned=not approve, approval=approve, origin=origin,
                            after_step=after_step, created_at=utcnow())

    async def ui_announce(self, job: Job, actor: str, approve: bool) -> None:
        """Record a dashboard action in the event store. An approval is a
        decision and is left on the issue too (the bot's own comments never
        re-trigger it); a message reaches the issue only where it decides
        something (`_decision_note`)."""
        if approve:
            with project_scope.scope(job.project or None):
                line = self.profile.messages.dashboard_approval.format(actor=actor)
                await self.comment(job.issue_id, f"✅ {line}")
        await self.record(self.events.record_event(
            "archbot", "archbot.ui_approve" if approve else "archbot.ui_message", origin="human",
            issue=job.issue_identifier, job_id=job.id, payload={"actor": actor},
        ))

    async def ui_ask(self, job: Job, origin: str, question: str) -> tuple[int | None, asyncio.Task]:
        """Ask mode (dashboard / CLI): a question to a job that is not
        running. Its build session resumes read-only in its worktree — no
        phase change, nothing on the issue; the question and the answer are
        conversation messages (`ask` / `answer`). Honors the global brakes
        but takes no work slot (no job, no PR); runs in the background under
        the issue's lock, so it never shares the session with another run.
        Returns the question's message id (None when it was not recorded) —
        the answer carries it as `data.ask` — and the background task.
        Raises AskRefused when it cannot run."""
        with project_scope.scope(job.project or None):   # the task below inherits it
            return await self._ui_ask(job, origin, question)

    async def _ui_ask(self, job: Job, origin: str, question: str) -> tuple[int | None, asyncio.Task]:
        repo, home = self._ask_target(job)
        braked = await self.brakes()
        if braked:
            raise AskRefused(braked)
        question, _ = self.mask(question, job.issue_identifier, "question")
        await self.record(self.events.record_event(
            "archbot", "archbot.ui_ask", origin="human", issue=job.issue_identifier, job_id=job.id,
            payload={"actor": origin},
        ))
        asked = await self.record_message(job, "human", "ask", question, data={"origin": origin})
        ask_id = asked["id"] if asked else None
        return ask_id, self.spawn(self._ask(job, question, repo, home, ask_id))

    def _ask_target(self, job: Job) -> tuple[RepoConfig, str | None]:
        """(repo, agent home) for resuming the job's build session in an
        ask; AskRefused when that session cannot be resumed or there is no
        branch to read. On the host: the host's own agent state (a missing
        transcript fails the run instead)."""
        if not job.agent_session_id:
            raise AskRefused("the job has no agent session to resume")
        repo = self.registry.get(job.repo_key) if job.repo_key else None
        if repo is None or not job.branch:
            raise AskRefused("the job has no branch to read")
        if not self.settings.run_agent_in_container:
            return repo, None
        home = self.agent_home(job.id, create=False)
        if home is None or not session_exists(home, job.agent_session_id, self.settings.runtime):
            raise AskRefused("the job's agent session files are gone")
        return repo, home

    async def _ask(
        self, job: Job, question: str, repo: RepoConfig, agent_home: str | None,
        ask_id: int | None,
    ) -> None:
        handle = RunHandle()
        # The final text only as the answer below, not once more as a step.
        handle.on_message = steps = AnswerSink(
            self._message_sink(job, "ask", PHASE_ROLES["ask"], handle.run_id))
        try:
            async with self._lock(job.issue_id):
                job = await self.store.get(job.id) or job   # it may have moved on meanwhile
                issue = IssueContext(id=job.issue_id, identifier=job.issue_identifier, title=job.title)
                # A finished job's worktree was removed after its PR: a
                # DETACHED checkout of the pushed branch's remote tip at the
                # same path (the session's project dir) — no local branch,
                # nothing to commit or push — removed again afterwards.
                kept = self.sandbox.worktree(repo, job.branch)
                tree = (nullcontext(kept) if kept else
                        self._worktree(repo, job.branch, existing=True, detached=True))
                async with tree as workdir:
                    result = await self.runner.ask(issue, question, workdir, job.agent_session_id,
                                                   agent_home=agent_home, handle=handle)
                result.run_id = handle.run_id
                await self._account(job, "ask", result)
                await self.store.save(job)
        except git_ops.GitError as exc:   # the rebuild: the branch is not on the remote
            log.warning("ask on %s: worktree not rebuilt: %s", job.id, exc)
            result = AgentResult(
                ok=False, run_id=handle.run_id,
                error=f"the job's worktree is gone and branch {job.branch} could not be "
                      f"checked out from the remote (was it pushed?): {exc}")
        except Exception as exc:
            log.exception("ask on %s failed", job.id)
            result = AgentResult(ok=False, error=str(exc), run_id=handle.run_id)
        await steps.finish(result.text if result.ok else None)
        if result.ok:
            await self.record_message(job, "agent", "answer", result.text, run_id=result.run_id,
                                      data={"phase": "ask", "agent": PHASE_ROLES["ask"],
                                            "ask": ask_id})
        else:
            await self.record_message(job, "system", "status", f"No answer: {result.error}",
                                      run_id=result.run_id, data={"phase": "ask", "ask": ask_id})
        bus.publish({"type": "jobs", "issue": job.issue_id})

    async def set_limits(self, glob: dict, repos: dict, actor: str) -> dict:
        """Apply runtime overrides (None clears one) and re-check the queues.
        Raises ValueError on an unknown cap or repository."""
        errors = limits.validate(glob, repos, self._repo_keys())
        if errors:
            raise ValueError("; ".join(errors))
        for key, value in glob.items():
            await limits.set_override(self.store, limits.GLOBAL, key, value)
        for repo, values in repos.items():
            for key, value in values.items():
                await limits.set_override(self.store, repo, key, value)
        await self.record(self.events.record_event(
            "archbot", "archbot.limits", origin="human",
            payload={"actor": actor, "global": glob, "repos": repos},
        ))
        bus.publish({"type": "limits"})
        self.kick()
        return await self.limits_view()
