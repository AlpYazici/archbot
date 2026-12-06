"""GitHub webhook classification.

Signals the factory records (and partly acts on): pull requests (opened,
synchronized, ready for review, back to draft, closed/merged), reviews, and
CI results (check_suite / workflow_run completed). Every delivery carries an
`X-GitHub-Delivery` id — the event store's UNIQUE key, so a redelivery is
recorded once and acted on once.

Signature: `X-Hub-Signature-256: sha256=<hex>` over the raw body
(`webhooks.verify_signature`).

The poller (poller.py) builds the same payload shapes from the REST API and
goes through `parse` and `ingest` too, with stable synthetic delivery ids.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from .event_bus import bus
from .eventstore import EventStore
from .instance import OriginsProfile
from .models import GitHubEvent

# event header -> actions we keep (None = every action)
_KEEP: dict[str, set[str] | None] = {
    "pull_request": {"opened", "reopened", "synchronize", "ready_for_review",
                     "converted_to_draft", "closed"},
    "pull_request_review": {"submitted"},
    "check_suite": {"completed"},
    "workflow_run": {"completed"},
}


def parse(
    event_name: str, delivery_id: str, payload: dict[str, Any],
    origins: OriginsProfile, bot_prefix: str,
) -> GitHubEvent | None:
    """Classify one delivery; None for anything the factory ignores."""
    action = payload.get("action")
    keep = _KEEP.get(event_name, set())
    if keep is not None and action not in keep:
        return None
    repo = (payload.get("repository") or {}).get("full_name") or ""
    pr = payload.get("pull_request")
    ci = payload.get("check_suite") or payload.get("workflow_run")
    if pr is None and ci and ci.get("pull_requests"):
        pr = ci["pull_requests"][0]
    head = (pr or {}).get("head") or {}
    head_ref = head.get("ref") or (ci or {}).get("head_branch")
    author = ((pr or {}).get("user") or {}).get("login")
    return GitHubEvent(
        delivery_id=delivery_id,
        kind=f"{event_name}.{action}" if action else event_name,
        repo=repo,
        origin=origins.origin(head_ref, author, bot_prefix),
        pr_number=(pr or {}).get("number"),
        pr_url=(pr or {}).get("html_url") or (
            f"https://github.com/{repo}/pull/{pr['number']}" if pr and pr.get("number") else None
        ),
        head_ref=head_ref,
        head_sha=head.get("sha") or (ci or {}).get("head_sha"),
        base_ref=((pr or {}).get("base") or {}).get("ref"),
        author=author,
        title=(pr or {}).get("title"),
        draft=bool((pr or {}).get("draft")),
        merged=bool((pr or {}).get("merged")),
        conclusion=(ci or {}).get("conclusion") or ((payload.get("review") or {}).get("state")),
        additions=(pr or {}).get("additions"),
        deletions=(pr or {}).get("deletions"),
        review_id=(payload.get("review") or {}).get("id"),
        review_state=((payload.get("review") or {}).get("state") or "").lower() or None,
        review_body=(payload.get("review") or {}).get("body"),
        actor=((payload.get("review") or {}).get("user") or {}).get("login")
        or (payload.get("sender") or {}).get("login"),
        actor_association=(payload.get("review") or {}).get("author_association"),
    )


async def ingest(events: EventStore, ev: GitHubEvent, enqueue: Callable[[GitHubEvent], Any]) -> bool:
    """Record a classified event — its delivery id is the event store's
    UNIQUE key — and queue it for `engine.handle_github`. False (nothing
    queued) for a delivery that was already recorded."""
    fresh = await events.record_event(
        "github", f"github.{ev.kind}", origin=ev.origin, delivery_id=ev.delivery_id,
        repo=ev.repo, pr=ev.pr_url, payload=ev.model_dump(),
    )
    if fresh:
        bus.publish({"type": "factory"})
        enqueue(ev)
    return fresh
