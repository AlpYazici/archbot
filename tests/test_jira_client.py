from pathlib import Path

import httpx
import pytest

from archbot.adf import MENTION
from archbot.config import Settings
from archbot.jira_client import (
    HumanAssignmentBlocked,
    JiraClient,
    JiraError,
    resolve_components,
)
from archbot.models import IssueContext, Person
from archbot.simulation import RecordingTracker
from archbot.tracker import Tracker

ACME_PROFILE = Path(__file__).resolve().parents[1] / "examples" / "acme" / "projects" / "acme"
BASE = "https://example.atlassian.net"


@pytest.fixture(autouse=True)
def _own_db(tmp_path, monkeypatch):
    """The profile lives in the database: a fresh one per test, seeded from ACME_PROFILE."""
    monkeypatch.setenv("ARCHBOT_DB_PATH", str(tmp_path / "a.db"))


def _settings(**kw) -> Settings:
    base = {
        "jira_bot_email": "bot@x.com",
        "jira_bot_api_token": "tok",
        "jira_base_url": BASE,
        "dry_run": True,
        "allow_human_assignment": False,
        # The analysis custom fields (customfield_10100/10101) are profile data.
        "profile_dir": str(ACME_PROFILE),
    }
    base.update(kw)
    return Settings(**base)


def _client(handler, settings: Settings | None = None) -> JiraClient:
    transport = httpx.MockTransport(handler)
    http = httpx.AsyncClient(transport=transport, base_url=BASE)
    return JiraClient(settings=settings or _settings(), client=http)


# ---------------- auth ----------------


async def test_aenter_fails_fast_on_missing_bot_email():
    client = JiraClient(settings=_settings(jira_bot_email=None))
    with pytest.raises(RuntimeError, match="Jira bot email missing"):
        async with client:
            pass


# ---------------- me() ----------------


async def test_me_fetches_and_caches():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(200, json={"accountId": "acc-1"})

    async with _client(handler) as c:
        assert await c.me() == "acc-1"
        assert await c.me() == "acc-1"
    assert calls == ["/rest/api/3/myself"]  # second call used the cache


# ---------------- get_issue ----------------


def _issue_payload(**overrides):
    payload = {
        "id": "10001",
        "key": "ACME-5",
        "fields": {
            "summary": "Do the thing",
            "description": {
                "type": "doc",
                "version": 1,
                "content": [{"type": "paragraph", "content": [{"type": "text", "text": "desc body"}]}],
            },
            "status": {"name": "In Progress"},
            "issuetype": {"name": "Sub-task"},
            "priority": {"name": "High"},
            "labels": ["arch-bot", "security"],
            "components": [{"id": "1", "name": "backend"}],
            "parent": {
                "id": "9999",
                "key": "ACME-1",
                "fields": {"summary": "Parent story", "issuetype": {"name": "Story"}},
            },
            "subtasks": [
                {"id": "10002", "key": "ACME-6", "fields": {"summary": "Other sub", "status": {"name": "Done"}}}
            ],
            "attachment": [
                {"id": "1", "filename": "shot.png", "content": f"{BASE}/rest/api/3/attachment/content/1"}
            ],
            "customfield_10101": "https://confluence.example/ta",
        },
    }
    payload["fields"].update(overrides)
    return payload


async def test_get_issue_maps_all_fields():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/rest/api/3/issue/ACME-5":
            return httpx.Response(200, json=_issue_payload())
        if request.url.path == "/rest/api/3/issue/ACME-5/comment":
            return httpx.Response(
                200,
                json={
                    "comments": [
                        {
                            "id": "c1",
                            "body": {
                                "type": "doc",
                                "version": 1,
                                "content": [{"type": "paragraph", "content": [{"type": "text", "text": "approved"}]}],
                            },
                            "author": {"accountId": "acc-human", "displayName": "Dana"},
                            "created": "2024-01-01T10:00:00.000+0000",
                        }
                    ]
                },
            )
        raise AssertionError(request.url.path)

    async with _client(handler) as c:
        issue = await c.get_issue("ACME-5")

    assert isinstance(issue, IssueContext)
    assert issue.id == "10001"
    assert issue.identifier == "ACME-5"
    assert issue.title == "Do the thing"
    assert issue.description == "desc body"
    assert issue.url == f"{BASE}/browse/ACME-5"
    assert issue.state == "In Progress"
    assert issue.issue_type == "Sub-task"
    assert issue.priority == "High"
    assert issue.technical_analysis_url == "https://confluence.example/ta"
    assert issue.labels == ["arch-bot", "security"]
    assert issue.components == ["backend"]
    assert issue.parent == {
        "id": "9999", "identifier": "ACME-1", "title": "Parent story",
        "url": f"{BASE}/browse/ACME-1", "issue_type": "Story",
    }
    assert issue.sub_issues == [
        {
            "id": "10002",
            "identifier": "ACME-6",
            "title": "Other sub",
            "description": "",
            "url": f"{BASE}/browse/ACME-6",
            "state": "Done",
            "labels": [],
        }
    ]
    assert issue.attachments == [
        {"id": "1", "title": "shot.png", "url": f"{BASE}/rest/api/3/attachment/content/1"}
    ]
    assert len(issue.comments) == 1
    assert issue.comments[0].body == "approved"
    assert issue.comments[0].user_id == "acc-human"
    assert issue.comments[0].user_name == "Dana"


async def test_get_issue_no_parent_no_description():
    payload = _issue_payload(parent=None, description=None, components=[], attachment=[], subtasks=[])

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/comment"):
            return httpx.Response(200, json={"comments": []})
        return httpx.Response(200, json=payload)

    async with _client(handler) as c:
        issue = await c.get_issue("ACME-5")
    assert issue.parent is None
    assert issue.description == ""
    assert issue.components == []
    assert issue.sub_issues == []


async def test_get_issue_technical_analysis_as_link_object():
    # The field's exact schema is unconfirmed (plain string vs. a web-link
    # object) — a dict value is probed for its common URL keys.
    payload = _issue_payload(customfield_10101={"url": "https://confluence.example/other"})

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/comment"):
            return httpx.Response(200, json={"comments": []})
        return httpx.Response(200, json=payload)

    async with _client(handler) as c:
        issue = await c.get_issue("ACME-5")
    assert issue.technical_analysis_url == "https://confluence.example/other"


async def test_get_issue_reads_the_reporter():
    seen = {}
    payload = _issue_payload(reporter={"accountId": "acc-rep", "displayName": "Rep Orter"})

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/comment"):
            return httpx.Response(200, json={"comments": []})
        seen["fields"] = request.url.params["fields"].split(",")
        return httpx.Response(200, json=payload)

    async with _client(handler) as c:
        issue = await c.get_issue("ACME-5")
        assert "reporter" in seen["fields"]
        assert issue.reporter == Person(account_id="acc-rep", name="Rep Orter")
        # No reporter field (anonymous / hidden) -> nobody to ask.
        payload["fields"]["reporter"] = None
        assert (await c.get_issue("ACME-5")).reporter is None


# ---------------- post_comment ----------------


async def test_post_comment_dry_run_skips(caplog):
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no HTTP call expected in dry_run")

    caplog.set_level("INFO")
    async with _client(handler, _settings(dry_run=True)) as c:
        assert await c.post_comment("ACME-5", "hello") is None
        assert await c.post_comment("ACME-5", f"{MENTION} hi", mention=Person(account_id="a")) is None
    # Logged under the client's own module, as a logger-name filter expects.
    assert {r.name for r in caplog.records if "[dry_run]" in r.message} == {"archbot.jira_client"}


async def test_post_comment_mentions_and_never_assigns():
    import json as _json

    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path, _json.loads(request.content)))
        return httpx.Response(200, json={"id": "c-7"})

    async with _client(handler, _settings(dry_run=False)) as c:
        await c.post_comment("ACME-5", f"{MENTION} please answer:\n- why?",
                             mention=Person(account_id="acc-rep", name="Rep"))

    [(method, path, body)] = calls  # one write: the comment, nothing else
    assert (method, path) == ("POST", "/rest/api/3/issue/ACME-5/comment")
    assert body["body"]["content"][0]["content"][0] == {
        "type": "mention", "attrs": {"id": "acc-rep", "text": "@Rep"},
    }
    assert "assignee" not in _json.dumps(body)


async def test_post_comment_sends_adf_body():
    import json as _json

    sent = {}

    def handler(request: httpx.Request) -> httpx.Response:
        sent["path"] = request.url.path
        sent["body"] = _json.loads(request.content)
        return httpx.Response(200, json={"id": "c-99"})

    async with _client(handler, _settings(dry_run=False)) as c:
        cid = await c.post_comment("ACME-5", "**onemli** not")

    assert cid == "c-99"
    assert sent["path"] == "/rest/api/3/issue/ACME-5/comment"
    body_adf = sent["body"]["body"]
    assert body_adf["type"] == "doc"
    texts = body_adf["content"][0]["content"]
    assert any(n.get("marks") for n in texts)  # the bold mark made it through


# ---------------- worklog ----------------

async def test_log_work_posts_seconds_floored_to_a_minute():
    import json as _json

    sent = {}

    def handler(request: httpx.Request) -> httpx.Response:
        sent["path"] = request.url.path
        sent["body"] = _json.loads(request.content)
        return httpx.Response(201, json={"id": "w-1"})

    async with _client(handler, _settings(dry_run=False)) as c:
        assert await c.log_work("ACME-5", 12, "run time") is True

    assert sent["path"] == "/rest/api/3/issue/ACME-5/worklog"
    assert sent["body"]["timeSpentSeconds"] == 60
    assert sent["body"]["comment"]["type"] == "doc"


async def test_log_work_dry_run_skips():
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no HTTP call expected in dry_run")

    async with _client(handler, _settings(dry_run=True)) as c:
        assert await c.log_work("ACME-5", 600, "run time") is False


# ---------------- transition ----------------


def _issue_ctx(**kw) -> IssueContext:
    base = {"id": "1", "identifier": "ACME-5", "title": "t"}
    base.update(kw)
    return IssueContext(**base)


async def test_transition_success():
    posted = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/rest/api/3/issue/ACME-5/transitions" and request.method == "GET":
            return httpx.Response(
                200,
                json={"transitions": [{"id": "11", "name": "Start"}, {"id": "21", "name": "Review"}]},
            )
        if request.url.path == "/rest/api/3/issue/ACME-5/transitions" and request.method == "POST":
            import json as _json

            posted["body"] = _json.loads(request.content)
            return httpx.Response(204)
        raise AssertionError((request.method, request.url.path))

    async with _client(handler, _settings(dry_run=False)) as c:
        ok = await c.transition(_issue_ctx(), "start")

    assert ok is True
    assert posted["body"] == {"transition": {"id": "11"}}


async def test_transition_dry_run_skips_post_but_still_resolves_name():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"  # the write (POST) must never happen
        return httpx.Response(200, json={"transitions": [{"id": "11", "name": "Start"}]})

    async with _client(handler, _settings(dry_run=True)) as c:
        assert await c.transition(_issue_ctx(), "Start") is False


async def test_transition_name_not_reachable_raises():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"transitions": [{"id": "11", "name": "Start"}]})

    async with _client(handler, _settings(dry_run=False)) as c:
        with pytest.raises(JiraError, match="not reachable"):
            await c.transition(_issue_ctx(), "Review")


async def test_transition_validator_rejection_surfaces_as_jira_error():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"transitions": [{"id": "11", "name": "Start"}]})
        return httpx.Response(400, json={"errorMessages": ["Original estimate is required"]})

    async with _client(handler, _settings(dry_run=False)) as c:
        with pytest.raises(JiraError, match="Original estimate"):
            await c.transition(_issue_ctx(), "Start")


async def test_transition_blocks_human_assignee():
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("must never reach HTTP when assignee guard fires")

    async with _client(handler, _settings(dry_run=False)) as c:
        with pytest.raises(HumanAssignmentBlocked):
            await c.transition(_issue_ctx(), "Start", fields={"assignee": {"accountId": "human-1"}})


# ---------------- download_file ----------------


async def test_download_file_accepts_site_host():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "image/png"}, content=b"PNGDATA")

    async with _client(handler) as c:
        data = await c.download_file(f"{BASE}/rest/api/3/attachment/content/1", 1024)
    assert data == b"PNGDATA"


async def test_download_file_accepts_media_host():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "image/jpeg"}, content=b"JPEGDATA")

    async with _client(handler) as c:
        data = await c.download_file("https://api.media.atlassian.com/file/abc", 1024)
    assert data == b"JPEGDATA"


async def test_download_file_rejects_other_hosts():
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("must not be called for a disallowed host")

    async with _client(handler) as c:
        assert await c.download_file("https://evil.example.com/x.png", 1024) is None


async def test_download_file_rejects_non_image_content_type():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/html"}, content=b"<html>")

    async with _client(handler) as c:
        assert await c.download_file(f"{BASE}/rest/api/3/attachment/content/1", 1024) is None


async def test_download_file_rejects_over_max_bytes():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "image/png"}, content=b"X" * 100)

    async with _client(handler) as c:
        assert await c.download_file(f"{BASE}/rest/api/3/attachment/content/1", 10) is None


# ---------------- attach (no-op: GitHub for Jira links automatically) ----------------


async def test_attach_is_a_noop():
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("attach must never call the Jira API")

    async with _client(handler) as c:
        assert await c.attach("ACME-5", "https://github.com/x/y/pull/1", "PR") is None


# ---------------- upload_attachment (a UI change's screenshots) ----------------

PNG = b"\x89PNG\r\n\x1a\n" + bytes(24)


async def test_upload_attachment_posts_multipart_with_the_no_check_header():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(method=request.method, path=request.url.path, headers=request.headers,
                    body=request.read())
        return httpx.Response(200, json=[{"id": "10100", "filename": "invoice-list-empty.png"}])

    # The client the way JiraClient builds its own: a JSON Content-Type by default.
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url=BASE,
                             headers={"Content-Type": "application/json"})
    async with JiraClient(settings=_settings(dry_run=False), client=http) as c:
        assert await c.upload_attachment("10001", "invoice-list-empty.png", PNG, "image/png") == "10100"
    assert (seen["method"], seen["path"]) == ("POST", "/rest/api/3/issue/10001/attachments")
    assert seen["headers"]["x-atlassian-token"] == "no-check"
    ctype = seen["headers"]["content-type"]
    assert ctype.startswith("multipart/form-data; boundary=")
    boundary = ctype.split("boundary=", 1)[1].encode()
    body = seen["body"]
    assert body.startswith(b"--" + boundary + b"\r\n") and body.endswith(b"--" + boundary + b"--\r\n")
    assert (b'Content-Disposition: form-data; name="file"; filename="invoice-list-empty.png"\r\n'
            b"Content-Type: image/png\r\n\r\n" + PNG + b"\r\n") in body


async def test_upload_attachment_dry_run_sends_nothing():
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("a dry run must not upload")

    async with _client(handler) as c:
        assert await c.upload_attachment("10001", "a.png", PNG, "image/png") is None


async def test_delete_attachment_and_its_dry_run():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        return httpx.Response(204)

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url=BASE)
    async with JiraClient(settings=_settings(dry_run=False), client=http) as c:
        await c.delete_attachment("10100")
    assert seen == [("DELETE", "/rest/api/3/attachment/10100")]

    def refuse(request: httpx.Request) -> httpx.Response:
        raise AssertionError("a dry run must not delete")

    async with _client(refuse) as c:
        await c.delete_attachment("10100")


# ---------------- changelog (poller) ----------------


async def test_changelog_reads_the_latest_page():
    """Histories page oldest first: past 100 the last page is read."""
    starts = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/rest/api/3/issue/10001/changelog"
        start = int(request.url.params.get("startAt", 0))
        starts.append(start)
        values = [{"id": str(i), "created": "2026-10-14T10:00:00.000+0000",
                   "items": [{"field": "assignee", "to": "bot"}]} for i in range(start, min(start + 100, 130))]
        return httpx.Response(200, json={"total": 130, "isLast": start + 100 >= 130, "values": values})

    async with _client(handler) as c:
        history = await c.changelog("10001")
    assert starts == [0, 30]
    assert [h["id"] for h in history] == [str(i) for i in range(30, 130)]
    assert history[-1]["items"] == [{"field": "assignee", "to": "bot"}]


# ---------------- pure helpers ----------------


def test_resolve_components_falls_back_to_parent():
    sub = _issue_ctx(components=[])
    assert resolve_components(sub, ["backend", "frontend"]) == ["backend", "frontend"]


def test_resolve_components_keeps_own():
    sub = _issue_ctx(components=["backend"])
    assert resolve_components(sub, ["other"]) == ["backend"]


def test_resolve_components_no_parent_either():
    sub = _issue_ctx(components=[])
    assert resolve_components(sub, None) == []


# ---------------- transient errors ----------------

async def test_reads_retry_a_transient_error_writes_only_a_429(monkeypatch):
    monkeypatch.setattr("archbot.jira_client._RETRY_DELAYS", (0, 0))
    calls = []

    def handler(req):
        calls.append(req.method)
        if req.method == "GET" and len(calls) == 1:
            return httpx.Response(503, text="busy")
        if req.method == "POST" and calls.count("POST") == 1:
            return httpx.Response(429, headers={"Retry-After": "0"}, text="slow down")
        if req.method == "POST":
            raise httpx.ConnectError("reset")
        return httpx.Response(200, json={"accountId": "bot-1"})
    async with _client(handler) as jira:
        assert await jira.me() == "bot-1"                       # 503, then the answer
        with pytest.raises(JiraError) as err:                   # a write is not repeated
            await jira._request("POST", "/rest/api/3/issue/1/comment", json={})
        assert err.value.transient
    assert calls == ["GET", "GET", "POST", "POST"]              # the 429 was, the reset was not

    def failing(req):
        return httpx.Response(503, text="down")
    async with _client(failing) as jira:
        with pytest.raises(JiraError) as err:
            await jira.me()
        assert err.value.transient and "HTTP 503" in str(err.value)


async def test_comments_mark_the_bots_own():
    def handler(req):
        if req.url.path.endswith("/myself"):
            return httpx.Response(200, json={"accountId": "bot-1"})
        return httpx.Response(200, json={"comments": [
            {"id": "1", "author": {"accountId": "bot-1", "displayName": "archbot"}, "body": None},
            {"id": "2", "author": {"accountId": "u-2", "displayName": "Ada"}, "body": None}]})
    async with _client(handler) as jira:
        assert [c.by_bot for c in await jira.comments("K-1")] == [True, False]


# ---------------- the Tracker protocol ----------------

def test_the_trackers_implement_the_tracker_protocol():
    """Every module reaches the tracker through `Tracker` (tracker.py): the
    Jira client and the simulation's recording tracker carry all of it."""
    assert isinstance(_client(lambda req: httpx.Response(200)), Tracker)
    assert isinstance(RecordingTracker({}), Tracker)
