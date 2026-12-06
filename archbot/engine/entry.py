"""The tracker entry point: an event handled to the end under its issue's lock,
dispatched by its trigger, the bot taken off a sub-task, and the queue drained when
capacity returns.
"""

from __future__ import annotations

import logging

from .. import project_scope
from ..event_bus import bus
from ..jira_client import JiraError
from ..models import ACTIVE_PHASES, TERMINAL_PHASES, Job, Phase, TriggerEvent, TriggerKind
from .approvals import bare_approval
from .comments import CommentsPart
from .phases import STOPPED

log = logging.getLogger(__name__)


# A person taking the sub-task back, and the reason its stopped jobs give.
_WITHDRAWN = {
    TriggerKind.UNASSIGNED: ("because the sub-task was unassigned from the bot", "stopped_unassigned"),
    TriggerKind.CLOSED: ("because the sub-task was closed in the tracker", "stopped_closed"),
}


class EntryPart(CommentsPart):
    """Tracker events, dispatch and the queue drain."""

    async def handle(self, event: TriggerEvent, project: str | None = None) -> None:
        """A tracker event (or a dashboard message, a dequeued start), in its
        issue's project: `project` when the caller knows it (`archbot
        local-run`), else that of the issue's jobs, else the one listing its
        key. An issue of no project is recorded (`tracker.unrouted`) and
        ignored."""
        jobs = await self.store.get_for_issue(event.issue_id)
        project = (project or next((j.project for j in jobs if j.project), None)
                   or self.projects.for_issue(event.issue_key))
        if project is None:
            log.info("%s is in no project's [tracker] project_keys — ignored",
                     event.issue_key or event.issue_id)
            await self.record(self.events.record_event(
                "tracker", "tracker.unrouted", origin="human", issue=event.issue_key or event.issue_id,
                delivery_id=event.delivery_id, payload={"kind": event.kind.value}))
            if event.delivery_id:
                await self.events.mark_delivery_handled(event.delivery_id)
            return
        with project_scope.scope(project):
            await self._handle(event)

    async def _handle(self, event: TriggerEvent) -> None:
        """A delivery is handled once it was dispatched to the end (`deliveries`):
        a re-delivery of it — or of one still in flight here — is skipped; one
        a restart cut short, or a transient tracker error stopped, comes back
        with the poller's next read (its cursor waits for it) and is handled
        then."""
        delivery = event.delivery_id if event.kind != TriggerKind.DEQUEUED else None
        if event.kind != TriggerKind.DEQUEUED:  # internal; recorded by the drain
            await self.record(self.events.record_event(
                "tracker", f"tracker.{event.kind.value}", origin="human", issue=event.issue_id,
                delivery_id=event.delivery_id,
                payload={"comment_id": event.comment_id, "mentioned": event.mentioned,
                         "origin": event.origin},
            ))
            if delivery and (delivery in self._inflight or await self.events.delivery_handled(delivery)):
                log.info("duplicate delivery %s — ignoring", delivery)
                return
        if delivery:
            self._inflight.add(delivery)
        done = True
        try:
            done = await self._process(event)
        finally:
            if delivery:
                self._inflight.discard(delivery)
                if done:
                    await self.events.mark_delivery_handled(delivery)

    async def _process(self, event: TriggerEvent) -> bool:
        """`_handle`'s work; False when a transient tracker error stopped it
        (the delivery is then not marked handled)."""
        done = True
        if event.kind in _WITHDRAWN:
            # Not behind the issue's lock: a running flow holds it.
            await self._withdrawn(event.issue_id, *_WITHDRAWN[event.kind])
            return done
        # Mid-run steering: a comment while this issue's agent run is LIVE must
        # not queue behind the phase lock (it would only be seen after the phase
        # ends). Interrupt the run instead; the phase's steer loop picks the
        # comment up and resumes the same session. Anything without a live run
        # (e.g. AWAITING_APPROVAL) takes the normal locked path below.
        if event.kind == TriggerKind.COMMENT_MENTION:
            # An approval for a job parked at the gate is never steering for
            # a sibling that happens to be running: it takes the locked path
            # (and waits for the sibling's phase to end).
            awaiting = any(
                j.phase == Phase.AWAITING_APPROVAL
                for j in await self.store.get_for_issue(event.issue_id)
            )
            if self._steerable_jobs(event.issue_id) and not (awaiting and self._approves(event)):
                # A bare 👍 is only ever an approval; nothing here is awaiting
                # one, so don't kill a live run over it.
                if bare_approval(event.comment_body or ""):
                    log.info(
                        "bare approval emoji during a live run on %s — ignored",
                        event.issue_id,
                    )
                    return done
                if await self._steer_interrupt(event):
                    return done
                event = event.model_copy(update={"deduped": True})
        self._lock_users[event.issue_id] = self._lock_users.get(event.issue_id, 0) + 1
        try:
            async with self._lock(event.issue_id):
                try:
                    await self._dispatch(event)
                except JiraError as exc:
                    if not exc.transient:
                        log.exception("handling %s failed", event.issue_id)
                        await self._fail(event.issue_id, "internal_error", error=exc)
                    else:
                        # Jira briefly down: the work is not wrong — every job
                        # keeps its phase; recorded, not reported as a failure,
                        # and the delivery comes back (not marked handled).
                        done = False
                        log.warning("tracker unavailable while handling %s: %s", event.issue_id, exc)
                        await self.record(self.events.record_event(
                            "archbot", "archbot.tracker_unavailable", origin="agent",
                            issue=event.issue_id, payload={"error": str(exc)[:300],
                                                           "kind": event.kind.value}))
                except Exception as exc:
                    log.exception("handling %s failed", event.issue_id)
                    await self._fail(event.issue_id, "internal_error", error=exc)
                finally:
                    # A stop aborts the flow it landed in; the issue's next
                    # event starts clean.
                    self._stopped = {j: why for j, why in self._stopped.items()
                                     if j != event.issue_id and not j.startswith(f"{event.issue_id}:")}
        finally:
            self._lock_users[event.issue_id] -= 1
            if not self._lock_users[event.issue_id]:
                del self._lock_users[event.issue_id]
        # Push a state-change event so the dashboard refetches (SSE, no polling).
        bus.publish({"type": "jobs", "issue": event.issue_id})
        # Evict per-issue state once ALL of the issue's jobs reached a terminal
        # state so the dicts do not grow without bound over the process
        # lifetime.
        jobs = await self.store.get_for_issue(event.issue_id)
        # Never while another event waits on the lock: it would run beside
        # the next one, which gets a new lock.
        if (not jobs or all(j.phase in TERMINAL_PHASES for j in jobs)) \
                and not self._lock_users.get(event.issue_id):
            self._locks.pop(event.issue_id, None)
            self._recent_comment.pop(event.issue_id, None)
            for jid in [
                k for k in self._steer
                if k == event.issue_id or k.startswith(f"{event.issue_id}:")
            ]:
                self._steer.pop(jid, None)
        # A job that finished or failed released its reservation.
        await self.drain()
        return done

    async def _stop_job(self, job: Job, actor: str, why: str | None = None,
                        comment: bool = True) -> str:
        """`why`: the stop's reason on the job (English, the code's); the
        comment on the issue is the profile's `stopped_dashboard`."""
        note = self.profile.messages.stopped_dashboard.format(actor=actor)
        why = f"{STOPPED}{why or f'from the dashboard by {actor}'}"
        job_id = job.id
        handle = self._running.get(job_id)
        await self.record(self.events.record_event(
            "archbot", "archbot.ui_stop", origin="human", issue=job.issue_identifier,
            job_id=job_id, payload={"actor": actor},
        ))
        # A live run, or the issue's flow running a step without one (verify,
        # the gates, finalize): the mark stops its next run and the policy
        # gate refuses the commit.
        lock = self._locks.get(job.issue_id)
        flowing = job.phase in (Phase.PLANNING, Phase.IMPLEMENTING) and lock is not None and lock.locked()
        if job_id in self._steerable or handle is not None or flowing:
            self._stopped[job_id] = why
            if handle is not None:
                await handle.interrupt()
            if comment:
                await self.comment(job.issue_id, f"⏹️ {note}")
            return "stopping"
        if job.phase in (Phase.AWAITING_APPROVAL, Phase.PLANNING, Phase.QUEUED):
            queued = job.phase == Phase.QUEUED
            job.phase, job.error = Phase.ERROR, why
            await self.store.save(job)
            if comment:
                await self.comment(job.issue_id, f"⏹️ {note}")
            bus.publish({"type": "jobs", "issue": job.issue_id})
            if queued:
                bus.publish({"type": "queue"})
            else:
                await self.drain()  # its reservation is free
            return "stopped"
        return f"nothing to stop ({job.phase.value})"

    async def _withdrawn(self, issue_id: str, why: str, message: str) -> None:
        """A person took the sub-task back (unassigned the bot, or closed
        it): its unfinished jobs stop like a dashboard stop — a live run
        killed, a plan at the gate or a queued job released — and the ones
        waiting without a PR (a closed analysis gate, a missing component,
        a failure) no longer resume on a comment or an approval; one
        comment says so. Assigning it again starts over. A job with its PR
        open stays as it is."""
        stopped = False
        for job in await self.store.get_for_issue(issue_id):
            if job.phase in ACTIVE_PHASES:
                await self._stop_job(job, "tracker", why, comment=False)
                stopped = True
            elif (job.phase == Phase.ERROR and not job.pr_url
                  and not (job.error or "").startswith(STOPPED)):
                job.error, job.analysis_gate_closed = f"{STOPPED}{why}", False
                await self.store.save(job)
                stopped = True
        if stopped:
            await self.comment(issue_id, f"⏹️ {getattr(self.profile.messages, message)}")

    async def drain(self) -> None:
        """Start queued jobs whose brakes and caps now allow them."""
        if self.submit is None:
            return
        try:
            async with self._admit_lock:
                claimed = await self._claim_queued()
            await self._start_claimed(claimed)
            while self._inline_starts:
                await self.handle(self._inline_starts.pop(0))
        except Exception:
            log.exception("dequeue failed")

    async def _dispatch(self, event: TriggerEvent) -> None:
        async with self.tracker_factory() as tr:
            issue = self.mask_issue(await tr.get_issue(event.issue_id))
            if event.kind == TriggerKind.ASSIGNED and (
                    issue.closed or issue.assignee_id not in (None, await tr.me())):
                # Taken back or closed since (a withdrawal handled before
                # this assignment created its jobs would miss them).
                log.info("%s is no longer assigned to the bot, or closed — not starting",
                         issue.identifier)
                return
        if event.comment_body:
            event.comment_body, _ = self.mask(event.comment_body, issue.identifier, "comment")
        jobs = await self.store.get_for_issue(event.issue_id)
        self._attach_package(issue, jobs)

        if event.kind == TriggerKind.ASSIGNED:
            await self._do_plan(issue, jobs, auto_approve=self._auto_approve(issue))
        elif event.kind == TriggerKind.DEQUEUED:
            await self._start_dequeued(issue, jobs)
        elif event.kind == TriggerKind.COMMENT_MENTION:
            await self._do_comment(issue, jobs, event)
