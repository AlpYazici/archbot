"""Confluence client: URL -> page id (same host only), page reads, CQL
escaping, dry-run gated writes and the version bump on update."""

import json

import httpx
import pytest

from archbot.config import Settings
from archbot.confluence_client import ConfluenceClient, ConfluenceError, Page

BASE = "https://example.atlassian.net"


def _settings(**kw) -> Settings:
    base = {"jira_bot_email": "bot@x.com", "jira_bot_api_token": "tok", "jira_base_url": BASE,
                "dry_run": True}
    base.update(kw)
    return Settings(**base)


def _client(handler, **kw) -> ConfluenceClient:
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url=BASE)
    return ConfluenceClient(settings=_settings(**kw), client=http)


def _page_json(**over):
    data = {
        "id": "123", "title": "X-1 · Business analysis", "spaceId": "77", "parentId": "9",
        "version": {"number": 4},
        "body": {"storage": {"value": "<p>hi</p>"}},
        "_links": {"base": f"{BASE}/wiki", "webui": "/spaces/AN/pages/123/X-1"},
    }
    data.update(over)
    return data


def test_page_id_from_url():
    c = ConfluenceClient(settings=_settings())
    assert c.page_id_from_url(f"{BASE}/wiki/spaces/AN/pages/123/Some+Title") == "123"
    assert c.page_id_from_url(f"{BASE}/wiki/spaces/AN/pages/123") == "123"
    assert c.page_id_from_url(f"{BASE}/wiki/pages/viewpage.action?pageId=456") == "456"
    assert c.page_id_from_url(f"{BASE}/wiki/x/AbCd") is None  # tiny link: not resolved
    # Foreign host / non-https: never followed with the site credential.
    assert c.page_id_from_url("https://evil.example/wiki/spaces/AN/pages/123/x") is None
    assert c.page_id_from_url("http://example.atlassian.net/wiki/spaces/AN/pages/123") is None
    assert c.page_id_from_url("https://example.atlassian.net.evil.io/wiki/spaces/A/pages/1") is None


async def test_get_page():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, dict(request.url.params)))
        return httpx.Response(200, json=_page_json())

    async with _client(handler) as c:
        page = await c.get_page("123")
    assert seen == [("/wiki/api/v2/pages/123", {"body-format": "storage"})]
    assert page == Page(id="123", title="X-1 · Business analysis", version=4, space_id="77",
                        parent_id="9", storage="<p>hi</p>",
                        url=f"{BASE}/wiki/spaces/AN/pages/123/X-1")


async def test_get_page_rejects_non_numeric_id():
    async with _client(lambda r: httpx.Response(200, json={})) as c:
        with pytest.raises(ValueError):
            await c.get_page("../../rest/api/3/myself")


async def test_find_page_escapes_cql():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.params.get("cql"))
        if request.url.path == "/wiki/rest/api/content/search":
            return httpx.Response(200, json={"results": [{"id": "123"}]})
        return httpx.Response(200, json=_page_json())

    async with _client(handler) as c:
        page = await c.find_page("AN", 'X-1 "quoted" \\ title')
    assert seen[0] == 'space="AN" AND title="X-1 \\"quoted\\" \\\\ title"'
    assert page is not None and page.id == "123"


async def test_find_page_none():
    async with _client(lambda r: httpx.Response(200, json={"results": []})) as c:
        assert await c.find_page("AN", "nope") is None


async def test_http_error_raises():
    async with _client(lambda r: httpx.Response(404, text="gone")) as c:
        with pytest.raises(ConfluenceError, match="404"):
            await c.get_page("1")


async def test_writes_skipped_in_dry_run():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.method)
        return httpx.Response(200, json=_page_json())

    page = Page(id="123", title="t", version=4, space_id="77")
    async with _client(handler) as c:
        assert await c.create_page("77", "9", "t", "<p>x</p>") is None
        assert await c.update_page(page, "<p>x</p>") is None
    assert calls == []


async def test_create_and_update_live():
    bodies = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        bodies.append((request.method, request.url.path, body))
        number = (body.get("version") or {}).get("number", 1)
        return httpx.Response(200, json=_page_json(title=body["title"], version={"number": number},
                                                   body={}))

    async with _client(handler, dry_run=False) as c:
        created = await c.create_page("77", "9", "new", "<p>a</p>")
        updated = await c.update_page(created, "<p>b</p>", title="renamed")

    method, path, body = bodies[0]
    assert (method, path) == ("POST", "/wiki/api/v2/pages")
    assert body == {"spaceId": "77", "status": "current", "title": "new", "parentId": "9",
                    "body": {"representation": "storage", "value": "<p>a</p>"}}
    assert created.storage == "<p>a</p>"  # response without a body: what was sent
    method, path, body = bodies[1]
    assert (method, path) == ("PUT", "/wiki/api/v2/pages/123")
    assert body["version"] == {"number": created.version + 1}
    assert body["title"] == "renamed" and body["body"]["value"] == "<p>b</p>"
    assert updated.version == created.version + 1 and updated.storage == "<p>b</p>"


# ---------------- space listing (the knowledge copy) and rate limits ----------------

async def test_space_and_paginated_pages():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, dict(request.url.params)))
        if request.url.path == "/wiki/api/v2/spaces":
            return httpx.Response(200, json={"results": [
                {"id": "77", "key": "AN", "name": "Analyses", "type": "global"}]})
        if "cursor" not in request.url.params:
            return httpx.Response(200, json={
                "results": [_page_json(id="1", parentId=None,
                                       version={"number": 3, "createdAt": "2026-10-01T10:00:00Z"})],
                "_links": {"next": "/wiki/api/v2/spaces/77/pages?cursor=abc&limit=250"}})
        if request.url.params["cursor"] == "abc":
            return httpx.Response(200, json={
                "results": [_page_json(id="2", parentId="1")],
                # a next link off this site's API path is never followed
                "_links": {"next": "https://evil.example/wiki/api/v2/x?cursor=zzz"}})
        return httpx.Response(500)

    async with _client(handler) as c:
        space = await c.space("AN")
        pages = await c.space_pages(space["id"])
        with pytest.raises(ValueError):
            await c.space_pages("../pages")
    assert space["name"] == "Analyses"
    assert seen[0] == ("/wiki/api/v2/spaces", {"keys": "AN"})
    assert seen[1] == ("/wiki/api/v2/spaces/77/pages", {"limit": "250", "status": "current"})
    assert seen[2] == ("/wiki/api/v2/spaces/77/pages", {"cursor": "abc", "limit": "250"})
    assert len(seen) == 3
    assert [(p.id, p.parent_id, p.version) for p in pages] == [("1", None, 3), ("2", "1", 4)]
    assert pages[0].updated == "2026-10-01T10:00:00Z"


async def test_rate_limit_waits_retry_after(monkeypatch):
    waits, calls = [], []

    async def fake_sleep(s):
        waits.append(s)

    monkeypatch.setattr("archbot.confluence_client.asyncio.sleep", fake_sleep)

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) <= 2:
            return httpx.Response(429, headers={"Retry-After": "7" if len(calls) == 1 else "999"})
        return httpx.Response(200, json=_page_json())

    async with _client(handler) as c:
        assert (await c.get_page("123")).id == "123"
    assert waits == [7.0, 60.0]                                   # capped

    calls.clear()
    async with _client(lambda r: calls.append(1) or httpx.Response(429)) as c:
        with pytest.raises(ConfluenceError, match="429"):
            await c.get_page("123")
    assert len(calls) == 5                                         # 1 + 4 retries, then the error
