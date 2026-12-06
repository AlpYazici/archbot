"""The approval gate's SLA and the merge reminders: the periodic sweeps that remind who
was asked, expire a plan nobody approved, and name the PRs waiting for a merge.
"""

from __future__ import annotations

import logging
from datetime import timedelta

from .. import project_scope
from ..github import repo_slug
from ..models import Job, Phase, has_tracker_issue, utcnow
from .tracker_io import TrackerPart, ask_whom

log = logging.getLogger(__name__)


def _pr_lines(jobs: list[Job]) -> str:
    """One Slack line per job's PR."""
    return "\n".join(f"• {j.issue_identifier} — {j.title}: {j.pr_url}" for j in jobs)


def _working_days(start, end) -> int:
    """Whole Mon–Fri days elapsed between two instants."""
    days, d = 0, start
    while d + timedelta(days=1) <= end:
        d += timedelta(days=1)
        if d.weekday() < 5:
            days += 1
    return days


class RemindersPart(TrackerPart):
    """The gate sweep and the merge reminders."""

    async def sweep_gates(self, now=None) -> dict[str, int]:
        """Approval-gate SLA, run periodically (`archbot sweep`): after
        `gate_remind_days` working days one reminder; after `gate_expire_days`
        the job is released (phase error, worktree kept) and the sub-task is
        moved back with the profile's `stop` transition when configured —
        each job by its own project's profile."""
        now = now or utcnow()
        stats = {"reminded": 0, "expired": 0}
        for job in await self.store.list_all(phase=Phase.AWAITING_APPROVAL):
            if job.id.startswith("pr:"):
                continue
            with project_scope.scope(job.project or None):
                done = await self._sweep_gate(job, now)
            if done:
                stats[done] += 1
        return stats

    async def remind_merges(self) -> int:
        """The bot's open PRs that are approved but not merged, one Slack
        message per project in its channel tagging its `[slack]
        merge_reminders`, and — `merge_reminders_dm` — one direct message
        to each person who asked for such work; with `merge_reminders_authors`
        the people's own approved PRs, a direct message to each author
        (`archbot remind` / the nightly sweep; none without any). Returns
        the PRs reminded of."""
        jobs = [j for j in await self.store.list_all()
                if j.pr_url and has_tracker_issue(j.id) and j.phase == Phase.DONE]
        states = (await self.github.pr_states([j.pr_url for j in jobs]))[0] if jobs else {}
        waiting: dict[str, list[Job]] = {}
        for j in jobs:
            st = states.get(j.pr_url) or {}
            if st.get("state") == "open" and not st.get("draft") and st.get("review") == "approved":
                waiting.setdefault(j.project, []).append(j)
        reminded: set[str] = set()
        for key in self.projects:
            with project_scope.scope(key):
                if self.slack.enabled() and self.profile.slack.merge_reminders_authors:
                    try:
                        reminded |= await self._remind_authors()
                    except Exception:
                        log.exception("author merge reminders of %s failed", key)
        for key, prs in waiting.items():
            with project_scope.scope(key or None):
                cfg = self.profile.slack
                if not self.slack.enabled():
                    continue
                if cfg.merge_reminders and cfg.channel:
                    tags = " ".join(f"<@{u}>" for u in cfg.merge_reminders)
                    head = self.profile.messages.merge_reminder_channel.format(tags=tags)
                    await self.slack.client.post(cfg.channel, f"{head}\n{_pr_lines(prs)}")
                    reminded |= {j.pr_url for j in prs}
                if cfg.merge_reminders_dm:
                    reminded |= await self._remind_askers(prs)
        if reminded:
            # Seen in the factory history like the other nightly steps.
            await self.record(self.events.record_event(
                "archbot", "archbot.merge_reminders", origin="agent",
                payload={"count": len(reminded), "prs": sorted(reminded)}))
        return len(reminded)

    async def _remind_authors(self) -> set[str]:
        """The people's own PRs in the project's repositories that are open,
        ready and approved with no change request standing: one direct
        message per author whom `[pr] github_users` (their GitHub login) and
        `[slack] people` map to Slack. The bot's own PRs (its branch prefix)
        are not theirs. The PR urls reminded of."""
        slack, pr = self.profile.slack, self.profile.pr
        account = {login.lower(): acc for acc, login in pr.github_users.items()}
        slugs = [s for r in self.project_repos() if (s := repo_slug(r.remote))]
        by_user: dict[str, list[dict]] = {}
        for p in await self.github.approved_prs(slugs):
            if p["head"].startswith(self.settings.branch_prefix):
                continue
            if user := slack.people.get(account.get(p["author"].lower(), "")):
                by_user.setdefault(user, []).append(p)
        reminded: set[str] = set()
        for user, own in by_user.items():
            lines = "\n".join(f"• {p['title']}: {p['url']}" for p in own)
            try:
                await self.slack.client.post(user, f"{self.profile.messages.author_merge_reminder}\n{lines}")
            except Exception as exc:  # noqa: BLE001 — one person's message never stops the others
                log.warning("author merge reminder to %s failed: %s", user, exc)
                continue
            reminded |= {p["url"] for p in own}
        return reminded

    async def _remind_askers(self, prs: list[Job]) -> set[str]:
        """One direct message per person who asked for some of `prs` (the
        one asked to approve its plan) whom `[slack] people` maps; the PR
        urls reminded of."""
        cfg = self.profile.slack
        by_user: dict[str, list[Job]] = {}
        for j in prs:
            try:
                async with self.tracker_factory() as tr:
                    issue = await tr.get_issue(j.issue_id)
                person = ask_whom(issue, await self.parent_context(issue))
            except Exception as exc:  # noqa: BLE001 — one issue never stops the others
                log.warning("merge reminder: %s not read: %s", j.issue_identifier, exc)
                continue
            if user := person and cfg.people.get(person.account_id):
                by_user.setdefault(user, []).append(j)
        reminded: set[str] = set()
        for user, own in by_user.items():
            try:
                await self.slack.client.post(user, f"{self.profile.messages.merge_reminder}\n{_pr_lines(own)}")
            except Exception as exc:  # noqa: BLE001 — one person's message never stops the others
                log.warning("merge reminder to %s failed: %s", user, exc)
                continue
            reminded |= {j.pr_url for j in own}
        return reminded

    async def _sweep_gate(self, job: Job, now) -> str | None:
        """One job at the gate: "expired", "reminded" or None (nothing due)."""
        t = self.profile.tracker
        if job.gate_since is None:
            job.gate_since = job.updated_at
            await self.store.save(job)
        days = _working_days(job.gate_since, now)
        if days >= t.gate_expire_days:
            job.phase, job.error = Phase.ERROR, "approval expired"
            await self.store.save(job)
            note = self.profile.messages.gate_expired.format(days=days)
            await self.comment(job.issue_id, f"⌛ {note}")
            if t.transitions.get("stop"):
                async with self.tracker_factory() as tr:
                    issue = await tr.get_issue(job.issue_id)
                await self._transition(issue, t.transitions["stop"])
            await self._outcome(job, None, "failed", reason="approval expired")
            return "expired"
        if days >= t.gate_remind_days and not job.gate_reminded:
            job.gate_reminded = True
            await self.store.save(job)
            note = self.profile.messages.gate_reminder.format(days=days, expire=t.gate_expire_days)
            await self.comment(job.issue_id, f"⏰ {note}")
            return "reminded"
        return None
