"""Domain models shared across the bot."""

from __future__ import annotations

import enum
from datetime import UTC, date, datetime, time, timedelta
from typing import Literal

from pydantic import BaseModel, Field


def utcnow() -> datetime:
    return datetime.now(UTC)


def day_range(day: date, tz) -> tuple[str, str]:
    """Slack ts bounds of a calendar day in `tz`."""
    start = datetime.combine(day, time.min, tzinfo=tz)
    return f"{start.timestamp():.6f}", f"{(start + timedelta(days=1)).timestamp():.6f}"


class Phase(str, enum.Enum):
    """Lifecycle of a single job (one issue being worked)."""

    # Admitted later: waits for a work cap, the pause switch or the daily
    # token ceiling (Job.queue_reason), then starts planning by itself.
    QUEUED = "queued"
    PLANNING = "planning"
    AWAITING_APPROVAL = "awaiting_approval"
    IMPLEMENTING = "implementing"
    PR_OPEN = "pr_open"
    DONE = "done"
    ERROR = "error"


# A job live or holding its slot: what a stop (`engine.ui_stop`) or taking the
# bot off its sub-task ends.
ACTIVE_PHASES = (Phase.QUEUED, Phase.PLANNING, Phase.AWAITING_APPROVAL, Phase.IMPLEMENTING)
# A job whose run is over, with or without a PR.
TERMINAL_PHASES = (Phase.DONE, Phase.ERROR)


class TriggerKind(str, enum.Enum):
    ASSIGNED = "assigned"                # sub-task assigned to the bot -> plan (+ implement if no gate)
    COMMENT_MENTION = "comment_mention"  # @mention in a comment -> converse / revise PR
    DEQUEUED = "dequeued"                # internal: a queued job got its slot -> plan
    UNASSIGNED = "unassigned"            # the bot taken off the sub-task -> stop its unfinished jobs
    CLOSED = "closed"                    # a person closed the sub-task (done / cancelled) -> the same


class Comment(BaseModel):
    id: str
    body: str
    user_name: str | None = None
    user_id: str | None = None  # Jira comment author accountId
    created_at: datetime | None = None
    by_bot: bool = False        # the bot's own comment (its account wrote it)


class Person(BaseModel):
    """A tracker user the bot may address in a comment (a mention) — never
    one it assigns anything to."""

    account_id: str
    name: str | None = None  # display name, only for the mention's fallback text


class IssueContext(BaseModel):
    """Everything the agent needs to understand an issue."""

    id: str
    identifier: str            # e.g. PROJ-123
    title: str
    description: str = ""
    url: str = ""
    state: str | None = None
    labels: list[str] = Field(default_factory=list)
    # Jira components (repo mapping, see jira_client.resolve_components).
    components: list[str] = Field(default_factory=list)
    issue_type: str | None = None  # Jira issuetype name (e.g. "Sub-task", "Hotfix")
    priority: str | None = None  # Jira priority name (e.g. "Highest")
    # Who reported this issue: the person a question about it goes to (see
    # engine.tracker_io.ask_whom — the parent's reporter first). Never rendered into a
    # prompt.
    reporter: Person | None = None
    # Its assignee's accountId — "" when unassigned, None when the tracker
    # did not say (a stand-in) — and whether its status is in the done
    # category (done / cancelled): a sub-task taken back or closed is not
    # started.
    assignee_id: str | None = None
    closed: bool = False
    # The PARENT's analysis page links (the profile's `tracker.fields`
    # custom fields), populated only when this IssueContext IS a fetched
    # parent — see engine.Engine.parent_context. Unset on the sub-task's own
    # context.
    business_analysis_url: str | None = None
    technical_analysis_url: str | None = None
    comments: list[Comment] = Field(default_factory=list)
    parent: dict | None = None  # {id, identifier, title, url, issue_type}
    # [{id, identifier, title, description, url, state, labels}] — this
    # issue's OWN Jira subtasks; unused by the engine (the bot's unit of work
    # is a single sub-task, which never has subtasks of its own), kept for
    # the dashboard API.
    sub_issues: list[dict] = Field(default_factory=list)
    attachments: list[dict] = Field(default_factory=list)  # [{id, title, url}]
    # Downloaded inline screenshots (attachments.py): attachment id ->
    # worktree-relative path. `local_images` (the paths) is rendered as an
    # <images> hint so the agent opens them with Read; the id keys let a
    # later phase re-download into a fresh worktree after the text was
    # already localized.
    image_map: dict[str, str] = Field(default_factory=dict)
    local_images: list[str] = Field(default_factory=list)
    # Compiled by the orchestrator (workpackage.py), never read from the
    # tracker: the analysis pages / recent context, and the acceptance
    # criteria table with ids. Rendered into every phase prompt.
    work_package: str = ""
    acceptance_criteria: str = ""


class TriggerEvent(BaseModel):
    kind: TriggerKind
    issue_id: str
    # The issue's tracker key (e.g. PROJ-12) when the producer knows it: an
    # issue without a job is routed to the project listing its prefix
    # (projects.for_issue).
    issue_key: str | None = None
    # For COMMENT_MENTION: the comment that addressed the bot.
    comment_id: str | None = None
    comment_body: str | None = None
    # Whether the comment actually @-mentioned the bot. Approval of an awaiting
    # plan works without a mention; conversation/revision requires one.
    mentioned: bool = True
    # Internal: the steering path already ran the duplicate check on this
    # comment before falling back to the normal path (never set by a webhook).
    deduped: bool = False
    # The dashboard's explicit intent: True = its Approve button, False = its
    # message box (feedback — never an approval, whatever the words). None =
    # a tracker comment, judged by its text (engine.approvals._is_approval).
    approval: bool | None = None
    # The dashboard's "after this step": a steering message waits for the
    # live run to finish and is answered then, instead of interrupting it.
    after_step: bool = False
    # Set by the poller: a stable id of the tracker change behind the event
    # (e.g. "jira:comment:<id>") — the event store's dedup key, so a change
    # seen by two overlapping polls is handled once.
    delivery_id: str | None = None
    # Where the comment was written, set by its producer (never inferred
    # from the text): "jira" — a tracker comment (a Slack thread reply too:
    # it is echoed onto the issue first) — or the platform, "dashboard" /
    # "cli": the message and the agent's answer stay in the job's
    # conversation, only decisions reach the issue.
    origin: Literal["jira", "dashboard", "cli"] = "jira"
    # When the tracker comment was written (its producer's timestamp): an
    # approval written before the plan reached the gate never approves it.
    created_at: datetime | None = None
    # The tracker comment's author (accountId) — who may approve
    # (profile `[tracker] approvers`).
    author_id: str | None = None
    # A reply in the bot's Slack thread: its Slack user (mapped to a tracker
    # account by the profile's `[slack] people`).
    slack_user: str | None = None


class GitHubEvent(BaseModel):
    """A classified GitHub webhook delivery (github_webhook.parse). Only the
    fields the factory acts on; the raw payload is recorded in the event
    store, never passed around."""

    delivery_id: str
    kind: str                       # e.g. "pull_request.opened", "check_suite.completed"
    repo: str                       # "owner/name"
    origin: str = "unknown"         # agent | human | tool | unknown
    pr_number: int | None = None
    pr_url: str | None = None
    head_ref: str | None = None
    head_sha: str | None = None
    base_ref: str | None = None
    author: str | None = None
    title: str | None = None
    draft: bool = False
    merged: bool = False
    conclusion: str | None = None   # CI: success | failure | …
    additions: int | None = None
    deletions: int | None = None
    # pull_request_review: the review's id, state, body and author.
    review_id: int | None = None
    review_state: str | None = None
    review_body: str | None = None
    actor: str | None = None
    # GitHub's author_association of the review (OWNER / MEMBER /
    # COLLABORATOR / CONTRIBUTOR / NONE …).
    actor_association: str | None = None


class DeployEvent(BaseModel):
    """A deploy notification (`/webhook/deploy`, generic shape — adapt the
    deploy tool's webhook to it)."""

    delivery_id: str
    repo: str                       # registered repo key or "owner/name"
    environment: str = "test"
    status: str                     # started | success | failure
    sha: str | None = None
    url: str | None = None          # base URL of the deployed service
    issues: list[str] = Field(default_factory=list)  # tracker keys shipped


class RunUsage(BaseModel):
    """What ONE agent run reported in its final `result` event. Every field
    is optional by construction: a steered/timed-out run emits no result event
    at all, and the CLI may omit individual keys — missing values degrade to
    0 (counters) or None (cost/duration/turns), never to an error."""

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    cost_usd: float | None = None
    duration_ms: int | None = None
    num_turns: int | None = None


class JobUsage(BaseModel):
    """Accumulated usage — of a whole job, of one of its phases, or of a
    workspace-level aggregate (`/api/usage`). Purely informational: no flow is
    ever gated on it."""

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    cost_usd: float = 0.0
    duration_ms: int = 0
    runs: int = 0

    def add(self, other: RunUsage | JobUsage) -> None:
        """Fold one run's usage — or another accumulated total — in place.
        The single accumulation rule, shared by the engine and the API."""
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens
        self.cache_read_tokens += other.cache_read_tokens
        self.cache_creation_tokens += other.cache_creation_tokens
        self.cost_usd += other.cost_usd or 0.0
        self.duration_ms += other.duration_ms or 0
        self.runs += other.runs if isinstance(other, JobUsage) else 1


# Routine names of the intelligence loops, keyed by the phase their runs record.
_LOOP_ROUTINES = {"scan": "nightly_scan", "deep_analysis": "deep_analysis",
                  "insight": "weekly_insight", "slack_answer": "slack_answer"}
LOOP_JOB_PREFIX = "insight:"      # job ids of the loops (see analyst_run.loop_job)


def has_tracker_issue(job_id: str) -> bool:
    """False for the jobs that run without a tracker issue behind them: the
    intelligence loops and the mandatory reviews of human PRs."""
    return not job_id.startswith((LOOP_JOB_PREFIX, "pr:"))


def usage_routine(job_id: str, phase_name: str) -> str:
    """The kind of work a run belongs to, derived from the job id and the
    phase: a loop (nightly scan, deep analysis, weekly insight, Slack answer),
    the mandatory review of a human PR, a technical analysis, or — everything
    else — work on a sub-task (plan, implement, fix, review, revise, reply)."""
    if job_id.startswith(LOOP_JOB_PREFIX):
        return _LOOP_ROUTINES.get(phase_name, phase_name)
    if job_id.startswith("pr:"):
        return "pr_review"
    return "technical_analysis" if phase_name == "technical_analysis" else "subtask"


class IntegrityFlag(BaseModel):
    """One test-integrity flag computed in code from a change's diff
    (verifier.integrity_flags): its kind, the file, and what was found."""

    kind: str
    path: str
    detail: str = ""


class DependencyChange(BaseModel):
    """One dependency change computed in code from a change's diff
    (verifier.dependency_changes): its kind (added / changed / removed /
    lockfile), the
    file, and for a manifest's dependency its name, spec and, when changed,
    the spec before."""

    kind: str
    path: str
    name: str = ""
    spec: str = ""
    old: str = ""


class Screenshot(BaseModel):
    """One screenshot of a UI change that code kept (engine._screenshots):
    its file in the job's shots dir and the screenshotter's caption."""

    file: str
    caption: str


class PrReview(BaseModel):
    """What the factory review of a human / tool PR (the `pr:` job) keeps
    from one review of the PR to the next (engine._review_pr)."""

    # The reasons of the last note that handed the PR to a person (their
    # kinds): the same ones are not posted again on the next push.
    noted: list[str] = Field(default_factory=list)
    # The bot's own APPROVE review while it may still stand (dismissed when
    # a later review is not approvable).
    approval_id: int | None = None
    # The reviewer's security score (1-10) of the last agent review; None
    # when it gave none or a malformed one.
    security: int | None = None
    # The last review's inline comments: comment id -> the finding it
    # carries (the author answers in its thread).
    threads: dict[str, str] = Field(default_factory=dict)
    # [finding, reason]: findings the author's explanation closed for this
    # PR (an independent check accepted it); later re-reviews are told.
    closed: list[list[str]] = Field(default_factory=list)


class Job(BaseModel):
    """Persisted state for one (issue, repo) being worked. An issue with
    several Jira components fans out into one job per repo."""

    id: str                     # f"{issue_id}:{repo_key}" for repo jobs;
                                # == issue_id for the repo-less waiting job
    issue_id: str
    issue_identifier: str
    # The project the job works in (projects.py); "" = the installation's
    # own (the Slack role's runs).
    project: str = ""
    title: str = ""
    issue_url: str | None = None
    repo_key: str | None = None
    base_branch: str = "test"
    # Branch the PR is opened INTO (decided at plan time: the repo's
    # pr_base/base_branch). Never pushed onto.
    pr_base: str | None = None
    branch: str | None = None
    phase: Phase
    # The tracker's start transition went through for this job: a
    # re-approval (after `<blocked>`, at the high-risk gate) or an ERROR retry
    # never fires it again (the issue is in progress already).
    started: bool = False
    # The workflow tier's name at admission (chore / standard / hotfix) — a
    # label for queries; the engine resolves the tier from the issue on every
    # dispatch. None for jobs that are not sub-task work.
    tier: str | None = None
    plan_text: str | None = None
    # The planner's open questions (its last `<questions>` block, parsed in
    # code). Non-empty holds the job at the approval gate whatever the tier.
    questions: list[str] = Field(default_factory=list)
    # A write run's `<blocked>` reason while it holds the job at the gate
    # (engine._block); cleared by the re-plan or the next implement run.
    blocked: str | None = None
    # The analysis gates (technical_analysis.GateClosed) stopped this job:
    # a later human comment on the sub-task re-runs admission and the gates.
    analysis_gate_closed: bool = False
    # The bot picked this job's repo itself — no component placed the
    # sub-task (engine._pick_repos): the line naming the repo and why, shown
    # on the plan comment. It holds the plan at the gate whatever the tier.
    repo_picked: str | None = None
    summary: str | None = None
    changed_files: list[str] = Field(default_factory=list)
    # Live agent progress: thinking / tool-use / text steps captured per phase.
    steps: list[dict] = Field(default_factory=list)
    pr_url: str | None = None
    error: str | None = None
    # Verify loop bookkeeping: failed rounds this run (0 = passed first try or
    # no verify configured) and the last joined failure tail (dashboard drawer).
    verify_attempts: int = 0
    verify_failed: str | None = None
    # The last verify round's failures that the base commit has too (joined
    # like verify_failed): failing before this change, never fed to a fix turn.
    verify_preexisting: str | None = None
    # Self-review bookkeeping: the reviewer's last verdict ("OK"/"FIX") and the
    # findings left unresolved when rounds ran out (dashboard drawer); the
    # findings the refute pass refuted ([finding, reason], PR body); the
    # first pass's finding count and how many of its confirmed ones the fix
    # rounds cleared (job outcome).
    review_verdict: str | None = None
    review_findings: str | None = None
    review_refuted: list[list[str]] = Field(default_factory=list)
    review_found: int = 0
    review_fixed: int = 0
    # The commit `review_findings` refer to (their file:line): the head pushed
    # after the self-review, the checked-out PR head of a mandatory review;
    # None while the last review has not reached the PR. At merge the
    # findings are checked against what changed since (finding resolution).
    review_sha: str | None = None
    # Why the last reviewer run gave no review (it failed — the token
    # ceiling, stuck, a timeout, a CLI error — or returned nothing): the
    # change is "not reviewed", never OK (PR body, completion message,
    # outcome reason). None when it ran or was skipped by design.
    not_reviewed: str | None = None
    # The factory review of a human / tool PR across its re-reviews.
    pr_review: PrReview = Field(default_factory=PrReview)
    # Policy bookkeeping (policy.py): a human approved the plan at the gate
    # (auto-approved tiers leave it False), and the risk class / size of the
    # last diff checked before finalize.
    human_approved: bool = False
    # Test-pattern files the change touches (from the diff at the policy gate).
    test_files: list[str] = Field(default_factory=list)
    # Test integrity of the last verified state (engine._test_integrity): the
    # flags from the change's diff against its base commit, and the verify
    # commands that pass at base but fail when the base commit's tests run
    # against this change's source (joined like verify_failed).
    test_integrity: list[IntegrityFlag] = Field(default_factory=list)
    base_tests_failed: str | None = None
    # The direct dependencies the same diff adds or re-specifies in its
    # manifests, and its lockfiles changed without their manifest
    # (engine._test_integrity): a fact for the reviewer and the PR body.
    dependency_changes: list[DependencyChange] = Field(default_factory=list)
    # The policy gate's note when the diff is over `max_diff_lines` but within
    # its stretch (a PR still opens, marked over the limit); None otherwise.
    oversize: str | None = None
    # The separate test writer (engine._test_writer): its commit in the
    # worktree, the test files it wrote that the implementer sees (read-only
    # for it) and the new ones held back in the job's hidden dir, and the
    # hidden run's failures on the last verified state (joined like
    # verify_failed): held-back tests that fail while the visible ones pass.
    tester_commit: str | None = None
    tester_files: list[str] = Field(default_factory=list)
    hidden_tests: list[str] = Field(default_factory=list)
    hidden_tests_failed: str | None = None
    # Held-back tests restored into the change under another name because
    # the implementer wrote its own file at their path {path: restored as}
    # (verifier.heldback_path); both files stay.
    hidden_renamed: dict[str, str] = Field(default_factory=dict)
    # The screenshots of a UI change (profile `[pr] screenshots`,
    # engine._screenshots): the PNGs code kept from the screenshotter's run —
    # once the PR is open, those uploaded to the tracker issue —, else why
    # there are none (None: none were due).
    screenshots: list[Screenshot] = Field(default_factory=list)
    screenshots_missing: str | None = None
    # The tracker attachment ids of the screenshots last uploaded (a
    # revision's replace them).
    screenshot_attachments: list[str] = Field(default_factory=list)
    # Work package (workpackage.py), compiled at plan time and re-attached to
    # the issue on every later phase: prompt text, criteria table + ids, and
    # the manifest of what was supplied (written on every run row).
    work_package: str | None = None
    criteria: str | None = None
    criteria_ids: list[str] = Field(default_factory=list)
    # The business analysis's user story (the PR body's), "" when none.
    user_story: str = ""
    criteria_covered: list[str] = Field(default_factory=list)
    # The reviewer's per-criterion verdict {id: [met|not_met|unclear,
    # evidence]} and the overall pass / fail / incomplete.
    criteria_verdicts: dict[str, list[str]] = Field(default_factory=dict)
    criteria_verdict: str | None = None
    # PR shepherd: CI fix turns spent, head shas already handled (CI red /
    # merge proposal), and whether a merge was proposed for the current head.
    # Approval-gate SLA: when the job started waiting, and whether the
    # reminder went out.
    gate_since: datetime | None = None
    # Whom the bot asked to approve when the job reached the gate
    # (`engine.tracker_io.ask_whom`): `[tracker] approvers = ["asked"]` holds to this
    # account even if a reporter changes afterwards.
    asked_id: str | None = None
    gate_reminded: bool = False
    # Work queue: when the job was queued and what it waits for.
    queued_at: datetime | None = None
    queue_reason: str | None = None
    ci_fix_attempts: int = 0
    ci_seen_shas: list[str] = Field(default_factory=list)
    merge_proposed_sha: str | None = None
    context_manifest: dict = Field(default_factory=dict)
    risk_class: str | None = None
    # Why the risk class is high: the high-risk paths and the content rules'
    # hits (`path: matched text`) of the finished change (engine._policy_gate).
    risk_reasons: list[str] = Field(default_factory=list)
    diff_lines: int | None = None
    # What a regression replay of the job needs (replay.py): the issue and
    # its parent as the plan read them (masked; `{issue, parent}`), and the
    # commit the implementation started from.
    snapshot: dict | None = None
    base_sha: str | None = None
    # Agent usage (tokens/cost/duration), accumulated per runner call. JSON-only
    # fields (no table columns). Phase keys: planning/replan/implementing/
    # fix/review/revise/reply/steer.
    usage_total: JobUsage = Field(default_factory=JobUsage)
    usage_by_phase: dict[str, JobUsage] = Field(default_factory=dict)
    # One persistent agent session per issue (resumed across phases/comments).
    agent_session_id: str | None = None
    last_seen_comment_id: str | None = None
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class AgentResult(BaseModel):
    # The model that actually ran (CLI init / result event, else the requested
    # one; None = the CLI default) and the credential label the runner used.
    model: str | None = None
    account: str = "a1"
    ok: bool
    text: str = ""
    error: str | None = None
    # Agent session id, so later phases/comments on the same issue can resume.
    session_id: str | None = None
    # Usage from this run's `result` event; None when the run produced none
    # (steered, timed out, or non-JSON output).
    usage: RunUsage | None = None
    # What this run was given (recorded on the run for the dashboard's
    # context view): the system prompt, the user prompt, the tool list.
    system_prompt: str | None = None
    prompt: str | None = None
    tools: str | None = None
    # The harness revision the run was built from (harness.py).
    harness_rev: int | None = None
    # The run's id (RunHandle.run_id), stamped by the engine: its `runs` row
    # and its conversation messages share it.
    run_id: str | None = None


class SandboxResult(BaseModel):
    ok: bool
    branch: str
    workdir: str
    changed_files: list[str] = Field(default_factory=list)
    committed: bool = False
    pushed: bool = False
    error: str | None = None
