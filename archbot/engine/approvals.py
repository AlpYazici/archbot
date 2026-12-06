"""What approves a plan and who may: approval words and emoji, the approver check and
its refusal, auto-approval, and the approval gate's state.
"""

from __future__ import annotations

import re

from .. import policy as pol
from ..models import IssueContext, Job, Person, Phase, TriggerEvent, utcnow
from .tiers import resolve_tier
from .tracker_io import TrackerPart, ask_whom

# Words that approve an awaiting plan come from the profile
# (`tracker.approval_words` / `approval_prefixes`) — reviewers' own language.
# Emoji/shortcode approval: 👍 (any skin tone), ✅, :+1:, :thumbsup:. Kept as a
# separate alternation because \b does not work adjacent to emoji.
_APPROVE_EMOJI_RE = re.compile(r"👍[\U0001F3FB-\U0001F3FF]?|✅|:\+1:|:thumbsup:", re.IGNORECASE)
# A mention in a comment: Jira's flattened "@<accountId>" / "[~accountid:…]",
# a Slack "<@U…>" — addressing the bot or a person, never the decision.
_MENTION_RE = re.compile(r"<@[A-Z0-9]+>|\[~accountid:[^\]]+\]|(?<!\S)@\S+")


# Word-based approval only counts on a SHORT comment: a long comment that
# happens to contain "implement"/"continue" mid-sentence is plan feedback, not an
# approval of the old plan — it routes to the re-plan path instead. Emoji
# approval (👍/✅) is a deliberate signal and has no length limit.
_APPROVE_MAX_LEN = 80


def _is_approval(body: str, words: re.Pattern[str], vetoes: re.Pattern[str] | None = None) -> bool:
    """A comment approves when it holds an approval emoji or one of the
    profile's approval words in a short comment (see _APPROVE_MAX_LEN) that
    asks nothing (no "?") and holds none of its `approval_vetoes` ("ok but
    …") — such a comment is plan feedback, an emoji in it too ("👍 but not
    before Friday")."""
    if len(body.strip()) > _APPROVE_MAX_LEN or "?" in body or (vetoes and vetoes.search(body)):
        return False
    return bool(_APPROVE_EMOJI_RE.search(body) or words.search(body))


def sole_approval(body: str, words: re.Pattern[str]) -> bool:
    """The whole comment is approval — approval words and emoji alone ("go",
    "sure, continue 👍"): while the planner's questions are open, an answer
    that merely starts with "yes" is an answer, not an approval."""
    bare = _MENTION_RE.sub(" ", _APPROVE_EMOJI_RE.sub(" ", body).replace("\ufe0f", ""))
    tokens = re.sub(r"[.!,;:]", " ", bare).split()
    return bool(tokens) and all(words.fullmatch(t) for t in tokens)


def bare_approval(body: str) -> bool:
    """True when the body is ONLY approval emoji + whitespace (a stray 👍).
    Such a comment means nothing outside an approval gate and must not
    trigger a reply/revision/steer run."""
    rest = _APPROVE_EMOJI_RE.sub("", body).replace("\ufe0f", "")  # strip VS16
    return bool(body.strip()) and not rest.strip()


def open_gate(job: Job, person: Person | None) -> None:
    """The job waits at the gate from now: the SLA clock restarts, and the
    person asked to approve is the one fixed (`Job.asked_id`)."""
    job.gate_since, job.gate_reminded = utcnow(), False
    job.asked_id = person.account_id if person else None


def from_slack(event: TriggerEvent) -> bool:
    """A reply in the bot's Slack thread (what the bot says back belongs there too)."""
    return (event.comment_id or "").startswith("slack-")


class ApprovalsPart(TrackerPart):
    """Approval comments and the approval gate."""

    @property
    def _approve_re(self) -> re.Pattern[str]:
        return self.profile.tracker.approval_regex()

    async def _approver_refusal(self, issue: IssueContext, event: TriggerEvent) -> str | None:
        """Why the author of an approval comment may not approve (profile
        `[tracker] approvers` / `slack_approves`), or None. The dashboard's
        explicit Approve is not this check's."""
        tracker = self.profile.tracker
        msgs = self.profile.messages
        if event.approval is not None:
            return None
        author = event.author_id
        if from_slack(event):
            if not tracker.slack_approves:
                return msgs.approval_slack_off
            author = {s: a for a, s in self.profile.slack.people.items()}.get(event.slack_user or "")
        if not tracker.approvers:
            return None
        allowed: set[str] = set()
        for who in tracker.approvers:
            if who == "asked":
                # Whom the bot asked when the plan reached the gate; when it
                # asked no one then: whom it would ask now.
                fixed = {j.asked_id for j in await self.store.get_for_issue(issue.id)
                         if j.phase == Phase.AWAITING_APPROVAL and j.asked_id}
                person = None if fixed else ask_whom(issue, await self.parent_context(issue))
                allowed |= fixed or ({person.account_id} if person else set())
            elif who == "reporter":
                allowed |= {issue.reporter.account_id} if issue.reporter else set()
            elif who == "parent_reporter":
                parent = await self.parent_context(issue)
                allowed |= {parent.reporter.account_id} if parent and parent.reporter else set()
            else:
                allowed.add(who)
        if author and author in allowed:
            return None
        if not allowed:
            return msgs.approval_nobody
        roles = [{"asked": msgs.approver_asked, "reporter": msgs.approver_reporter,
                  "parent_reporter": msgs.approver_parent_reporter}.get(w) for w in tracker.approvers]
        named = [r for r in roles if r] + ([msgs.approver_named] if None in roles else [])
        return msgs.approval_not_allowed.format(who=msgs.approver_or.join(named))

    async def _refuse_approval(self, issue: IssueContext, why: str, event: TriggerEvent) -> None:
        await self._notify(issue.id, why, mirror=from_slack(event))
        self._recent_comment.pop(issue.id, None)   # the same words from an approver are new

    async def _approval_refused(self, issue: IssueContext, event: TriggerEvent) -> bool:
        """Whether the comment's author may not approve; the refusal is then said."""
        if refusal := await self._approver_refusal(issue, event):
            await self._refuse_approval(issue, refusal, event)
            return True
        return False

    def _approves(self, event: TriggerEvent) -> bool:
        """Whether a comment approves an awaiting plan: the dashboard says so
        explicitly (`event.approval`), a tracker comment by its text."""
        if event.approval is not None:
            return event.approval
        return _is_approval(event.comment_body or "", self._approve_re,
                            self.profile.tracker.veto_regex())

    def _auto_approve(self, issue: IssueContext) -> bool:
        """With require_approval the flow stops after the plan and waits for
        an approval comment; without it — or when the issue's tier (chore
        label / parent Hotfix type) auto-approves — plan -> implement -> PR
        runs straight through."""
        return (resolve_tier(issue, self.profile.tracker).auto_approve
                or not self.settings.require_approval)

    def _approval_hint(self) -> str:
        """The profile's approval hint, naming its first approval word."""
        return self.profile.messages.approval_hint.format(word=self.profile.tracker.approval_words[0])

    def _risky_paths(self, jobs: list[Job]) -> list[str]:
        """The high-risk paths the jobs' plans name, when the policy wants a
        human approval for high-risk work (none otherwise)."""
        if not pol.needs_approval("high", self.policy):
            return []
        return sorted({p for j in jobs
                       for p in pol.high_paths(pol.paths_in_text(j.plan_text), self.policy)})

    def _gated(self, auto_approve: bool, jobs: list[Job]) -> bool:
        """Whether planned jobs wait at the approval gate: a tier that does not
        auto-approve, a plan naming a high-risk path, open questions or a
        repo the bot picked itself — they hold the plan whatever the tier
        (the answers re-plan, an approval implements the plan as it is)."""
        return (not auto_approve or bool(self._risky_paths(jobs))
                or any(j.questions or j.repo_picked for j in jobs))
