"""Review queue (mandatory reviewer of non-bot PRs): persisted, one entry per
PR (the newest event wins), one review at a time; over a daily / weekly cap
(global or per repo), while paused or over the token ceiling an entry waits
for the next window instead of being dropped; a PR closed or turned draft
before its turn leaves the queue."""

import asyncio
from datetime import timedelta

from test_pr_review import _engine, _event, _open_pr

from archbot.models import utcnow
from archbot.policy import RepoLimits


async def _queue(engine):
    return (await engine.queue_view())["reviews"]


async def test_over_the_daily_cap_a_review_waits_for_the_next_day(tmp_path):
    engine, _ = await _engine(tmp_path)
    engine.instance.limits.max_reviews_per_day = 1
    await _open_pr(tmp_path, 7)
    await _open_pr(tmp_path, 8)
    await engine.handle_github(_event(7))
    await engine.handle_github(_event(8))
    assert [r["number"] for r in engine.github.posted_reviews] == [7]
    waiting = await _queue(engine)
    assert [(r["pr_number"], r["reason"], r["position"]) for r in waiting] == [
        (8, "factory reviews today: 1 (limit 1 per day).", 1)]
    assert waiting[0]["repo"] == "demo" and waiting[0]["url"].endswith("/pull/8")

    yesterday = (utcnow() - timedelta(days=1)).isoformat()
    engine.events._conn.execute("UPDATE events SET ts = ? WHERE kind = 'archbot.pr_review'", (yesterday,))
    engine.events._conn.commit()
    await engine.process_reviews()                      # the window timer's re-check
    assert [r["number"] for r in engine.github.posted_reviews] == [7, 8] and await _queue(engine) == []


async def test_repo_cap(tmp_path):
    engine, _ = await _engine(tmp_path)
    engine.policy.limits.repo["demo"] = RepoLimits(max_reviews_per_week=1)
    await _open_pr(tmp_path, 7)
    await engine.handle_github(_event(7))
    await engine.handle_github(_event(8))
    assert (await _queue(engine))[0]["reason"] == "factory reviews this week in demo: 1 (limit 1 per week)."


async def test_paused_reviews_wait_and_one_entry_per_pr(tmp_path):
    engine, _ = await _engine(tmp_path)
    await engine.store.set_setting("paused", True)
    await _open_pr(tmp_path, 7)
    await engine.handle_github(_event(7))
    await engine.handle_github(_event(7, kind="pull_request.synchronize"))   # newer event, same PR
    queued = await _queue(engine)
    assert len(queued) == 1 and queued[0]["reason"] == "the factory is paused."
    entry = (await engine.store.review_queue())[0]
    assert entry["event"].kind == "pull_request.synchronize"                # the latest one
    assert engine.runner.review_calls == []

    await engine.store.set_setting("paused", False)
    await engine.process_reviews()
    assert len(engine.runner.review_calls) == 1 and await _queue(engine) == []


async def test_closed_or_drafted_prs_leave_the_queue(tmp_path):
    engine, _ = await _engine(tmp_path)
    await engine.store.set_setting("paused", True)
    for n in (7, 8, 9):
        await engine.handle_github(_event(n))
    await engine.handle_github(_event(7, kind="pull_request.closed"))
    await engine.handle_github(_event(8, kind="pull_request.converted_to_draft"))
    assert [r["pr_number"] for r in await _queue(engine)] == [9]

    # Closed without a delivered event: skipped when its turn comes.
    engine.github.prs = {9: {"title": "t", "body": "", "headRefName": "f", "baseRefName": "test",
                             "isDraft": False, "state": "CLOSED", "url": "u"}}
    await engine.store.set_setting("paused", False)
    await engine.process_reviews()
    assert engine.runner.review_calls == [] and await _queue(engine) == []


async def test_one_review_at_a_time(tmp_path):
    engine, _ = await _engine(tmp_path)
    await engine.store.set_setting("paused", True)
    for n in (7, 8):
        await _open_pr(tmp_path, n)
        await engine.handle_github(_event(n))
    live, peak = 0, 0
    orig = engine.runner.review_diff

    async def review(*a, **kw):
        nonlocal live, peak
        live += 1
        peak = max(peak, live)
        await asyncio.sleep(0.05)
        live -= 1
        return await orig(*a, **kw)
    engine.runner.review_diff = review
    await engine.store.set_setting("paused", False)
    await asyncio.gather(engine.process_reviews(), engine.process_reviews())
    assert peak == 1 and sorted(r["number"] for r in engine.github.posted_reviews) == [7, 8]


async def test_a_review_arriving_mid_run_is_picked_up(tmp_path):
    engine, _ = await _engine(tmp_path)
    await _open_pr(tmp_path, 7)
    await _open_pr(tmp_path, 8)
    orig = engine.runner.review_diff
    started = asyncio.Event()

    async def review(*a, **kw):
        started.set()
        await asyncio.sleep(0.05)
        return await orig(*a, **kw)
    engine.runner.review_diff = review
    first = asyncio.create_task(engine.handle_github(_event(7)))
    await started.wait()
    await engine.handle_github(_event(8))       # returns at once: a review is running
    assert not engine.github.posted_reviews
    await first                                 # the running loop reviews #8 too
    assert [r["number"] for r in engine.github.posted_reviews] == [7, 8]
