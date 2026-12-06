"""The project profile (`profile.toml`) — everything organization-specific, as data.

The package itself knows no organization: no tracker workflow names, labels or
custom field ids, no ecosystem map, no PR template, no reply language. All of
that is a project's configuration, versioned in the database together with
its harness (harness.py, projects.py). A profile directory
(`ARCHBOT_PROFILE_DIR`) seeds an empty database, and it is the layout
`archbot project import` / `export` read and write:

    <profile>/
      profile.toml            name, tracker names + project_keys, approval words,
                              tiers, fields, language, privacy, [slack] channel,
                              [knowledge] spaces, [pr] labels, [messages] comment texts
      policy.toml             (optional) risk, limits, flow, insights (policy.py)
      analysis-format.toml    (optional) headings + table columns of analysis pages
                              (analysis_format.py)
      pool.toml               (optional) the repository pool — import / export only
      harness/
        guidance.md           the agent's global guidance (its own "CLAUDE.md")
        pr-template.md        PR body layout with {placeholders}
        agents.toml           the project's agent roles, [agents.<role>] (agent_roles.py)
        skills/<name>/…       injected into every worktree as .claude/skills/<name>
        rules/<name>.md       injected as .claude/rules/<name>.md

This module models `profile.toml`: the tables `[tracker]`, `[pr]`, `[slack]`,
`[knowledge]`, `[intake]`, `[privacy]`, with `[messages]` (profile_messages.py)
and the analysis format as members of `Profile`. A key in a project's file that
belongs in the instance (instance.py) fails the write, naming where it belongs
(`MISPLACED`, policy.MISPLACED). `parse_profile` reads `profile.toml` +
`analysis-format.toml` from their texts (a revision's snapshot).

`archbot/default_profile/` is the neutral file set the package ships with (the
tests and `simulate` run against it); an organization keeps its own outside
this repository (examples/acme shows the layout).
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .analysis_format import AnalysisFormat
from .policy import refuse_misplaced
from .profile_messages import MessagesProfile
from .redact import PrivacyRules

DEFAULT_PROFILE_DIR = Path(__file__).parent / "default_profile"

# Placeholders `render_pr_body` substitutes in the PR template, every one
# required; `{user_story}` (the business analysis's) is optional.
PR_PLACEHOLDERS = ("{migration_banner}", "{title}", "{tracker_lines}", "{summary}",
                   "{migration_files}", "{extras}")


class TrackerProfile(BaseModel):
    # The tracker project keys of this project: the poller watches them (the
    # union over all projects), `doctor` checks access, the nightly scan reads them.
    project_keys: list[str] = Field(default_factory=list)
    # Workflow transition NAMES the bot fires on the sub-task: `start` when
    # implementation begins, `review` when the PR is open.
    transitions: dict[str, str] = Field(default_factory=lambda: {"start": "Start", "review": "Review"})
    # Words that approve an awaiting plan (whole words, case-insensitive) and
    # prefixes that approve with any suffix ("start" -> "starting").
    approval_words: list[str] = Field(default_factory=list)
    approval_prefixes: list[str] = Field(default_factory=list)
    # Words that make a short comment with an approval word NOT an approval
    # ("ok but …"; whole words, case-insensitive) — it is plan feedback then.
    approval_vetoes: list[str] = Field(default_factory=list)
    # Who may approve by a comment: "asked" (the person the bot asks — the
    # parent's reporter, else the sub-task's), "reporter" (the sub-task's),
    # "parent_reporter", or account ids; empty = anyone. A Slack reply counts
    # as the tracker account `[slack] people` maps its user to. The
    # dashboard's Approve button is not affected.
    approvers: list[str] = Field(default_factory=list)
    # Whether a reply in the bot's Slack thread (echoed onto the issue) may approve.
    slack_approves: bool = True
    # Tiers: the PARENT's issue type -> hotfix; a label on the sub-task -> chore.
    hotfix_issue_types: list[str] = Field(default_factory=list)
    chore_labels: list[str] = Field(default_factory=list)
    # A label or priority that raises the self-review effort.
    security_labels: list[str] = Field(default_factory=list)
    high_review_priorities: list[str] = Field(default_factory=list)
    # Custom field ids: business_analysis / technical_analysis (URL fields read
    # off the parent issue).
    fields: dict[str, str] = Field(default_factory=dict)
    # Approval-gate SLA in working days: reminder, then the job is released
    # (and the `stop` transition, when configured, moves the sub-task back).
    gate_remind_days: int = 2
    gate_expire_days: int = 5

    @model_validator(mode="after")
    def _check(self) -> TrackerProfile:
        for key in ("start", "review"):
            if not self.transitions.get(key):
                raise ValueError(f"tracker.transitions.{key} is required")
        if not self.approval_words:
            raise ValueError("tracker.approval_words must not be empty")
        return self

    def approval_regex(self) -> re.Pattern[str]:
        words = [re.escape(w) for w in self.approval_words]
        words += [re.escape(p) + r"\w*" for p in self.approval_prefixes]
        return re.compile(r"\b(?:" + "|".join(words) + r")\b", re.IGNORECASE)

    def veto_regex(self) -> re.Pattern[str] | None:
        if not self.approval_vetoes:
            return None
        words = [re.escape(w) for w in self.approval_vetoes]
        return re.compile(r"\b(?:" + "|".join(words) + r")\b", re.IGNORECASE)

    def is_hotfix_type(self, issue_type: str | None) -> bool:
        return (issue_type or "").lower() in {t.lower() for t in self.hotfix_issue_types}

    def has_chore_label(self, labels: list[str]) -> bool:
        return bool({lbl.lower() for lbl in labels} & {c.lower() for c in self.chore_labels})

    def has_security_label(self, labels: list[str]) -> bool:
        return bool({lbl.lower() for lbl in labels} & {c.lower() for c in self.security_labels})

    def is_high_review_priority(self, priority: str | None) -> bool:
        return (priority or "").lower() in {p.lower() for p in self.high_review_priorities}


class SlackProfile(BaseModel):
    """The project's Slack channel and which alerts go there (slack.py)."""

    channel: str = ""                     # channel id (C…); empty = no alerts
    alerts: list[str] = Field(default_factory=lambda: [
        "job_failed", "gate_closed", "decision", "security_high", "ci_red", "smoke_failed",
        "insight_high", "account_limit", "poll_down", "disk_low"])
    mirror_comments: bool = True          # the bot's tracker comments also under the item's thread
    # Tracker account id -> Slack user id: whom the bot tags in Slack (the
    # person it asks at the approval gate) and who a Slack reply is when
    # `[tracker] approvers` decides whose approval counts.
    people: dict[str, str] = Field(default_factory=dict)
    # A reply in a finding's Slack thread that is one of these words, from one
    # of `people`'s Slack users, files the finding as a tracker issue or
    # dismisses it; empty = off (a reply is a question to the Slack role).
    finding_file_words: list[str] = Field(default_factory=list)
    finding_dismiss_words: list[str] = Field(default_factory=list)
    # Slack users tagged in the nightly reminder of the bot's PRs that are
    # approved but not merged (`archbot sweep`); empty = no reminder.
    merge_reminders: list[str] = Field(default_factory=list)
    # The same reminder as a direct message to the person who asked for the
    # work (the one asked to approve its plan, `ask_whom`), when `people`
    # maps them; off by default.
    merge_reminders_dm: bool = False
    # The people's own PRs that are approved with no change request standing:
    # a polite direct message to the author (their GitHub login mapped by
    # `[pr] github_users`, then `people`) to test and merge them; off by default.
    merge_reminders_authors: bool = False
    # The weekly critical review's channel (insights.critical_review): a
    # finding confirmed critical by two independent runs is posted there;
    # empty = off.
    critical_channel: str = ""


class IntakeProfile(BaseModel):
    """`[intake]` (intake.py): new tracker issues the project's `jql` matches
    — e.g. support tickets another system filed into the tracker — get one
    read-only first look posted on the issue (empty `jql` = off); and the
    nightly list of sub-tasks the bot could take (`candidates_jql`)."""

    model_config = ConfigDict(extra="forbid")

    jql: str = ""
    per_day: int = Field(10, ge=0)       # first looks a day at most (cost)
    since_days: int = Field(2, ge=1)     # only issues created this recently: turning it on triages no backlog
    # Sub-tasks a person may hand to the bot, listed nightly in the project's
    # Slack channel (`archbot sweep`): those this query finds whose
    # repository has verify commands and whose parent links a business
    # analysis. Empty = off.
    candidates_jql: str = ""


class KnowledgeProfile(BaseModel):
    """The knowledge layer (knowledge.py). `confluence_spaces`: the space keys
    copied read-only into the knowledge folder (empty = no Confluence copy;
    personal `~` spaces are refused)."""

    confluence_spaces: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check(self) -> KnowledgeProfile:
        if any(k.startswith("~") for k in self.confluence_spaces):
            raise ValueError("knowledge.confluence_spaces: personal spaces are never synced")
        return self


class PrProfile(BaseModel):
    """Labels the PR body renderer needs besides the template file."""

    template: str = "pr-template.md"     # the template's path in the harness
    migration_banner: str = "**CONTAINS A MIGRATION**"
    none: str = "None"
    parent_label: str = "Parent"
    business_analysis_label: str = "Business analysis"
    technical_analysis_label: str = "Technical analysis"
    extras_heading: str = "## Additional notes"
    # A change touching one of `ui_paths` (globs) is a UI change. With
    # `screenshots` the screenshotter role renders it and the PNGs go to the
    # tracker issue (engine._screenshots); a UI change without them (off, or
    # none taken) gets `screenshot_note` in the PR body and the completion
    # comment.
    ui_paths: list[str] = Field(default_factory=list)
    screenshots: bool = False
    screenshot_note: str = "UI change: add screenshots."
    # The bot's PRs open as drafts; false: ready for review (the bot still
    # never merges).
    draft: bool = True
    # Whose GitHub review a PR asks for: the person asked for the work
    # (engine.tracker_io.ask_whom) as `github_users` maps their tracker account id to
    # a GitHub login, else `default_reviewers` (logins); none = no request.
    github_users: dict[str, str] = Field(default_factory=dict)
    default_reviewers: list[str] = Field(default_factory=list)


class Profile(BaseModel):
    # Required: an empty database's project is keyed by it (projects.py).
    name: str = Field(min_length=1)
    # Language the agent writes user-facing text in (replies, plan summaries).
    language: str = "English"
    tracker: TrackerProfile
    pr: PrProfile = Field(default_factory=PrProfile)
    messages: MessagesProfile = Field(default_factory=MessagesProfile)
    privacy: PrivacyRules = Field(default_factory=PrivacyRules)
    slack: SlackProfile = Field(default_factory=SlackProfile)
    knowledge: KnowledgeProfile = Field(default_factory=KnowledgeProfile)
    intake: IntakeProfile = Field(default_factory=IntakeProfile)
    analysis: AnalysisFormat | None = None


# Keys that belong outside profile.toml, most in the instance file set (a
# profile holding one is refused, naming where the key belongs).
MISPLACED = {
    "agents": "harness/agents.toml",
    "timezone": "instance.toml",
    "origins": "instance.toml [origins]",
    **{f"slack.{k}": "instance.toml [slack]"
       for k in ("ignore_channels", "backfill_days", "files", "mask", "patterns")},
    "slack.digest": "instance.toml [slack] digest_channel",
    "knowledge.refresh_hours": "instance.toml [schedule]",
}


def parse_profile(texts: dict[str, str]) -> Profile:
    """A profile from the texts of `profile.toml` and the optional
    `analysis-format.toml`, by file name. Raises ValueError on anything
    missing or malformed — the bot must not run on a half-configured profile."""
    if "profile.toml" not in texts:
        raise ValueError("profile.toml is required")
    data = tomllib.loads(texts["profile.toml"])
    refuse_misplaced(data, MISPLACED)
    analysis = texts.get("analysis-format.toml")
    return Profile(
        name=data.get("name", ""),
        language=data.get("language", "English"),
        tracker=TrackerProfile(**data.get("tracker", {})),
        pr=PrProfile(**data.get("pr", {})),
        messages=MessagesProfile(**data.get("messages", {})),
        privacy=PrivacyRules(**data.get("privacy", {})),
        slack=SlackProfile(**data.get("slack", {})),
        knowledge=KnowledgeProfile(**data.get("knowledge", {})),
        intake=IntakeProfile(**data.get("intake", {})),
        analysis=AnalysisFormat(**tomllib.loads(analysis)) if analysis is not None else None,
    )


def render_pr_body(profile: Profile, template: str, *, title: str, tracker_lines: str,
                   summary: str, migration_files: list[str], extras: list[str],
                   user_story: str = "") -> str:
    """Fill the PR template (the harness's, harness.py) with the profile's
    labels. Plain substitution (no format-string parsing, so a template may
    contain braces of its own)."""
    banner = f"{profile.pr.migration_banner}\n\n" if migration_files else ""
    files = ", ".join(f"`{f}`" for f in migration_files) if migration_files else profile.pr.none
    extra = f"{profile.pr.extras_heading}\n\n" + "\n\n".join(extras) if extras else ""
    body = template
    for key, value in (
        ("{migration_banner}", banner), ("{title}", title), ("{tracker_lines}", tracker_lines),
        ("{summary}", summary.strip()), ("{migration_files}", files),
        ("{user_story}", user_story.strip() or profile.pr.none), ("{extras}", extra),
    ):
        body = body.replace(key, value)
    return body.strip()
