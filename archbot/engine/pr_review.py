"""Factory review of people's PRs: the review queue's worker, the issue a PR names, the
code gate, the reviewer run, the posted review, the approval and its withdrawal.
"""

from __future__ import annotations

import logging
import re

from .. import policy as pol
from .. import project_scope, redact
from ..config import RepoConfig
from ..event_bus import bus
from ..git_ops import run_git
from ..models import GitHubEvent, IssueContext, Job, Phase, PrReview
from .contracts import parse_review, security_score
from .findings import (
    blocking_findings,
    criteria_table,
    findings_table,
    high_findings,
    nonempty_lines,
)
from .queues import QueuesPart
from .review import ReviewPart
from .tiers import resolve_review_effort

log = logging.getLogger(__name__)


# The factory review of a person's PR: the important paths its note names
# (the rest as "…"), and the reasons that ask a reviewer only while nobody
# is requested and no person reviewed it yet (engine._to_humans).
_IMPORTANT_SHOWN = 10
_SOFT_REASONS = {"size", "not_reviewed"}


# A tracker key in a branch name or PR title (e.g. `arch-bot/PROJ-12-x`).
_ISSUE_KEY_RE = re.compile(r"\b[A-Z][A-Z0-9]+-\d+\b")


class PrReviewPart(ReviewPart, QueuesPart):
    """The review of a person's PR."""

    async def _linked_issue(self, *texts: str | None) -> IssueContext | None:
        """The tracker issue a PR names (branch or title, e.g. `KEY-123`) —
        one of the project's own —, read best-effort: its acceptance
        criteria sharpen the review."""
        for text in texts:
            m = _ISSUE_KEY_RE.search(text or "")
            if not m or self.projects.for_issue(m.group(0)) != self.project_key():
                continue
            try:
                async with self.tracker_factory() as tr:
                    return self.mask_issue(await tr.get_issue(m.group(0)))
            except Exception as exc:  # noqa: BLE001 — a missing link only weakens the review
                log.info("linked issue %s not readable: %s", m.group(0), exc)
        return None

    async def _review_pr(self, event: GitHubEvent) -> None:
        """Factory review of a human / tool PR; the project's policy `[review]`
        decides in code (policy.py). A PR whose base `bases` leaves out, or
        whose head is a protected branch (a sync PR), is skipped. Then the
        code gate on the PR's files: more changed lines than `max_lines`
        (counted like `[limits]`) or a path an `important` glob matches hands
        it to the repo's reviewers with one note (`_to_humans`), and no agent
        runs. Otherwise the SAME fresh-session, read-only, three-lens reviewer
        the bot's own jobs get, on a detached checkout of the PR head, with
        the repo's conventions from the PR's BASE and the bot's previous
        findings on the PR (after a push); its high findings get the refute
        pass. The bot APPROVES when the run gave a valid verdict, its
        security score is under `security_threshold` and no finding of
        medium or high severity is open (low ones are listed); otherwise it
        posts a COMMENT review — inline where GitHub accepts the line, with
        a per-criterion verdict table when the linked issue has
        factory-compiled acceptance criteria —, a score at or over the
        threshold (or none) also goes to the reviewers, and the bot's own
        earlier approval still standing is dismissed. A failed reviewer run
        posts no review: it goes to the reviewers. The author's explanations
        of its findings are checked by `_explanations`. The bot never merges.
        Runs from the review queue (`process_reviews`), which owns the caps
        and brakes; a PR closed or turned draft meanwhile is skipped."""
        repo = self._reviewable_repo(event)
        if repo is None:
            return
        job_id = f"pr:{event.repo}#{event.pr_number}"
        async with self._lock(job_id):
            try:
                info = await self.github.pr_info(event.repo, event.pr_number)
            except Exception as exc:  # noqa: BLE001
                log.warning("review skipped: %s", exc)
                return
            if info.get("isDraft") or (info.get("state") or "OPEN") != "OPEN":
                return
            base = info.get("baseRefName") or event.base_ref or repo.base_branch
            if why := self._review_skipped(base, info.get("headRefName") or event.head_ref):
                log.info("review of %s skipped: %s", job_id, why)
                return
            issue, linked, ids = await self._review_issue(event, info, job_id)
            prior = await self.store.get(job_id)
            job = Job(
                id=job_id, issue_id=job_id, issue_identifier=f"{event.repo}#{event.pr_number}",
                project=repo.project,
                title=info.get("title") or "", issue_url=info.get("url"), repo_key=repo.key,
                base_branch=base, branch=info.get("headRefName"), pr_url=info.get("url"),
                phase=Phase.IMPLEMENTING, pr_review=prior.pr_review if prior else PrReview(),
            )
            await self.store.save(job)
            bus.publish({"type": "jobs", "issue": job_id})
            outcome: str | None = "failed"
            workdir = None
            try:
                if reasons := await self._review_gate(event, repo):
                    # No agent run: the last agent review's findings stay the PR's.
                    if prior:
                        job.review_findings, job.review_sha = prior.review_findings, prior.review_sha
                        job.criteria_verdicts = prior.criteria_verdicts
                        job.criteria_verdict = prior.criteria_verdict
                    await self._withdraw_approval(event, job)
                    await self._to_humans(event, job, info, reasons)
                    job.phase, outcome = Phase.DONE, "human_review"
                else:
                    workdir = await self.sandbox.prepare_review(repo, event.pr_number, base)
                    outcome = await self._agent_pr_review(
                        event, job, info, issue, linked, ids, base, workdir,
                        prior.review_findings if prior else None)
            except Exception as exc:
                log.exception("review of %s failed", job_id)
                job.phase, job.error, outcome = Phase.ERROR, f"review failed: {exc}", "failed"
            finally:
                if workdir:
                    await self.sandbox.cleanup(workdir)
            await self.store.save(job)
            if outcome:
                await self._outcome(job, None, outcome, reason=job.error or (
                    ", ".join(job.pr_review.noted) if outcome == "human_review" else None))
            bus.publish({"type": "jobs", "issue": job_id})

    async def _review_issue(
        self, event: GitHubEvent, info: dict, job_id: str,
    ) -> tuple[IssueContext, IssueContext | None, list[str]]:
        """What the review of a person's PR is judged against: the tracker
        issue the PR names (with the PR's own description) or the PR itself,
        the linked issue, and the criterion ids the factory compiled for it."""
        linked = await self._linked_issue(info.get("headRefName"), info.get("title"))
        ids: list[str] = []
        if linked:
            # Criteria the factory compiled for the issue (its own jobs'
            # work package) turn into a verdict per criterion.
            own = await self.store.get_for_issue(linked.id)
            self._attach_package(linked, own)
            ids = next((j.criteria_ids for j in own if j.criteria_ids), [])
            # The PR's own text still matters next to the issue's criteria.
            pr_body = redact.mask(info.get("body") or "", self.privacy)[0]
            issue = linked.model_copy(update={
                "description": f"{linked.description}\n\nPR description:\n{pr_body}",
            })
        else:
            issue = self.mask_issue(IssueContext(
                id=job_id, identifier=f"{event.repo}#{event.pr_number}",
                title=info.get("title") or "", description=info.get("body") or "",
                url=info.get("url") or event.pr_url or "",
            ))
        return issue, linked, ids

    async def _review_gate(self, event: GitHubEvent, repo: RepoConfig) -> list[tuple[str, str]]:
        """The code gate of a person's PR over its files
        (`policy.human_review_reasons`): the reasons it goes to a person
        without an agent run, as (kind, text); empty = the agent reviews it."""
        files = await self.github.pr_files(event.repo, event.pr_number)
        lines = {f["filename"]: (f.get("additions") or 0) + (f.get("deletions") or 0) for f in files}
        paths = [*lines, *(f["previous_filename"] for f in files if f.get("previous_filename"))]
        m, out = self.profile.messages, []
        for r in pol.human_review_reasons(paths, lines, repo.key, self.policy):
            if r.kind == "size":
                text = m.review_reason_size.format(lines=r.lines, limit=self.policy.review.max_lines)
            else:
                more = ", …" if len(r.paths) > _IMPORTANT_SHOWN else ""
                text = m.review_reason_important.format(
                    paths=", ".join(f"`{p}`" for p in r.paths[:_IMPORTANT_SHOWN]) + more)
            out.append((r.kind, text))
        return out

    async def _agent_pr_review(
        self, event: GitHubEvent, job: Job, info: dict, issue: IssueContext,
        linked: IssueContext | None, ids: list[str], base: str, workdir: str,
        previous: str | None,
    ) -> str | None:
        """The agent review of a person's PR and the decision on it (see
        `_review_pr`); returns the outcome (None: an empty diff, nothing to
        review)."""
        _, job.review_sha, _ = await run_git(["rev-parse", "HEAD"], cwd=workdir, check=False)
        diff = await self._review_diff_text(workdir, base, pr_head=True)
        if not diff.strip():
            job.phase = Phase.DONE
            return None
        conventions = f"origin/{base}"   # never the PR's own CLAUDE.md
        async with self.live_tools() as tools:
            result = await self.steered_run(
                issue, job, Phase.PLANNING, "review", workdir,
                lambda h, on_step, home, d=diff: self.runner.review_diff(
                    issue, None, d, workdir, agent_home=home, on_step=on_step, handle=h,
                    effort_override=resolve_review_effort(issue, self.profile.tracker),
                    tools=tools, previous=previous, guidance_ref=conventions,
                    closed=[f"{f} — {why}" for f, why in job.pr_review.closed],
                ),
            )
        text = (result.text or "").strip() if result.ok else ""
        verdict, findings, criteria, overall = (parse_review(text, ids) if text
                                                else (None, None, {}, None))
        m = self.profile.messages
        if verdict is None:
            # A failed or empty run, or an answer without a valid verdict, is
            # no review: no review is posted, never an all-clear.
            job.not_reviewed = ((result.error if not result.ok else None)
                                or ("the reviewer's answer had no valid verdict" if text
                                    else "the reviewer returned no output"))[:500]
            job.phase, job.error = Phase.ERROR, f"not reviewed: {job.not_reviewed}"
            await self._withdraw_approval(event, job)
            await self._to_humans(event, job, info, [
                ("not_reviewed", m.review_reason_not_reviewed.format(error=job.not_reviewed))])
            return "failed"
        job.criteria_verdicts, job.criteria_verdict = criteria, overall
        job.review_verdict = verdict
        job.review_found = len(nonempty_lines(findings))
        if findings:   # its high findings get the refute pass, as a bot PR's do
            findings = await self._refute_pass(issue, job, findings, diff, workdir, False, [],
                                               guidance_ref=conventions)
        job.review_findings = findings
        score, why = security_score(text)
        job.pr_review.security = score
        humans = []
        if pol.security_needs_human(score, self.policy):
            humans.append(("no_score", m.review_reason_no_score) if score is None else
                          ("security", m.review_reason_security.format(
                              score=score, threshold=self.policy.review.security_threshold,
                              reason=why)))
        approve = (not humans and not blocking_findings(findings, job.pr_review.closed)
                   and await self._head_unmoved(workdir, job, event))
        if not approve:
            await self._withdraw_approval(event, job)
        await self._post_pr_review(event, job, findings, linked, approve)
        if humans:
            await self._to_humans(event, job, info, humans)
        else:
            job.pr_review.noted = []
        job.phase = Phase.DONE
        return "approved" if approve else "reviewed"

    async def _post_pr_review(
        self, event: GitHubEvent, job: Job, findings: str | None, linked: IssueContext | None,
        approve: bool, inline: bool = True,
    ) -> None:
        """The review of a person's PR: an APPROVE (its low findings and the
        ones the author's explanation closed listed) or a COMMENT review,
        its findings inline where they name a line (`inline`; the threads
        are kept for the author's answers); the approval's id is kept to
        withdraw it later."""
        lines = [ln.strip() for ln in (findings or "").splitlines() if ln.strip()]
        comments, carried = [], []
        for ln in lines if inline else []:
            parts = [p.strip() for p in ln.split("|")]
            if len(parts) < 4:
                continue
            path, _, line = parts[2].rpartition(":")
            if path and line.isdigit():
                comments.append({"path": path, "line": int(line),
                                 "body": f"**{parts[0]} · {parts[1]}** — {' | '.join(parts[3:])}"})
                carried.append(ln)
        name, m = self.instance.name, self.profile.messages
        if approve:
            body = f"✅ {m.pr_review_approved.format(name=name)}"
            if lines:
                body += "\n\n" + findings_table(lines)
            if job.pr_review.closed:
                body += f"\n\n{m.pr_review_closed}\n" + "\n".join(
                    f"- {f} — {why}" for f, why in job.pr_review.closed)
        elif lines:
            body = f"🔍 {m.pr_review.format(name=name)}\n\n" + findings_table(lines)
        else:
            body = f"🔍 {m.pr_review_clean.format(name=name)}"
        if job.criteria_verdicts:
            body += "\n\n" + criteria_table(job.criteria_verdicts, job.criteria_verdict)
        posted = await self.github.post_review(event.repo, event.pr_number, body, comments,
                                               "APPROVE" if approve else "COMMENT",
                                               commit_id=job.review_sha)
        if approve:
            job.pr_review.approval_id = posted
        if inline:
            job.pr_review.threads = await self._threads(event, posted, comments, carried)
        await self.record(self.events.record_event(
            "archbot", "archbot.pr_review", origin="agent", repo=job.repo_key, pr=job.pr_url,
            job_id=job.id, payload={"verdict": job.review_verdict, "findings": len(lines),
                                    "inline": len(comments), "posted": bool(posted),
                                    "approved": approve, "security": job.pr_review.security,
                                    "author_origin": event.origin},
        ))
        high = high_findings(findings or "")
        if any(ln.lower().startswith("security") for ln in high):
            await self.slack.alert("security_high",
                                   f"🔐 {m.pr_review_security.format(name=name, pr=job.pr_url)}\n"
                                   + "\n".join(f"• {ln}" for ln in high))
        if high and linked:
            await self.comment(
                linked.id,
                f"🔍 {m.pr_review_high.format(pr=job.pr_url)}\n```\n" + "\n".join(high) + "\n```",
            )

    async def _head_unmoved(self, workdir: str, job: Job, event: GitHubEvent) -> bool:
        """Whether the PR's head on GitHub is still the commit the review saw
        (`job.review_sha`): an approval never lands on a newer push nobody
        reviewed — that push's own review is queued. Unknown counts as moved."""
        head = await self.sandbox.pr_head(workdir, event.pr_number)
        if head and head == job.review_sha:
            return True
        log.info("%s not approved: its head is %s now, the review saw %s", job.id, head, job.review_sha)
        return False

    async def _threads(
        self, event: GitHubEvent, review_id: int | None, comments: list[dict], carried: list[str],
    ) -> dict[str, str]:
        """The posted review's inline comments by id -> the finding each
        carries (by its path and body); none in dry_run or when GitHub took
        the review without them."""
        if not (review_id and comments):
            return {}
        try:
            posted = await self.github.review_comments(event.repo, event.pr_number, review_id)
        except Exception as exc:  # noqa: BLE001 — the answers in a review body still count
            log.warning("comments of review %s on %s#%s unavailable: %s", review_id, event.repo,
                        event.pr_number, exc)
            return {}
        by = {(c["path"], c["body"]): ln for c, ln in zip(comments, carried)}
        return {str(c["id"]): f for c in posted if (f := by.get((c.get("path"), c.get("body"))))}

    async def _to_humans(
        self, event: GitHubEvent, job: Job, info: dict, reasons: list[tuple[str, str]],
    ) -> None:
        """Hand a person's PR to a person for `reasons` ((kind, text)): the
        first of the repo's `[review.repo.<key>] reviewers` who is not its
        author is requested unless one of them is requested already
        (`policy.reviewers_to_ask`) — for a size or a failed-run reason
        only while nobody is requested and no person reviewed it yet —, and
        ONE note names the reasons and who is asked; the same reasons are
        not posted again on the next push (`PrReview.noted`). Best effort:
        a failed request or note is logged and never fails the review."""
        kinds = sorted({k for k, _ in reasons})
        author = (info.get("author") or {}).get("login") or event.author
        requested = [r["login"] for r in info.get("reviewRequests") or [] if r.get("login")]
        eligible, ask = pol.reviewers_to_ask(job.repo_key or "", author, requested, self.policy)
        if ask and set(kinds) <= _SOFT_REASONS and (requested or await self._human_reviewed(event, author)):
            ask = []
        ok = True
        if ask:
            try:
                ok = await self.github.request_reviewers(event.repo, event.pr_number, ask)
            except Exception as exc:  # noqa: BLE001 — best effort
                log.warning("review request %s on %s failed: %s", ask, job.pr_url, exc)
                ok = False
        await self.record(self.events.record_event(
            "archbot", "archbot.review_human", origin="agent", repo=job.repo_key, pr=job.pr_url,
            job_id=job.id, payload={"reasons": kinds, "asked": ask if ok else [],
                                    "requested": requested, "author_origin": event.origin},
        ))
        if job.pr_review.noted == kinds:
            log.info("%s still goes to a person (%s): noted already", job.id, ", ".join(kinds))
            return
        m = self.profile.messages
        logins = ", ".join(f"`{u}`" for u in dict.fromkeys([*ask, *requested]))
        who = (m.review_request_failed.format(logins=", ".join(f"`{u}`" for u in ask)) if not ok
               else m.review_asked.format(logins=logins) if logins
               else m.review_no_reviewer if not eligible else m.review_on_it)
        reasons_text = "; ".join(t for _, t in reasons)
        try:
            await self.github.pr_comment(
                event.repo, event.pr_number,
                f"👤 {m.review_human.format(name=self.instance.name, reasons=reasons_text)}\n\n{who}")
        except Exception as exc:  # noqa: BLE001 — posted again on the next review
            log.warning("review note on %s not posted: %s", job.pr_url, exc)
            return
        job.pr_review.noted = kinds

    async def _human_reviewed(self, event: GitHubEvent, author: str | None) -> bool:
        """Whether a person other than the PR's author reviewed it (no bot);
        unknown (GitHub unavailable) counts as no."""
        try:
            reviews = await self.github.reviews(event.repo, event.pr_number)
        except Exception as exc:  # noqa: BLE001
            log.warning("reviews of %s#%s unavailable: %s", event.repo, event.pr_number, exc)
            return False
        return any((r.get("user") or {}).get("type") != "Bot" and r.get("state") != "PENDING"
                   and ((r.get("user") or {}).get("login") or "").lower() != (author or "").lower()
                   for r in reviews)

    async def _withdraw_approval(self, event: GitHubEvent, job: Job) -> None:
        """The PR's head is not approvable now: the bot's own earlier
        approval is dismissed while it still stands (some repos dismiss an
        approval on a push, some do not). A failure keeps it for the next
        review to try again."""
        rid = job.pr_review.approval_id
        if not rid:
            return
        try:
            state = next((r.get("state") for r in await self.github.reviews(event.repo, event.pr_number)
                          if r.get("id") == rid), None)
            if state == "APPROVED":
                await self.github.dismiss_review(
                    event.repo, event.pr_number, rid,
                    self.profile.messages.pr_review_withdrawn.format(name=self.instance.name))
                await self.record(self.events.record_event(
                    "archbot", "archbot.review_withdrawn", origin="agent", repo=job.repo_key,
                    pr=job.pr_url, job_id=job.id, payload={"review": rid},
                ))
        except Exception as exc:  # noqa: BLE001 — the next review tries again
            log.warning("approval %s on %s not withdrawn: %s", rid, job.pr_url, exc)
            return
        job.pr_review.approval_id = None

    async def process_reviews(self) -> None:
        """Run queued reviews ONE at a time while the brakes and caps allow.
        A caller arriving while the loop runs returns at once; the loop picks
        its entry up before it ends."""
        if self._review_lock.locked():
            self._reviews_pending = True
            return
        async with self._review_lock:
            while True:
                self._reviews_pending = False
                try:
                    entry = await self._next_review()
                    if entry is not None:
                        with project_scope.scope(self.registry.project_of(entry["repo_key"])):
                            await self._review_pr(entry["event"])
                except Exception:
                    log.exception("review queue failed")
                    return
                if entry is None and not self._reviews_pending:
                    return
