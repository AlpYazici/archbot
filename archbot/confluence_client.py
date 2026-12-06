"""Confluence Cloud client (analysis pages, the knowledge copy).

Same Atlassian site and credential as `jira_client.JiraClient` (Basic auth:
bot email + API token, both from the environment). Reads are always live; writes
(`create_page`, `update_page`) are dry-run gated and return None when skipped.
A 429 is retried after its `Retry-After`.

Only ever talks to `settings.jira_base_url`: page links come from issue fields
(untrusted text), so `page_id_from_url` refuses any URL on another host and
page ids must be numeric — an authorized client is never pointed elsewhere.
"""

from __future__ import annotations

import asyncio
import re
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
from pydantic import BaseModel

from .atlassian import AtlassianClient

_PAGE_PATH_RE = re.compile(r"/wiki/spaces/[^/]+/pages/(\d+)(?:/|$)")
_RATE_LIMIT_RETRIES = 4
_RETRY_AFTER_MAX = 60.0


class ConfluenceError(RuntimeError):
    pass


class Page(BaseModel):
    id: str
    title: str
    version: int
    space_id: str
    parent_id: str | None = None
    storage: str = ""
    url: str = ""
    updated: str = ""  # when the current version was created (ISO)


def _cql_quote(value: str) -> str:
    """A CQL string literal: backslashes and double quotes escaped."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _retry_after(resp: httpx.Response) -> float:
    """Seconds a 429 asks to wait (`Retry-After`), 5 when absent, capped."""
    try:
        return min(max(float(resp.headers.get("Retry-After", "5")), 0.0), _RETRY_AFTER_MAX)
    except ValueError:
        return 5.0


class ConfluenceClient(AtlassianClient):
    async def _request(self, method: str, path: str, **kw: Any) -> httpx.Response:
        assert self._client is not None, "use `async with ConfluenceClient(...)`"
        # Rate limited (429): wait what Retry-After asks (capped), a few times.
        for attempt in range(_RATE_LIMIT_RETRIES + 1):
            resp = await self._client.request(method, path, **kw)
            if resp.status_code != 429 or attempt == _RATE_LIMIT_RETRIES:
                break
            await asyncio.sleep(_retry_after(resp))
        if resp.status_code >= 400:
            raise ConfluenceError(f"{method} {path} -> HTTP {resp.status_code}: {resp.text[:400]}")
        return resp

    def page_id_from_url(self, url: str) -> str | None:
        """The page id in a Confluence link on this site: `/wiki/spaces/<KEY>/
        pages/<id>/…` or `…?pageId=<id>`. None for any other host, for a
        non-https URL, and for tiny links (`/wiki/x/<code>`) — those encode the
        id and would need a redirect to resolve."""
        parts = urlsplit((url or "").strip())
        site_host = urlsplit(self.settings.jira_base_url).hostname
        if parts.scheme != "https" or not site_host or parts.hostname != site_host:
            return None
        if m := _PAGE_PATH_RE.search(parts.path):
            return m.group(1)
        page_id = (parse_qs(parts.query).get("pageId") or [""])[0]
        return page_id if page_id.isdigit() else None

    def _page(self, data: dict[str, Any], storage: str = "") -> Page:
        links = data.get("_links") or {}
        base = links.get("base") or f"{self.settings.jira_base_url}/wiki"
        body = ((data.get("body") or {}).get("storage") or {}).get("value")
        version = data.get("version") or {}
        return Page(
            id=str(data["id"]),
            title=data.get("title") or "",
            version=int(version.get("number") or 1),
            space_id=str(data.get("spaceId") or ""),
            parent_id=str(data["parentId"]) if data.get("parentId") else None,
            storage=body if body is not None else storage,
            url=base + links["webui"] if links.get("webui") else "",
            updated=version.get("createdAt") or "",
        )

    # ---------------- reads ----------------

    async def get_page(self, page_id: str) -> Page:
        if not str(page_id).isdigit():
            raise ValueError(f"not a Confluence page id: {page_id!r}")
        data = (
            await self._request(
                "GET", f"/wiki/api/v2/pages/{page_id}", params={"body-format": "storage"}
            )
        ).json()
        return self._page(data)

    async def find_page(self, space_key: str, title: str) -> Page | None:
        """The page titled exactly `title` in space `space_key`, or None."""
        cql = f"space={_cql_quote(space_key)} AND title={_cql_quote(title)}"
        data = (
            await self._request(
                "GET", "/wiki/rest/api/content/search", params={"cql": cql, "limit": 1}
            )
        ).json()
        results = data.get("results") or []
        return await self.get_page(str(results[0]["id"])) if results else None

    async def space(self, key: str) -> dict | None:
        """The space with key `key` (v2: id, key, name, type), or None."""
        data = (await self._request("GET", "/wiki/api/v2/spaces", params={"keys": key})).json()
        return next((s for s in data.get("results") or [] if s.get("key") == key), None)

    async def space_pages(self, space_id: str) -> list[Page]:
        """Every current page of a space — id, title, version, parent, link;
        no bodies — following the v2 cursor pagination (only ever on this
        site's own API path)."""
        if not str(space_id).isdigit():
            raise ValueError(f"not a Confluence space id: {space_id!r}")
        pages: list[Page] = []
        path: str | None = f"/wiki/api/v2/spaces/{space_id}/pages"
        params: dict | None = {"limit": 250, "status": "current"}
        while path:
            data = (await self._request("GET", path, params=params)).json()
            pages += [self._page(p) for p in data.get("results") or []]
            nxt = (data.get("_links") or {}).get("next") or ""
            path = nxt if nxt.startswith("/wiki/api/v2/") else None
            params = None  # the next link carries the cursor and the limit
        return pages

    # ---------------- writes (guarded) ----------------

    async def create_page(
        self, space_id: str, parent_id: str | None, title: str, storage: str
    ) -> Page | None:
        if not self._writes_enabled("create page", f"{space_id}: {title}"):
            return None
        payload: dict[str, Any] = {
            "spaceId": space_id,
            "status": "current",
            "title": title,
            "body": {"representation": "storage", "value": storage},
        }
        if parent_id:
            payload["parentId"] = parent_id
        data = (await self._request("POST", "/wiki/api/v2/pages", json=payload)).json()
        return self._page(data, storage)

    async def update_page(self, page: Page, storage: str, title: str | None = None) -> Page | None:
        """Replace the page body (and optionally its title) as version + 1."""
        new_title = title or page.title
        if not self._writes_enabled("update page", f"{page.id}: {new_title}"):
            return None
        payload = {
            "id": page.id,
            "status": "current",
            "title": new_title,
            "body": {"representation": "storage", "value": storage},
            "version": {"number": page.version + 1},
        }
        data = (await self._request("PUT", f"/wiki/api/v2/pages/{page.id}", json=payload)).json()
        return self._page(data, storage)
