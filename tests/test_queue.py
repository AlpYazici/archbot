"""Job queue: new work a work cap (or the pause switch / token ceiling)
blocks is QUEUED, not refused — one comment, an event, FIFO — and starts by
itself when capacity comes back: an agent PR closes, a reservation is
released, limits change, a new day begins, or after a restart. Admitted jobs
reserve their PR slot, so concurrent admissions cannot overshoot; a job must
fit its repository's cap and the global one."""

import asyncio
from datetime import timedelta

from archbot.engine import Engine
from archbot.event_bus import bus
from archbot.models import GitHubEvent, IssueContext, Phase, TriggerEvent, TriggerKind, utcnow
from archbot.policy import RepoLimits
from archbot.simulation import build_engine


def _issue(n: int, components=()) -> IssueContext:
    return IssueContext(id=f"i{n}", identifier=f"DEMO-{n}", title=f"Change {n}",
                        url=f"https://example.atlassian.net/browse/DEMO-{n}",
                        components=list(components))


async def _engine(tmp_path, *issues, **kw):
    engine, state = await build_engine(tmp_path, **kw)
    state["issues"] = {i.id: i for i in issues}
    return engine, state


async def _assign(engine, issue):
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue.id))
    return await engine.store.get_for_issue(issue.id)


async def _close_pr(engine, url, n=1):
    """What the GitHub webhook does: record the event, then hand it over."""
    await engine.events.record_event("github", "github.pull_request.closed", origin="agent",
                                     delivery_id=f"close-{n}", pr=url)
    await engine.handle_github(GitHubEvent(delivery_id=f"close-{n}", kind="pull_request.closed",
                                           repo="example/demo", origin="agent", pr_number=n,
                                           pr_url=url, merged=True))


async def _settle(engine):
    while engine._tasks:
        await asyncio.gather(*list(engine._tasks))


async def test_cap_queues_then_a_closed_agent_pr_dequeues(tmp_path):
    a, b = _issue(1), _issue(2)
    engine, state = await _engine(tmp_path, a, b)
    engine.instance.limits.max_pending_agent_prs = 1
    first = (await _assign(engine, a))[0]
    assert first.pr_url

    sse = bus.subscribe()
    queued = (await _assign(engine, b))[0]
    published = [sse.get_nowait() for _ in range(sse.qsize())]
    bus.unsubscribe(sse)
    assert {"type": "queue"} in published
    assert queued.phase == Phase.QUEUED and not queued.pr_url
    assert queued.queue_reason == "agent PRs open or in progress: 1 (limit 1)."
    notes = [c for c in state["comments"] if c.startswith("⏳ Queued")]
    assert notes == [("⏳ Queued (position 1) — agent PRs open or in progress: 1 (limit 1). "
                     "The work starts by itself as soon as this clears.")]
    assert len(engine.github.calls) == 1

    await _close_pr(engine, first.pr_url)
    job = (await engine.store.get_for_issue(b.id))[0]
    assert job.phase == Phase.DONE and job.pr_url and job.queue_reason is None
    kinds = [(e["kind"], e["job_id"]) for e in await engine.events.events()]
    assert ("archbot.queued", job.id) in kinds and ("archbot.dequeued", job.id) in kinds
    waited = [e for e in await engine.events.events(kind_prefix="archbot.dequeued")]
    assert waited[0]["payload"] and '"waited_seconds"' in waited[0]["payload"]
    assert len([c for c in state["comments"] if c.startswith("⏳ Queued")]) == 1  # one comment


async def test_a_repo_the_bot_picked_waits_at_the_gate_after_the_queue_too(tmp_path):
    """No approval gate configured; the repo picker's choice queued by a cap
    still stops at the gate once dequeued (the job keeps its `repo_picked`)."""
    a, b = _issue(1, ["demo"]), _issue(2)                       # b: no component
    engine, state = await _engine(tmp_path, a, b, extra_repos=("api",))
    engine.instance.limits.max_pending_agent_prs = 1
    engine.runner.analyst_outputs = {"deep_analyst": ["<repos>api</repos><why>It is there.</why>"]}
    first = (await _assign(engine, a))[0]
    queued = (await _assign(engine, b))[0]
    assert (queued.repo_key, queued.phase) == ("api", Phase.QUEUED) and queued.repo_picked

    await _close_pr(engine, first.pr_url)
    job = (await engine.store.get_for_issue(b.id))[0]
    assert job.phase == Phase.AWAITING_APPROVAL and not job.pr_url
    assert "`api` — It is there." in state["comments"][-1]


async def test_reservations_hold_the_slot_until_the_pr(tmp_path):
    a, b = _issue(1), _issue(2)
    engine, _state = await _engine(tmp_path, a, b)
    engine.settings.require_approval = True
    engine.instance.limits.max_pending_agent_prs = 1
    assert (await _assign(engine, a))[0].phase == Phase.AWAITING_APPROVAL   # reserved, no PR yet
    assert (await _assign(engine, b))[0].phase == Phase.QUEUED

    await engine.handle(TriggerEvent(kind=TriggerKind.COMMENT_MENTION, issue_id=a.id,
                                     comment_body="approve", mentioned=False))
    pr = (await engine.store.get_for_issue(a.id))[0].pr_url
    assert pr and (await engine.store.get_for_issue(b.id))[0].phase == Phase.QUEUED

    await _close_pr(engine, pr)
    assert (await engine.store.get_for_issue(b.id))[0].phase == Phase.AWAITING_APPROVAL


async def test_failed_job_releases_its_reservation(tmp_path):
    a, b = _issue(1), _issue(2)
    engine, _state = await _engine(tmp_path, a, b)
    engine.settings.require_approval = True
    engine.instance.limits.max_pending_agent_prs = 1
    await _assign(engine, a)
    assert (await _assign(engine, b))[0].phase == Phase.QUEUED
    # The gated plan is stopped from the dashboard: its slot frees up.
    assert await engine.ui_stop(f"{a.id}:demo", "ops@example.com") == "stopped"
    assert (await engine.store.get_for_issue(b.id))[0].phase == Phase.AWAITING_APPROVAL


async def test_repo_cap_does_not_hold_back_other_repos_and_global_cap_does(tmp_path):
    a, b, c, d = _issue(1, ["demo"]), _issue(2, ["demo"]), _issue(3, ["api"]), _issue(4, ["api"])
    engine, _state = await _engine(tmp_path, a, b, c, d, extra_repos=("api",))
    engine.policy.limits.repo["demo"] = RepoLimits(max_agent_prs_per_day=1)
    engine.instance.limits.max_agent_prs_per_week = 2
    assert (await _assign(engine, a))[0].pr_url
    b_job = (await _assign(engine, b))[0]
    assert b_job.phase == Phase.QUEUED
    assert b_job.queue_reason == "agent PRs today in demo: 1 (limit 1 per day)."
    # api is not capped per repo: C runs although B waits ahead of it.
    assert (await _assign(engine, c))[0].pr_url
    # The global weekly cap (2) now blocks every repo.
    d_job = (await _assign(engine, d))[0]
    assert d_job.queue_reason == "agent PRs this week: 2 (limit 2 per week)."


async def test_limit_change_dequeues_in_fifo_order(tmp_path):
    a, b, c = _issue(1), _issue(2), _issue(3)
    engine, _state = await _engine(tmp_path, a, b, c)
    engine.instance.limits.max_agent_prs_per_day = 1
    await _assign(engine, a)
    await _assign(engine, b)
    await _assign(engine, c)
    assert [j["issue"] for j in (await engine.queue_view())["jobs"]] == ["DEMO-2", "DEMO-3"]

    view = await engine.set_limits({"max_agent_prs_per_day": 2}, {}, "ops@example.com")
    assert view["global"]["max_agent_prs_per_day"] == {"value": 2, "file": 1, "override": 2}
    await _settle(engine)
    assert (await engine.store.get_for_issue(b.id))[0].pr_url          # the older one went first
    assert (await engine.store.get_for_issue(c.id))[0].phase == Phase.QUEUED

    await engine.set_limits({"max_agent_prs_per_day": None}, {}, "ops@example.com")
    assert (await engine.limits_view())["global"]["max_agent_prs_per_day"]["value"] == 1


async def test_new_work_does_not_jump_the_queue(tmp_path):
    a, b, c = _issue(1), _issue(2), _issue(3)
    engine, _state = await _engine(tmp_path, a, b, c)
    engine.settings.require_approval = True
    engine.instance.limits.max_pending_agent_prs = 1
    await _assign(engine, a)
    await _assign(engine, b)                                         # queued behind A
    a_job = (await engine.store.get_for_issue(a.id))[0]
    a_job.phase = Phase.ERROR                                       # slot freed, no drain yet
    await engine.store.save(a_job)
    # C arrives first, but B claims the free slot before C is admitted.
    c_job = (await _assign(engine, c))[0]
    assert c_job.phase == Phase.QUEUED
    assert (await engine.store.get_for_issue(b.id))[0].phase == Phase.AWAITING_APPROVAL


async def test_new_day_dequeues(tmp_path):
    a, b = _issue(1), _issue(2)
    engine, _state = await _engine(tmp_path, a, b)
    engine.instance.limits.max_agent_prs_per_day = 1
    await _assign(engine, a)
    assert (await _assign(engine, b))[0].phase == Phase.QUEUED
    # Midnight passes: yesterday's PR no longer counts for today.
    yesterday = (utcnow() - timedelta(days=1)).isoformat()
    engine.events._conn.execute("UPDATE events SET ts = ? WHERE kind = 'archbot.pr_opened'", (yesterday,))
    engine.events._conn.commit()
    engine.kick()                                       # what the window timer does
    await _settle(engine)
    assert (await engine.store.get_for_issue(b.id))[0].pr_url


async def test_window_timer_kicks_at_each_boundary(tmp_path, monkeypatch):
    engine, _ = await build_engine(tmp_path)
    kicks = []
    monkeypatch.setattr("archbot.limits.next_boundary", lambda tz, now: now)
    monkeypatch.setattr(engine, "kick", lambda: kicks.append(1))
    engine.start(lambda event: True)
    for _ in range(300):
        if len(kicks) >= 3:     # start() itself, then the timer twice
            break
        await asyncio.sleep(0.01)
    engine.close()
    assert len(kicks) >= 3


async def test_queued_work_resumes_after_restart(tmp_path):
    a = _issue(1)
    engine, _state = await _engine(tmp_path, a)
    await engine.store.set_setting("paused", True)
    assert (await _assign(engine, a))[0].phase == Phase.QUEUED
    engine.close()

    restarted = Engine(settings=engine.settings, registry=engine.registry, sandbox=engine.sandbox,
                       runner=engine.runner, github=engine.github,
                       tracker_factory=engine.tracker_factory,
                       confluence_factory=engine.confluence_factory)
    await restarted.recover_stuck()                     # leaves queued work alone
    assert (await restarted.store.get_for_issue(a.id))[0].phase == Phase.QUEUED
    await restarted.store.set_setting("paused", False)
    submitted = []
    restarted.start(lambda event: submitted.append(event) or True)
    for _ in range(300):
        if submitted:
            break
        await asyncio.sleep(0.01)
    assert [(e.kind, e.issue_id) for e in submitted] == [(TriggerKind.DEQUEUED, a.id)]
    assert (await restarted.store.get_for_issue(a.id))[0].phase == Phase.PLANNING  # reserved
    await restarted.handle(submitted[0])                # the worker pool's part
    assert (await restarted.store.get_for_issue(a.id))[0].pr_url
    restarted.close()


async def test_stopping_a_queued_job(tmp_path):
    a = _issue(1)
    engine, _state = await _engine(tmp_path, a)
    await engine.store.set_setting("paused", True)
    job = (await _assign(engine, a))[0]
    assert await engine.ui_stop(job.id, "ops@example.com") == "stopped"
    assert (await engine.store.get(job.id)).phase == Phase.ERROR
    assert (await engine.queue_view())["jobs"] == []


async def test_retrigger_of_a_queued_issue_is_ignored(tmp_path):
    a = _issue(1)
    engine, state = await _engine(tmp_path, a)
    await engine.store.set_setting("paused", True)
    await _assign(engine, a)
    await _assign(engine, a)
    assert len([c for c in state["comments"] if c.startswith("⏳ Queued")]) == 1


async def test_an_engine_that_is_not_serving_leaves_the_queue_alone(tmp_path):
    # A CLI tool's engine (neither started nor inline) never starts queued work.
    a = _issue(1)
    engine, _state = await _engine(tmp_path, a)
    await engine.store.set_setting("paused", True)
    await _assign(engine, a)
    await engine.store.set_setting("paused", False)
    engine.submit = None
    await engine.drain()
    assert (await engine.store.get_for_issue(a.id))[0].phase == Phase.QUEUED
