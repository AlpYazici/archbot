"""The verify loop: the repo's own commands decide, and only new failures go back to the
same session as bounded fix turns.
"""

from __future__ import annotations

from collections.abc import Callable

from ..config import RepoConfig
from ..models import IssueContext, Job, Phase, utcnow
from ..verifier import (
    VerifyResult,
    failure_hash,
    join_failures,
    snapshot_changes,
    snapshot_test_files,
    test_files_touched,
    tests_of,
)
from .baseline import new_failure
from .contracts import blocked_reason
from .integrity import IntegrityPart


class VerifyPart(IntegrityPart):
    """The deterministic gate after a write run."""

    async def _verify_loop(
        self, issue: IssueContext, job: Job, repo: RepoConfig, workdir: str, multi: bool,
        reset: bool = True,
    ) -> tuple[bool, list[str]]:
        """Deterministic gate between a write phase and finalize: run the
        repo's verify commands (exit codes decide — never the agent's claim)
        and feed failures back as bounded low-effort fix turns on the SAME
        session. Only NEW failures count: a command that also fails on the
        job's base commit (`_base_failures`) is failing before this change —
        recorded in `job.verify_preexisting`, never fed to a fix turn, and it
        does not stop the run. Stops at verify_max_attempts, or earlier when a
        fix turn makes no progress — it changed no file, or the failure output
        repeats unchanged (a stuck job); then the job fails with the REAL
        output and nothing is committed/pushed/PRed. A new
        failure that is a timeout is infrastructure, not the agent's: the job
        fails at once, without a fix turn. A fix turn that answers
        `<blocked>` stops it without a PR as well (`_block`). A pass runs
        the test-integrity check on the state it verified (`_test_integrity`).
        Returns (passed, test-pattern files the fix turns touched). Empty
        `repo.verify` ⇒ no commands run (the integrity flags still do)."""
        if not repo.verify:
            await self._test_integrity(job, repo, workdir)
            return True, []
        # Reset per phase run so approval/comment retries start a fresh count;
        # the post-review-fix pass (reset=False, see _review_loop) accumulates
        # onto the phase's count instead of wiping it.
        if reset:
            job.verify_attempts = 0
            job.verify_failed = None
            job.verify_preexisting = None
        prior_attempts = job.verify_attempts
        on_step = self._step_cb(issue.id, job, "verify")
        attempt = 0
        last_hash: str | None = None
        pre_fix_tests: dict[str, str] | None = None
        while True:
            failing = await self._verify_round(job, repo, workdir, attempt, on_step)
            if not failing:
                return await self._verify_passed(job, repo, workdir, pre_fix_tests)
            payload = join_failures(failing, self.settings)
            job.verify_failed = payload
            cmds = ", ".join(f"`{r.cmd}`" for r in failing)
            if any(r.timed_out for r in failing):
                self._keep_for_retry(workdir)
                await self._fail_job(job, "verify_timeout", output=payload, commands=cmds)
                return False, []
            attempt += 1
            job.verify_attempts = prior_attempts + attempt
            await self.store.save(job)
            h = failure_hash(payload)
            stuck = "verify_stuck_output" if h == last_hash else None
            if stuck or attempt >= self.settings.verify_max_attempts:
                return await self._verify_failed(job, workdir, attempt, cmds, payload, stuck)
            last_hash = h
            before = await snapshot_changes(workdir)
            # Snapshot test files ONCE, before the first fix turn: whatever the
            # implement/revise run itself did to tests is legitimate; only
            # fix-turn edits are stamped on the PR (anti reward-hacking).
            if pre_fix_tests is None:
                pre_fix_tests = tests_of(before)
            if not await self._verify_fix(issue, job, workdir, payload, attempt, multi):
                return False, []
            if await snapshot_changes(workdir) == before:
                return await self._verify_failed(job, workdir, attempt, cmds, payload,
                                                 "verify_stuck_unchanged")

    async def _verify_round(
        self, job: Job, repo: RepoConfig, workdir: str, attempt: int,
        on_step: Callable[[dict], None],
    ) -> list[VerifyResult]:
        """Run the verify commands once (steps, `verify_preexisting`): the new failures."""
        # The change's paths (a fix turn may add some), and the base
        # commit's failures for the same set of paths.
        changed = await self._changed(job, repo, workdir)
        known = await self._base_failures(job, repo, workdir)
        results = await self.verify_runner(self.settings, repo, workdir, known_failing=known,
                                           changed=changed)
        for r in results:
            # When it finished, how long it took and how often it ran
            # (the job page's verify stage and activity timeline).
            step = {
                "kind": "verify",
                "text": f"{attempt + 1}/{self.settings.verify_max_attempts} · "
                        f"{r.cmd} {'✓' if r.rc == 0 else '✗'}",
                "ts": utcnow().isoformat(),
                "seconds": round(r.seconds, 1),
            }
            if r.runs > 1:
                step["runs"] = r.runs
            if r.rc != 0 and not new_failure(r, known):
                step["preexisting"] = True
            on_step(step)
        failing = [r for r in results if new_failure(r, known)]
        job.verify_preexisting = join_failures(
            [r for r in results if r.rc != 0 and r.cmd in known], self.settings
        ) or None
        return failing

    async def _verify_passed(
        self, job: Job, repo: RepoConfig, workdir: str, pre_fix_tests: dict[str, str] | None,
    ) -> tuple[bool, list[str]]:
        """A pass: the test files the fix turns touched, then the test-integrity check."""
        job.verify_failed = None
        touched = (
            test_files_touched(pre_fix_tests, await snapshot_test_files(workdir))
            if pre_fix_tests is not None else []
        )
        # After the snapshot: the integrity check stages the worktree.
        await self._test_integrity(job, repo, workdir)
        return True, touched

    async def _verify_fix(
        self, issue: IssueContext, job: Job, workdir: str, payload: str, attempt: int,
        multi: bool,
    ) -> bool:
        """One fix turn for the new failures; False when it failed or blocked the job."""
        # Two failed rounds on the role's model: later fix turns use its
        # escalation model (if the harness names one).
        esc = (self.projects.current().active().agent("implementer").escalate_model
               if attempt >= 2 else None)
        result = await self.steered_run(
            issue, job, Phase.IMPLEMENTING, "fix", workdir,
            lambda h_, on_step_, home, p=payload, m=esc: self.runner.fix(
                issue, p, workdir, session_id=job.agent_session_id,
                agent_home=home, on_step=on_step_, handle=h_, model_override=m,
            ),
            multi=multi,
        )
        if not result.ok:
            self._keep_for_retry(workdir)
            await self._fail_job(job, "fix_failed", error=result.error)
            return False
        if reason := blocked_reason(result.text):
            await self._block(issue, job, reason, multi, workdir)
            return False
        return True

    async def _verify_failed(self, job: Job, workdir: str, attempt: int, cmds: str, payload: str,
                             stuck: str | None) -> tuple[bool, list[str]]:
        """The verify loop ends without a pass: the job fails with the real
        output (worktree kept). `stuck` is the `[messages]` key of the
        no-progress signal that ended it early — then it is a stuck job
        (observer class `stuck`)."""
        self._keep_for_retry(workdir)
        await self._fail_job(job, stuck or "verify_failed", output=payload, attempts=attempt,
                             commands=cmds)
        return False, []
