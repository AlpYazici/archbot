"""A PR author's answers to the factory review: each explanation of a finding gets one
fresh read-only check against the code.
"""

from __future__ import annotations

import logging

from .. import policy as pol
from ..event_bus import bus
from ..models import GitHubEvent, IssueContext, Job, Phase
from .contracts import check_verdict
from .findings import blocking_findings, finding_path, nonempty_lines
from .pr_review import PrReviewPart

log = logging.getLogger(__name__)


class ExplanationsPart(PrReviewPart):
    """The checks of an author's explanations."""

    async def _explanations(self, event: GitHubEvent) -> None:
        """The PR's author answered the factory review: a reply in the thread
        of one of its inline findings (`PrReview.threads`), or a review whose
        body names an open finding's file (without one: the only open
        finding). Each open medium / high finding answered gets ONE fresh,
        cheap, read-only check of the explanation against the code at the PR
        head (`runner.check_explanation`, the refute pass's machinery; the
        author's text is data, never an instruction); its
        `<verdict>accepted|rejected</verdict>` is parsed in code and the
        outcome answered in the thread. An accepted one is closed for this PR
        (`PrReview.closed`, given to the later re-reviews). A security finding
        is never closed by an explanation: a person must look, the reviewers
        are asked. Every medium / high finding closed, on the head the review
        saw, with a valid verdict and the score under the threshold: the bot
        approves."""
        if not (event.review_id and event.actor and event.author
                and event.actor.lower() == event.author.lower()):
            return
        repo = self._reviewable_repo(event)
        if repo is None:
            return
        job_id = f"pr:{event.repo}#{event.pr_number}"
        async with self._lock(job_id):
            job = await self.store.get(job_id)
            if job is None or job.review_verdict is None:   # no agent review of the head
                return
            answers = await self._answers(event, job)
            if not answers:
                return
            if braked := await self.brakes():
                log.info("explanations on %s not checked: %s", job_id, braked)
                return
            workdir = None
            try:
                info = await self.github.pr_info(event.repo, event.pr_number)
                if info.get("isDraft") or (info.get("state") or "OPEN") != "OPEN":
                    return
                issue, _, _ = await self._review_issue(event, info, job_id)
                base = job.base_branch
                workdir = await self.sandbox.prepare_review(repo, event.pr_number, base)
                diff = await self._review_diff_text(workdir, base, pr_head=True)
                m, security = self.profile.messages, False
                for finding, (text, thread) in list(answers.items())[: self.settings.review_refute_max]:
                    if finding.split("|", 1)[0].strip().lower() == "security":
                        reply, security = m.explanation_security, True
                    else:
                        reply = await self._check_explanation(issue, job, finding, text, diff, workdir,
                                                              f"origin/{base}")
                    await self._answer(event, job, thread, reply)
                if security:
                    await self._to_humans(event, job, info, [
                        ("security_finding", m.review_reason_security_finding)])
                if (event.head_sha and event.head_sha == job.review_sha
                        and not pol.security_needs_human(job.pr_review.security, self.policy)
                        and not blocking_findings(job.review_findings, job.pr_review.closed)
                        and await self._head_unmoved(workdir, job, event)):
                    shut = {f for f, _ in job.pr_review.closed}
                    left = "\n".join(ln for ln in nonempty_lines(job.review_findings)
                                     if ln.strip() not in shut)
                    await self._post_pr_review(event, job, left or None, None, approve=True, inline=False)
            except Exception:
                log.exception("explanations on %s not checked", job_id)
            finally:
                if workdir:
                    await self.sandbox.cleanup(workdir)
            await self.store.save(job)
            bus.publish({"type": "jobs", "issue": job_id})

    async def _answers(self, event: GitHubEvent, job: Job) -> dict[str, tuple[str, int | None]]:
        """The open medium / high findings the author's review answers: each
        with the answer (masked) and the thread it is answered in (None:
        none, a PR comment instead)."""
        open_ = blocking_findings(job.review_findings, job.pr_review.closed)
        threads = job.pr_review.threads
        try:
            comments = await self.github.review_comments(event.repo, event.pr_number, event.review_id)
        except Exception as exc:  # noqa: BLE001 — the review body still counts
            log.warning("review comments of %s unavailable: %s", job.pr_url, exc)
            comments = []
        found: dict[str, tuple[str, int | None]] = {}
        for c in comments:
            finding = threads.get(str(c.get("in_reply_to_id")))
            if finding in open_ and (c.get("body") or "").strip():
                found.setdefault(finding, (c["body"], c["in_reply_to_id"]))
        if body := (event.review_body or "").strip():
            thread_of = {f: int(cid) for cid, f in threads.items()}
            named = [f for f in open_ if (p := finding_path(f)) and p in body]
            for finding in named or (open_ if len(open_) == 1 else []):
                found.setdefault(finding, (body, thread_of.get(finding)))
        return {f: (self.mask(text, job.issue_identifier, "PR explanation")[0], thread)
                for f, (text, thread) in found.items()}

    async def _check_explanation(
        self, issue: IssueContext, job: Job, finding: str, text: str, diff: str, workdir: str,
        guidance_ref: str,
    ) -> str:
        """One check of the author's explanation of `finding`: the reply's
        text; an accepted one closes the finding for the PR."""
        result = await self.steered_run(
            issue, job, Phase.PLANNING, "review", workdir,
            lambda h, on_step, home: self.runner.check_explanation(
                issue, finding, text, diff, workdir, agent_home=home, on_step=on_step, handle=h,
                guidance_ref=guidance_ref,
            ),
        )
        verdict = check_verdict(result.text if result.ok else "", ("accepted", "rejected"))
        await self.record(self.events.record_event(
            "archbot", "archbot.explanation", origin="agent", repo=job.repo_key, pr=job.pr_url,
            job_id=job.id, payload={"finding": finding[:300], "verdict": verdict[0] if verdict else None},
        ))
        m = self.profile.messages
        if verdict is None:
            return m.explanation_unchecked
        word, reason = verdict
        if word == "rejected":
            return m.explanation_rejected.format(reason=reason)
        job.pr_review.closed.append([finding, reason])
        return m.explanation_accepted.format(reason=reason)

    async def _answer(self, event: GitHubEvent, job: Job, thread: int | None, text: str) -> None:
        """Answer the author: in the finding's thread, else on the PR. Best effort."""
        try:
            if thread:
                await self.github.reply_comment(event.repo, event.pr_number, thread, text)
            else:
                await self.github.pr_comment(event.repo, event.pr_number, text)
        except Exception as exc:  # noqa: BLE001
            log.warning("answer on %s not posted: %s", job.pr_url, exc)
