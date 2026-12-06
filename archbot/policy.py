"""Factory policy — every brake and gate decision is code over data.

The data is the project's `policy.toml` (versioned in the database with the
rest of its configuration, harness.py; optional: missing file = the defaults
below) and, for what the installation shares, the instance's `instance.toml`
(`[limits]` → GlobalLimits, `[accounts]`; instance.InstanceConfig). Pure
functions only; the engine calls them and owns the side effects (comments,
events, job state).

- Risk class from touched paths: `high` if any path matches a high pattern,
  `low` if every path matches a low pattern, otherwise `medium`.
- Classes listed in `require_approval` need a human-approved plan: a tier
  that would auto-approve is overridden when the PLAN already names such a
  path, and a diff that touches one without approval is parked for approval
  instead of becoming a PR.
- Limits: the project's diff size (changed lines and files), tokens per job
  and per-repository work caps (`[limits.repo.<repo_key>]`); the instance's global work caps on
  agent PRs and factory reviews, the daily token ceiling and auto-issues;
  limits.py counts and overrides them.
- Agent account pool: per-account utilization switch points and the cool-down
  (the instance's `[accounts]`, accounts.py).
- Paths the implementer must never write (e.g. CI workflows).
- When the separate test writer runs (`[flow] test_writer`, needs_test_writer).
- The factory review of human / tool PRs (`[review]`): which bases it takes
  on, the PRs it hands to a person without an agent run (human_review_reasons),
  the security score that asks for one too, and whom it asks (reviewers_to_ask).

Patterns are POSIX globs over repo-relative paths: `*` stays inside one path
segment, `**` crosses segments, `**/` may match nothing (so `**/x/**`
matches `x/a` too).
"""

from __future__ import annotations

import re
import tomllib
from functools import lru_cache
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class ContentRule(BaseModel):
    """`[[risk.high_content]]`: a change to a file under `paths` whose ADDED
    lines match one of `patterns` (regexes, case-insensitive) is high risk,
    whatever its path's class — e.g. a migration that drops or rewrites
    data. The added lines after the first match of `ignore_after` (e.g. a
    migration's `down(`, which undoes the change) are not read."""

    model_config = ConfigDict(extra="forbid")

    paths: list[str]
    patterns: list[str]
    ignore_after: str = ""

    @field_validator("patterns")
    @classmethod
    def _compiles(cls, patterns: list[str]) -> list[str]:
        for p in patterns:
            try:
                re.compile(p)
            except re.error as exc:
                raise ValueError(f"pattern {p!r}: {exc}") from None
        return patterns


class RiskRules(BaseModel):
    high: list[str] = Field(default_factory=list)
    low: list[str] = Field(default_factory=list)
    high_content: list[ContentRule] = Field(default_factory=list)
    require_approval: list[str] = Field(default_factory=lambda: ["high"])


class RepoLimits(BaseModel):
    """`[limits.repo.<repo_key>]`: one repository's work caps. A key left out
    adds no repository cap — the global one still applies."""

    max_pending_agent_prs: int | None = None
    max_agent_prs_per_day: int | None = None
    max_agent_prs_per_week: int | None = None
    max_reviews_per_day: int | None = None
    max_reviews_per_week: int | None = None


class ProjectLimits(BaseModel):
    """A project's `[limits]`."""

    max_diff_lines: int = 400           # 0 = off
    # A diff over max_diff_lines but within this still becomes a PR, marked
    # over the limit (for a change that cannot be split); 0 = no stretch.
    max_diff_lines_stretch: int = 0
    max_files: int = 15                 # changed files per diff, 0 = off
    # Paths the two caps do not count (globs: documentation, lock files).
    size_ignore: list[str] = Field(default_factory=list)
    max_tokens_per_job: int = 0         # 0 = off
    repo: dict[str, RepoLimits] = Field(default_factory=dict)


class GlobalLimits(BaseModel):
    """The instance's `[limits]`, installation-wide. Work caps (0 = off):
    agent PRs open + jobs on their way to one, agent PRs per calendar day /
    ISO week, mandatory reviews per day / week; the daily token ceiling; the
    work candidates promoted to issues per day."""

    model_config = ConfigDict(extra="forbid")

    max_pending_agent_prs: int = 5
    max_agent_prs_per_day: int = 0
    max_agent_prs_per_week: int = 0
    max_reviews_per_day: int = 0
    max_reviews_per_week: int = 0
    max_tokens_per_day: int = 0         # 0 = off
    max_auto_issues_per_day: int = 5


class Accounts(BaseModel):
    """The instance's `[accounts]`: switch away from an agent account once the
    subscription utilization the CLI reports reaches these fractions (0 = off;
    accounts.py), and how long an account that hit its usage limit rests when
    the CLI gives no reset."""

    model_config = ConfigDict(extra="forbid")

    switch_at_5h: float = Field(0.0, ge=0, le=1)
    switch_at_7d: float = Field(0.0, ge=0, le=1)
    cooldown_minutes: int = 60


class ImplementerRules(BaseModel):
    forbidden_paths: list[str] = Field(default_factory=list)


class FlowRules(BaseModel):
    """The gates of the code-production flow: the analysis gates
    (technical_analysis.py), the plan critic (engine._plan_critic) and the
    separate test writer (engine._test_writer)."""

    require_business_analysis: bool = False
    technical_analysis: str = "off"          # agent | human | off
    technical_analysis_template: str = "auto"  # auto (by issue type) | full | short
    max_extra_repos: int = 3                 # repos the analyst may ask for beyond `related`
    # The separate test writer before the implementer (engine._test_writer):
    # for plans whose predicted risk class is high, for every job, or never.
    test_writer: Literal["high", "all", "off"] = "high"
    # The plan critic before a human sees the plan (engine._plan_critic): the
    # same choice, on the plan as written.
    plan_critic: Literal["high", "all", "off"] = "high"


class InsightRules(BaseModel):
    """The autonomous intelligence loops (insights.py)."""

    scan: bool = False                 # nightly technical scan of open issues
    scan_jql: str = ""                 # empty = all open issues of the project's project_keys
    scan_limit: int = 300
    deep_analysis: bool = False        # deep dives (on request from the inbox)
    deep_analysis_per_day: int = 3
    auto_deep_dive_severity: str = ""  # e.g. "high": dive without asking; empty = only on request
    weekly_insights: bool = False      # weekly hypotheses from metrics / observer / history
    accept_project: str = ""           # tracker project of accepted suggestions (empty = the first key)
    accept_issue_type: str = "Task"


class RepoReview(BaseModel):
    """`[review.repo.<repo_key>]`: one repository's factory review of human /
    tool PRs."""

    model_config = ConfigDict(extra="forbid")

    important: list[str] = Field(default_factory=list)   # added to `[review] important`
    reviewers: list[str] = Field(default_factory=list)   # GitHub logins, in order


class ReviewRules(BaseModel):
    """`[review]`: the factory review of human / tool PRs (engine._review_pr).
    The defaults take on every PR and hand none to a person by code."""

    model_config = ConfigDict(extra="forbid")

    bases: list[str] = Field(default_factory=list)      # reviewed bases; empty = every base
    max_lines: int = Field(0, ge=0)                     # changed lines over this: a person (0 = off)
    security_threshold: int = Field(0, ge=0, le=10)     # the reviewer's score at or over it: a person (0 = off)
    important: list[str] = Field(default_factory=list)  # globs important in every repo
    repo: dict[str, RepoReview] = Field(default_factory=dict)


class Policy(BaseModel):
    risk: RiskRules = Field(default_factory=RiskRules)
    limits: ProjectLimits = Field(default_factory=ProjectLimits)
    implementer: ImplementerRules = Field(default_factory=ImplementerRules)
    flow: FlowRules = Field(default_factory=FlowRules)
    insights: InsightRules = Field(default_factory=InsightRules)
    review: ReviewRules = Field(default_factory=ReviewRules)


# Keys that belong in the instance file set: a policy.toml holding one is
# refused, naming where the key belongs.
MISPLACED = {"accounts": "instance.toml [accounts]",
             **{f"limits.{k}": "instance.toml [limits]" for k in GlobalLimits.model_fields}}


def refuse_misplaced(data: dict, table: dict[str, str]) -> None:
    """ValueError for the first key of `table` (dotted, `section.key`) that
    the parsed file holds, naming where it belongs."""
    for dotted, home in table.items():
        section, _, key = dotted.rpartition(".")
        node = data.get(section) if section else data
        if isinstance(node, dict) and key in node:
            raise ValueError(f"`{dotted}` belongs in {home}")


def parse_policy(text: str) -> Policy:
    """The policy from `policy.toml`'s text (empty = the defaults). Raises
    ValueError on a malformed file or a key that belongs in the instance."""
    data = tomllib.loads(text)
    refuse_misplaced(data, MISPLACED)
    return Policy(**data)


@lru_cache(maxsize=512)
def _glob_re(pattern: str) -> re.Pattern[str]:
    out, i = [], 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out) + r"\Z")


def glob_match(path: str, pattern: str) -> bool:
    """Whether a repo-relative `path` matches the glob; a leading "./" (or
    "/") is dropped, a leading dot is part of the name (`.github/…`)."""
    return bool(_glob_re(pattern).match(re.sub(r"^(?:\./)+", "", path).lstrip("/")))


def _any(path: str, patterns: list[str]) -> bool:
    return any(glob_match(path, p) for p in patterns)


def risk_class(paths: list[str], policy: Policy) -> str:
    if not paths:
        return "low"
    if any(_any(p, policy.risk.high) for p in paths):
        return "high"
    if all(_any(p, policy.risk.low) for p in paths):
        return "low"
    return "medium"


def content_risks(added: dict[str, str], policy: Policy) -> list[str]:
    """What makes a change high risk by its content: `path: matched text`
    for each changed file's added lines (`added`: path -> those lines) that
    a `[[risk.high_content]]` rule flags."""
    hits: list[str] = []
    for path, text in added.items():
        for rule in policy.risk.high_content:
            if not _any(path, rule.paths):
                continue
            if rule.ignore_after and (cut := re.search(rule.ignore_after, text, re.IGNORECASE)):
                text = text[:cut.start()]
            for pattern in rule.patterns:
                if m := re.search(pattern, text, re.IGNORECASE):
                    hits.append(f"{path}: {m.group(0).strip()}")
                    break
    return hits


def high_paths(paths: list[str], policy: Policy) -> list[str]:
    return [p for p in paths if _any(p, policy.risk.high)]


def needs_approval(risk: str, policy: Policy) -> bool:
    return risk in policy.risk.require_approval


def needs_test_writer(plan_text: str | None, policy: Policy) -> bool:
    """Whether the separate test writer runs for a job with this approved
    plan: `[flow] test_writer` "all", or "high" and the risk class the plan
    predicts (the paths it names) is high."""
    return _by_plan_risk(policy.flow.test_writer, plan_text, policy)


def needs_plan_critic(plan_text: str | None, policy: Policy) -> bool:
    """Whether the plan critic checks this plan before it is posted: `[flow]
    plan_critic`, decided like the test writer."""
    return _by_plan_risk(policy.flow.plan_critic, plan_text, policy)


def _by_plan_risk(mode: str, plan_text: str | None, policy: Policy) -> bool:
    return mode == "all" or (mode == "high" and risk_class(paths_in_text(plan_text), policy) == "high")


def forbidden_touched(paths: list[str], policy: Policy) -> list[str]:
    return [p for p in paths if _any(p, policy.implementer.forbidden_paths)]


def counted_lines(lines: dict[str, int], policy: Policy) -> dict[str, int]:
    """The changed lines per path a size limit counts: every path but those
    `[limits] size_ignore` names (the agent's diff caps and `[review]
    max_lines` alike)."""
    return {p: n for p, n in lines.items() if not _any(p, policy.limits.size_ignore)}


class HumanReason(BaseModel):
    """Why a human / tool PR goes to a person without an agent review:
    `size` (`lines` counted over `[review] max_lines`) or `important` (the
    `paths` an important glob matches)."""

    kind: Literal["size", "important"]
    lines: int = 0
    paths: list[str] = Field(default_factory=list)


def review_base(base: str, policy: Policy) -> bool:
    """Whether the factory review takes on a PR into `base` (`[review] bases`)."""
    return not policy.review.bases or base in policy.review.bases


def human_review_reasons(
    paths: list[str], lines: dict[str, int], repo_key: str, policy: Policy,
) -> list[HumanReason]:
    """The code gate of a human / tool PR: `paths` its files (renamed ones
    by both names), `lines` the changed lines per file. Empty = the agent
    reviews it."""
    rules = policy.review
    own = rules.repo.get(repo_key) or RepoReview()
    out: list[HumanReason] = []
    counted = sum(counted_lines(lines, policy).values())
    if rules.max_lines and counted > rules.max_lines:
        out.append(HumanReason(kind="size", lines=counted))
    if hits := [p for p in dict.fromkeys(paths) if _any(p, [*rules.important, *own.important])]:
        out.append(HumanReason(kind="important", paths=hits))
    return out


def security_needs_human(score: int | None, policy: Policy) -> bool:
    """The reviewer's security score (1-10) hands the PR to a person: at or
    over `[review] security_threshold`, or none / a malformed one (fail
    closed). Never while the threshold is off (0)."""
    threshold = policy.review.security_threshold
    return bool(threshold) and (score is None or score >= threshold)


def reviewers_to_ask(
    repo_key: str, author: str | None, requested: list[str], policy: Policy,
) -> tuple[list[str], list[str]]:
    """(eligible, ask): the repo's `reviewers` without the PR's author, and
    whom to request — the first of them, unless one of them is requested
    already (the request stands; nobody else is added). No eligible one:
    nobody to ask."""
    own = policy.review.repo.get(repo_key) or RepoReview()
    eligible = [r for r in own.reviewers if r.lower() != (author or "").lower()]
    asked = {r.lower() for r in requested}
    if any(r.lower() in asked for r in eligible):
        return eligible, []
    return eligible, eligible[:1]


# Path-like tokens in free text (a plan): at least one slash or a dotted file
# name, optionally wrapped in backticks. Good enough to PREDICT the risk class
# before any code exists; the diff check after implementation is the real gate.
_PATH_RE = re.compile(r"`?((?:[\w.\-\[\]]+/)+[\w.\-\[\]]+|[\w\-]+\.[A-Za-z]{1,5})`?")


def paths_in_text(text: str | None) -> list[str]:
    """The path-like tokens of `text`, in order. A code-formatted token (or
    one written with its trailing slash) whose last segment has no dot may
    be a directory (`src/migrations/<timestamp>-x.ts` yields `src/migrations`):
    something inside it, `<token>/…`, follows it. Prose like "and/or" is
    no directory."""
    seen: list[str] = []
    text = re.sub(r"\w+://\S+", " ", text or "")
    for m in _PATH_RE.finditer(text):
        p = m.group(1).rstrip(".")
        marked = m.group(0).startswith("`") or text[m.end(1):m.end(1) + 1] == "/"
        for q in (p, f"{p}/…") if marked and "/" in p and "." not in p.rsplit("/", 1)[1] else (p,):
            if q not in seen:
                seen.append(q)
    return seen
