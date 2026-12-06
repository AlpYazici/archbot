"""The test integrity of a change, computed in code: the flags from the diff, the base
commit's tests against the agent's source, and the facts the reviewer and the PR get.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from pathlib import Path

from ..config import RepoConfig
from ..job_worktrees import job_cache_dir
from ..models import Job
from ..verifier import (
    DiffFile,
    dependency_changes,
    dependency_line,
    existing_tests_changed,
    flag_line,
    integrity_flags,
    join_failures,
    overlay_source,
)
from .baseline import new_failure
from .tester import TesterPart

log = logging.getLogger(__name__)


class IntegrityPart(TesterPart):
    """Test-integrity checks and their report."""

    async def _test_integrity(self, job: Job, repo: RepoConfig, workdir: str) -> None:
        """The test-integrity check on a verified state (anti reward-hacking,
        computed in code, never a gate): the stamp's flags over the whole
        change's diff against its base commit — whichever phase wrote it —
        and, when the change edits or deletes test files / test config that
        exist at base, the base-tests run (`_base_tests`); while the separate
        test writer's tests are guarded (`_guarded`), its files the change
        modified (`_tester_flags`) and the hidden run (`_hidden_run`). The
        same diff gives the dependency changes (`dependency_changes`, a
        `security.dependency_changes` event once per job and set).
        Recorded on the job for the reviewer and the PR body."""
        job.test_integrity, job.base_tests_failed, job.hidden_tests_failed = [], None, None
        job.dependency_changes = []
        sha = await self._merge_base(job, repo, workdir)
        if sha:
            files = await self._diff_files(workdir, sha)
            job.test_integrity = integrity_flags(files, repo.verify)
            job.dependency_changes = dependency_changes(files)
            if repo.verify and existing_tests_changed(files):
                job.base_tests_failed = await self._base_tests(job, repo, workdir, sha, files)
            if self._guarded(job):
                job.test_integrity += await self._tester_flags(job, workdir)
                if repo.verify and job.hidden_tests:
                    await self._hidden_run(job, repo, workdir, sha, files)
        await self.store.save(job)
        if job.dependency_changes:
            lines = [job.id, *map(dependency_line, job.dependency_changes)]
            digest = hashlib.sha256("\0".join(lines).encode()).hexdigest()[:32]
            await self.record(self.events.record_event(
                "archbot", "security.dependency_changes", origin="agent",
                issue=job.issue_identifier, repo=job.repo_key, job_id=job.id,
                delivery_id=f"dependencies:{digest}",
                payload={"changes": [d.model_dump() for d in job.dependency_changes]},
            ))

    async def _base_tests(
        self, job: Job, repo: RepoConfig, workdir: str, sha: str, files: list[DiffFile],
    ) -> str | None:
        """The base commit's tests against the agent's source: a detached
        snapshot of the base commit (the baseline's machinery) gets the
        change's non-test files copied in (`overlay_source`), and the repo's
        verify commands run there with the same runner and sandbox mode, no
        fail-fast. The commands that pass on the base commit (its cached
        baseline) but fail here, joined: existing tests that now fail with
        the change — a regression or an intended behaviour change, for the
        reviewer and the PR body. A broken run ⇒ None."""
        known = await self._base_failures(job, repo, workdir)
        changed = await self._changed(job, repo, workdir)
        snap = None
        try:
            snap = await self.sandbox.prepare_snapshot(repo, f"tests-{Path(workdir).name}", ref=sha)
            await asyncio.to_thread(overlay_source, files, workdir, snap)
            # The job's code: the job's own warm cache, never the shared one.
            results = await self.verify_runner(self.settings, repo, snap, known_failing=known,
                                               keep_going=True, cache_dir=job_cache_dir(workdir),
                                               changed=changed)
        except Exception:
            log.warning("base-tests run failed for %s", job.id, exc_info=True)
            return None
        finally:
            if snap:
                await self.sandbox.cleanup(snap)
        # A timeout is a broken run, not a failing test (as in `_hidden_run`).
        return join_failures([r for r in results if new_failure(r, known) and not r.timed_out],
                             self.settings) or None

    @staticmethod
    def _integrity_facts(job: Job) -> str | None:
        """The test-integrity results and the dependency changes as the
        reviewer's facts."""
        lines = [f"- {flag_line(f)}" for f in job.test_integrity]
        if job.base_tests_failed:
            lines.append("Existing tests that now fail with the change (the base commit's "
                         "tests and test config run against this change's source):\n"
                         + job.base_tests_failed)
        if job.hidden_tests_failed:
            # Which commands, never their output: the review's findings feed
            # the fix turn, which must not learn the held-back tests.
            cmds = [f.path for f in job.test_integrity if f.kind == "hidden"]
            lines.append("Held-back tests of the separate test writer fail with the change while "
                         "the visible tests pass (run in a scratch copy; the implementer never saw "
                         f"them) in: {', '.join(f'`{c}`' for c in cmds) or 'the verify commands'}. "
                         "Their output is withheld; find the gap from the criteria and the code.")
        if job.dependency_changes:
            lines.append("Dependency changes in the change's manifests and lockfiles:\n"
                         + "\n".join(f"- {dependency_line(d)}" for d in job.dependency_changes))
        return "\n".join(lines) or None

    @staticmethod
    def _test_edit_warning(job: Job, test_edits: list[str]) -> str | None:
        """The PR body's / completion message's ⚠️ test-integrity section:
        the test-pattern files fix turns touched, the stamp's flags
        (`job.test_integrity`), the existing tests that now fail with the
        change and the test writer's held-back tests that fail; and the
        📦 dependency changes (`job.dependency_changes`). None when there
        is nothing to report."""
        lines = [f"- {flag_line(f)}" for f in job.test_integrity]
        if test_edits:
            files = ", ".join(f"`{f}`" for f in test_edits)
            lines.insert(0, f"- Test files were modified during the verification loop: {files}")
        parts = ["## ⚠️ Test integrity\n\n" + "\n".join(lines)] if lines else []
        if job.base_tests_failed:
            parts.append(
                "## ⚠️ Existing tests that now fail with the change\n\n"
                "The base commit's tests and test config, run against this change's source "
                "(a regression or an intended behaviour change; not a gate):\n\n"
                f"```\n{job.base_tests_failed}\n```"
            )
        if job.hidden_tests_failed:
            parts.append(
                "## ⚠️ Held-back tests that fail\n\n"
                "The separate test writer's held-back tests, run against this change in a "
                "scratch copy, fail while the visible tests pass (a visible-vs-hidden gap):"
                f"\n\n```\n{job.hidden_tests_failed}\n```"
            )
        if job.oversize:
            parts.append(
                "## 📏 Over the size limit\n\n"
                f"{job.oversize}: within the stretch the policy allows for a change that cannot "
                "be split; the plan says why. Review it as one change."
            )
        if job.dependency_changes:
            parts.append(
                "## 📦 Dependency changes\n\n"
                "Computed in code from the change's manifests and lockfiles (not a gate). "
                "Check that each package is needed and is the real one, not a look-alike:\n\n"
                + "\n".join(f"- {dependency_line(d)}" for d in job.dependency_changes)
            )
        return "\n\n".join(parts) or None
