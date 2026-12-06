"""The GitHub client (github.py) around the `gh` CLI: which PR counts as the
branch's existing one, a body over GitHub's limit, a review's inline comments."""

import asyncio
import json

from archbot import github, github_auth
from archbot.config import Settings


def _client(monkeypatch, out: str, rc: int = 0) -> github.GitHubClient:
    async def run(argv, cwd=None, check=True, **kw):
        assert argv[1:4] == ["pr", "view", "arch-bot/X-1-y"] and "url,state" in argv
        return rc, out, ""
    monkeypatch.setattr(github, "gh_run", run)
    return github.GitHubClient(Settings())


def test_only_an_open_pr_is_the_branchs_existing_one(monkeypatch):
    # A human closed the PR, the bot ran again on the same branch
    # and reported the closed PR instead of opening a new one.
    def url(out, rc=0):
        return asyncio.run(_client(monkeypatch, out, rc).existing_pr_url("/wd", "arch-bot/X-1-y"))

    assert url('{"url": "https://github.com/o/r/pull/7", "state": "OPEN"}') == "https://github.com/o/r/pull/7"
    assert url('{"url": "https://github.com/o/r/pull/7", "state": "CLOSED"}') is None
    assert url('{"url": "https://github.com/o/r/pull/7", "state": "MERGED"}') is None
    assert url("no pull requests found for branch", rc=1) is None
    assert url("not json") is None


def test_a_pr_body_over_githubs_limit_is_cut(monkeypatch):
    """GitHub refuses a body over 65,536 characters: a long self-review list
    must never stop the PR from opening."""
    seen = []

    async def run(argv, cwd=None, check=True, **kw):
        if argv[1:3] == ["pr", "view"]:
            return 1, "no pull requests found", ""
        seen.append(argv[argv.index("--body") + 1])
        return 0, "https://github.com/o/r/pull/8", ""
    monkeypatch.setattr(github, "gh_run", run)
    client = github.GitHubClient(Settings(dry_run=False))
    url = asyncio.run(client.create_pr("/wd", "test", "arch-bot/X-1-y", "t", "x" * 100_000))
    assert url == "https://github.com/o/r/pull/8"
    assert len(seen[0]) < 65_536 and seen[0].endswith("conversation on the dashboard)")
    assert github._fit("short") == "short"


def test_a_reviews_inline_comments_are_read_page_by_page(monkeypatch):
    pages = {1: [{"path": "a.py", "line": i, "body": "x"} for i in range(100)],
             2: [{"path": "b.py", "original_line": 7, "body": "y"}]}

    async def run(argv, cwd=None, check=True, **kw):
        page = int(argv[2].rsplit("page=", 1)[1])
        return 0, json.dumps(pages.get(page, [])), ""
    monkeypatch.setattr(github, "gh_run", run)
    got = asyncio.run(github.GitHubClient(Settings()).review_comments("o/r", 8, 5))
    assert len(got) == 101
    assert got[-1] == {"id": None, "in_reply_to_id": None, "path": "b.py", "line": 7, "body": "y"}


def test_a_pr_opens_as_draft_or_ready_and_asks_its_reviewers(monkeypatch):
    """`draft` (the project's `[pr] draft`) decides draft or ready; the
    reviewers are asked after the PR opened, and a refused request never
    costs the PR."""
    calls = []

    async def run(argv, cwd=None, check=True, **kw):
        calls.append(argv[1:])
        if argv[1:3] == ["pr", "view"]:
            return 1, "no pull requests found", ""
        if argv[1:3] == ["pr", "edit"]:
            return 1, "", "could not request reviewer"
        return 0, "https://github.com/o/r/pull/9", ""
    monkeypatch.setattr(github, "gh_run", run)
    client = github.GitHubClient(Settings(dry_run=False))
    assert asyncio.run(client.create_pr("/wd", "test", "arch-bot/X-1-y", "t", "b",
                                        reviewers=["ana", "bob"])) == "https://github.com/o/r/pull/9"
    create = next(c for c in calls if c[:2] == ["pr", "create"])
    assert "--draft" in create
    assert ["pr", "edit", "https://github.com/o/r/pull/9", "--add-reviewer", "ana,bob"] in calls
    calls.clear()
    asyncio.run(client.create_pr("/wd", "test", "arch-bot/X-1-y", "t", "b", draft=False))
    assert "--draft" not in next(c for c in calls if c[:2] == ["pr", "create"])
    assert not any(c[:2] == ["pr", "edit"] for c in calls)               # nobody to ask


def test_approved_prs_search_each_owners_repos_once(monkeypatch):
    calls = []

    async def run(argv, cwd=None, check=True, slug=None, **kw):
        calls.append((argv, slug))
        nodes = [{"url": "https://github.com/o/a/pull/1", "title": "t", "isDraft": False,
                  "reviewDecision": "APPROVED", "headRefName": "f", "author": {"login": "ana"}},
                 {"url": "https://github.com/o/a/pull/2", "title": "t", "isDraft": False,
                  "reviewDecision": "CHANGES_REQUESTED", "headRefName": "g", "author": {"login": "bob"}}]
        return 0, json.dumps({"data": {"search": {"nodes": nodes}}}), ""
    monkeypatch.setattr(github, "gh_run", run)
    client = github.GitHubClient(Settings(dry_run=False))
    prs = asyncio.run(client.approved_prs(["o/a", "o/b", "p/c"]))
    assert [p["url"] for p in prs] == ["https://github.com/o/a/pull/1"] * 2   # one search per owner
    q = next(a for a, _ in calls)[-1]
    assert q == "q=is:pr is:open draft:false review:approved repo:o/a repo:o/b"
    assert [s for _, s in calls] == ["o/a", "p/c"]


def test_approved_prs_skip_an_owner_without_the_app(monkeypatch):
    async def run(argv, cwd=None, check=True, slug=None, **kw):
        if slug.startswith("gone/"):
            raise github_auth.GitHubAuthError("the GitHub App is not installed on 'gone'")
        node = {"url": "https://github.com/o/a/pull/1", "title": "t", "isDraft": False,
                "reviewDecision": "APPROVED", "headRefName": "f", "author": {"login": "ana"}}
        return 0, json.dumps({"data": {"search": {"nodes": [node]}}}), ""
    monkeypatch.setattr(github, "gh_run", run)
    client = github.GitHubClient(Settings(dry_run=False))
    prs = asyncio.run(client.approved_prs(["gone/x", "o/a"]))
    assert [p["url"] for p in prs] == ["https://github.com/o/a/pull/1"]


def test_a_review_comments_or_approves_and_an_approval_can_be_dismissed(monkeypatch):
    """The factory review of a person's PR posts COMMENT or APPROVE (never
    REQUEST_CHANGES) and gets the review's id back; the bot's own approval
    is dismissed by that id. Bodies go on stdin, never in argv; dry_run
    writes nothing."""
    calls = []

    async def write(self, slug, method, path, payload):
        calls.append((method, path, payload))
        return 0, '{"id": 77}', ""
    monkeypatch.setattr(github.GitHubClient, "_api_write", write)
    client = github.GitHubClient(Settings(dry_run=False))
    inline = [{"path": "a.py", "line": 1, "body": "x"}]
    assert asyncio.run(client.post_review("o/r", 8, "b", inline, "APPROVE")) == 77
    method, path, payload = calls[0]
    assert (method, path, payload["event"]) == ("POST", "repos/o/r/pulls/8/reviews", "APPROVE")
    assert payload["comments"] == [{**inline[0], "side": "RIGHT"}]
    assert asyncio.run(client.post_review("o/r", 8, "b", []))
    assert calls[-1][2]["event"] == "COMMENT"
    assert asyncio.run(client.dismiss_review("o/r", 8, 77, "withdrawn"))
    assert calls[-1] == ("PUT", "repos/o/r/pulls/8/reviews/77/dismissals",
                         {"message": "withdrawn", "event": "DISMISS"})
    assert asyncio.run(client.reply_comment("o/r", 8, 501, "accepted"))      # in the finding's thread
    assert calls[-1] == ("POST", "repos/o/r/pulls/8/comments/501/replies", {"body": "accepted"})
    calls.clear()
    dry = github.GitHubClient(Settings())
    assert asyncio.run(dry.post_review("o/r", 8, "b", [], "APPROVE")) is None
    assert not asyncio.run(dry.dismiss_review("o/r", 8, 77, "m")) and not calls
    assert not asyncio.run(dry.reply_comment("o/r", 8, 501, "x")) and not calls


def test_reviewers_are_requested_on_an_existing_pr_the_way_a_new_pr_asks_them(monkeypatch):
    calls = []

    async def run(argv, cwd=None, check=True, slug=None):
        calls.append((argv[1:], slug))
        return (1, "", "not a collaborator") if "nobody" in argv else (0, "", "")
    monkeypatch.setattr(github, "gh_run", run)
    client = github.GitHubClient(Settings(dry_run=False))
    assert asyncio.run(client.request_reviewers("o/r", 9, ["bob"]))
    assert calls == [(["pr", "edit", "https://github.com/o/r/pull/9", "--add-reviewer", "bob"], "o/r")]
    assert not asyncio.run(client.request_reviewers("o/r", 9, ["nobody"]))   # logged, never raised
    calls.clear()
    assert not asyncio.run(github.GitHubClient(Settings()).request_reviewers("o/r", 9, ["bob"]))
    assert not calls
    # dry_run (the default) opens no PR and comments on none: no gh call at all.
    dry = github.GitHubClient(Settings())
    assert asyncio.run(dry.create_pr(".", "test", "arch-bot/x", "t", "b")) is None
    assert not asyncio.run(dry.pr_comment("o/r", 9, "x"))
    assert not calls
