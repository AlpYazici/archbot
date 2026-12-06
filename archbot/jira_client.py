"""Jira Cloud client.

Implements the `Tracker` protocol (tracker.py) — the engine talks to this
client only through that interface.

Auth is Basic (bot email + API token, both from the environment). Read paths are always
live. Write paths (comments, transitions) are gated by two safety mechanisms:

  1. dry_run (default True): writes are logged and skipped, never sent.
  2. human-assignment guard: a transition's `fields` may never set an
     `assignee`. This bot must never assign a Jira issue to a human.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
from typing import Any
from urllib.parse import urlsplit

import httpx

from .adf import adf_to_text, markdown_to_adf
from .atlassian import AtlassianClient
from .config import Settings
from .models import Comment, IssueContext, Person
from .projects import Projects

log = logging.getLogger(__name__)

# The profile's analysis custom fields (URL fields) are appended to this;
# they are read only off a sub-task's PARENT for the PR body.
_BASE_FIELDS = (
    "summary,description,status,issuetype,labels,priority,parent,subtasks,"
    "components,attachment,reporter,assignee"
)

# Media host Jira redirects attachment downloads through; the site's own host
# (settings.jira_base_url) is allowed too. Nothing else is ever fetched.
_MEDIA_HOST = "api.media.atlassian.com"


class JiraError(RuntimeError):
    """A failed Jira call; `transient` when Jira was briefly unavailable (a
    429, a 5xx or a broken connection) after its retries — not a verdict on
    the work."""

    def __init__(self, message: str, transient: bool = False):
        super().__init__(message)
        self.transient = transient


# Seconds between the attempts of a call Jira answered with a transient error.
_RETRY_DELAYS = (1.0, 3.0)
_TRANSIENT_STATUS = frozenset((429, 502, 503, 504))


class HumanAssignmentBlocked(RuntimeError):
    """Raised when a transition would set a human assignee. Hard safety stop."""


def _assert_no_assignee(fields: dict[str, Any] | None, allowed: bool) -> None:
    """Refuse a transition whose `fields` would set `assignee.accountId`. This
    bot must never assign a Jira issue to a human."""
    if allowed or not fields:
        return
    if fields.get("assignee"):
        raise HumanAssignmentBlocked(
            "Refusing a transition that sets `assignee`. This bot must never "
            "assign issues to humans. Set allow_human_assignment=True to "
            "override (not recommended)."
        )


def resolve_components(issue: IssueContext, parent_components: list[str] | None) -> list[str]:
    """Repo mapping is by Jira component. A sub-task with no components of its
    own inherits its parent's."""
    return issue.components or list(parent_components or [])


def _field_link(value: Any) -> str | None:
    """Best-effort URL extraction for a custom field whose exact schema is
    unconfirmed (plain string vs. a web-link object): a non-empty string is
    used as-is, a dict is probed for its common URL keys."""
    if isinstance(value, str) and value.strip():
        return value.strip()
    if isinstance(value, dict):
        for key in ("url", "href", "value"):
            v = value.get(key)
            if isinstance(v, str) and v.strip():
                return v.strip()
    return None


class JiraClient(AtlassianClient):
    def __init__(self, settings: Settings | None = None, client: httpx.AsyncClient | None = None,
                 projects: Projects | None = None):
        super().__init__(settings, client)
        self.projects = projects or Projects.open(self.settings)
        self._bot_account_id: str | None = None

    async def _request(self, method: str, path: str, **kw: Any) -> httpx.Response:
        """One Jira call. A 429 is repeated for any call (Jira did not run
        it); a 5xx or a broken connection only for a read (GET, a search) —
        a write may have happened. Up to `_RETRY_DELAYS` more attempts, a
        Retry-After honoured (≤ 30 s)."""
        assert self._client is not None, "use `async with JiraClient(...)`"
        read = method == "GET" or path.endswith("/search/jql")
        for attempt, delay in enumerate((*_RETRY_DELAYS, None)):
            try:
                resp = await self._client.request(method, path, **kw)
            except httpx.TransportError as exc:
                if not read or delay is None:
                    raise JiraError(f"{method} {path} -> {type(exc).__name__}: {exc}", transient=True) from exc
                await asyncio.sleep(delay)
                continue
            transient = resp.status_code in _TRANSIENT_STATUS
            if transient and delay is not None and (read or resp.status_code == 429):
                after = resp.headers.get("Retry-After", "")
                await asyncio.sleep(min(float(after), 30.0) if after.isdigit() else delay)
                continue
            if resp.status_code >= 400:
                raise JiraError(f"{method} {path} -> HTTP {resp.status_code}: {resp.text[:400]}",
                                transient=transient)
            return resp
        raise AssertionError("unreachable")

    def _browse_url(self, key: str) -> str:
        return f"{self.settings.jira_base_url}/browse/{key}"

    # ---------------- identity ----------------

    async def me(self) -> str:
        if self._bot_account_id is None:
            data = (await self._request("GET", "/rest/api/3/myself")).json()
            self._bot_account_id = data["accountId"]
        return self._bot_account_id

    # ---------------- reads ----------------

    async def search(self, jql: str, limit: int = 300) -> list[dict]:
        """Issues matching `jql` as plain dicts (key, type, status and its
        category — new / indeterminate / done —, summary, description text,
        components, labels, parent key, assignee accountId, created, updated)
        — the nightly scanner's and the poller's input. Pages through the
        enhanced search API."""
        out: list[dict] = []
        token = None
        while len(out) < limit:
            body = {"jql": jql, "maxResults": min(100, limit - len(out)),
                    "fields": ["summary", "description", "issuetype", "status", "components",
                               "labels", "parent", "assignee", "created", "updated"]}
            if token:
                body["nextPageToken"] = token
            data = (await self._request("POST", "/rest/api/3/search/jql", json=body)).json()
            for it in data.get("issues", []):
                f = it.get("fields") or {}
                desc = f.get("description")
                out.append({
                    "key": it.get("key"), "id": it.get("id"),
                    "type": (f.get("issuetype") or {}).get("name"),
                    "subtask": (f.get("issuetype") or {}).get("subtask") is True,
                    "status": (f.get("status") or {}).get("name"),
                    "status_category": ((f.get("status") or {}).get("statusCategory") or {}).get("key"),
                    "summary": f.get("summary") or "",
                    "description": (adf_to_text(desc) if isinstance(desc, dict) else (desc or ""))[:1500],
                    "components": [c.get("name") for c in f.get("components") or []],
                    "labels": f.get("labels") or [],
                    "parent": (f.get("parent") or {}).get("key"),
                    "assignee": (f.get("assignee") or {}).get("accountId"),
                    "assignee_name": (f.get("assignee") or {}).get("displayName"),
                    "created": f.get("created"),
                    "updated": f.get("updated"),
                    "url": self._browse_url(it.get("key", "")),
                })
            token = data.get("nextPageToken")
            if not token or not data.get("issues"):
                break
        return out

    async def create_issue(self, project: str, issue_type: str, summary: str, description: str,
                           labels: list[str] | None = None, parent: str | None = None) -> str | None:
        """Create an issue (accepted factory suggestions, confirmed Assistant
        proposals) — under `parent` (a key) for a sub-task. Never sets an
        assignee; dry-run gated. Returns the new key."""
        if not self._writes_enabled("create issue", f"{project}: {summary[:80]}"):
            return None
        fields = {"project": {"key": project}, "issuetype": {"name": issue_type},
                  "summary": summary[:250], "description": markdown_to_adf(description),
                  "labels": labels or []}
        if parent:
            fields["parent"] = {"key": parent}
        _assert_no_assignee(fields, self.settings.allow_human_assignment)
        data = (await self._request("POST", "/rest/api/3/issue", json={"fields": fields})).json()
        return data.get("key")

    async def get_issue(self, issue_id: str) -> IssueContext:
        custom = self.projects.profile.tracker.fields
        wanted = ",".join([_BASE_FIELDS, *custom.values()])
        data = (
            await self._request("GET", f"/rest/api/3/issue/{issue_id}", params={"fields": wanted})
        ).json()
        fields = data["fields"]
        ba_field, ta_field = custom.get("business_analysis"), custom.get("technical_analysis")
        parent = fields.get("parent")
        parent_block = (
            {
                "id": parent["id"],
                "identifier": parent["key"],
                "title": (parent.get("fields") or {}).get("summary") or "",
                "url": self._browse_url(parent["key"]),
                # Jira's embedded parent summary always carries issuetype (no
                # extra read) — the hotfix tier reads it straight off here.
                "issue_type": ((parent.get("fields") or {}).get("issuetype") or {}).get("name"),
            }
            if parent
            else None
        )
        sub_issues = [
            {
                "id": s["id"],
                "identifier": s["key"],
                "title": (s.get("fields") or {}).get("summary") or "",
                "description": "",
                "url": self._browse_url(s["key"]),
                "state": ((s.get("fields") or {}).get("status") or {}).get("name"),
                "labels": [],
            }
            for s in fields.get("subtasks") or []
        ]
        description = fields.get("description")
        reporter = fields.get("reporter") or {}
        return IssueContext(
            id=data["id"],
            identifier=data["key"],
            title=fields.get("summary") or "",
            description=adf_to_text(description) if description else "",
            url=self._browse_url(data["key"]),
            state=(fields.get("status") or {}).get("name"),
            labels=list(fields.get("labels") or []),
            components=[c["name"] for c in fields.get("components") or []],
            issue_type=(fields.get("issuetype") or {}).get("name"),
            priority=(fields.get("priority") or {}).get("name"),
            reporter=(
                Person(account_id=reporter["accountId"], name=reporter.get("displayName"))
                if reporter.get("accountId") else None
            ),
            assignee_id=(fields.get("assignee") or {}).get("accountId") or "",
            closed=((fields.get("status") or {}).get("statusCategory") or {}).get("key") == "done",
            business_analysis_url=_field_link(fields.get(ba_field)) if ba_field else None,
            technical_analysis_url=_field_link(fields.get(ta_field)) if ta_field else None,
            parent=parent_block,
            sub_issues=sub_issues,
            attachments=[
                {"id": a.get("id"), "title": a.get("filename"), "url": a.get("content")}
                for a in fields.get("attachment") or []
            ],
            comments=await self.comments(issue_id),
        )

    async def changelog(self, issue_id: str) -> list[dict]:
        """The issue's latest (up to 100) change histories, oldest first:
        [{id, created, items: [{field, from, to, …}]}]. The API pages oldest
        first, so a longer history is read from its last page. `author` is
        the accountId of whoever made the change."""
        path = f"/rest/api/3/issue/{issue_id}/changelog"
        data = (await self._request("GET", path, params={"maxResults": 100})).json()
        if not data.get("isLast", True) and (data.get("total") or 0) > 100:
            params = {"startAt": data["total"] - 100, "maxResults": 100}
            data = (await self._request("GET", path, params=params)).json()
        return [{"id": h.get("id"), "created": h.get("created"), "items": h.get("items") or [],
                 "author": (h.get("author") or {}).get("accountId")}
                for h in data.get("values", [])]

    async def comments(self, issue_id: str) -> list[Comment]:
        """The issue's comments, each marked when the bot's account wrote it
        (best-effort: unmarked when the account cannot be read)."""
        data = (await self._request("GET", f"/rest/api/3/issue/{issue_id}/comment")).json()
        try:
            bot = await self.me()
        except Exception:  # noqa: BLE001 — the marking is best-effort, the comments are not
            bot = None
        comments = []
        for c in data.get("comments", []):
            author = c.get("author") or {}
            body = c.get("body")
            comments.append(
                Comment(
                    id=c["id"],
                    body=adf_to_text(body) if body else "",
                    user_name=author.get("displayName"),
                    user_id=author.get("accountId"),
                    created_at=c.get("created"),
                    by_bot=bool(bot) and author.get("accountId") == bot,
                )
            )
        return comments

    async def download_file(self, url: str, max_bytes: int) -> bytes | None:
        """Fetch a Jira attachment (issue screenshots). Restricted to the
        site's own host and Atlassian's media host — issue text is untrusted,
        and following it to arbitrary hosts with an authorized client would be
        an SSRF vector. Image content only, size-capped; returns None on any
        failure (the caller degrades gracefully)."""
        assert self._client is not None, "use `async with JiraClient(...)`"
        parts = urlsplit(url)
        site_host = urlsplit(self.settings.jira_base_url).hostname
        if parts.scheme != "https" or parts.hostname not in {site_host, _MEDIA_HOST}:
            log.warning("refusing non-Jira download: %s", url[:120])
            return None
        try:
            async with self._client.stream("GET", url, follow_redirects=True) as resp:
                if resp.status_code >= 400:
                    log.warning("download %s -> HTTP %s", url[:120], resp.status_code)
                    return None
                ctype = resp.headers.get("content-type", "")
                if not ctype.startswith("image/"):
                    log.warning("download %s: not an image (%s)", url[:120], ctype)
                    return None
                buf = bytearray()
                async for chunk in resp.aiter_bytes():
                    buf.extend(chunk)
                    if len(buf) > max_bytes:
                        log.warning("download %s over %d bytes — skipped", url[:120], max_bytes)
                        return None
                return bytes(buf)
        except httpx.HTTPError as exc:
            log.warning("download %s failed: %s", url[:120], exc)
            return None

    # ---------------- writes (guarded) ----------------

    async def post_comment(
        self, issue_id: str, body: str, mention: Person | None = None
    ) -> str | None:
        """Comment in ADF; `mention` is who the body's `adf.MENTION`
        placeholder addresses (a mention notifies — it never assigns)."""
        if not self._writes_enabled("comment", f"{issue_id}: {body[:80]}"):
            return None
        data = (
            await self._request(
                "POST",
                f"/rest/api/3/issue/{issue_id}/comment",
                json={"body": markdown_to_adf(body, mention)},
            )
        ).json()
        return data.get("id")

    async def set_field(self, issue_id: str, field: str, value: Any) -> bool:
        """Write ONE field (e.g. an analysis link custom field). Assignee is
        refused like everywhere else."""
        _assert_no_assignee({field: value}, self.settings.allow_human_assignment)
        if not self._writes_enabled("field", f"{issue_id}: {field}"):
            return False
        await self._request("PUT", f"/rest/api/3/issue/{issue_id}", json={"fields": {field: value}})
        return True

    async def log_work(self, issue_id: str, seconds: int, comment: str) -> bool:
        """Add a worklog entry. Jira rejects entries under one minute, so
        `seconds` is floored to 60. Workflows whose transitions require
        `timespent > 0` (the sub-task "Review" transition here) need one
        before the bot can move the issue."""
        seconds = max(60, int(seconds))
        if not self._writes_enabled("worklog", f"{issue_id}: {seconds}s"):
            return False
        await self._request(
            "POST",
            f"/rest/api/3/issue/{issue_id}/worklog",
            json={"timeSpentSeconds": seconds, "comment": markdown_to_adf(comment)},
        )
        return True

    async def attach(
        self, issue_id: str, url: str, title: str, subtitle: str | None = None
    ) -> str | None:
        # GitHub for Jira links PRs automatically via the branch/commit key
        # (see docs) — the bot never creates a remote link itself.
        return None

    async def upload_attachment(
        self, issue_id: str, filename: str, data: bytes, content_type: str
    ) -> str | None:
        """Attach a file to the issue: a multipart POST, field `file`, with
        `X-Atlassian-Token: no-check` (Jira refuses an upload without it).
        The multipart Content-Type is set here, with its boundary (httpx
        encodes the body with it): the client's JSON default would win
        otherwise. Returns the attachment's id."""
        if not self._writes_enabled("attachment", f"{issue_id}: {filename} ({len(data)} bytes)"):
            return None
        resp = await self._request(
            "POST", f"/rest/api/3/issue/{issue_id}/attachments",
            files={"file": (filename, data, content_type)},
            headers={"X-Atlassian-Token": "no-check",
                     "Content-Type": f"multipart/form-data; boundary={secrets.token_hex(16)}"},
        )
        items = resp.json()
        return str(items[0]["id"]) if items else None

    async def delete_attachment(self, attachment_id: str) -> None:
        if not self._writes_enabled("attachment delete", attachment_id):
            return
        await self._request("DELETE", f"/rest/api/3/attachment/{attachment_id}")

    async def _available_transitions(self, issue_id: str) -> list[dict[str, Any]]:
        data = (
            await self._request(
                "GET",
                f"/rest/api/3/issue/{issue_id}/transitions",
                params={"expand": "transitions.fields"},
            )
        ).json()
        return data.get("transitions", [])

    async def transition(
        self, issue: IssueContext, status_name: str, fields: dict[str, Any] | None = None
    ) -> bool:
        """Move an issue through the named workflow transition (found among
        those reachable from its CURRENT status — Jira has no direct "set
        state" mutation). Raises JiraError when the name isn't reachable or a
        screen validator rejects the transition (e.g. a missing required
        field); the caller decides how to surface that."""
        _assert_no_assignee(fields, self.settings.allow_human_assignment)
        available = await self._available_transitions(issue.identifier)
        match = next(
            (t for t in available if t["name"].lower() == status_name.lower()), None
        )
        if match is None:
            names = ", ".join(t["name"] for t in available) or "none"
            raise JiraError(
                f"transition '{status_name}' not reachable from the current status "
                f"(available: {names})"
            )
        if not self._writes_enabled("transition", f"{issue.identifier} -> {status_name}"):
            return False
        payload: dict[str, Any] = {"transition": {"id": match["id"]}}
        if fields:
            payload["fields"] = fields
        await self._request(
            "POST", f"/rest/api/3/issue/{issue.identifier}/transitions", json=payload
        )
        return True
