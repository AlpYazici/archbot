"""The `[messages]` table of `profile.toml`: the texts the bot says in its plan
comment, approval gate, completion comment, alerts and failure reasons.

`MessagesProfile` holds every text with its English default; a project's
`[messages]` overrides single keys, and a template may use only the
placeholders of its default. `english` fills a default in, for the texts code
reads back (a job's error, an outcome's reason).
"""

from __future__ import annotations

import string

from pydantic import BaseModel, ConfigDict, model_validator


def _placeholders(text: str) -> set[str]:
    """The `{name}` fields of a format string (ValueError when malformed)."""
    return {field for _, field, _, _ in string.Formatter().parse(text) if field is not None}


class MessagesProfile(BaseModel):
    """`[messages]`: the visible text of the bot's plan comment, its approval
    gate and its completion comment, in the project's language (the code
    adds the emoji and the KPI values). A key left out keeps its English
    default; a template may use only its default's `{placeholders}` (a
    literal brace is doubled)."""

    model_config = ConfigDict(extra="forbid")

    # The plan comment: its title, the KPI header, the approval hint and the
    # collapsed full plan (the technical-analysis link uses `[pr]`'s label).
    plan: str = "Plan"
    updated_plan: str = "Updated plan"
    plan_files: str = "files: {n}"
    plan_risk: str = "risk: {risk}"
    plan_criteria: str = "criteria {ids}: {mapped}/{total} mapped to tests"
    plan_questions: str = "open questions: {n}"
    plan_check_ok: str = "plan check: no gaps"
    plan_check_revised: str = "plan check: {n} gaps, plan revised"
    plan_check_open: str = "plan check: {n} gaps, not revised; weigh them before approving"
    approval_hint: str = ("Waiting for your approval: reply `{word}` (or 👍) to have me implement "
                          "it, or comment what to change.")
    updated_plan_note: str = "I updated the plan based on your feedback."
    plan_details: str = "Full plan"
    # The planner's open questions under the plan.
    questions: str = "Questions"
    questions_ask: str = "please answer these before I implement:"
    questions_after: str = ("Answer in a comment and I will update the plan — or approve it to have me "
                            "implement it as it is.")
    # The completion comment when the draft PR opens, and a revision's.
    pr_opened: str = "Draft PR opened"
    pr_updated: str = "PR updated ({n} files)"
    verify: str = "Verify: {passed}/{total} passed"
    verify_preexisting: str = "{n} failing before this change"
    verify_none: str = "Verify: no commands configured"
    criteria_met: str = "Criteria: {met}/{total} met"
    review: str = "Review: {found} findings, {fixed} fixed, {refuted} refuted, {open} open"
    review_skipped: str = "Review: skipped"
    not_reviewed: str = "Not reviewed: {reason}"
    diff: str = "Diff: ±{lines} lines, files: {files}"
    integrity: str = "Test integrity warnings: {n} (see the PR)"
    dependencies: str = "Dependency changes: {n} (see the PR)"
    oversize: str = "Over the {limit}-line size limit: a change that cannot be split (see the PR)"
    screenshots: str = "Screenshots attached: {n}"
    screenshots_none: str = "No screenshots: {reason}"
    # The PR body's screenshot section: its heading and the line above the captions.
    screenshots_heading: str = "Screenshots"
    screenshots_intro: str = ("The changed UI, rendered by archbot in its sandbox with mock data; "
                              "the images are attached to the sub-task {key}:")
    # The comment proposing a merge once CI is green and the review is clean.
    merge_proposed: str = "CI is green and the factory review left no open findings{criteria}. Proposed for merge — the module owner decides."
    merge_proposed_criteria: str = " and every acceptance criterion was judged met"
    agent_time: str = "Agent time: {minutes} min"
    details: str = "Details"
    # A plan approved with the dashboard's (or the Assistant's) button.
    dashboard_approval: str = "Approved from the dashboard by {actor}."
    # The intake's first look at a new issue (intake.py), above its findings.
    intake_title: str = "Automated first look"
    intake_note: str = ("Read-only: nothing was assigned, created or changed. A person decides "
                        "what to do with it.")
    # The nightly direct message about the bot's approved, unmerged PRs.
    merge_reminder: str = "🔔 Approved, not merged yet:"
    # The reply when no repository resolves and none could be picked: the
    # project's repos to choose from.
    repo_wait: str = ("I could not determine which repo to work in for this issue. Please add a "
                      "component to the issue (or its parent) — one of {repos} —, then reply here "
                      "with an approval to start.")
    # The plan comment's line when the bot picked the repo itself (no
    # component maps to one): the repos and why — the repo picker's reason,
    # or `repo_named` when the task's text names them.
    repo_picked: str = ("No component of the issue maps to a repo, so I picked the repo myself: "
                        "{repos} — {why} If it is wrong, correct the sub-task's component, then take "
                        "the sub-task back from me and assign it to me again.")
    repo_named: str = "named in the task's text."
    # A stop, said on the issue.
    stopped_dashboard: str = "Stopped from the dashboard by {actor}."
    stopped_unassigned: str = "Stopped because the sub-task was unassigned from the bot (assign it again to start over)."
    stopped_closed: str = "Stopped because the sub-task was closed in the tracker."
    # An approval the bot does not take, and why.
    approval_stale: str = ("That approval was written before this plan reached the gate. Read the plan "
                           "above and approve again.")
    approval_braked: str = "Approved, but not implementing now: {why} Approve again once that is lifted."
    approval_slack_off: str = "Approval not taken: a reply in Slack does not approve; approve on the issue."
    approval_nobody: str = ("Approval not taken: nobody on the issue may approve it (no reporter to ask): "
                            "approve from the dashboard.")
    approval_not_allowed: str = "Approval not taken: only {who} may approve."
    approver_asked: str = "the person asked for it"
    approver_reporter: str = "the issue's reporter"
    approver_parent_reporter: str = "the parent's reporter"
    approver_named: str = "the named approvers"
    approver_or: str = " or "
    # The Slack alerts of a plan at the gate and of a closed analysis gate
    # (`slack_not_starting` also heads the gate's comment on the issue).
    slack_plan_waits: str = "The plan waits for approval by {who}: reply `{word}` {where}, or write what to change."
    slack_approver_any: str = "an approver"
    slack_where_thread: str = "in this thread (or on the issue)"
    slack_where_issue: str = "on the issue"
    slack_not_starting: str = "Not starting: {reason}"
    # A finding in Slack: its alert, how to decide it, and the replies.
    finding_overseer: str = "🌙 Overseer #{id} ({kind}): *{title}*"
    finding_suggestion: str = "🧭 Suggestion #{id} ({kind}): *{title}*"
    finding_issues: str = "Issues: {issues}."
    finding_hint: str = "Reply `{file}` to file it in the tracker, `{dismiss}` to drop it, or ask a question."
    finding_hint_inbox: str = "Reply here to ask; decide in the dashboard inbox."
    finding_filed: str = "📌 Filed: {outcome}"
    finding_dismissed: str = "🗑️ Dismissed."
    finding_already_filed: str = "Not dismissed: it is already filed ({outcome})."
    finding_not_team: str = "Only the team members the profile lists can file or dismiss a finding."
    finding_failed: str = "⚠️ Could not do it: {error}."
    finding_maybe_filed: str = "The issue may have been created anyway: check the tracker before trying again."
    # The account pool's alert ({runtime}: how the agent runtime names its accounts).
    account_rests: str = "⏸️ {runtime} account {account}: {what}; it rests until {until}."
    account_threshold: str = "its {window} usage reached the switch point"
    account_limit_hit: str = "hit its usage limit"
    account_none_left: str = "No other account is available: new work waits until then."
    # The channel's reminder of approved, unmerged PRs and the nightly list of candidates.
    merge_reminder_channel: str = "🔔 {tags} approved, not merged yet:"
    candidates: str = "🤖 Sub-tasks the bot could take — assign one to it to start:"
    # A finding the weekly critical review confirmed (`[slack] critical_channel`).
    critical_title: str = "🚨 Critical finding #{id}: *{title}*"
    critical_note: str = ("Found by the weekly review and confirmed by a second, independent check. "
                          "Details: finding #{id} in the dashboard, or ask the bot.")
    # The weekly review's list of findings that look no longer valid (the alert channel).
    stale_findings: str = ("🧹 Weekly review: these findings look no longer valid. Nothing was closed — "
                           "close the ones you agree with (reply in its thread, or the inbox):")
    # The direct message to the author of approved PRs (`merge_reminders_authors`).
    author_merge_reminder: str = ("🔔 Your PRs below are approved and wait for you: please test them "
                                  "and merge when ready.")
    # A job's failure, said on the issue and in the `job_failed` alert. The
    # English default is also the job's error and the outcome's reason,
    # which code reads (observer.FAILURE_CLASSES; a stuck one begins with
    # agent_stream.STUCK). `{repo}`: " (<repo>)" when the issue fans out
    # to several repos, else empty.
    internal_error: str = "internal error: {error}"
    planning_failed: str = "planning failed{repo}: {error}"
    analysis_failed: str = "technical analysis failed: {error}"
    tester_failed: str = "test writer failed: {error}"
    tester_stray: str = "the test writer changed files outside the test paths: {files}"
    implementation_failed: str = "implementation failed{repo}: {error}"
    fix_failed: str = "verification fix failed: {error}"
    verify_timeout: str = ("verification timed out (infrastructure, no fix turn — retry the job): "
                           "{commands}")
    verify_failed: str = "verification failed ({attempts} attempts): {commands}"
    verify_stuck_output: str = ("stuck: the fix turn left the verify output unchanged; "
                                "verification failed ({attempts} attempts): {commands}")
    verify_stuck_unchanged: str = ("stuck: the fix turn changed no file; verification failed "
                                   "({attempts} attempts): {commands}")
    policy_refused: str = "policy: {reason}"
    repo_gone: str = "repo `{repo}` is no longer registered"
    repo_unresolved: str = "repo could not be resolved (implement)"
    # A closed analysis gate (its "Not starting" line is `slack_not_starting`).
    # Its English reason is also the job's error.
    gate_recheck: str = "once this is fixed, comment on this sub-task and I will check again."
    gate_fix: str = "please fix the following, then comment on this sub-task and I will check again:"
    gate_more: str = "… and {n} more"
    gate_no_format: str = "the instance has no analysis format configured (analysis-format.toml)."
    gate_no_business: str = "{issue} has no business analysis (writing it is human work)."
    gate_no_criteria: str = "The business analysis of {issue} has no acceptance criteria."
    gate_open_questions: str = "The business analysis of {issue} still has open questions."
    gate_no_technical: str = "{issue} has no technical analysis."
    gate_link_business: str = "link it on {issue}, or title the page '{title}' in the {space} space"
    gate_link_technical: str = "link it on {issue}, or title the page '{title}'"
    gate_link_technical_parent: str = "link it on {issue} or {parent}, or title the page '{title}'"
    gate_question_owner: str = "{question} (owner: {owner})"
    # The approval gate's reminder and its release (`archbot sweep`).
    gate_reminder: str = ("The plan has been waiting for approval for {days} working days. "
                          "It is released after {expire}.")
    gate_expired: str = ("No approval for {days} working days — releasing this sub-task. "
                         "Assign it to me again to restart.")
    # Planning and implementing: what the bot says on the issue.
    pr_exists: str = ("I already opened a PR for this issue: {pr}\nTo re-plan, first close or merge "
                      "the existing PR.")
    pr_exists_many: str = ("I already opened PRs for this issue:\n{prs}\nTo re-plan, first close or "
                           "merge the existing PRs.")
    queued: str = ("Queued (position {position}) — {reason} The work starts by itself as soon as "
                   "this clears.")
    risky_plan: str = ("The plan touches high-risk paths ({paths}), so it needs a human approval even "
                       "on this tier.")
    replan_failed: str = "(could not update the plan{repo}: {error})"
    review_high: str = "Review rounds finished; HIGH-severity findings remain unresolved:"
    review_high_in_pr: str = ("Review rounds finished; HIGH-severity findings remain unresolved "
                              "(also listed in the PR description):")
    retry_braked: str = "Not retrying now: {reason} Try again once that is lifted."
    retrying: str = "Retrying {repos} with the approved plan."
    pr_already_open: str = "A PR is already open for this issue: {pr}"
    not_implementable: str = ("This issue is not in an implementable state; to make me run again, "
                              "assign the issue to someone else and then back to me.")
    risky_change: str = ("The change touches high-risk paths (risk class **{risk}**). It was not "
                         "pushed. Approve to open the PR (the change is re-checked first).")
    no_change: str = "No changes were needed."
    unresolved_findings: str = "Unresolved review findings:"
    pushed_branch: str = "Changes pushed to branch `{branch}`."
    parent_pointer: str = "PR opened for sub-task `{key}`: {pr}"
    transition_failed: str = "status transition failed (`{transition}`): {error}"
    worklog: str = "{name}: automated implementation run"
    restart_interrupted: str = ("My previous run was interrupted by a restart. To make me try again, "
                                "assign the issue to someone else and then back to me.")
    restart_report: str = "(A restart interrupted the rest of this run's report.)"
    # A platform message that decides something, left on the issue; a
    # reply in the bot's Slack thread, echoed there.
    message_dashboard: str = "Message from the dashboard:"
    message_cli: str = "Message from the CLI:"
    from_slack: str = "From Slack ({user}):"
    # Answers and revisions on the issue.
    need_repo: str = "I need a repo context to answer; could you add a component to the issue?"
    answer_failed: str = "(could not produce an answer: {error})"
    revision_no_repo: str = "(could not apply the revision: repo could not be resolved)"
    revision_failed: str = "(could not apply the revision: {error})"
    revision_run_failed: str = "Revision could not be applied: {error}"
    revision_risky: str = ("Revision not pushed: it touches high-risk paths and the plan was not "
                           "approved by a human.")
    revision_refused: str = "Revision not pushed: {reason}."
    # A write run answered `<blocked>`: the stop and the question to the reporter.
    blocked: str = "Stopped without a PR: the task cannot be done as specified."
    blocked_ask: str = ("please decide: answer in a comment and I will update the plan, or reply "
                        "`{word}` to have me try again as it is.")
    blocked_revision: str = "Revision not pushed: the request cannot be done as asked."
    blocked_revision_ask: str = "please decide in a comment; the PR stays as it is."
    # CI, on the issue, the PR and in Slack; the review of a person's PR.
    ci_gave_up: str = ("CI is still red on {pr} after {attempts} automatic fix attempts — a human "
                       "needs to take over.")
    pr_review: str = ("**{name} review** — findings under three lenses (correctness, consistency, "
                      "security). Advisory: the merge decision stays with the module owner.")
    pr_review_clean: str = ("**{name} review** — no findings under the three lenses (correctness, "
                            "consistency, security).")
    pr_review_security: str = "{name} review of {pr}:"
    pr_review_high: str = "High-severity findings on {pr}:"
    pr_review_approved: str = ("**{name} review** — approved: no finding of medium or high severity "
                               "under the three lenses (correctness, consistency, security). The "
                               "merge decision stays with the module owner.")
    pr_review_withdrawn: str = "{name} review: approval withdrawn, the latest change is not approvable."
    pr_review_closed: str = "Closed by the author's explanation:"
    # The answer to the author's explanation of a finding, in its thread.
    explanation_accepted: str = "Explanation accepted, the finding is closed for this PR: {reason}"
    explanation_rejected: str = "Explanation not accepted: {reason}"
    explanation_unchecked: str = "The explanation could not be checked; the finding stays open."
    explanation_security: str = ("A security finding is never closed by an explanation: a person must "
                                 "look at it, and the reviewers are asked.")
    # A person's PR the review hands to a person (policy [review]): the note
    # with its reasons and whom it asks.
    review_human: str = "**{name} review** — this PR needs a person's review: {reasons}."
    review_reason_size: str = "{lines} changed lines (limit {limit})"
    review_reason_important: str = "it changes important files ({paths})"
    review_reason_security: str = "security risk {score}/10 (threshold {threshold}): {reason}"
    review_reason_no_score: str = "the review gave no security score"
    review_reason_not_reviewed: str = "the automatic review failed ({error})"
    review_reason_security_finding: str = "the author explained a security finding"
    review_asked: str = "Review requested from {logins}."
    review_request_failed: str = "The review request to {logins} failed: please ask a reviewer."
    review_no_reviewer: str = "No eligible reviewer is configured for this repository."
    review_on_it: str = "A person has reviewed it already."
    # Deploy verification: the shipped issues' comment and the Slack alert.
    deploy_ok: str = "Deployed to {environment} and the smoke checks passed."
    deploy_failed: str = "Deployed to {environment} but smoke checks failed:"
    smoke_alert: str = "*{repo}* {environment} ({sha}): smoke checks failed"
    # The installation's alerts, in every project's channel.
    disk_full: str = "{mb} MB free on the {disk} disk: new agent work waits until there is room."
    disk_low: str = "Disk space is low after housekeeping: {disks}."
    disk_low_item: str = "{disk} {free} GB free of {total} GB ({share})"
    poll_down: str = ("{source} polling has failed for {minutes} min: no new {source} events reach "
                      "the bot. Last error: {error}")
    poll_up: str = "{source} polling works again."
    # The Assistant in Slack (a post of no project: the only project's text).
    assistant_busy: str = "(still answering the previous question here)"
    assistant_proposed: str = "proposed: {action} — confirm in the dashboard"
    assistant_braked: str = "(not answering now: {reason})"
    assistant_failed: str = "(could not answer: {error})"
    assistant_private_only: str = "I answer in private channels and direct messages only."
    # A finding filed in the tracker: the label of its evidence.
    finding_evidence: str = "Evidence:"

    @model_validator(mode="after")
    def _check(self) -> MessagesProfile:
        for key, text in self:
            allowed = _placeholders(type(self).model_fields[key].default)
            try:
                unknown = _placeholders(text) - allowed
            except ValueError as exc:
                raise ValueError(f"messages.{key}: {exc}") from exc
            if unknown:
                raise ValueError(f"messages.{key}: unknown placeholders {sorted(unknown)}; "
                                 f"allowed: {sorted(allowed)}")
        return self


def english(key: str, **fields) -> str:
    """`[messages]` `key`'s English default, filled in: the text code keeps
    and reads (a job's error, an outcome's reason) where a person reads the
    project's."""
    return MessagesProfile.model_fields[key].default.format(**fields)
