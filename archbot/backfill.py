"""Backfill the event store from GitHub history — the metrics baseline.

The factory starts recording on day one, but the plan's baseline ("in the
last 30 days N PRs merged, M without review, K over the size cap…") needs the
history before it. For every registered GitHub repo this reads the PRs
created in the window (`gh pr list --state all`) and writes the same event
shapes the live webhook writes — opened, a push (`synchronize`, actor = the
commit's author) per commit committed after the PR opened, reviews,
closed/merged — with their real timestamps and origins. Delivery ids are
synthetic and stable (`backfill:<repo>#<n>:<what>`), so running it twice
records nothing twice.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta

from .github import gh_run, repo_slug
from .models import utcnow

_FIELDS = ("number,url,title,createdAt,mergedAt,closedAt,state,additions,deletions,headRefName,"
           "author,reviews,isDraft,commits")


def _ts(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


async def fetch_prs(gh_bin: str, slug: str, since: datetime, limit: int = 1000) -> list[dict]:
    rc, out, err = await gh_run(
        [gh_bin, "pr", "list", "--repo", slug, "--state", "all", "--limit", str(limit),
         "--search", f"created:>={since:%Y-%m-%d}", "--json", _FIELDS],
        cwd=".", check=False, slug=slug,
    )
    if rc != 0:
        raise RuntimeError(f"gh pr list {slug}: {err or out}")
    return json.loads(out or "[]")


async def record_prs(es, slug: str, prs: list[dict], origins, bot_prefix: str) -> int:
    """Write opened / review / closed events for `prs`; returns events added."""
    added = 0
    for pr in prs:
        author = (pr.get("author") or {}).get("login")
        origin = origins.origin(pr.get("headRefName"), author, bot_prefix)
        base = {"repo": slug, "pr": pr.get("url"), "origin": origin}
        payload = {"pr_url": pr.get("url"), "pr_number": pr.get("number"), "title": pr.get("title"),
                   "head_ref": pr.get("headRefName"), "author": author, "draft": pr.get("isDraft"),
                   "additions": pr.get("additions"), "deletions": pr.get("deletions"),
                   "backfill": True}
        key = f"backfill:{slug}#{pr.get('number')}"
        opened = _ts(pr.get("createdAt"))
        added += await es.record_event(
            "github", "github.pull_request.opened", delivery_id=f"{key}:opened",
            payload=payload, ts=opened, **base)
        for c in pr.get("commits") or []:
            when = _ts(c.get("committedDate"))
            if not (opened and when and when > opened):
                continue                     # part of the opening push
            login = next((a.get("login") for a in c.get("authors") or [] if a.get("login")), None)
            added += await es.record_event(
                "github", "github.pull_request.synchronize", delivery_id=f"{key}:commit:{c.get('oid')}",
                ts=when, payload={**payload, "actor": login}, **base)
        for i, rv in enumerate(pr.get("reviews") or []):
            added += await es.record_event(
                "github", "github.pull_request_review.submitted",
                delivery_id=f"{key}:review:{i}", ts=_ts(rv.get("submittedAt")),
                payload={**payload, "review_state": (rv.get("state") or "").lower(),
                         "actor": (rv.get("author") or {}).get("login")}, **base)
        closed = pr.get("mergedAt") or pr.get("closedAt")
        if closed:
            added += await es.record_event(
                "github", "github.pull_request.closed", delivery_id=f"{key}:closed",
                ts=_ts(closed), payload={**payload, "merged": bool(pr.get("mergedAt"))}, **base)
    return added


async def backfill(settings, projects, registry, es, days: int = 30) -> dict[str, int]:
    since = utcnow() - timedelta(days=days)
    result: dict[str, int] = {}
    for repo in registry.repos:
        slug = repo_slug(repo.remote)
        if not slug:
            continue
        try:
            prs = await fetch_prs(settings.gh_bin, slug, since)
        except RuntimeError as exc:
            result[slug] = -1
            print(f"!! {exc}")
            continue
        result[slug] = await record_prs(es, slug, prs, projects.instance_config.origins,
                                        settings.branch_prefix)
    return result
