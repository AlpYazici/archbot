"""Workflow tiers: `Tier`, the three tiers, and which one an issue gets from the
profile's `[tracker]` (`resolve_tier`, `resolve_review_effort`).
"""

from __future__ import annotations

from dataclasses import dataclass

from ..models import IssueContext
from ..profile import TrackerProfile


@dataclass(frozen=True)
class Tier:
    """Workflow tier: a small map onto EXISTING toggles, resolved from the
    issue on every dispatch (a job keeps only its name at admission, as a
    label: `Job.tier`). Tiers never touch the verify
    gate — it runs for every tier."""

    auto_approve: bool           # skip the approval gate (plan runs straight to implement)
    effort_override: str | None  # fixed effort for plan/implement/revise; None = adaptive
    self_review: bool            # AND-ed with settings.self_review_enabled
    urgent: bool                 # 🚨 prefix on the plan comment and the start status messages


TIER_CHORE = Tier(auto_approve=True, effort_override="low", self_review=False, urgent=False)
TIER_STANDARD = Tier(auto_approve=False, effort_override=None, self_review=True, urgent=False)
TIER_HOTFIX = Tier(auto_approve=True, effort_override="high", self_review=True, urgent=True)
_TIER_NAMES = {"chore": TIER_CHORE, "standard": TIER_STANDARD, "hotfix": TIER_HOTFIX}


def tier_name(tier: Tier) -> str:
    return next(n for n, t in _TIER_NAMES.items() if t is tier)


def resolve_tier(issue: IssueContext, tracker: TrackerProfile) -> Tier:
    """The PARENT's issue TYPE in the profile's `hotfix_issue_types` → HOTFIX
    (an issue type, never a label, and it always wins); one of the profile's
    `chore_labels` on the sub-task itself → CHORE; anything else → STANDARD.
    Case-insensitive. The parent's issue type comes for free on the embedded
    `parent` summary (see jira_client.get_issue) — resolving it never reads
    the parent itself."""
    if tracker.is_hotfix_type((issue.parent or {}).get("issue_type")):
        return TIER_HOTFIX
    if tracker.has_chore_label(issue.labels):
        return TIER_CHORE
    return TIER_STANDARD


def resolve_review_effort(issue: IssueContext, tracker: TrackerProfile) -> str | None:
    """One of the profile's `high_review_priorities` or `security_labels`
    raises the self-review pass to `xhigh` effort; otherwise the reviewer
    keeps its adaptive default."""
    if tracker.is_high_review_priority(issue.priority):
        return "xhigh"
    if tracker.has_security_label(issue.labels):
        return "xhigh"
    return None
