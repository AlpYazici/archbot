"""What the engine writes down: factory events, runs and their usage, outcomes, and the
job's conversation (messages, agent steps). Best-effort: a failed write never breaks a
job.
"""

from __future__ import annotations

import itertools
import logging

from .. import redact
from ..event_bus import bus
from ..models import AgentResult, IssueContext, Job, JobUsage, TriggerEvent
from .core import EngineCore
from .findings import nonempty_lines
from .tiers import resolve_tier, tier_name

log = logging.getLogger(__name__)


class RecordsPart(EngineCore):
    """Events, runs, usage, outcomes and the conversation."""

    @staticmethod
    def _capture_session(job: Job, result) -> None:
        """Record the agent session id from the first run so later phases resume it."""
        if result.session_id and job.agent_session_id != result.session_id:
            job.agent_session_id = result.session_id

    @staticmethod
    def _record_usage(job: Job, phase_name: str, result: AgentResult) -> None:
        """Fold ONE runner call's usage into the job's running total and its
        per-phase breakdown. The single accumulation point for every phase
        (planning/implementing/fix/review/revise/reply/steer) — call sites never
        touch the counters themselves. Runs that reported nothing (steered,
        timed out) are skipped. Informational only: nothing is ever gated on it."""
        if result.usage is None:
            return
        job.usage_total.add(result.usage)
        job.usage_by_phase.setdefault(phase_name, JobUsage()).add(result.usage)

    def _step_cb(self, issue_id: str, job: Job, phase: str):
        """Callback fed to the runner: append each agent step to the job and push
        it live over SSE so the dashboard shows the agent's progress in real time.
        The process's credentials are scrubbed from the step text, as from
        every stored agent output (`redact.scrub_env`)."""
        def cb(step: dict) -> None:
            entry = {**step, "phase": phase}
            if isinstance(entry.get("text"), str):
                entry["text"] = redact.scrub_env(entry["text"])
            job.steps.append(entry)
            if len(job.steps) > 500:  # bound growth
                del job.steps[: len(job.steps) - 500]
            bus.publish({"type": "step", "issue": issue_id, "job": job.id, "step": entry})
        return cb

    def _message_sink(self, job: Job, phase_name: str, role: str | None, run_id: str):
        """The conversation sink of one agent run (`RunHandle.on_message`):
        each message its stream yields goes into the job's conversation with
        the run's id, its order, and the phase / agent role — the
        intelligence loops' runs too, so their job pages show what they did."""
        seq = itertools.count()

        async def sink(msg: dict) -> None:
            await self.record_message(job, msg["role"], msg["kind"], msg["text"], run_id=run_id,
                                      seq=next(seq),
                                      data={**msg["data"], "phase": phase_name, "agent": role})
        return sink

    async def record_message(
        self, job: Job, role: str, kind: str, text: str, *, run_id: str | None = None,
        seq: int | None = None, data: dict | None = None,
    ) -> dict | None:
        """One message into the job's conversation and live to the dashboard
        (SSE `message` with the stored row, also returned). The process's
        credentials never get stored, whatever an agent printed
        (`redact.scrub_env`). Best-effort, like every recording: None when
        it failed."""
        try:
            row = await self.events.record_message(
                job.id, role, kind, redact.scrub_env(text), run_id=run_id, seq=seq,
                data=redact.scrub_json(data) if data else None,
            )
        except Exception:
            log.exception("conversation message not recorded")
            return None
        bus.publish({"type": "message", "issue": job.issue_id, "job": job.id, "message": row})
        return row

    async def _human_message(self, jobs: list[Job], event: TriggerEvent, kind: str, body: str) -> None:
        """An accepted tracker comment or platform message (the masked body
        the agent gets) in the conversation of each of the issue's jobs."""
        data = {"origin": event.origin, "comment_id": event.comment_id}
        if event.approval:
            data["approval"] = True
        for job in jobs:
            await self.record_message(job, "human", kind, body, data=data)

    async def record(self, coro) -> bool | None:
        """The write's result (`record_event`: False for an already recorded
        delivery id), None when the write failed."""
        try:
            result = await coro
        except Exception:
            log.exception("event store write failed")
            return None
        bus.publish({"type": "factory"})  # dashboard Factory tab refetches
        return result

    async def _account(self, job: Job, phase_name: str, result: AgentResult) -> None:
        """Fold a runner call into the job's usage AND append a `runs` row
        (with the context manifest the job was given, see work package). Its
        texts never carry the process's credentials (`redact.scrub_env`)."""
        self._record_usage(job, phase_name, result)
        await self.record_run(result, phase_name, job=job, context=job.context_manifest or None)

    async def record_run(self, result: AgentResult, phase_name: str, *, job: Job | None = None,
                         context: dict | None = None) -> None:
        """The `runs` row of one runner call — of a job, or of none (the
        Assistant) — with its texts scrubbed of the process's credentials."""
        def scrub(text: str | None) -> str | None:
            return redact.scrub_env(text) if text else text

        await self.record(self.events.record_run(
            phase=phase_name, ok=result.ok, job_id=job.id if job else None,
            issue=job.issue_identifier if job else None, repo=job.repo_key if job else None,
            session_id=result.session_id, error=scrub(result.error), usage=result.usage,
            context=redact.scrub_json(context) if context else None,
            system_prompt=scrub(result.system_prompt), prompt=scrub(result.prompt),
            tools=result.tools, output=scrub(result.text), account=result.account,
            model=result.model, run_id=result.run_id,
            # A result that never reached the CLI carries none: the active one.
            harness_rev=result.harness_rev or self.projects.current().active().rev,
        ))

    async def _outcome(self, job: Job, issue: IssueContext | None, outcome: str, **extra) -> None:
        tier = resolve_tier(issue, self.profile.tracker) if issue else None
        fields = {
            "issue": job.issue_identifier, "repo": job.repo_key, "outcome": outcome,
            "pr_url": job.pr_url, "verify_attempts": job.verify_attempts,
            "review_verdict": job.review_verdict, "findings": job.review_found,
            "refuted": len(job.review_refuted), "fixed": job.review_fixed,
            "unresolved": len(nonempty_lines(job.review_findings)),
            "tier": tier_name(tier) if tier else None,
        }
        fields.update(extra)
        await self.record(self.events.record_outcome(job.id, **fields))
