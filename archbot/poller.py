"""Event polling: Jira and GitHub without an inbound route.

The bot runs without public ingress, so instead of receiving webhooks it
polls both sources every `poll_seconds` — one loop per source, so a failing
source never stops the other; a failed poll is logged and retried on the
next tick. What changed is fed through the webhook path itself:

  - Jira: the changes of every issue updated in the configured projects
    become webhook-shaped payloads for `jira_webhook.parse_event` (a
    sub-task assigned to the bot on creation or by an `assignee` changelog
    entry, taken off it or closed by a person, every comment — the bot's own
    filtered there) and the
    TriggerEvent goes to `engine.handle`, which records it.
  - GitHub: every registered repo's PRs are listed by latest update and
    compared with a snapshot of each open PR (head sha, draft, the
    submitted review ids, CI conclusion of the head); a difference becomes the
    webhook's payload for `github_webhook.parse` + `ingest` (event store,
    then `engine.handle_github`): pull_request opened / reopened /
    synchronize / ready_for_review / converted_to_draft / closed,
    pull_request_review submitted, and check_suite completed once every
    check run of the head completed.

Every derived event carries a stable synthetic delivery id
(`jira:comment:<id>`, `jira:changelog:<id>`, `jira:created:<id>`,
`github:pr:<repo>#<n>:…`, `github:review:<id>`, `github:ci:<repo>#<n>:<sha>:
<conclusion>`) — the event store's UNIQUE key, so overlapping windows and a
retried poll never fire an event twice.

State lives in the job store's settings (JSON): `poll.jira` = {cursor, floor}
(the start of the last successful poll and of the very first one) and
`poll.github.<owner/name>` = {cursor, repo, prs}. The very first start only
records the state — no history is replayed; a restart resumes at the saved
cursor, so nothing that happened while the bot was down is lost.
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta

from . import github_webhook, jira_webhook
from .config import Settings
from .github import repo_slug
from .jira_client import JiraError
from .models import utcnow
from .profile_messages import MessagesProfile
from .projects import Projects
from .tracker import Tracker

log = logging.getLogger(__name__)

# Jira re-reads this much before the cursor: JQL dates have minute
# granularity, the search index lags a little, clocks drift.
_JIRA_OVERLAP = timedelta(minutes=3)
_JIRA_LIMIT = 1000           # issues per poll; a longer backlog continues next poll
_GH_OVERLAP = timedelta(minutes=2)
# A source failing this long straight is a `poll_down` alert (once per outage).
_DOWN_ALERT = timedelta(minutes=15)
_GH_PAGE = 50
# A head with no check run at all this long after it was first seen has no
# CI: it is not checked again.
_CI_GRACE = timedelta(minutes=15)
# A head's CI result as its check suite reports it: the first of these any
# run concluded with, else success (success / neutral / skipped).
_CI_NOT_GREEN = ("failure", "timed_out", "startup_failure", "cancelled", "action_required", "stale")

_ts = datetime.fromisoformat


def _assignee_item(history: dict) -> dict | None:
    return next((i for i in history["items"] if i.get("field") == "assignee"), None)


def _conclusion(runs: list[dict]) -> str:
    found = {r.get("conclusion") for r in runs}
    return next((c for c in _CI_NOT_GREEN if c in found), "success")


class Poller:
    def __init__(self, engine, enqueue: Callable[[object], bool], settings: Settings,
                 projects: Projects):
        self.engine = engine
        self.enqueue = enqueue
        self.settings = settings
        self.projects = projects
        self._tasks: list[asyncio.Task] = []
        self._status: dict[str, dict] = {}
        self._bot: str | None = None
        # Issue id -> the `updated` value its changes were last read at: an
        # issue still inside the overlap but unchanged is not read again.
        self._jira_read: dict[str, str] = {}
        # Deliveries enqueued and not yet handled: delivery id -> (change
        # time, issue id). The cursor waits for them; their issues are read
        # again until they are handled.
        self._pending: dict[str, tuple[datetime, str]] = {}
        # GitHub repos whose last poll failed: a failure is logged when it
        # starts (or its error changes) and when the repo recovers, not every tick.
        self._gh_failing: dict[str, str] = {}
        # Sources whose ticks fail, since when; those alerted (`_down`).
        self._failing_since: dict[str, datetime] = {}
        self._alerted: set[str] = set()

    # ---------------- loops ----------------

    def start(self) -> None:
        s = self.settings
        if s.poll_seconds <= 0:
            log.info("polling off (ARCHBOT_POLL_SECONDS=0)")
            return
        sources: dict[str, Callable[[], Awaitable[None]]] = {"github": self.github_tick,
                                                             "jira": self.jira_tick}
        # Read on every tick: a project created or edited later counts.
        if not self.projects.tracker_keys():
            log.warning("Jira polling idle: no project lists [tracker] project_keys yet")
        for name, secret in (("jira", s.jira_webhook_secret), ("github", s.github_webhook_secret)):
            if name in sources and secret:
                log.warning("%s is polled AND its webhook secret is set: a reachable webhook "
                            "delivers the same events a second time", name)
        for name, tick in sources.items():
            self._status[name] = {"last_ok": None, "last_error": None, "last_error_at": None}
            self._tasks.append(asyncio.create_task(self._loop(name, tick), name=f"archbot-poll-{name}"))

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._tasks = []

    def status(self) -> dict[str, dict]:
        """Per polled source: the last successful poll and the last error."""
        return {name: dict(st) for name, st in self._status.items()}

    async def _loop(self, name: str, tick: Callable[[], Awaitable[None]]) -> None:
        while True:
            try:
                await tick()
                self._status[name]["last_ok"] = utcnow().isoformat()
            except Exception as exc:
                log.exception("%s poll failed", name)
                error = f"{type(exc).__name__}: {exc}"[:500]
                self._status[name].update(last_error=error, last_error_at=utcnow().isoformat())
                await self._down(name, error)
            else:
                await self._up(name)
            await asyncio.sleep(self.settings.poll_seconds)

    async def _down(self, name: str, error: str) -> None:
        """A failed tick: a source failing for `_DOWN_ALERT` straight — the bot
        sees none of its events — is a `poll_down` alert, once per outage."""
        since = self._failing_since.setdefault(name, utcnow())
        if name not in self._alerted and utcnow() - since >= _DOWN_ALERT:
            self._alerted.add(name)
            minutes = int((utcnow() - since).total_seconds() // 60)
            await self._alert(lambda m: "⚠️ " + m.poll_down.format(
                source=name.capitalize(), minutes=minutes, error=error[:300]))

    async def _up(self, name: str) -> None:
        self._failing_since.pop(name, None)
        if name in self._alerted:
            self._alerted.discard(name)
            await self._alert(lambda m: "✅ " + m.poll_up.format(source=name.capitalize()))

    async def _alert(self, text: Callable[[MessagesProfile], str]) -> None:
        try:
            await self.engine.installation_alert("poll_down", text)
        except Exception:
            log.exception("poll alert failed")

    # ---------------- Jira ----------------

    async def jira_tick(self) -> None:
        now = utcnow()
        state = await self.engine.store.get_setting("poll.jira")
        keys = self.projects.tracker_keys()     # live: the projects' project_keys
        if state is None or not keys:
            # The very first start — or nothing to poll yet: from now on, no
            # history (keys listed later are read from their first tick).
            floor = state["floor"] if state else now.isoformat()
            await self.engine.store.set_setting("poll.jira", {"cursor": now.isoformat(), "floor": floor})
            return
        since = max(_ts(state["cursor"]) - _JIRA_OVERLAP, _ts(state["floor"]))
        # Relative JQL dates are free of the searching user's time zone.
        minutes = math.ceil((now - since).total_seconds() / 60) + 1
        changes: list[tuple[datetime, str, dict, str]] = []
        for delivery in list(self._pending):
            if await self.engine.events.delivery_handled(delivery):
                del self._pending[delivery]
        waiting = {iid for _, iid in self._pending.values()}
        async with self.engine.tracker_factory() as tr:
            self._bot = self._bot or await tr.me()
            issues = await self._jira_search(tr, keys, minutes)
            for it in issues:
                if self._jira_read.get(it["id"]) != it["updated"] or it["id"] in waiting:
                    changes += [(*c, it["id"]) for c in await self._jira_changes(tr, it, since)]
        for when, delivery, payload, iid in sorted(changes, key=lambda c: c[0]):
            trigger = jira_webhook.parse_event(payload, self._bot)
            if trigger is not None:
                self.enqueue(trigger.model_copy(update={"delivery_id": delivery}))
                self._pending.setdefault(delivery, (when, iid))
        self._jira_read = {it["id"]: it["updated"] for it in issues}
        # A truncated result continues after its last issue on the next poll.
        cursor = _ts(issues[-1]["updated"]) if len(issues) >= _JIRA_LIMIT else now
        # Never past an event the engine has not handled yet: a restart (or a
        # full queue) would lose it — it is read again from there.
        if self._pending:
            cursor = min(cursor, *(when for when, _ in self._pending.values()))
        await self.engine.store.set_setting("poll.jira", {**state, "cursor": cursor.isoformat()})

    async def _jira_search(self, tr: Tracker, keys: list[str], minutes: int) -> list[dict]:
        """The issues of the projects `keys` updated in the last `minutes`.
        A key Jira refuses (a typo, a project the bot cannot see) is left out
        and shown as the source's last error, instead of stopping every
        project's poll; a transient error fails the tick (the cursor waits)."""
        def jql(ks: list[str]) -> str:
            projects = ", ".join(f'"{k}"' for k in ks)
            return f'project in ({projects}) AND updated >= "-{minutes}m" ORDER BY updated ASC'

        try:
            return await tr.search(jql(keys), limit=_JIRA_LIMIT)
        except JiraError as exc:
            if exc.transient or len(keys) == 1:
                raise
        good = []
        for k in keys:
            try:
                await tr.search(f'project = "{k}"', limit=1)
                good.append(k)
            except JiraError as exc:
                if exc.transient:
                    raise
        refused = ", ".join(k for k in keys if k not in good)
        self._status.setdefault("jira", {}).update(
            last_error=f"project key(s) Jira refuses: {refused}", last_error_at=utcnow().isoformat())
        if not good:
            raise JiraError(f"Jira refuses every project key: {refused}")
        return await tr.search(jql(good), limit=_JIRA_LIMIT)

    async def _jira_changes(self, tr: Tracker, it: dict,
                            since: datetime) -> list[tuple[datetime, str, dict]]:
        """(time, delivery id, webhook payload) of one issue's changes since
        `since`: its creation, assignee changes and the status change that
        closed it (sub-tasks only — nothing else is ever assigned work) and
        its comments."""
        issue = {"id": it["id"], "key": it["key"],
                 "fields": {"issuetype": {"name": it["type"], "subtask": it.get("subtask")},
                            "status": {"name": it.get("status"),
                                       "statusCategory": {"key": it.get("status_category")}}}}
        out = []
        if jira_webhook.is_subtask(issue):
            changes = await tr.changelog(it["id"])
            history = [h for h in changes if _assignee_item(h)]
            # Closed now (the done category): the status change that did it.
            closing = next((h for h in reversed(changes)
                            if any(i.get("field") == "status" for i in h["items"])), None) \
                if it.get("status_category") == "done" else None
            created = _ts(it["created"])
            if created >= since:
                # The assignee at creation: before its first change, else today's.
                assignee = _assignee_item(history[0]).get("from") if history else it["assignee"]
                out.append((created, f"jira:created:{it['id']}", {
                    "webhookEvent": "jira:issue_created",
                    "issue": {**issue, "fields": {**issue["fields"], "assignee": {"accountId": assignee}}},
                }))
            for h in changes:
                if _ts(h["created"]) >= since and (_assignee_item(h) or h is closing):
                    out.append((_ts(h["created"]), f"jira:changelog:{h['id']}", {
                        "webhookEvent": "jira:issue_updated", "issue": issue,
                        "user": {"accountId": h.get("author")},
                        "changelog": {"id": h["id"], "items": h["items"]},
                    }))
        for c in await tr.comments(it["id"]):
            if c.created_at and c.created_at >= since:
                out.append((c.created_at, f"jira:comment:{c.id}", {
                    "webhookEvent": "comment_created", "issue": issue,
                    "comment": {"id": c.id, "author": {"accountId": c.user_id}, "body": c.body,
                                "created": c.created_at.isoformat()},
                }))
        return out

    # ---------------- GitHub ----------------

    async def github_tick(self) -> None:
        failed = []
        slugs = dict.fromkeys(filter(None, (repo_slug(r.remote) for r in self.engine.registry.repos)))
        for slug in slugs:
            try:
                await self._github_repo(slug)
            except Exception as exc:  # noqa: BLE001 — the other repos still poll
                if self._gh_failing.get(slug) != str(exc):
                    log.warning("GitHub poll of %s failed: %s", slug, exc)
                self._gh_failing[slug] = str(exc)
                failed.append(f"{slug}: {exc}")
            else:
                if self._gh_failing.pop(slug, None) is not None:
                    log.info("GitHub poll of %s works again", slug)
        if failed and len(failed) == len(slugs):
            raise RuntimeError("; ".join(failed))
        if failed:
            # Some repos polled: the source works. The ones the credentials
            # cannot reach show as its last error, without a traceback a tick.
            self._status.setdefault("github", {}).update(
                last_error="; ".join(failed)[:500], last_error_at=utcnow().isoformat())

    async def _github_repo(self, slug: str) -> None:
        key = f"poll.github.{slug}"
        now = utcnow()
        state = await self.engine.store.get_setting(key)
        if state is None:  # first sight of the repo: snapshot its open PRs silently
            state = {"cursor": now.isoformat(), "repo": slug, "prs": {}}
            for p in await self._pulls(slug, None):
                await self._sync_pr(slug, state, p, now, emit=False)
            await self._check_ci(slug, state, emit=False)
            await self.engine.store.set_setting(key, state)
            return
        since = _ts(state["cursor"]) - _GH_OVERLAP
        changed = [p for p in await self._pulls(slug, since)
                   if (state["prs"].get(str(p["number"])) or {}).get("updated") != p["updated_at"]]
        for p in reversed(changed):  # oldest update first
            await self._sync_pr(slug, state, p, since, emit=True)
        await self._check_ci(slug, state, emit=True)
        state["cursor"] = now.isoformat()
        await self.engine.store.set_setting(key, state)

    async def _pulls(self, slug: str, since: datetime | None) -> list[dict]:
        """PRs updated since `since`, latest first (paging stops there); all
        open PRs for `since=None`."""
        out: list[dict] = []
        page = 1
        while True:
            batch = await self.engine.github.pulls(slug, "all" if since else "open", page, _GH_PAGE)
            for p in batch:
                if since and _ts(p["updated_at"]) < since:
                    return out
                out.append(p)
            if len(batch) < _GH_PAGE:
                return out
            page += 1

    async def _sync_pr(self, slug: str, state: dict, p: dict, since: datetime, emit: bool) -> None:
        """Compare one listed PR with its snapshot, emit the webhook events
        of the difference, update the snapshot (dropped once closed)."""
        gh = self.engine.github
        n, head, is_open = str(p["number"]), p["head"]["sha"], p["state"] == "open"
        state["repo"] = p["base"]["repo"]["full_name"]
        snap = state["prs"].get(n)
        known = snap is not None
        actions: list[str] = []
        if not known:
            new = _ts(p["created_at"]) >= since
            if not (new or is_open):
                return  # an old closed PR was touched (a comment, a label)
            actions.append("opened" if new else "reopened")
            snap = {"reviews": [], "sha": None}
        else:
            if head != snap["sha"]:
                actions.append("synchronize")
            if is_open and p["draft"] != snap["draft"]:
                actions.append("converted_to_draft" if p["draft"] else "ready_for_review")
        if not is_open:
            actions.append("closed")
        # The submitted reviews already seen, by id: a review left pending
        # keeps the id it was started with, so one submitted after a newer
        # one is still new.
        reviews = await gh.reviews(slug, p["number"])
        submitted = [r for r in reviews if r.get("state") != "PENDING"]

        def new(r: dict) -> bool:
            if not known:
                return _ts(r["submitted_at"]) >= since
            return r["id"] not in snap["reviews"]

        fresh = [r for r in submitted if new(r)]
        if emit:
            await self._emit_pr(slug, state, p, actions, fresh)
        snap.update(draft=p["draft"], updated=p["updated_at"], ref=p["head"]["ref"],
                    base=p["base"]["ref"], reviews=[r["id"] for r in submitted])
        if head != snap["sha"]:
            snap.update(sha=head, ci=None, head_at=utcnow().isoformat())
        if is_open:
            state["prs"][n] = snap
        else:
            state["prs"].pop(n, None)

    async def _emit_pr(self, slug: str, state: dict, p: dict, actions: list[str],
                       reviews: list[dict]) -> None:
        """PR actions in order, the new reviews before a `closed`. Only a close
        reads the full PR (merged, additions / deletions — what its webhook
        carries and the metrics use); the rest carry the listed PR."""
        gh = self.engine.github
        repo = {"full_name": state["repo"]}
        # Stable ids: a PR opens once and a close has its time; any other
        # change is "the one to this head after the previous poll" (head sha
        # + that poll's cursor), which a retried poll derives again from the
        # same unsaved snapshot while a newer push still gets its own id.
        tag = f"github:pr:{slug}#{p['number']}"
        for action in [a for a in actions if a != "closed"]:
            payload = {"action": action, "repository": repo, "pull_request": p}
            if action == "synchronize":  # the pusher, as near as REST tells
                payload["sender"] = {"login": await gh.commit_author(slug, p["head"]["sha"])}
            await self._emit("pull_request", f"{tag}:opened" if action == "opened"
                             else f"{tag}:{action}:{p['head']['sha']}:{state['cursor']}", payload)
        for r in reviews:
            await self._emit("pull_request_review", f"github:review:{r['id']}", {
                "action": "submitted", "repository": repo, "pull_request": p,
                "review": {**r, "state": (r.get("state") or "").lower()},
            })
        if "closed" in actions:
            await self._emit("pull_request", f"{tag}:closed:{p['closed_at']}", {
                "action": "closed", "repository": repo,
                "pull_request": await gh.pull(slug, p["number"]),
            })

    async def _check_ci(self, slug: str, state: dict, emit: bool) -> None:
        """A head's CI is reported once every check run on it completed. Only
        the bot's own PRs are checked again while red — a re-run going green
        is what the PR shepherd waits for."""
        origins, prefix = self.projects.instance_config.origins, self.settings.branch_prefix
        for n, snap in state["prs"].items():
            agent = origins.origin(snap["ref"], None, prefix) == "agent"
            if snap["ci"] in ("none", "success") or (snap["ci"] and not agent):
                continue
            runs = await self.engine.github.check_runs(slug, snap["sha"])
            if not runs:
                if utcnow() - _ts(snap["head_at"]) > _CI_GRACE:
                    snap["ci"] = "none"
                continue
            if any(r.get("status") != "completed" for r in runs):
                continue
            conclusion = _conclusion(runs)
            if conclusion == snap["ci"]:
                continue
            snap["ci"] = conclusion
            if not emit:
                continue
            await self._emit("check_suite", f"github:ci:{slug}#{n}:{snap['sha']}:{snap['ci']}", {
                "action": "completed", "repository": {"full_name": state["repo"]},
                "check_suite": {
                    "conclusion": snap["ci"], "head_branch": snap["ref"], "head_sha": snap["sha"],
                    "pull_requests": [{"number": int(n), "head": {"ref": snap["ref"], "sha": snap["sha"]},
                                       "base": {"ref": snap["base"]}}],
                },
            })

    async def _emit(self, name: str, delivery: str, payload: dict) -> None:
        ev = github_webhook.parse(name, delivery, payload, self.projects.instance_config.origins,
                                  self.settings.branch_prefix)
        if ev is not None:
            await github_webhook.ingest(self.engine.events, ev, self.enqueue)
