"""Factory metrics (M): every metric computed from a synthetic event store,
None + note when its signal is missing, origin / risk / size-band / tier
split, the field metrics, loop-closed check, markdown, CLI and API."""

import copy
from datetime import timedelta

import pytest

from archbot import metrics
from archbot.eventstore import EventStore
from archbot.models import RunUsage, utcnow

NOW = utcnow()
A, B, C, D, E = (f"https://github.com/o/r/pull/{n}" for n in range(1, 6))


def ago(hours: float):
    return NOW - timedelta(hours=hours)


async def gh(es, kind, origin, pr, hours, **payload):
    await es.record_event("github", f"github.{kind}", origin=origin, pr=pr, ts=ago(hours), payload=payload)


async def seed(es: EventStore) -> None:
    # PRs: A agent (10 h, 1500 lines, reviewed), B agent (28 h, unreviewed),
    # C human (49 h, two reviews), D human open, E merged outside the window.
    await gh(es, "pull_request.opened", "agent", A, 10)
    await gh(es, "pull_request_review.submitted", "agent", A, 5)
    await gh(es, "pull_request.closed", "agent", A, 0, merged=True, additions=1400, deletions=100)
    await gh(es, "pull_request.opened", "agent", B, 30)
    await gh(es, "pull_request.closed", "agent", B, 2, merged=True, additions=60, deletions=40)
    await gh(es, "pull_request.opened", "human", C, 50)
    await gh(es, "pull_request_review.submitted", "human", C, 20)
    await gh(es, "pull_request_review.submitted", "human", C, 10)
    await gh(es, "pull_request.closed", "human", C, 1, merged=True, additions=10, deletions=5)
    await gh(es, "pull_request.opened", "human", D, 5)
    await gh(es, "pull_request.opened", "human", E, 24 * 61)
    await gh(es, "pull_request.closed", "human", E, 24 * 60, merged=True, additions=1, deletions=1)
    # CI: agent 1 red of 2, human 0 of 1; one without a conclusion is ignored
    await gh(es, "check_suite.completed", "agent", A, 6, conclusion="failure")
    await gh(es, "check_suite.completed", "agent", A, 5, conclusion="success")
    await gh(es, "workflow_run.completed", "human", C, 3, conclusion="success")
    await gh(es, "workflow_run.completed", "human", C, 3)
    await es.record_event("archbot", "archbot.ci_fix", origin="agent", ts=ago(4), payload={"ok": True})
    await es.record_event("archbot", "archbot.ci_fix", origin="agent", ts=ago(4), payload={"ok": False})

    await es.record_outcome("jA", ts=ago(3), issue="X-1", tier="chore", risk_class="low", outcome="pr_opened",
                            pr_url=A, first_pass=True, criteria_total=4, criteria_tested=3, criteria_verdict="pass")
    await es.record_outcome("jB", ts=ago(3), issue="X-2", tier="standard", risk_class="high", outcome="pr_opened",
                            pr_url=B, first_pass=False, criteria_total=2, criteria_tested=2, criteria_verdict="fail")
    await es.record_outcome("jC", ts=ago(1), issue="X-3", risk_class="high", outcome="failed",
                            reason="verify: flaky-date test")
    await es.record_outcome("jOld", ts=ago(24 * 40), outcome="failed", reason="flaky-date")

    await es.record_run(phase="implementing", ok=True, job_id="jA",
                        usage=RunUsage(input_tokens=100, output_tokens=50, cache_creation_tokens=10, cache_read_tokens=999))
    await es.record_run(phase="review", ok=True, job_id="jA", usage=RunUsage(input_tokens=40))
    await es.record_run(phase="implementing", ok=True, job_id="jB", usage=RunUsage(input_tokens=300))
    await es.record_run(phase="implementing", ok=True, job_id="jX", usage=RunUsage(input_tokens=7777))

    lid = await es.add_learning("flaky-date", "pin the clock in date tests")
    es._conn.execute("UPDATE learnings SET status = 'merged', ts = ? WHERE id = ?", (ago(2).isoformat(), lid))
    es._conn.commit()


@pytest.fixture
async def report(tmp_path):
    es = EventStore(str(tmp_path / "e.db"))
    await seed(es)
    yield await metrics.compute(es, days=30, now=NOW)
    es.close()


PLAN_KEYS = ["pr_lead_time", "first_pass", "human_correction", "ac_coverage", "finding_recurrence", "ci_red_rate", "tokens_per_merged_pr", "size_or_unreviewed",
             "manual_takeovers", "reviews_per_pr", "started_without_human"]
FIELD_KEYS = ["merge_rate", "revert_rate", "rework_rate", "agent_time", "review_wait",
              "cost_per_merged_pr", "cost_per_closed_pr", "finding_resolution"]
RUN_KEYS = ["run_pass_rate", "run_cost"]


async def test_plan_metrics_then_field_metrics(report):
    assert [m.key for m in report.metrics] == PLAN_KEYS + FIELD_KEYS + RUN_KEYS


async def test_lead_time_median_p90_and_origin(report):
    m = report.get("pr_lead_time")
    assert m.sample == 3                                   # E is outside the window, D never merged
    assert m.value == pytest.approx(28)
    assert m.by_origin == {"agent": pytest.approx(19), "human": pytest.approx(49)}
    assert "p90 49.0 h" in m.note


async def test_outcome_metrics_with_risk_split(report):
    fp = report.get("first_pass")
    assert fp.value == 0.5 and fp.sample == 2 and fp.by_origin == {"agent": 0.5}
    assert fp.by_risk == {"high": 0.0, "low": 1.0}
    assert report.get("ac_coverage").value == pytest.approx(5 / 6)
    t = report.get("manual_takeovers")
    assert t.value == 1 and t.sample == 3 and t.by_risk == {"high": 1, "low": 0}   # jOld is outside the window


async def test_recurrence_counts_the_observers_class_of_a_failure(tmp_path):
    """A learning's class is the observer's (`verify_failed`), which a
    failure's reason never spells out — matching the reason text alone
    always counted 0."""
    es = EventStore(str(tmp_path / "e.db"))
    lid = await es.add_learning("verify_failed", "verify_failed: 2 occurrence(s)")
    es._conn.execute("UPDATE learnings SET status = 'merged', ts = ? WHERE id = ?", (ago(5).isoformat(), lid))
    es._conn.commit()
    await es.record_outcome("j1", ts=ago(1), outcome="failed", reason="verification failed (3 attempts)")
    await es.record_outcome("j2", ts=ago(1), outcome="pr_opened")
    report = await metrics.compute(es, days=30, now=NOW)
    assert report.get("finding_recurrence").value == 1
    es.close()


async def test_learnings_ci_tokens(report):
    rec = report.get("finding_recurrence")
    assert rec.value == 1 and rec.sample == 1             # jC after the rule; jOld before it
    ci = report.get("ci_red_rate")
    assert ci.value == pytest.approx(1 / 3) and ci.sample == 3
    assert ci.by_origin == {"agent": 0.5, "human": 0.0}
    assert "auto-fix success 1/2" in ci.note
    tok = report.get("tokens_per_merged_pr")
    assert tok.value == 250 and tok.sample == 2           # (160 + 40 + 300) / 2; jX has no merged PR


async def test_size_review_comments_and_no_human_start(report):
    s = report.get("size_or_unreviewed")
    assert s.value == 2 and s.by_origin == {"agent": 2, "human": 0}
    assert "size > 400 lines: 1" in s.note and "merged without review: 1" in s.note
    r = report.get("reviews_per_pr")
    assert r.value == 1 and r.by_origin == {"agent": 0.5, "human": 2}
    assert report.get("started_without_human").value == 0.25    # A (chore) of A, B, C, D


async def test_unrecorded_signals_are_none_with_a_note(report):
    for key in ("human_correction", "cost_per_closed_pr"):   # no PR author recorded; no closed agent PR
        m = report.get(key)
        assert m.value is None and m.note


async def test_empty_store_fabricates_nothing(tmp_path):
    es = EventStore(str(tmp_path / "e.db"))
    rep = await metrics.compute(es)
    assert all(m.value is None and m.note for m in rep.metrics)
    closed, reasons = metrics.loop_closed(rep)
    assert not closed and any("sample: 0 merges" in r for r in reasons)


async def test_loop_closed_needs_baseline_and_thresholds(report):
    closed, reasons = metrics.loop_closed(report)
    assert not closed
    assert any("baseline" in r for r in reasons) and any("sample: 3 merges" in r for r in reasons)
    assert not any("UAT" in r or "Change-failure" in r or "Escaped" in r for r in reasons)

    good = copy.deepcopy(report)
    for key, value, split in (
        ("revert_rate", 0.0, {"agent": 0.0, "human": 0.05}),
        ("human_correction", 0.1, {}),
        ("finding_recurrence", 0.0, {}),
    ):
        good.get(key).value, good.get(key).by_origin = value, split
    good.get("size_or_unreviewed").sample = 30
    base = copy.deepcopy(good)
    base.get("pr_lead_time").value, base.get("human_correction").value = 100, 0.5
    assert metrics.loop_closed(good, baseline=base) == (True, [])

    good.get("revert_rate").by_origin["agent"] = 0.3
    closed, reasons = metrics.loop_closed(good, baseline=base)
    assert not closed and reasons == ["Reverted merged PRs: agent 0.30 exceeds human 0.05"]


async def test_markdown_and_dict(report):
    md = report.to_markdown()
    assert "| # | Metric | Value | Agent | Human | Tool | Sample | Note |" in md
    assert "| 1 | PR lead time open to merge (median) | 28 h | 19 | 49 | n/a | 3 |" in md
    assert "size 0-100: 1, 401+: 1" in md                 # merge rate of A (1500 lines) and B (100)
    assert "Loop closed: no" in md
    d = report.as_dict()
    assert len(d["metrics"]) == 21 and d["loop_closed"]["closed"] is False
    assert d["metrics"][11]["by_size"] == {"0-100": 1.0, "401+": 1.0}
    assert d["metrics"][11]["by_tier"] == {"chore": 1.0, "standard": 1.0}


def test_metrics_cli(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from archbot import cli
    from archbot.config import get_settings

    monkeypatch.setenv("ARCHBOT_DB_PATH", str(tmp_path / "archbot.db"))
    get_settings.cache_clear()
    try:
        r = CliRunner().invoke(cli.app, ["metrics", "--days", "7", "--markdown"])
        assert r.exit_code == 0, r.output
        assert "| 11 | Share of PRs started without a human |" in r.output
        assert "| 18 | Cost per closed unmerged agent PR |" in r.output
        r = CliRunner().invoke(cli.app, ["metrics"])
        assert r.exit_code == 0 and '"days": 30' in r.output
    finally:
        get_settings.cache_clear()


def test_metrics_api(tmp_path):
    from fastapi.testclient import TestClient
    from test_github_webhook import FakeEngine

    from archbot.config import Settings
    from archbot.server import create_app

    eng = FakeEngine(str(tmp_path / "e.db"))
    with TestClient(create_app(Settings(), engine=eng)) as c:
        body = c.get("/api/factory/metrics?days=7").json()
    assert body["days"] == 7 and [m["key"] for m in body["metrics"]] == PLAN_KEYS + FIELD_KEYS + RUN_KEYS
    splits = {"by_size", "by_tier", "by_phase_model", "by_severity"}
    assert all(splits <= set(m) for m in body["metrics"])


async def test_human_correction_from_foreign_pushes(tmp_path):
    from datetime import timedelta

    from archbot.eventstore import EventStore
    from archbot.metrics import compute
    from archbot.models import utcnow

    es = EventStore(str(tmp_path / "hc.db"))
    now = utcnow()
    for n, pushes in ((1, ["bot", "alice"]), (2, ["bot"])):
        url = f"https://github.com/o/r/pull/{n}"
        await es.record_event("github", "github.pull_request.opened", origin="agent", pr=url,
                              payload={"author": "bot"}, ts=now - timedelta(days=2))
        for i, who in enumerate(pushes):
            await es.record_event("github", "github.pull_request.synchronize", origin="agent", pr=url,
                                  payload={"actor": who}, ts=now - timedelta(days=1, hours=i))
        await es.record_event("github", "github.pull_request.closed", origin="agent", pr=url,
                              payload={"merged": True, "additions": 1, "deletions": 1},
                              ts=now - timedelta(hours=2))
    m = (await compute(es, days=7)).get("human_correction")
    assert m.value == 0.5 and m.sample == 2


# ---------------- the field metrics ----------------

def test_size_bands():
    assert [metrics._band(n) for n in (None, 0, 100, 101, 400, 401)] == [
        None, "0-100", "0-100", "101-400", "101-400", "401+"]


F = [f"https://github.com/o/f/pull/{n}" for n in range(7)]   # F[1]..F[6]


async def field_seed(es: EventStore) -> None:
    """P1 agent, 80 lines, chore, a bot push after opening, merged, later
    reverted by P5 (GitHub's revert branch); P2 agent, 300 lines, a human
    push, merged; P3 agent, 900 lines, closed unmerged; P4 human, merged,
    reverted by P6 (matched by title)."""
    async def pr(n, origin, opened, done, size, merged=True, title="t", head="b", author="bot"):
        common = {"title": title, "head_ref": head}
        await gh(es, "pull_request.opened", origin, F[n], opened, author=author, **common)
        await gh(es, "pull_request.closed", origin, F[n], done, merged=merged,
                 additions=size, deletions=0, **common)

    await pr(1, "agent", 50, 2, 80, title="Fix the parser", head="arch-bot/X-1")
    await gh(es, "pull_request.synchronize", "agent", F[1], 20, actor="bot")
    await pr(2, "agent", 30, 6, 300, head="arch-bot/X-2")
    await gh(es, "pull_request.synchronize", "agent", F[2], 10, actor="alice")
    await pr(3, "agent", 20, 10, 900, merged=False, head="arch-bot/X-3")
    await pr(4, "human", 40, 30, 50, title="Add login", author="alice")
    await pr(5, "human", 1.5, 1, 80, title='Revert "Fix the parser"', head="revert-1-arch-bot/X-1",
             author="alice")
    await pr(6, "human", 1.5, 1, 50, title='Revert "Add login"', head="undo-login", author="alice")

    for job, n, tier in (("j1", 1, "chore"), ("j2", 2, "standard"), ("j3", 3, "standard")):
        await es.record_outcome(job, ts=ago(3), tier=tier, outcome="pr_opened", pr_url=F[n])
    for job, hours_ago, ms, usd in (("j1", 51, 3_600_000, 1.0), ("j1", 19, 1_800_000, 0.5),
                                    ("j2", 31, 7_200_000, 2.0), ("j3", 21, 3_600_000, 3.0)):
        await es.record_run(phase="implementing", ok=True, job_id=job,
                            usage=RunUsage(duration_ms=ms, cost_usd=usd))
        es._conn.execute("UPDATE runs SET ts = ? WHERE id = (SELECT MAX(id) FROM runs)",
                         (ago(hours_ago).isoformat(),))
    es._conn.commit()


@pytest.fixture
async def field(tmp_path):
    es = EventStore(str(tmp_path / "f.db"))
    await field_seed(es)
    yield es
    es.close()


async def test_merge_rate_by_origin_size_band_and_tier(field):
    m = (await metrics.compute(field, days=30, now=NOW)).get("merge_rate")
    assert m.value == pytest.approx(2 / 3) and m.sample == 3
    assert m.by_origin == {"agent": pytest.approx(2 / 3), "human": 1.0}
    assert m.by_size == {"0-100": 1.0, "101-400": 1.0, "401+": 0.0}     # success by size band
    assert m.by_tier == {"chore": 1.0, "standard": 0.5}


async def test_reverts_rework_and_human_commits(field):
    rep = await metrics.compute(field, days=30, now=NOW)
    rv = rep.get("revert_rate")
    assert rv.value == 0.5 and rv.by_origin == {"agent": 0.5, "human": pytest.approx(1 / 3)}
    assert rv.by_size == {"0-100": 1.0, "101-400": 0.0}
    rw = rep.get("rework_rate")
    assert rw.value == 1.0 and rw.by_origin == {"agent": 1.0, "human": 0.0}
    hc = rep.get("human_correction")
    assert hc.value == 0.5 and hc.by_tier == {"chore": 0.0, "standard": 1.0}
    assert "merged without human commits: 1 of 2" in hc.note


async def test_time_to_merge_split_and_cost(field):
    rep = await metrics.compute(field, days=30, now=NOW)
    # P1: 1 h + 0.5 h of runs, 48 h open minus the 0.5 h revision run; P2: 2 h, 24 h
    assert rep.get("agent_time").value == pytest.approx(1.75)
    assert rep.get("agent_time").by_tier == {"chore": pytest.approx(1.5), "standard": pytest.approx(2)}
    assert rep.get("review_wait").value == pytest.approx((47.5 + 24) / 2)
    assert rep.get("cost_per_merged_pr").value == pytest.approx(1.75)
    closed = rep.get("cost_per_closed_pr")
    assert closed.value == pytest.approx(3.0) and closed.sample == 1 and closed.by_size == {"401+": 3.0}


async def test_field_metrics_on_an_empty_window(field):
    rep = await metrics.compute(field, days=7, now=NOW + timedelta(days=60))
    for key in FIELD_KEYS:
        m = rep.get(key)
        assert m.value is None and m.note and m.sample == 0 and not m.by_size and not m.by_tier, key


# ---------------- runs per phase × model ----------------

async def test_pass_rate_and_cost_per_phase_and_model(tmp_path):
    es = EventStore(str(tmp_path / "r.db"))
    for phase, model, ok, usd, error in (
        ("implementing", "claude-sonnet", True, 1.0, None),
        ("implementing", "claude-sonnet", False, 3.0, "stuck: the same tool call failed 3 times"),
        ("implementing", "claude-opus", True, 4.0, None),
        ("review", "claude-opus", True, 0.5, None),
        ("fix", None, False, None, "timeout"),                     # no cost reported
        ("implementing", "claude-sonnet", False, 0.2, "steered"),  # interrupted: neither pass nor failure
        ("review", "claude-opus", False, 9.0, None),               # outside the window (below)
    ):
        await es.record_run(phase=phase, ok=ok, model=model, error=error, usage=RunUsage(cost_usd=usd))
    es._conn.execute("UPDATE runs SET ts = ? WHERE id = (SELECT MAX(id) FROM runs)", (ago(24 * 40).isoformat(),))
    es._conn.commit()

    rep = await metrics.compute(es, days=30)
    passed = rep.get("run_pass_rate")
    assert passed.sample == 5 and passed.value == pytest.approx(3 / 5)
    assert passed.by_phase_model == {"fix/default": 0.0, "implementing/claude-opus": 1.0,
                                     "implementing/claude-sonnet": 0.5, "review/claude-opus": 1.0}
    cost = rep.get("run_cost")
    assert cost.sample == 5 and cost.value == pytest.approx((1.0 + 3.0 + 4.0 + 0.5 + 0.2) / 5)
    assert cost.by_phase_model == {"implementing/claude-opus": 4.0,
                                   "implementing/claude-sonnet": pytest.approx(1.4),
                                   "review/claude-opus": 0.5}
    assert "phase/model fix/default: 0, implementing/claude-opus: 1," in rep.to_markdown()
    empty = await metrics.compute(es, days=7, now=NOW + timedelta(days=60))
    assert all(empty.get(k).value is None and empty.get(k).note == "no agent runs" for k in RUN_KEYS)
    es.close()


async def test_outcome_metrics_split_by_the_attempts_harness_revision(tmp_path, monkeypatch):
    """Did a rule help? Each attempt counts under the revision its last run
    used — a retried job's earlier attempt under its own."""
    es = EventStore(str(tmp_path / "e.db"))
    for job, rev, at, outcome in (("j1", 3, 5, "failed"), ("j1", 4, 2, "pr_opened"), ("j2", 4, 2, "pr_opened")):
        with monkeypatch.context() as m:
            m.setattr("archbot.eventstore.base.utcnow", lambda at=at: ago(at + 0.5))
            await es.record_run(phase="implementing", ok=True, job_id=job,
                                usage=RunUsage(input_tokens=1), harness_rev=rev)
        await es.record_outcome(job, ts=ago(at), outcome=outcome,
                                first_pass=True if outcome == "pr_opened" else None)
    report = await metrics.compute(es, days=30, now=NOW)
    assert report.get("first_pass").by_rev == {"r4": 1.0}       # failures carry no verify result
    assert report.get("manual_takeovers").by_rev == {"r4": 0.0}  # j1's last attempt opened its PR
    es.close()
