"""Self-review: a fresh read-only reviewer on the diff, a refute pass for its high
findings, one fix round on the build session, a verdict per acceptance criterion; and
the two gates after a write run (verify, then review) that implement and revise share.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from .. import git_ops
from .. import policy as pol
from ..config import RepoConfig
from ..git_ops import run_git
from ..models import AgentResult, IssueContext, Job, Phase
from ..profile_messages import MessagesProfile
from ..verifier import integrity_findings, snapshot_changes, test_files_touched, tests_of
from .contracts import blocked_reason, not_met_lines, parse_review, refuted_reason
from .findings import high_findings, nonempty_lines
from .tiers import resolve_review_effort, resolve_tier
from .tracker_io import repo_tag
from .verify import VerifyPart

log = logging.getLogger(__name__)


# The review diff: at most this many characters, lockfiles named, not shown.
_REVIEW_DIFF_CHARS = 150_000
_REVIEW_LOCKFILES = ("package-lock.json", "yarn.lock", "pnpm-lock.yaml", "uv.lock", "poetry.lock",
                     "go.sum", "Cargo.lock", "composer.lock", "Gemfile.lock")


# _review_loop / _review_fix return marker: a post-fix verify failed (the job
# already errored through the normal verify failure path) or the fix turn
# answered `<blocked>` (the job is already parked); the caller must abort.
_REVIEW_ABORT = object()


@dataclass(frozen=True)
class WriteRun:
    """What the steps of one implement or revise run share; `messages` as read at its start."""

    issue: IssueContext
    job: Job
    repo: RepoConfig
    branch: str
    multi: bool
    messages: MessagesProfile


class ReviewPart(VerifyPart):
    """The reviewer, the refute pass, the review loop and the gates after a write run."""

    async def _review_diff_text(self, workdir: str, base: str, pr_head: bool = False) -> str:
        """The diff the reviewer audits, computed host-side by the
        orchestrator: the worktree vs `base`, the job's base commit
        (everything staged first, as finalize stages, so files the agent
        created show up too) — or, for a PR checkout (`pr_head`, `base` the
        branch name), the PR's own change against its merge base with the
        base branch. Lockfiles are named, not shown (machine-written; their
        dependency changes are computed in code). Oversized diffs — over
        review_diff_max_lines lines or `_REVIEW_DIFF_CHARS` characters —
        become `--stat` + their head with a truncation note."""
        if pr_head:
            rev = f"origin/{base}...HEAD"
        else:
            await run_git(["add", "-A"], cwd=workdir, check=False)
            rev = base
        locks = [f":(glob)**/{name}" for name in _REVIEW_LOCKFILES]
        _, diff, _ = await run_git(["diff", rev, "--", ".", *(f":(exclude,glob)**/{n}" for n in _REVIEW_LOCKFILES)],
                                   cwd=workdir, check=False)
        _, changed, _ = await run_git(["diff", "--name-only", rev, "--", *locks], cwd=workdir, check=False)
        note = ("\n\nLockfiles changed (not shown; the dependency changes are computed in code): "
                + ", ".join(changed.split())) if changed.strip() else ""
        lines = diff.splitlines()
        limit = self.settings.review_diff_max_lines
        if len(lines) <= limit and len(diff) <= _REVIEW_DIFF_CHARS:
            return diff + note
        _, stat, _ = await run_git(["diff", "--stat", rev], cwd=workdir, check=False)
        head = "\n".join(lines[:limit])[:_REVIEW_DIFF_CHARS]
        return (f"{stat}\n\n{head}\n\n… (diff truncated: first {head.count(chr(10)) + 1} of "
                f"{len(lines)} lines){note}")

    async def _review_model(self, job: Job, workdir: str) -> str | None:
        """The reviewer role's `escalate_model` (when it sets one) for a
        high-risk change — by the paths it touches or its plan names: eyes
        other than the builder's model where a miss costs most."""
        model = self.projects.current().active().agent("reviewer").escalate_model
        if not model:
            return None
        paths = pol.paths_in_text(job.plan_text)
        if job.base_sha:
            paths += list(await git_ops.diff_numstat(workdir, job.base_sha))
        return model if pol.risk_class(paths, self.policy) == "high" else None

    async def _review_run(
        self, issue: IssueContext, job: Job, diff: str, workdir: str, multi: bool = False,
    ) -> AgentResult:
        """One reviewer run on `diff` (each pass of `_review_loop`): a FRESH session with read-only tools,
        given the job's plan and test-integrity facts, at the issue's review
        effort."""
        # The reviewer's fresh session must never replace the job's BUILD
        # session (later fixes/revisions resume that context). steered_run
        # captures the reviewer's session id into the job; restore the build
        # session as soon as the run is over.
        build_session = job.agent_session_id
        facts = self._integrity_facts(job)
        model = await self._review_model(job, workdir)
        async with self.live_tools() as tools:
            result = await self.steered_run(
                # The phase only matters to a steering run; the reviewer is never steered.
                issue, job, Phase.PLANNING, "review", workdir,
                lambda h, on_step, home: self.runner.review_diff(
                    issue, job.plan_text, diff, workdir,
                    agent_home=home, on_step=on_step, handle=h,
                    effort_override=resolve_review_effort(issue, self.profile.tracker),
                    integrity=facts, tools=tools, model_override=model,
                ),
                multi=multi,
            )
        job.agent_session_id = build_session
        return result

    async def _review_loop(
        self, issue: IssueContext, job: Job, repo: RepoConfig, workdir: str, multi: bool,
        findings_in_pr: bool = True,
    ):
        """REVIEW gate between verify and finalize: an independent reviewer —
        a FRESH agent session with read-only tools, never the build session —
        audits the diff under three lenses (correctness incl. acceptance
        criteria, consistency with the repo, security) and, when the work
        package has criteria, gives a verdict per criterion (recorded on the
        job; a `not_met` criterion counts as a finding). It gets the job's
        test-integrity report as facts, and an unsanctioned deleted test,
        a new skip marker, a test writer's file the implementer changed or a
        visible-vs-hidden gap (`integrity_findings`) is a high finding
        whatever its verdict. The reviewer's own high findings of each pass first go
        through the refute pass (`_refute_pass`; never a `not_met` or an
        integrity finding — both are computed in code); the ones left feed
        one fix turn on the BUILD session, verify re-runs, and the reviewer
        re-checks once (review_max_rounds passes total). Returns
        (findings, test_edits): findings is None when clean or skipped, the
        unresolved findings text when rounds ran out (the PR still opens,
        stamped with them), None as well when the last reviewer run failed or
        returned nothing — then `job.not_reviewed` holds why (no verdict,
        never OK; the PR still opens and says so) — or _REVIEW_ABORT when a post-fix verify failed
        (the job already errored — caller aborts) or the fix turn answered
        `<blocked>` (the job is already parked). test_edits are the
        test-pattern files the review's fix turns touched — the caller merges
        them into the PR's ⚠️ warning. `findings_in_pr` is False on the revise
        path (no PR body is edited there), so the high-severity notification
        never claims a PR-body listing it can't deliver."""
        job.review_verdict = None
        job.review_findings = None
        job.review_sha = None  # set again once the reviewed change is committed
        job.not_reviewed = None
        job.criteria_verdicts, job.criteria_verdict = {}, None
        job.review_refuted, job.review_found, job.review_fixed = [], 0, 0
        # Enabled globally AND by the issue's tier (chore skips the reviewer).
        if not (self.settings.self_review_enabled and resolve_tier(issue, self.profile.tracker).self_review):
            return None, []
        base = job.base_sha or f"origin/{job.base_branch or repo.base_branch}"
        diff = await self._review_diff_text(workdir, base)
        if not diff.strip() or len(diff.splitlines()) < self.settings.review_min_lines:
            return None, []
        findings: str | None = None
        touched: set[str] = set()
        rounds = 0
        first_confirmed = 0
        while rounds < self.settings.review_max_rounds:
            rounds += 1
            verdict, findings, code = await self._review_pass(issue, job, diff, workdir, multi)
            if verdict is None and job.not_reviewed:
                # Never OK: the PR opens (a draft a human reviews) and says so.
                log.warning("no review for %s (%s): %s", issue.identifier, job.repo_key,
                            job.not_reviewed)
                job.review_verdict = None
                await self.store.save(job)
                return None, sorted(touched)
            if verdict is None:
                # An answer without a valid verdict is no review either (never
                # OK): the reviewer is not retry-looped, the PR says so.
                job.not_reviewed = "the reviewer's answer had no valid verdict"
                log.warning("no review for %s (%s): %s", issue.identifier, job.repo_key,
                            job.not_reviewed)
                job.review_verdict = None
                await self.store.save(job)
                return None, sorted(touched)
            if findings:
                if rounds == 1:
                    job.review_found = len(nonempty_lines(findings))
                # Refuted high findings leave the list: no fix round for them.
                # The integrity findings are code facts, never refuted.
                findings = await self._refute_pass(issue, job, findings, diff, workdir, multi,
                                                   facts=code)
                verdict = "FIX" if findings else "OK"
            confirmed = len(nonempty_lines(findings))
            if rounds == 1:
                first_confirmed = confirmed
            else:
                job.review_fixed = max(first_confirmed - confirmed, 0)
            job.review_verdict = verdict
            await self.store.save(job)
            if verdict == "OK":
                return None, sorted(touched)
            if rounds >= self.settings.review_max_rounds:
                break  # rounds exhausted — unresolved, stamped on the PR
            fixed, fix_edits = await self._review_fix(issue, job, repo, workdir, multi, findings)
            if fixed is _REVIEW_ABORT:
                return _REVIEW_ABORT, []
            touched.update(fix_edits)
            if not fixed:
                break  # findings stay unresolved; the PR still opens
            diff = await self._review_diff_text(workdir, base)
        job.review_findings = findings
        await self.store.save(job)
        await self._notify_high(issue, job, findings, multi, findings_in_pr)
        return findings, sorted(touched)

    async def _review_pass(
        self, issue: IssueContext, job: Job, diff: str, workdir: str, multi: bool,
    ) -> tuple[str | None, str | None, list[str]]:
        """One reviewer run, judged in code: (verdict, findings, integrity findings)."""
        result = await self._review_run(issue, job, diff, workdir, multi)
        # A failed run (the token ceiling, stuck, a timeout, a CLI error)
        # or an empty answer is no review: recorded as not reviewed.
        if not result.ok:
            job.not_reviewed = (result.error or "the reviewer run failed")[:500]
        elif not (result.text or "").strip():
            job.not_reviewed = "the reviewer returned no output"
        else:
            job.not_reviewed = None
        verdict, findings, job.criteria_verdicts, job.criteria_verdict = parse_review(
            result.text if result.ok else "", job.criteria_ids)
        # A deleted test or a new skip marker the plan / criteria do not
        # call for is a high finding computed in code: it forces the fix
        # round whatever the reviewer said.
        sanctioned = f"{job.plan_text or ''}\n{job.criteria or ''}"
        if code := integrity_findings(job.test_integrity, sanctioned):
            verdict, findings = "FIX", "\n".join([*code, findings] if findings else code)
        return verdict, findings, code

    async def _review_fix(
        self, issue: IssueContext, job: Job, repo: RepoConfig, workdir: str, multi: bool,
        findings: str | None,
    ) -> tuple[bool | object, set[str]]:
        """Fix the findings, verify: (fixed, test edits); _REVIEW_ABORT when the job stopped."""
        touched: set[str] = set()
        # Snapshot test files around the fix turn: review-driven fix turns
        # are write-capable too, so their test-pattern edits must reach the
        # PR's ⚠️ warning exactly like the verify loop's fix turns.
        before = await snapshot_changes(workdir)
        result = await self.steered_run(
            issue, job, Phase.IMPLEMENTING, "fix", workdir,
            lambda h, on_step, home, p=findings: self.runner.fix(
                issue, f"Code review findings:\n\n{p}", workdir,
                session_id=job.agent_session_id,
                agent_home=home, on_step=on_step, handle=h,
            ),
            multi=multi,
        )
        if result.ok and (reason := blocked_reason(result.text)):
            await self._block(issue, job, reason, multi, workdir)
            return _REVIEW_ABORT, set()
        after = await snapshot_changes(workdir)
        touched.update(test_files_touched(tests_of(before), tests_of(after)))
        if not result.ok:
            log.warning(
                "review fix turn failed for %s: %s", issue.identifier, result.error
            )
            if after != before:
                # A run stopped mid-edit (timeout, stuck, its token cap)
                # left half-applied edits: they pass the gate or nothing
                # is committed, like any other fix turn.
                verified, fix_edits = await self._verify_loop(
                    issue, job, repo, workdir, multi, reset=False
                )
                if not verified:
                    return _REVIEW_ABORT, set()
                touched.update(fix_edits)
            return False, touched  # findings stay unresolved; the PR still opens
        if after == before:
            # No progress: re-verifying and re-reviewing an unchanged
            # diff would only repeat the findings.
            log.warning("review fix turn for %s changed no file", issue.identifier)
            return False, touched  # findings stay unresolved; the PR still opens
        # The fix must still pass the deterministic gate; failing here is
        # the normal verify failure path (job errors, no commit/push/PR).
        # reset=False: keep accumulating this phase run's attempt count.
        verified, fix_edits = await self._verify_loop(
            issue, job, repo, workdir, multi, reset=False
        )
        if not verified:
            return _REVIEW_ABORT, set()
        touched.update(fix_edits)
        return True, touched

    async def _notify_high(
        self, issue: IssueContext, job: Job, findings: str | None, multi: bool,
        findings_in_pr: bool,
    ) -> None:
        """Say the high-severity findings left on the issue, a security one on Slack too."""
        high = high_findings(findings or "")
        if high:
            m = self.profile.messages
            body = (
                f"{repo_tag(job, multi)}🔍 "
                f"{m.review_high_in_pr if findings_in_pr else m.review_high}\n"
                + "\n".join(f"- {ln}" for ln in high)
            )
            if any(ln.lower().startswith("security") for ln in high):
                await self.slack.alert("security_high", f"🔐 {await self._issue_label(issue.id)}\n{body}",
                                       issue.id)
            await self._notify(issue.id, body)

    async def _refute_pass(
        self, issue: IssueContext, job: Job, findings: str, diff: str, workdir: str, multi: bool,
        facts: list[str], guidance_ref: str | None = None,
    ) -> str | None:
        """The refute pass of one review pass: each of the reviewer's own high
        findings — never a code-decided fact: a `not_met` criterion or one
        of `facts` (the integrity findings) — gets one cheap check
        (`runner.refute_finding`: the reviewer role, a fresh read-only
        session, low effort), in order and at most `review_refute_max` of
        them. A refuted one leaves the findings and is kept with its reason
        on `job.review_refuted` (the PR body lists it); everything else
        stays. `guidance_ref`: where the repo's conventions are read (a
        person's PR: its base). Returns the findings left (None: none)."""
        code_facts = {ln.strip() for ln in (*not_met_lines(job.criteria_verdicts), *facts)}
        checks = [ln for ln in high_findings(findings) if ln not in code_facts]
        refuted: set[str] = set()
        for line in checks[: self.settings.review_refute_max]:
            build_session = job.agent_session_id  # a fresh session, like the reviewer's
            result = await self.steered_run(
                issue, job, Phase.PLANNING, "review", workdir,
                lambda h, on_step, home, f=line: self.runner.refute_finding(
                    issue, f, diff, workdir, agent_home=home, on_step=on_step, handle=h,
                    guidance_ref=guidance_ref,
                ),
                multi=multi,
            )
            job.agent_session_id = build_session
            if reason := refuted_reason(result.text if result.ok else ""):
                refuted.add(line)
                if [line, reason] not in job.review_refuted:
                    job.review_refuted.append([line, reason])
        left = [ln for ln in findings.splitlines() if ln.strip() not in refuted]
        return "\n".join(left).strip() or None

    async def _verify_and_review(
        self, run: WriteRun, workdir: str, findings_in_pr: bool = True,
    ) -> tuple[str | None, list[str]] | None:
        """Both gates after a write run: (findings, test edits), None when one stopped the job."""
        issue, job, repo, multi = run.issue, run.job, run.repo, run.multi
        # VERIFY gate: the orchestrator runs the repo's checks; failure
        # means no commit, no push, no PR (the job errors with the real
        # output and stays retryable).
        verified, test_edits = await self._verify_loop(issue, job, repo, workdir, multi)
        if not verified:
            return None
        # REVIEW gate: an independent fresh-session audit of the diff.
        # Unresolved findings never block — they are returned to be reported.
        review_findings, review_test_edits = await self._review_loop(
            issue, job, repo, workdir, multi, findings_in_pr=findings_in_pr
        )
        if review_findings is _REVIEW_ABORT:
            return None
        return review_findings, sorted(set(test_edits) | set(review_test_edits))
