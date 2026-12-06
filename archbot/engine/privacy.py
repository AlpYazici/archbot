"""The projects' `[privacy]` rules applied: personal data and secrets masked out of
tracker text before an agent reads it.
"""

from __future__ import annotations

import hashlib
import logging
import re

from .. import redact
from ..models import IssueContext
from .records import RecordsPart

log = logging.getLogger(__name__)


class PrivacyPart(RecordsPart):
    """Masking of tracker text."""

    @property
    def privacy(self) -> list[tuple[str, re.Pattern[str]]]:
        return self.profile.privacy.compiled()

    def all_privacy(self) -> list[tuple[str, re.Pattern[str]]]:
        """Every project's `[privacy]` rules: for the installation's own
        texts (the Assistant's questions, the Slack role's prompts), which
        belong to no single project."""
        p = self.projects
        return [rule for key in p for rule in p.get(key).active().profile.privacy.compiled()]

    def mask(self, text: str | None, issue: str | None, where: str) -> tuple[str, dict[str, int]]:
        """`redact.mask` of one tracker text — an issue's title, description or
        comment, a message from Jira, the dashboard, the CLI or Slack — with
        the scope's [privacy] rules. Stripped invisible characters can hide
        instructions from the people who read the ticket (an injection
        attempt): each such text is recorded once (its digest is the
        delivery id) as a `security.invisible_unicode` event with the count."""
        out, counts = redact.mask(text or "", self.privacy)
        if n := counts.get(redact.INVISIBLE):
            log.warning("%s: %d invisible characters stripped from a %s", issue, n, where)
            digest = hashlib.sha256(f"{issue}\0{text}".encode()).hexdigest()[:32]
            self.spawn(self.record(self.events.record_event(
                "archbot", "security.invisible_unicode", origin="human", issue=issue,
                delivery_id=f"invisible:{digest}", payload={"count": n, "where": where},
            )))
        return out, counts

    def mask_issue(self, issue: IssueContext) -> IssueContext:
        """Personal data and secrets out of everything an agent will read
        (profile [privacy]); the counts, never the values, are logged."""
        total: dict[str, int] = {}

        def m(text: str, where: str) -> str:
            out, counts = self.mask(text, issue.identifier, where)
            for k, v in counts.items():
                total[k] = total.get(k, 0) + v
            return out

        issue.title = m(issue.title, "title")
        issue.description = m(issue.description, "description")
        for c in issue.comments:
            c.body = m(c.body, "comment")
        if total:
            log.info("%s: masked %s", issue.identifier, total)
        return issue
