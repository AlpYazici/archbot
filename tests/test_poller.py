"""Polling (poller.py): Jira and GitHub changes become exactly the events the
webhooks produce, once each — overlapping windows, retries and restarts never
double-fire, the first start replays nothing, and one failing source never
stops the other. Fakes only, no network."""

import asyncio
import time
from datetime import UTC, datetime, timedelta

import pytest

from archbot import poller as poller_mod
from archbot.config import RepoConfig, Settings
from archbot.eventstore import EventStore
from archbot.jira_client import JiraError
from archbot.models import Comment, GitHubEvent, IssueContext, TriggerEvent, TriggerKind
from archbot.poller import Poller
from archbot.profile_messages import MessagesProfile
from archbot.projects import Projects
from archbot.repos import RepoRegistry
from archbot.simulation import RecordingTracker, build_engine
from archbot.store import JobStore

BOT = "bot_1"  # RecordingTracker.me()
T0 = datetime(2026, 10, 14, 10, 0, tzinfo=UTC)


@pytest.fixture
def clock(monkeypatch):
    class Clock:
        now = T0

        def at(self, seconds: float) -> datetime:
            self.now = T0 + timedelta(seconds=seconds)
            return self.now

    c = Clock()
    monkeypatch.setattr(poller_mod, "utcnow", lambda: c.now)
    return c


def _jira_ts(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S.000%z")  # Jira's shape: "…+0000"


def _gh_ts(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


# ---------------- fakes ----------------


class _Tracker(RecordingTracker):
    async def search(self, jql: str, limit: int = 300) -> list[dict]:
        self.state.setdefault("jql", []).append(jql)
        return await super().search(jql, limit)


class FakeGitHub:
    """GitHubClient's poller reads over in-memory PRs of `org/app`."""

    def __init__(self):
        self.prs: dict[int, dict] = {}
        self.reviews_by: dict[int, list[dict]] = {}
        self.runs: dict[str, list[dict]] = {}
        self.authors: dict[str, str] = {}
        self.calls: list[str] = []
        self.broken: set[str] = set()
        self.broken_reviews: set[int] = set()

    async def pulls(self, slug, state, page, per_page):
        self.calls.append("pulls")
        if slug in self.broken:
            raise RuntimeError(f"{slug} unreachable")
        items = [p for p in self.prs.values()
                 if slug == "org/app" and (state == "all" or p["state"] == "open")]
        items.sort(key=lambda p: p["updated_at"], reverse=True)
        return items[(page - 1) * per_page: page * per_page]

    async def pull(self, slug, number):
        self.calls.append("pull")
        p = self.prs[number]
        return {**p, "merged": bool(p["merged_at"]), "additions": 10, "deletions": 2}

    async def reviews(self, slug, number):
        self.calls.append("reviews")
        if number in self.broken_reviews:
            raise RuntimeError("HTTP 502")
        return list(self.reviews_by.get(number, []))

    async def check_runs(self, slug, sha):
        self.calls.append("check_runs")
        return list(self.runs.get(sha, []))

    async def commit_author(self, slug, sha):
        self.calls.append("commit_author")
        return self.authors.get(sha)


class FakeEngine:
    def __init__(self, tmp_path, slugs=("org/app",)):
        path = str(tmp_path / "archbot.db")
        self.events, self.store = EventStore(path), JobStore(path)
        self.state = {"issue": IssueContext(id="0", identifier="X-0", title="none"), "issues": {},
                      "changelogs": {}, "search": []}
        self.tracker_factory = lambda: _Tracker(self.state)
        self.github = FakeGitHub()
        self.registry = RepoRegistry([
            RepoConfig(key=s.split("/")[1], remote=f"git@github.com:{s}.git", local_path="/x")
            for s in slugs
        ])


def _settings(**kw) -> Settings:
    return Settings(poll_seconds=60, **kw)


def _projects(settings: Settings, *keys: str) -> Projects:
    """The registry of `settings`, its project listing `keys` as its `[tracker] project_keys`."""
    projects = Projects.open(settings)
    projects.profile.tracker.project_keys = list(keys)
    return projects


def _poller(engine, queued, handled=True, **kw) -> Poller:
    """A poller enqueuing into `queued`; `handled`: each event is handled at
    once, as the engine would (else it stays pending and holds the cursor)."""
    def enqueue(event):
        queued.append(event)
        if handled and event.delivery_id:
            asyncio.get_running_loop().create_task(engine.events.mark_delivery_handled(event.delivery_id))
        return True
    settings = _settings(**kw)
    return Poller(engine, enqueue, settings, _projects(settings, "ACME"))


def _issue(engine, id_, key, updated, *, type_="Sub-task", created=None, assignee=None,
           comments=(), category="indeterminate"):
    engine.state["search"] = [i for i in engine.state["search"] if i["id"] != id_] + [{
        "id": id_, "key": key, "type": type_, "assignee": assignee, "status_category": category,
        "created": _jira_ts(created or T0 - timedelta(days=1)), "updated": _jira_ts(updated),
    }]
    engine.state["issues"][id_] = IssueContext(id=id_, identifier=key, title=key,
                                               comments=list(comments))


def _comment(cid, author, seconds, body="hello"):
    return Comment(id=cid, body=body, user_id=author, created_at=_at(seconds))


def _assigned(hid, seconds, to=BOT, frm=None):
    return {"id": hid, "created": _jira_ts(_at(seconds)),
            "items": [{"field": "assignee", "from": frm, "to": to}]}


def _pr(n, sha, updated, *, created=None, state="open", draft=False, ref="feature/x",
        merged_at=None, closed_at=None):
    return {
        "number": n, "html_url": f"https://github.com/org/app/pull/{n}", "title": f"PR {n}",
        "state": state, "draft": draft, "user": {"login": "alice"},
        "head": {"ref": ref, "sha": sha}, "base": {"ref": "main", "repo": {"full_name": "org/app"}},
        "created_at": _gh_ts(created or T0 - timedelta(days=2)), "updated_at": _gh_ts(updated),
        "merged_at": merged_at and _gh_ts(merged_at), "closed_at": closed_at and _gh_ts(closed_at),
    }


def _review(rid, seconds, state="COMMENTED", login="bob"):
    return {"id": rid, "state": state, "body": "looks off", "user": {"login": login},
            "author_association": "MEMBER", "submitted_at": _gh_ts(_at(seconds))}


# ---------------- Jira ----------------


async def test_first_start_emits_nothing(tmp_path, clock):
    eng, queued = FakeEngine(tmp_path), []
    _issue(eng, "1", "ACME-1", _at(-30), comments=[_comment("c0", "alice", -30)])
    eng.state["changelogs"]["1"] = [_assigned("h0", -40)]
    eng.github.prs[7] = _pr(7, "a", _at(-60))
    eng.github.reviews_by[7] = [_review(100, -70)]
    eng.github.runs["a"] = [{"status": "completed", "conclusion": "failure"}]
    p = _poller(eng, queued)

    await p.jira_tick()
    await p.github_tick()

    assert queued == [] and await eng.events.events() == []
    jira = await eng.store.get_setting("poll.jira")
    assert jira == {"cursor": T0.isoformat(), "floor": T0.isoformat()}
    snap = (await eng.store.get_setting("poll.github.org/app"))["prs"]["7"]
    assert snap["sha"] == "a" and snap["reviews"] == [100] and snap["ci"] == "failure"

    # Nothing changed: the next polls stay silent too.
    clock.at(60)
    await p.jira_tick()
    await p.github_tick()
    assert queued == []


async def test_the_tracker_keys_are_read_on_every_tick(tmp_path, clock):
    eng, queued = FakeEngine(tmp_path), []
    p = _poller(eng, queued)
    await p.jira_tick()  # first start at T0
    p.projects.profile.tracker.project_keys = []           # an edit: no project lists a key
    clock.at(60)
    await p.jira_tick()
    assert "jql" not in eng.state                          # no `project in ()` search
    p.projects.profile.tracker.project_keys = ["ACME", "OPS"]
    clock.at(120)
    await p.jira_tick()
    assert eng.state["jql"][-1].startswith('project in ("ACME", "OPS") AND')


async def test_assignment_yields_exactly_one_event(tmp_path, clock):
    eng, queued = FakeEngine(tmp_path), []
    p = _poller(eng, queued)
    await p.jira_tick()  # first start at T0

    # A sub-task assigned to the bot, a sub-task created already assigned,
    # one assigned to someone else, and a Story assigned to the bot.
    _issue(eng, "1", "ACME-1", _at(30))
    eng.state["changelogs"]["1"] = [_assigned("h1", 30)]
    _issue(eng, "2", "ACME-2", _at(40), created=_at(40), assignee=BOT)
    _issue(eng, "3", "ACME-3", _at(45))
    eng.state["changelogs"]["3"] = [_assigned("h3", 45, to="alice")]
    _issue(eng, "4", "ACME-4", _at(50), type_="Story")
    eng.state["changelogs"]["4"] = [_assigned("h4", 50)]
    clock.at(60)
    await p.jira_tick()
    clock.at(120)  # everything is still inside the overlap
    await p.jira_tick()

    assert [(e.kind, e.issue_id, e.delivery_id) for e in queued] == [
        (TriggerKind.ASSIGNED, "1", "jira:changelog:h1"),
        (TriggerKind.ASSIGNED, "2", "jira:created:2"),
    ]
    # Cursor T0+60 minus the 3-minute overlap, floored at the first start.
    assert eng.state["jql"][-1] == 'project in ("ACME") AND updated >= "-3m" ORDER BY updated ASC'


async def test_taken_off_or_closed_by_a_person_is_one_event_each(tmp_path, clock):
    """The bot unassigned from a sub-task, and a sub-task a person closed
    (its status now in the done category): one event each. A closing the
    bot made, a status change that leaves the issue open, or an older
    status change of a closed issue fire nothing."""
    eng, queued = FakeEngine(tmp_path), []
    p = _poller(eng, queued)
    await p.jira_tick()

    def status(hid, seconds, author="alice"):
        return {"id": hid, "created": _jira_ts(_at(seconds)), "author": author,
                "items": [{"field": "status", "from": "1", "to": "2"}]}
    _issue(eng, "1", "ACME-1", _at(30))
    eng.state["changelogs"]["1"] = [_assigned("h1", 30, to="alice", frm=BOT)]
    _issue(eng, "2", "ACME-2", _at(40), category="done")
    eng.state["changelogs"]["2"] = [status("h2a", 20), status("h2", 40)]
    _issue(eng, "3", "ACME-3", _at(45), category="done")
    eng.state["changelogs"]["3"] = [status("h3", 45, author=BOT)]
    _issue(eng, "4", "ACME-4", _at(50))
    eng.state["changelogs"]["4"] = [status("h4", 50)]
    clock.at(60)
    await p.jira_tick()
    assert [(e.kind, e.issue_id, e.delivery_id) for e in queued] == [
        (TriggerKind.UNASSIGNED, "1", "jira:changelog:h1"),
        (TriggerKind.CLOSED, "2", "jira:changelog:h2"),
    ]


async def test_created_unassigned_then_assigned_fires_once(tmp_path, clock):
    eng, queued = FakeEngine(tmp_path), []
    p = _poller(eng, queued)
    await p.jira_tick()
    # Created unassigned, then assigned to the bot: today's assignee is the
    # bot, but at creation it was nobody — only the changelog entry fires.
    _issue(eng, "1", "ACME-1", _at(40), created=_at(20), assignee=BOT)
    eng.state["changelogs"]["1"] = [_assigned("h1", 40)]
    clock.at(60)
    await p.jira_tick()
    assert [e.delivery_id for e in queued] == ["jira:changelog:h1"]


async def test_bot_comment_ignored(tmp_path, clock):
    eng, queued = FakeEngine(tmp_path), []
    p = _poller(eng, queued)
    await p.jira_tick()
    _issue(eng, "1", "ACME-1", _at(30), type_="Task", comments=[
        _comment("c1", BOT, 20, "📝 plan"), _comment("c2", "alice", 30, f"@{BOT} why?")])
    clock.at(60)
    await p.jira_tick()
    assert [(e.comment_id, e.mentioned) for e in queued] == [("c2", True)]


async def test_overlap_window_never_double_fires(tmp_path, clock):
    """A re-read inside the overlap re-derives the same delivery id; the
    engine records it once and handles it once."""
    engine, state = await build_engine(tmp_path)
    queued: list = []
    settings = _settings()
    p = Poller(engine, queued.append, settings, _projects(settings, "DEMO"))
    await p.jira_tick()
    issue = state["issue"]
    state["search"] = [{"id": issue.id, "key": issue.identifier, "type": "Task", "assignee": None,
                        "created": _jira_ts(_at(-3600)), "updated": _jira_ts(_at(30))}]
    issue.comments.append(_comment("c1", "alice", 30))
    clock.at(60)
    await p.jira_tick()
    issue.comments.append(_comment("c2", "alice", 90, "and another"))
    state["search"][0]["updated"] = _jira_ts(_at(90))
    clock.at(120)
    await p.jira_tick()
    assert [e.delivery_id for e in queued] == ["jira:comment:c1", "jira:comment:c1", "jira:comment:c2"]

    handled: list[str] = []

    async def dispatch(event):
        handled.append(event.comment_id)

    engine._dispatch = dispatch
    for event in queued:
        await engine.handle(event)
    assert handled == ["c1", "c2"]
    rows = await engine.events.events(kind_prefix="tracker.")
    assert sorted(r["delivery_id"] for r in rows) == ["jira:comment:c1", "jira:comment:c2"]


async def test_restart_resumes_from_cursor(tmp_path, clock):
    eng, queued = FakeEngine(tmp_path), []
    await _poller(eng, queued).jira_tick()  # first start at T0, then the bot goes down

    # While down: an assignment at T0+5min; a comment from before the first
    # start on an issue updated since is history, never replayed.
    _issue(eng, "1", "ACME-1", _at(300))
    eng.state["changelogs"]["1"] = [_assigned("h1", 300)]
    _issue(eng, "2", "ACME-2", _at(310), type_="Task", comments=[_comment("old", "alice", -60)])
    clock.at(600)
    restarted = _poller(eng, queued)  # a fresh process: only the persisted cursor
    await restarted.jira_tick()

    assert 'updated >= "-11m"' in eng.state["jql"][-1]
    assert [e.delivery_id for e in queued] == ["jira:changelog:h1"]
    # The cursor waits at the event until it is handled, then moves on.
    assert (await eng.store.get_setting("poll.jira"))["cursor"] == _at(300).isoformat()
    clock.at(660)
    await restarted.jira_tick()
    assert (await eng.store.get_setting("poll.jira"))["cursor"] == _at(660).isoformat()


async def test_failed_jira_poll_keeps_the_cursor(tmp_path, clock):
    eng, queued = FakeEngine(tmp_path), []
    p = _poller(eng, queued)
    await p.jira_tick()

    class Broken(_Tracker):
        async def comments(self, issue_id):
            raise JiraError("GET comments -> HTTP 503")

    eng.tracker_factory = lambda: Broken(eng.state)
    _issue(eng, "1", "ACME-1", _at(30), type_="Task", comments=[_comment("c1", "alice", 30)])
    clock.at(60)
    with pytest.raises(JiraError):
        await p.jira_tick()
    assert queued == []
    eng.tracker_factory = lambda: _Tracker(eng.state)
    clock.at(120)
    await p.jira_tick()
    assert [e.delivery_id for e in queued] == ["jira:comment:c1"]


# ---------------- GitHub ----------------


def _gh(queued) -> list[GitHubEvent]:
    return [e for e in queued if isinstance(e, GitHubEvent)]


async def test_head_change_is_synchronize(tmp_path, clock):
    eng, queued = FakeEngine(tmp_path), []
    eng.github.prs[7] = _pr(7, "a", _at(-60))
    eng.github.runs["a"] = [{"status": "completed", "conclusion": "success"}]
    await _poller(eng, queued).github_tick()

    eng.github.prs[7] = _pr(7, "b", _at(30))
    eng.github.authors["b"] = "carol"
    clock.at(60)
    restarted = _poller(eng, queued)  # the snapshot is persisted, not in memory
    await restarted.github_tick()
    clock.at(120)
    await restarted.github_tick()

    [ev] = _gh(queued)
    assert (ev.kind, ev.repo, ev.pr_number, ev.head_sha, ev.actor, ev.origin) == (
        "pull_request.synchronize", "org/app", 7, "b", "carol", "human")
    [row] = await eng.events.events(kind_prefix="github.")
    assert row["delivery_id"] == f"github:pr:org/app#7:synchronize:b:{T0.isoformat()}"
    assert row["pr"] == "https://github.com/org/app/pull/7"


async def test_retried_poll_dedups_but_a_newer_push_fires(tmp_path, clock):
    eng, queued = FakeEngine(tmp_path), []
    eng.github.prs[7] = _pr(7, "a", _at(-60))
    eng.github.prs[8] = _pr(8, "x", _at(-50))
    p = _poller(eng, queued)
    await p.github_tick()

    eng.github.prs[7] = _pr(7, "b", _at(30))
    eng.github.prs[8] = _pr(8, "x", _at(40))
    eng.github.broken_reviews.add(8)  # the poll fails after PR 7's event went out
    for t in (60, 90):
        clock.at(t)
        with pytest.raises(RuntimeError, match="HTTP 502"):
            await p.github_tick()
    eng.github.prs[7] = _pr(7, "c", _at(100))
    eng.github.broken_reviews.clear()
    clock.at(120)
    await p.github_tick()

    assert [(e.kind, e.head_sha) for e in _gh(queued)] == [
        ("pull_request.synchronize", "b"), ("pull_request.synchronize", "c")]


async def test_merge_is_closed_and_merged(tmp_path, clock):
    eng, queued = FakeEngine(tmp_path), []
    eng.github.prs[7] = _pr(7, "a", _at(-60))
    p = _poller(eng, queued)
    await p.github_tick()

    eng.github.prs[7] = _pr(7, "a", _at(30), state="closed", merged_at=_at(30), closed_at=_at(30))
    # Opened and merged between two polls.
    eng.github.prs[8] = _pr(8, "c", _at(40), created=_at(10), state="closed",
                            merged_at=_at(40), closed_at=_at(40))
    clock.at(60)
    await p.github_tick()
    clock.at(90)  # both are listed again inside the overlap
    await p.github_tick()

    got = [(e.kind, e.pr_number, e.merged, e.additions) for e in _gh(queued)]
    assert got == [("pull_request.closed", 7, True, 10),
                   ("pull_request.opened", 8, False, None), ("pull_request.closed", 8, True, 10)]
    assert (await eng.store.get_setting("poll.github.org/app"))["prs"] == {}


async def test_new_review_is_a_review_event(tmp_path, clock):
    eng, queued = FakeEngine(tmp_path), []
    eng.github.prs[7] = _pr(7, "a", _at(-60))
    eng.github.reviews_by[7] = [_review(100, -70)]
    p = _poller(eng, queued)
    await p.github_tick()

    eng.github.reviews_by[7].append(_review(101, 30, "CHANGES_REQUESTED"))
    eng.github.prs[7] = _pr(7, "a", _at(30))
    clock.at(60)
    await p.github_tick()

    [ev] = _gh(queued)
    assert (ev.kind, ev.review_id, ev.review_state, ev.actor, ev.actor_association) == (
        "pull_request_review.submitted", 101, "changes_requested", "bob", "MEMBER")
    assert eng.github.calls.count("pull") == 0  # no PR action: the listed PR suffices


async def test_a_review_submitted_after_a_newer_one_is_still_new(tmp_path, clock):
    """A pending review keeps the id it was started with: submitted after a
    newer one, it is still a review event (an id watermark would drop it)."""
    eng, queued = FakeEngine(tmp_path), []
    eng.github.prs[7] = _pr(7, "a", _at(-60))
    eng.github.reviews_by[7] = [_review(100, -70, "PENDING")]
    p = _poller(eng, queued)
    await p.github_tick()

    eng.github.reviews_by[7].append(_review(101, 30))
    eng.github.prs[7] = _pr(7, "a", _at(30))
    clock.at(60)
    await p.github_tick()
    eng.github.reviews_by[7][0] = _review(100, 90, "CHANGES_REQUESTED")
    eng.github.prs[7] = _pr(7, "a", _at(90))
    clock.at(120)
    await p.github_tick()

    assert [ev.review_id for ev in _gh(queued)] == [101, 100]


async def test_ci_completion_is_reported_once(tmp_path, clock):
    eng, queued = FakeEngine(tmp_path), []
    p = _poller(eng, queued)
    await p.github_tick()  # empty repo at the first start

    eng.github.prs[9] = _pr(9, "s1", _at(30), created=_at(30), ref="arch-bot/ACME-1-x")
    eng.github.runs["s1"] = [{"status": "in_progress", "conclusion": None}]
    clock.at(60)
    await p.github_tick()
    assert [e.kind for e in _gh(queued)] == ["pull_request.opened"]

    eng.github.runs["s1"] = [{"status": "completed", "conclusion": "failure"},
                             {"status": "completed", "conclusion": "success"}]
    clock.at(120)
    await p.github_tick()
    clock.at(180)
    await p.github_tick()
    # A re-run of the bot's red head going green is reported too.
    eng.github.runs["s1"] = [{"status": "completed", "conclusion": "success"}] * 2
    clock.at(240)
    await p.github_tick()

    ci = [(e.kind, e.conclusion, e.origin, e.pr_number, e.head_sha) for e in _gh(queued)[1:]]
    assert ci == [("check_suite.completed", "failure", "agent", 9, "s1"),
                  ("check_suite.completed", "success", "agent", 9, "s1")]


async def test_quiet_poll_is_one_call_per_repo(tmp_path, clock):
    eng, queued = FakeEngine(tmp_path), []
    eng.github.prs[7] = _pr(7, "a", _at(-60))
    eng.github.runs["a"] = [{"status": "completed", "conclusion": "failure"}]  # human PR: settled
    p = _poller(eng, queued)
    await p.github_tick()
    eng.github.calls.clear()
    clock.at(60)
    await p.github_tick()
    assert eng.github.calls == ["pulls"]


async def test_failing_repo_does_not_stop_the_others(tmp_path, clock):
    eng, queued = FakeEngine(tmp_path, slugs=("org/broken", "org/app")), []
    eng.github.broken.add("org/broken")
    p = _poller(eng, queued)
    await p.github_tick()           # the source works: no raise, the repo is its last error
    eng.github.prs[7] = _pr(7, "a", _at(30), created=_at(30))
    clock.at(60)
    await p.github_tick()
    assert [e.kind for e in _gh(queued)] == ["pull_request.opened"]
    assert "org/broken" in p.status()["github"]["last_error"]


async def test_a_failing_repo_is_logged_once_and_again_when_it_recovers(tmp_path, clock, caplog):
    eng, queued = FakeEngine(tmp_path, slugs=("org/broken", "org/app")), []
    eng.github.broken.add("org/broken")
    p = _poller(eng, queued)
    with caplog.at_level("INFO", logger="archbot.poller"):
        for t in (0, 60, 120):
            clock.at(t)
            await p.github_tick()
        eng.github.broken.discard("org/broken")
        clock.at(180)
        await p.github_tick()
    lines = [r.getMessage() for r in caplog.records if "org/broken" in r.getMessage()]
    assert len([m for m in lines if "failed" in m]) == 1
    assert lines[-1] == "GitHub poll of org/broken works again"


async def test_every_repo_failing_fails_the_source(tmp_path, clock):
    eng, queued = FakeEngine(tmp_path, slugs=("org/broken",)), []
    eng.github.broken.add("org/broken")
    with pytest.raises(RuntimeError, match="org/broken"):
        await _poller(eng, queued).github_tick()


async def test_a_project_key_jira_refuses_does_not_stop_the_others(tmp_path, clock):
    eng, queued = FakeEngine(tmp_path), []
    p = _poller(eng, queued)
    p.projects.profile.tracker.project_keys = ["ACME", "TYPO"]
    await p.jira_tick()  # first start at T0

    class Picky(_Tracker):
        async def search(self, jql, limit=300):
            if "TYPO" in jql:
                raise JiraError("POST /rest/api/3/search/jql -> HTTP 400: 'TYPO' does not exist")
            return await super().search(jql, limit)

    eng.tracker_factory = lambda: Picky(eng.state)
    _issue(eng, "1", "ACME-1", _at(30))
    eng.state["changelogs"]["1"] = [_assigned("h1", 30)]
    clock.at(60)
    await p.jira_tick()

    assert [e.delivery_id for e in queued] == ["jira:changelog:h1"]
    assert eng.state["jql"][-1].startswith('project in ("ACME") AND')
    assert "TYPO" in p.status()["jira"]["last_error"]


# ---------------- loops and health ----------------


async def test_failing_source_does_not_stop_the_other(tmp_path):
    eng, queued = FakeEngine(tmp_path, slugs=()), []
    await eng.store.set_setting("poll.jira", {"cursor": T0.isoformat(), "floor": T0.isoformat()})

    class Down(_Tracker):
        async def search(self, jql, limit=300):
            raise JiraError("POST /rest/api/3/search/jql -> HTTP 503")

    eng.tracker_factory = lambda: Down(eng.state)
    p = _poller(eng, queued)
    p.settings.poll_seconds = 0.01  # fast loops for the test
    ticks = {"github": 0}
    real = p.github_tick

    async def counted():
        ticks["github"] += 1
        await real()

    p.github_tick = counted
    p.start()
    for _ in range(200):
        await asyncio.sleep(0.01)
        if ticks["github"] >= 3:
            break
    status = p.status()
    alive = all(not t.done() for t in p._tasks)
    await p.stop()

    assert ticks["github"] >= 3 and alive
    assert status["github"]["last_ok"] and status["github"]["last_error"] is None
    assert status["jira"]["last_ok"] is None and "HTTP 503" in status["jira"]["last_error"]


def test_health_exposes_poll_status(tmp_path):
    from fastapi.testclient import TestClient
    from test_github_webhook import FakeEngine as _Base

    from archbot.server import create_app

    class Engine(_Base):
        registry = RepoRegistry([])

        def __init__(self, path):
            super().__init__(path)
            self.store = JobStore(path)

        async def paused(self):
            return False

    settings = _settings()
    with TestClient(create_app(settings, engine=Engine(str(tmp_path / "e.db")))) as c:
        for _ in range(100):
            poll = c.get("/api/factory/health").json()["poll"]
            if poll["github"]["last_ok"] and poll["jira"]["last_ok"]:
                break
            time.sleep(0.02)
    assert poll["github"]["last_ok"] and poll["github"]["last_error"] is None
    # No project lists a tracker key yet: the Jira loop runs and idles (a
    # key added later is polled without a restart).
    assert poll["jira"]["last_ok"] and poll["jira"]["last_error"] is None


async def test_a_delivery_is_handled_once_and_one_cut_short_again(tmp_path):
    # Handled = dispatched to the end: a re-delivery of it is skipped; one a
    # restart cut short (recorded, never finished) is handled when it comes back.
    engine, state = await build_engine(tmp_path)
    handled: list[str] = []

    async def dispatch(event):
        handled.append(event.comment_id)
    engine._dispatch = dispatch

    def comment(cid):
        return TriggerEvent(kind=TriggerKind.COMMENT_MENTION, issue_id=state["issue"].id, comment_id=cid,
                            comment_body="hi", mentioned=True, delivery_id=f"jira:comment:{cid}")
    await engine.handle(comment("c1"))
    await engine.handle(comment("c1"))
    await engine.events.record_event("tracker", "tracker.comment_mention", origin="human",
                                     issue=state["issue"].id, delivery_id="jira:comment:c2")
    await engine.handle(comment("c2"))
    assert handled == ["c1", "c2"]
    assert await engine.events.delivery_handled("jira:comment:c2")


async def test_the_cursor_never_passes_an_event_not_yet_handled(tmp_path, clock):
    # A restart while an event waits in the queue (or runs) must not lose it:
    # the cursor stays at its time until the engine marks it handled.
    eng, queued = FakeEngine(tmp_path), []
    await _poller(eng, queued, handled=False).jira_tick()      # the first start, T0
    _issue(eng, "2", "ACME-2", _at(30), type_="Task", comments=[_comment("c1", "alice", 30)])
    clock.at(60)
    await _poller(eng, queued, handled=False).jira_tick()
    assert [e.delivery_id for e in queued] == ["jira:comment:c1"]
    assert (await eng.store.get_setting("poll.jira"))["cursor"] == _at(30).isoformat()
    clock.at(900)                                              # restarted, 15 minutes later
    restarted = _poller(eng, queued, handled=False)
    await restarted.jira_tick()
    assert [e.delivery_id for e in queued] == ["jira:comment:c1"] * 2
    await eng.events.mark_delivery_handled("jira:comment:c1")
    clock.at(960)
    await restarted.jira_tick()
    assert (await eng.store.get_setting("poll.jira"))["cursor"] == _at(960).isoformat()


async def test_a_github_event_a_restart_cut_short_is_resubmitted(tmp_path):
    """The poller's snapshot moves past a change once its event is recorded:
    an event recorded but never handled to the end (a restart in between)
    goes back to the worker pool at the next start — the first start only
    marks where tracking begins."""
    from archbot import github_webhook

    engine, _ = await build_engine(tmp_path)
    resubmitted: list = []
    engine.submit = resubmitted.append
    await engine._resubmit_github()                     # the first start: from now on
    assert resubmitted == [] and await engine.store.get_setting("github.durable_since")

    def event(n):
        return GitHubEvent(delivery_id=f"github:review:{n}", kind="pull_request_review.submitted",
                           repo="example/demo", origin="human", pr_number=n, review_id=n)

    await github_webhook.ingest(engine.events, event(1), lambda ev: None)     # cut short
    await github_webhook.ingest(engine.events, event(2), lambda ev: None)
    await engine.handle_github(event(2))                                       # handled
    await engine._resubmit_github()                     # the next start
    assert [ev.delivery_id for ev in resubmitted] == ["github:review:1"]
    engine.close()


async def test_a_source_down_for_fifteen_minutes_is_alerted_once_and_again_when_back(tmp_path, clock):
    eng, queued = FakeEngine(tmp_path), []
    alerts = []

    async def installation_alert(kind, text):
        alerts.append((kind, text(MessagesProfile())))
    eng.installation_alert = installation_alert
    p = _poller(eng, queued)
    p._status["jira"] = {}
    for minute in (0, 5, 14):
        clock.at(minute * 60)
        await p._down("jira", "JiraError: HTTP 503")
    assert alerts == []
    for minute in (15, 20):
        clock.at(minute * 60)
        await p._down("jira", "JiraError: HTTP 503")
    assert [k for k, _ in alerts] == ["poll_down"] and "failed for 15 min" in alerts[0][1]
    await p._up("jira")
    await p._up("jira")
    assert [t for _, t in alerts][1:] == ["✅ Jira polling works again."]
