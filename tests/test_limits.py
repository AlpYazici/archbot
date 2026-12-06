"""Work caps (limits.py) and their API: calendar windows in the instance's
timezone, file values vs runtime overrides (set / clear), the global + per
repo rule, usage counted from the factory's own records (reservations,
closed / reopened PRs), and `GET/PUT /api/limits`, `GET /api/queue` with
their validation and SSE."""

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from archbot import limits
from archbot.event_bus import bus
from archbot.eventstore import EventStore
from archbot.instance import DEFAULT_INSTANCE_DIR, parse_instance
from archbot.models import Job, Phase, TriggerEvent, TriggerKind
from archbot.policy import GlobalLimits, RepoLimits
from archbot.server import create_app
from archbot.simulation import build_engine
from archbot.store import JobStore
from tests.profile_dirs import load_policy

ACME = Path(__file__).resolve().parents[1] / "examples" / "acme" / "projects" / "acme"
INSTANCE = Path(__file__).resolve().parents[1] / "examples" / "acme" / "instance"


def _instance(directory):
    return parse_instance((Path(directory) / "instance.toml").read_text())
EAT = ZoneInfo("Africa/Nairobi")


# ---------------- windows / profile ----------------

def test_day_and_iso_week_in_the_profile_timezone():
    now = datetime(2026, 10, 13, 22, 30, tzinfo=UTC)      # Wed 01:30 in Nairobi (Thu 14th)
    day, week = limits.windows(EAT, now)
    assert day == datetime(2026, 10, 13, 21, 0, tzinfo=UTC)
    assert week == datetime(2026, 10, 11, 21, 0, tzinfo=UTC)  # Monday 12th, 00:00 local
    assert limits.next_boundary(EAT, now) == datetime(2026, 10, 14, 21, 0, tzinfo=UTC)
    assert limits.windows(UTC, now)[0] == datetime(2026, 10, 13, tzinfo=UTC)


def test_instance_timezone():
    assert _instance(INSTANCE).timezone == "UTC"
    assert _instance(DEFAULT_INSTANCE_DIR).timezone == "UTC"
    with pytest.raises(ValueError, match="timezone"):
        parse_instance('timezone = "Mars/Olympus"\n')


def test_acme_caps():
    lim = _instance(INSTANCE).limits
    assert (lim.max_pending_agent_prs, lim.max_agent_prs_per_day, lim.max_agent_prs_per_week,
            lim.max_reviews_per_day, lim.max_reviews_per_week) == (5, 5, 20, 20, 80)
    assert load_policy(ACME).limits.max_diff_lines == 400      # the project keeps its own


# ---------------- effective values and the cap rule ----------------

def test_overrides_win_and_repo_keys_inherit():
    file, repo = GlobalLimits(max_agent_prs_per_day=5), {"api": RepoLimits(max_agent_prs_per_day=2)}
    over = {"*": {"max_agent_prs_per_day": 7}, "web": {"max_reviews_per_day": 1}}
    glob, repos = limits.effective(file, repo, over, ["api", "web", "app"])
    assert glob["max_agent_prs_per_day"] == 7 and glob["max_pending_agent_prs"] == 5
    assert repos["api"]["max_agent_prs_per_day"] == 2
    assert repos["web"] == {**dict.fromkeys(limits.REPO_KEYS), "max_reviews_per_day": 1}
    assert repos["app"] == dict.fromkeys(limits.REPO_KEYS)


def _usage(glob=None, **repos):
    blank = dict.fromkeys(("open_prs", "prs_today", "prs_week", "reviews_today", "reviews_week"), 0)
    return {"global": {**blank, **(glob or {})}, "repos": {k: {**blank, **v} for k, v in repos.items()}}


def test_work_must_fit_repo_and_global_caps():
    glob, repos = limits.effective(GlobalLimits(max_pending_agent_prs=3),
                                   {"api": RepoLimits(max_pending_agent_prs=1)}, {}, ["api", "web"])
    use = _usage({"open_prs": 1}, api={"open_prs": 1}, web={})
    assert limits.job_blocked(glob, repos, use, ["api"]) == \
        "agent PRs open or in progress in api: 1 (limit 1)."
    assert limits.job_blocked(glob, repos, use, ["web"]) is None
    # Global: 1 in use + 3 more would exceed 3; wider-than-the-cap work runs alone.
    assert limits.job_blocked(glob, repos, use, ["web", "x", "y"]).startswith("agent PRs open")
    assert limits.job_blocked(glob, repos, _usage(), ["web", "x", "y", "z"]) is None
    unlimited, _ = limits.effective(GlobalLimits(max_pending_agent_prs=0), {}, {}, [])
    assert limits.job_blocked(unlimited, {}, _usage({"open_prs": 99}), ["web"]) is None
    rv_glob, rv_repos = limits.effective(GlobalLimits(max_reviews_per_week=2), {}, {}, ["web"])
    assert limits.review_blocked(rv_glob, rv_repos, _usage({"reviews_week": 2}), "web") == \
        "factory reviews this week: 2 (limit 2 per week)."


def test_validate():
    assert limits.validate({"max_tokens_per_day": 1}, {"web": {"max_reviews_per_day": 2}}, ["web"]) == []
    assert limits.validate({"bogus": 1}, {"nope": {}, "web": {"max_tokens_per_day": 1}}, ["web"]) == [
        "unknown limit: bogus", "unknown repo: nope", "unknown limit for web: max_tokens_per_day"]


# ---------------- usage from the factory's own records ----------------

async def test_usage_counts_records_and_reservations(tmp_path):
    es, store = EventStore(str(tmp_path / "e.db")), JobStore(str(tmp_path / "s.db"))
    now = datetime(2026, 10, 14, 9, 0, tzinfo=UTC)
    async def opened(url, repo, ts):
        await es.record_event("archbot", "archbot.pr_opened", origin="agent", repo=repo, pr=url, ts=ts)
    await opened("u1", "api", now - timedelta(hours=1))                # today, open
    await opened("u2", "api", now - timedelta(days=2))                 # this week (Mon 12th), closed
    await opened("u3", "web", now - timedelta(days=9))                 # last week, closed then reopened
    await es.record_event("github", "github.pull_request.closed", pr="u2", delivery_id="c2", ts=now)
    await es.record_event("github", "github.pull_request.closed", pr="u3", delivery_id="c3",
                          ts=now - timedelta(days=3))
    await es.record_event("github", "github.pull_request.reopened", pr="u3", delivery_id="r3",
                          ts=now - timedelta(days=1))
    await es.record_event("archbot", "archbot.pr_review", origin="agent", repo="web", pr="h1", ts=now)
    await es.record_event("archbot", "archbot.pr_review", origin="agent", repo="org/legacy", pr="h2",
                          ts=now - timedelta(days=1))
    for jid, phase, pr in (("i1:api", Phase.AWAITING_APPROVAL, None), ("i2:web", Phase.QUEUED, None),
                           ("i3:api", Phase.PR_OPEN, "u1"), ("pr:org/x#1", Phase.IMPLEMENTING, None)):
        await store.save(Job(id=jid, issue_id=jid.split(":")[0], issue_identifier="X",
                             repo_key=jid.split(":")[1].split("#")[0], phase=phase, pr_url=pr))

    use = await limits.usage(store, es, ["api", "web"], UTC, now)
    # open: u1 + u3 (reopened) + 1 reservation (i1); the queued job, the job whose
    # PR is already counted and the review job hold none.
    assert use["global"] == {"open_prs": 3, "prs_today": 2, "prs_week": 3,
                             "reviews_today": 1, "reviews_week": 2, "tokens_today": 0}
    assert use["repos"]["api"] == {"open_prs": 2, "prs_today": 2, "prs_week": 3,
                                   "reviews_today": 0, "reviews_week": 0}
    assert use["repos"]["web"]["open_prs"] == 1 and use["repos"]["web"]["reviews_today"] == 1
    es.close()
    store.close()


async def test_overrides_persist_and_clear(tmp_path):
    store = JobStore(str(tmp_path / "s.db"))
    await limits.set_override(store, "*", "max_agent_prs_per_day", 3)
    await limits.set_override(store, "api", "max_reviews_per_day", 0)
    await limits.set_override(store, "org:api", "max_reviews_per_day", 2)   # a scope may hold ":"
    await limits.set_override(store, "*", "max_agent_prs_per_day", 4)
    assert await limits.read_overrides(store) == {"*": {"max_agent_prs_per_day": 4},
                                                  "api": {"max_reviews_per_day": 0},
                                                  "org:api": {"max_reviews_per_day": 2}}
    assert await store.list_settings("limit:") == {"limit:*:max_agent_prs_per_day": 4,
                                                   "limit:api:max_reviews_per_day": 0,
                                                   "limit:org:api:max_reviews_per_day": 2}
    await limits.set_override(store, "api", "max_reviews_per_day", None)
    await limits.set_override(store, "org:api", "max_reviews_per_day", None)
    store.close()
    assert await limits.read_overrides(JobStore(str(tmp_path / "s.db"))) == {
        "*": {"max_agent_prs_per_day": 4}}


# ---------------- API ----------------

def _client(tmp_path):
    engine, state = asyncio.run(build_engine(tmp_path, extra_repos=("api",)))
    engine.instance.limits.max_agent_prs_per_day = 1
    engine.policy.limits.repo["api"] = RepoLimits(max_reviews_per_day=2)
    return engine, state, TestClient(create_app(engine.settings, engine=engine))


def test_limits_api_shape_set_and_clear(tmp_path):
    _engine, _, client = _client(tmp_path)
    q = bus.subscribe()
    try:
        with client as c:
            body = c.get("/api/limits").json()
            assert body["timezone"] == "UTC" and body["keys"] == list(limits.GLOBAL_KEYS)
            assert body["global"]["max_agent_prs_per_day"] == {"value": 1, "file": 1, "override": None}
            assert body["repos"]["api"]["max_reviews_per_day"] == {"value": 2, "file": 2, "override": None}
            assert body["repos"]["demo"]["max_reviews_per_day"] == {"value": None, "file": None, "override": None}
            assert body["usage"]["global"] == {"open_prs": 0, "prs_today": 0, "prs_week": 0,
                                               "reviews_today": 0, "reviews_week": 0, "tokens_today": 0}
            assert set(body["usage"]["repos"]) == {"demo", "api"}

            r = c.put("/api/limits", json={"global": {"max_agent_prs_per_day": 4},
                                           "repos": {"demo": {"max_pending_agent_prs": 0}}})
            assert r.status_code == 200
            assert r.json()["global"]["max_agent_prs_per_day"] == {"value": 4, "file": 1, "override": 4}
            assert r.json()["repos"]["demo"]["max_pending_agent_prs"] == {"value": 0, "file": None, "override": 0}
            events = []
            while not q.empty():
                events.append(q.get_nowait())
            assert {"type": "limits"} in events

            back = c.put("/api/limits", json={"global": {"max_agent_prs_per_day": None}}).json()
            assert back["global"]["max_agent_prs_per_day"] == {"value": 1, "file": 1, "override": None}
            assert back["repos"]["demo"]["max_pending_agent_prs"]["override"] == 0   # partial update
    finally:
        bus.unsubscribe(q)


@pytest.mark.parametrize("payload", [
    {"global": {"bogus": 1}},
    {"global": {"max_agent_prs_per_day": -1}},
    {"global": {"max_agent_prs_per_day": "3"}},
    {"global": {"max_agent_prs_per_day": True}},
    {"global": {"max_agent_prs_per_day": 1.5}},
    {"repos": {"nope": {"max_reviews_per_day": 1}}},
    {"repos": {"api": {"max_tokens_per_day": 1}}},
    {"other": {}},
])
def test_limits_api_validation(tmp_path, payload):
    _engine, _, client = _client(tmp_path)
    with client as c:
        assert c.put("/api/limits", json=payload).status_code == 422
        assert c.get("/api/limits").json()["global"]["max_agent_prs_per_day"]["override"] is None


def test_queue_api(tmp_path):
    engine, state, client = _client(tmp_path)

    async def queue_some():
        state["issue"].components = ["demo"]
        await engine.store.set_setting("paused", True)
        await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id))
    asyncio.run(queue_some())
    with client as c:
        body = c.get("/api/queue").json()
        detail = c.get("/api/jobs/issue_demo:demo").json()
    assert detail["phase"] == "queued" and detail["queue_reason"] == "the factory is paused."
    assert body["reviews"] == []
    [job] = body["jobs"]
    assert job["job_id"] == "issue_demo:demo" and job["issue"] == "DEMO-42" and job["repo"] == "demo"
    assert job["title"] == state["issue"].title and job["reason"] == "the factory is paused."
    assert job["wait"] == {"kind": "paused", "starts_at": None}
    assert job["position"] == 1 and job["queued_at"]
