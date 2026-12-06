"""The pull request a job opens: its body, its reviewers, the completion comment, and
the tracker writes once it is open.
"""

from __future__ import annotations

import logging

from ..config import RepoConfig
from ..models import IssueContext, Job, Person
from ..profile import render_pr_body
from .baseline import failing_before
from .findings import criteria_table, nonempty_lines
from .screenshots import ScreenshotsPart

log = logging.getLogger(__name__)


def pr_reviewers(pr, person: Person | None) -> list[str]:
    """Whose GitHub review a PR asks for (profile `[pr]`): the login
    `github_users` maps the person asked for the work to, else the
    `default_reviewers`."""
    login = pr.github_users.get(person.account_id) if person else None
    return [login] if login else list(pr.default_reviewers)


class PullRequestPart(ScreenshotsPart):
    """PR body, completion comment and the tracker writes of an open PR."""

    def _completion_comment(
        self, job: Job, repo: RepoConfig, head: str, details: str, test_edits: list[str],
    ) -> str:
        """The comment when the PR opens, KPI-first in the profile's
        `[messages]`, every value computed in code: `head` (the PR link),
        then the verify result (the ones failing before the change counted),
        the criteria verdicts, the review (or why there is none), the diff
        size, one line each for test-integrity and dependency warnings, the
        screenshots attached (or the note asking for them), the agent time;
        `details` (the agent's summary, the warnings' sections, the
        unresolved findings) collapsed."""
        m = self.profile.messages
        if repo.verify:
            before = sum(failing_before(job, c) for c in repo.verify)
            verify = m.verify.format(passed=len(repo.verify) - before, total=len(repo.verify))
            if before:
                verify += " · " + m.verify_preexisting.format(n=before)
        else:
            verify = m.verify_none
        kpis = [verify]
        if job.criteria_verdicts:
            met = sum(v == "met" for v, _ in job.criteria_verdicts.values())
            kpis.append(m.criteria_met.format(met=met, total=len(job.criteria_verdicts)))
        if job.not_reviewed:
            kpis.append(m.not_reviewed.format(reason=job.not_reviewed))
        elif job.review_verdict:
            kpis.append(m.review.format(found=job.review_found, fixed=job.review_fixed,
                                        refuted=len(job.review_refuted),
                                        open=len(nonempty_lines(job.review_findings))))
        else:
            kpis.append(m.review_skipped)
        kpis.append(m.diff.format(lines=job.diff_lines or 0, files=len(job.changed_files)))
        if job.oversize:
            kpis.append("📏 " + m.oversize.format(limit=self.policy.limits.max_diff_lines))
        integrity = (len(job.test_integrity) + len(test_edits) + bool(job.base_tests_failed)
                     + bool(job.hidden_tests_failed))
        if integrity:
            kpis.append("⚠️ " + m.integrity.format(n=integrity))
        if job.dependency_changes:
            kpis.append("📦 " + m.dependencies.format(n=len(job.dependency_changes)))
        if job.screenshots:
            kpis.append("📸 " + m.screenshots.format(n=len(job.screenshots)) + " — "
                        + "; ".join(s.caption for s in job.screenshots))
        elif note := self._screenshot_note(job):
            kpis.append(f"⚠️ {note}")
        if ms := job.usage_total.duration_ms:
            kpis.append(m.agent_time.format(minutes=max(1, round(ms / 60000))))
        body = head + "\n" + "\n".join(f"- {k}" for k in kpis)
        return f"{body}\n\n:::expand {m.details}\n{details}\n:::" if details else body

    async def _finish_pr(
        self, issue: IssueContext, branch: str, pr_url: str | None, comment: str | None
    ) -> None:
        # Fully best-effort: the PR already exists, so a tracker hiccup here
        # must NOT flip the job to ERROR (which would allow a duplicate PR).
        # Each sub-step is guarded independently. `attach` is a
        # no-op today (GitHub for Jira links the PR by its branch/commit key);
        # when this issue has a parent, the parent gets a SEPARATE one-line
        # pointer comment ONLY — never its own attach/transition/field write.
        async with self.tracker_factory() as tr:
            if pr_url:
                try:
                    await tr.attach(
                        issue.id, pr_url,
                        title=f"PR · {branch}", subtitle="Draft — awaiting review",
                    )
                except Exception:  # noqa: BLE001
                    log.warning("attach PR failed for %s (PR already open)", issue.identifier)
                parent_id = (issue.parent or {}).get("id")
                if parent_id:
                    try:
                        pointer = self.profile.messages.parent_pointer.format(key=issue.identifier,
                                                                              pr=pr_url)
                        await tr.post_comment(parent_id, f"🔗 {pointer}")
                    except Exception:  # noqa: BLE001
                        log.warning(
                            "parent pointer comment failed for %s", issue.parent.get("identifier")
                        )
            if comment:
                try:
                    await tr.post_comment(issue.id, comment)
                except Exception:  # noqa: BLE001
                    log.warning("post PR comment failed for %s", issue.identifier)

    def _pr_body(
        self, issue: IssueContext, job: Job, summary: str,
        warning: str | None = None, review_findings: str | None = None,
        parent: IssueContext | None = None,
    ) -> str:
        """The harness's PR template (`pr-template.md`), filled with:
        the sub-task key+link, the parent key+link, the parent's analysis page
        links when set, the agent's summary, a migration flag from the changed
        files, and — in the extras section — a UI change's screenshots (their
        captions; else the note asking for them), the separate test writer's files,
        the test-integrity and dependency sections
        (`_test_edit_warning`), each verify command's result, the ones failing before this change, unresolved
        and refuted self-review findings (or why the change is not reviewed)
        and the approved plan."""
        pr = self.profile.pr
        migration_files = [f for f in job.changed_files if "migration" in f.lower()]

        tracker_lines = [f"{issue.identifier} · {issue.url}" if issue.url else issue.identifier]
        if issue.parent:
            parent_line = f"{pr.parent_label}: {issue.parent.get('identifier')}"
            if issue.parent.get("url"):
                parent_line += f" · {issue.parent['url']}"
            tracker_lines.append(parent_line)
        if parent and parent.business_analysis_url:
            tracker_lines.append(f"{pr.business_analysis_label}: {parent.business_analysis_url}")
        if parent and parent.technical_analysis_url:
            tracker_lines.append(f"{pr.technical_analysis_label}: {parent.technical_analysis_url}")

        extras: list[str] = []
        if job.screenshots:
            m = self.profile.messages
            extras.append(
                f"## 📸 {m.screenshots_heading}\n\n{m.screenshots_intro.format(key=issue.identifier)}\n\n"
                + "\n".join(f"- {s.caption} (`{s.file}`)" for s in job.screenshots))
        elif note := self._screenshot_note(job):
            extras.append(f"⚠️ {note}")
        if job.risk_class:
            extras.append(f"Risk class: **{job.risk_class}** · {job.diff_lines or 0} changed lines")
        if job.criteria_verdicts:
            extras.append(
                criteria_table(job.criteria_verdicts, job.criteria_verdict)
                + f"\n\nTagged in tests: {len(set(job.criteria_covered))}/{len(job.criteria_ids)}"
            )
        if job.tester_files or job.hidden_tests:
            lines = [("A separate test writer wrote these tests from the acceptance criteria and "
                      "the plan's interfaces before the implementation. They were read-only for "
                      "the implementer (a change is flagged under Test integrity)."),
                     "- Visible to the implementer: "
                     + (", ".join(f"`{p}`" for p in job.tester_files) or "none")]
            if job.hidden_tests:
                lines.append("- Held back from the implementer, run only by the checks: " + ", ".join(
                    f"`{p}` (restored as `{job.hidden_renamed[p]}`: the implementer wrote its own "
                    "file at that path)" if p in job.hidden_renamed else f"`{p}`"
                    for p in job.hidden_tests))
            extras.append("## 🧪 Test writer\n\n" + "\n".join(lines))
        repo = self.registry.get(job.repo_key)
        if repo and repo.verify:
            # The gate's verdict is code's (a PR opens only past it); the
            # agent's own summary may well say it ran nothing.
            extras.append("## ✅ Verify\n\nThe repository's verify commands, run by archbot in "
                          "the sandbox on this change:\n\n" + "\n".join(
                              f"- `{c}`: " + ("failing before this change (below)"
                                              if failing_before(job, c) else "passed")
                              for c in repo.verify))
        if warning:
            extras.append(warning)
        if job.verify_preexisting:
            extras.append(
                "## ⚠️ Verify: failing before this change\n\n"
                "These verify commands fail on the base commit too; they were not "
                "fed to fix turns:\n\n"
                f"```\n{job.verify_preexisting}\n```"
            )
        if review_findings or job.review_refuted or job.not_reviewed:
            # Findings the self-review left unresolved, and the ones a second
            # check refuted (never fixed) — the human reviewer decides.
            parts = ["## 🔍 Self-review"]
            if job.not_reviewed:
                parts.append(f"Not reviewed: {job.not_reviewed}. The automatic review gave "
                             "no verdict on this change.")
            if review_findings:
                parts.append("Findings left unresolved by the automatic review:\n\n"
                             f"```\n{review_findings}\n```")
            if job.review_refuted:
                parts.append("Refuted by a second check (not sent to a fix round):\n\n" + "\n".join(
                    f"- {finding}\n  - Reason: {reason}" for finding, reason in job.review_refuted))
            extras.append("\n\n".join(parts))
        if job.plan_text:
            extras.append(f"<details><summary>Approved plan</summary>\n\n{job.plan_text}\n</details>")

        return render_pr_body(
            self.profile, self.projects.current().active().pr_template,
            title=issue.title or issue.identifier,
            tracker_lines="\n".join(tracker_lines), summary=summary,
            migration_files=migration_files, extras=extras, user_story=job.user_story,
        )
