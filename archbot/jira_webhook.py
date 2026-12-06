"""Jira Cloud webhook parsing.

Events registered on the Jira admin webhook: `jira:issue_updated` (an
`assignee` changelog entry whose new value is the bot's own accountId ->
ASSIGNED trigger, whose old one is -> UNASSIGNED; a `status` entry by a
person leaving the issue in the done category -> CLOSED), `jira:issue_created` (same check, on `fields.assignee` ->
ASSIGNED trigger), and `comment_created` (-> conversational / approval
trigger, classified by the engine). Only a **Sub-task** is ever triggered —
assigning a Story/Hotfix/etc. to the bot is a no-op.

Security:
  - HMAC-SHA256 signature over the RAW request body
    ("X-Hub-Signature: sha256=<hex>"), checked by `webhooks.verify_signature`.
  - Replay protection: when the payload carries a "timestamp" (ms), reject a
    stale delivery; payloads without one rely on the signature plus the
    engine's comment/job dedup (see `_seen_comment` in engine/tracker_io.py).

The payload is only a TRIGGER: the issue is always re-read from REST by the
engine before acting on it.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime
from typing import Any

from .adf import adf_to_text
from .models import TriggerEvent, TriggerKind

log = logging.getLogger(__name__)


def timestamp_fresh(payload: dict[str, Any], max_skew_seconds: int = 60) -> bool:
    """Replay protection. A missing "timestamp" passes through (the HMAC
    signature plus the engine's comment-id/job dedup are the guard then)."""
    ts = payload.get("timestamp")
    if ts is None:
        return True
    try:
        ts_seconds = float(ts) / 1000.0  # Jira sends epoch milliseconds
    except (TypeError, ValueError):
        return True
    return abs(time.time() - ts_seconds) <= max_skew_seconds


def _assignee_change(payload: dict[str, Any]) -> dict | None:
    """The assignee item (`from` / `to` accountIds) of an `issue_updated`
    changelog, or None when this update didn't touch the assignee."""
    changelog = payload.get("changelog")
    if not isinstance(changelog, dict):
        return None
    for item in changelog.get("items") or []:
        if isinstance(item, dict) and item.get("field") == "assignee":
            return item
    return None


def _closed_by_a_person(payload: dict[str, Any], bot_account_id: str | None) -> bool:
    """True when this update changed the status, someone other than the bot
    made it, and the issue's status is now in Jira's done category (e.g.
    Done, Cancelled — whatever a site names them)."""
    items = (payload.get("changelog") or {}).get("items") or []
    if not any(isinstance(i, dict) and i.get("field") == "status" for i in items):
        return False
    if not bot_account_id or (payload.get("user") or {}).get("accountId") == bot_account_id:
        return False
    status = ((payload.get("issue") or {}).get("fields") or {}).get("status") or {}
    return (status.get("statusCategory") or {}).get("key") == "done"


def is_subtask(issue: dict[str, Any]) -> bool:
    """The bot's unit of work is a Jira sub-task — never its parent or any
    other issue type. Assigning it to any other type is a no-op. Jira marks
    a sub-task type `subtask: true`; its default name is "Sub-task" on older
    sites and "Subtask" on newer ones."""
    issuetype = (issue.get("fields") or {}).get("issuetype") or {}
    return issuetype.get("subtask") is True or issuetype.get("name") in ("Sub-task", "Subtask")


def _mentions_bot(body: Any, bot_account_id: str) -> bool:
    """True when the comment addresses the bot: an ADF `mention` node for its
    accountId (flattened by `adf_to_text` to "@<accountId>"), or the
    "[~accountid:<id>]" wiki-markup form some tools still emit as plain text."""
    if not body:
        return False
    text = adf_to_text(body) if isinstance(body, dict) else str(body)
    return f"@{bot_account_id}" in text or f"[~accountid:{bot_account_id}]" in text


def parse_event(
    payload: dict[str, Any],
    bot_account_id: str | None,
) -> TriggerEvent | None:
    """Turn a raw Jira webhook payload into a TriggerEvent, or None if
    irrelevant. The engine's state machine is the authority on whether a
    trigger is valid for the issue's current phase; this only classifies the
    signal."""
    event = payload.get("webhookEvent")

    if event == "jira:issue_updated":
        issue = payload.get("issue")
        if not isinstance(issue, dict):
            return None
        # The tracker's stable id (what jobs are stored under — engine uses
        # IssueContext.id); the key only as a fallback. Jira REST accepts both.
        issue_key = issue.get("id") or issue.get("key")
        if not issue_key:
            return None
        change = _assignee_change(payload)
        closed = _closed_by_a_person(payload, bot_account_id)
        if change is None and not closed:
            return None  # this update touched neither the assignee nor closed it
        if not bot_account_id:
            log.warning("bot account id unknown — skipping assignment (GET /rest/api/3/myself failed?)")
            return None
        if not is_subtask(issue):
            return None
        if change and change.get("to") == bot_account_id:
            kind = TriggerKind.ASSIGNED
        elif change and change.get("from") == bot_account_id:
            kind = TriggerKind.UNASSIGNED  # a person took the work back
        elif closed:
            kind = TriggerKind.CLOSED
        else:
            return None
        return TriggerEvent(kind=kind, issue_id=issue_key, issue_key=issue.get("key"))

    if event == "jira:issue_created":
        issue = payload.get("issue")
        if not isinstance(issue, dict):
            return None
        # The tracker's stable id (what jobs are stored under — engine uses
        # IssueContext.id); the key only as a fallback. Jira REST accepts both.
        issue_key = issue.get("id") or issue.get("key")
        if not issue_key:
            return None
        if not bot_account_id:
            return None
        assignee = (issue.get("fields") or {}).get("assignee") or {}
        if assignee.get("accountId") != bot_account_id or not is_subtask(issue):
            return None
        return TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue_key,
                            issue_key=issue.get("key"))

    if event == "comment_created":
        comment = payload.get("comment")
        issue = payload.get("issue")
        if not isinstance(comment, dict) or not isinstance(issue, dict):
            return None  # malformed payload — never crash
        # The tracker's stable id (what jobs are stored under — engine uses
        # IssueContext.id); the key only as a fallback. Jira REST accepts both.
        issue_key = issue.get("id") or issue.get("key")
        if not issue_key:
            return None
        if not bot_account_id:
            log.warning("bot account id unknown — skipping comment (GET /rest/api/3/myself failed?)")
            return None
        author = comment.get("author") if isinstance(comment.get("author"), dict) else {}
        if author.get("accountId") == bot_account_id:
            return None  # ignore the bot's own comments
        body = comment.get("body")
        try:
            created = datetime.fromisoformat(comment["created"]) if comment.get("created") else None
        except (TypeError, ValueError):
            created = None
        return TriggerEvent(
            kind=TriggerKind.COMMENT_MENTION,
            issue_id=issue_key, issue_key=issue.get("key"),
            comment_id=comment.get("id"),
            comment_body=adf_to_text(body) if isinstance(body, dict) else (body or ""),
            mentioned=_mentions_bot(body, bot_account_id),
            created_at=created,
            author_id=author.get("accountId"),
        )

    return None
