"""The intelligence loops: the nightly technical scan (cleaned findings,
weekly dedup, brakes), deep analysis (on request, daily cap), weekly
insights, the weekly rule review (rules to retire), and accepting /
dismissing suggestions — plus the inbox API."""

import asyncio
import json
import sqlite3
from contextlib import closing
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from archbot import analyst_findings, insights, learned_rules
from archbot.agent_roles import PROJECT_ROLES, ROLE_FACTS
from archbot.config import Settings
from archbot.metrics import retro
from archbot.models import IssueContext, Job, Phase, utcnow
from archbot.simulation import build_engine

ISSUES = [
    {"key": "X-1", "id": "1", "type": "Story", "status": "To Do", "summary": "Add VAT to invoice",
     "description": "invoice totals", "components": ["demo"], "labels": [], "parent": None},
    {"key": "X-2", "id": "2", "type": "Story", "status": "To Do", "summary": "Invoice without VAT",
     "description": "remove tax", "components": ["demo"], "labels": [], "parent": None},
]


def _findings(*items):
    return "<findings>" + json.dumps(list(items)) + "</findings>"


async def _engine(tmp_path, **pol):
    engine, state = await build_engine(tmp_path)
    for k, v in {"scan": True, "deep_analysis": True, "weekly_insights": True, **pol}.items():
        setattr(engine.policy.insights, k, v)
    engine.profile.tracker.project_keys = ["X"]
    state["search"] = ISSUES
    return engine, state


def test_parse_findings_cleans():
    text = _findings(
        {"kind": "Conflict!", "severity": "HIGH", "title": "VAT both ways", "issues": ["X-1", "X-2", "Z-9"],
         "repos": ["demo", "ghost"], "why": "contradict"},
        {"kind": "risk", "title": "no known issue", "issues": ["Z-1"]},
        {"title": ""},
    )
    out = analyst_findings.parse_findings(text, {"X-1", "X-2"}, {"demo"})
    assert out == [{"kind": "conflict", "severity": "high", "title": "VAT both ways", "why": "contradict",
                    "issues": ["X-1", "X-2"], "repos": ["demo"], "draft": None}]
    assert analyst_findings.parse_findings("garbage") == []


async def test_scan_records_suggestions_once(tmp_path):
    engine, _state = await _engine(tmp_path)
    f = {"kind": "conflict", "severity": "high", "title": "VAT both ways", "issues": ["X-1", "X-2"],
         "repos": ["demo"], "why": "X-1 adds VAT, X-2 removes it"}
    engine.runner.analyst_outputs = {"scanner": [_findings(f), _findings(f)]}
    assert len(await insights.scan(engine)) == 1
    assert await insights.scan(engine) == []                       # same fingerprint this week
    call = engine.runner.analyst_calls[0]
    assert call["role"] == "scanner" and "X-2 | Story" in call["prompt"]
    s = (await engine.events.suggestions())[0]
    assert s["source"] == "scanner" and s["evidence"]["issues"] == ["X-1", "X-2"]
    runs = await engine.events.runs(job_id=f"insight:scan-{s['ts'][:10].replace('-', '')}")
    assert runs and runs[0]["phase"] == "scan"


async def test_scan_off_or_paused(tmp_path):
    engine, _ = await _engine(tmp_path, scan=False)
    assert await insights.scan(engine) == []
    engine.policy.insights.scan = True
    await engine.store.set_setting("paused", True)
    assert await insights.scan(engine) == [] and not getattr(engine.runner, "analyst_calls", [])


async def test_deep_dive_report_and_cap(tmp_path):
    engine, state = await _engine(tmp_path, deep_analysis_per_day=1)
    state["issues"] = {"X-1": IssueContext(id="1", identifier="X-1", title="Add VAT",
                                           description="totals", components=["demo"])}
    sid = await engine.events.add_suggestion("scanner", "conflict", "VAT both ways",
                                             evidence={"issues": ["X-1"], "repos": ["demo"]})
    engine.runner.analyst_outputs = {"deep_analyst": ["<report>## Finding\nreal</report>"]}
    assert await insights.deep_dive(engine, sid, "alice") == "reported"
    s = await engine.events.suggestion(sid)
    assert s["status"] == "reported" and "## Finding" in s["report"]
    call = engine.runner.analyst_calls[-1]
    assert call["role"] == "deep_analyst" and call["effort"] == "high" and "demo" in call["related"]
    assert "cap" in await insights.deep_dive(engine, sid, "alice")
    engine.policy.insights.deep_analysis = False
    assert await insights.deep_dive(engine, sid, "alice") == "deep analysis is off"


async def test_weekly_insights(tmp_path):
    engine, _ = await _engine(tmp_path)
    engine.runner.analyst_outputs = {"insight": [_findings(
        {"kind": "trend", "severity": "medium", "title": "Hotfixes cluster in billing",
         "issues": [], "repos": ["demo"], "why": "5 hotfixes / 3 weeks"})]}
    assert len(await insights.weekly(engine)) == 1
    assert (await engine.events.suggestions())[0]["source"] == "insight"


async def test_accept_and_dismiss(tmp_path):
    engine, state = await _engine(tmp_path, accept_project="X")
    sid = await engine.events.add_suggestion("scanner", "duplicate", "Same work twice",
                                             summary="X-1 and X-2", evidence={"issues": ["X-1", "X-2"]})
    assert await insights.accept(engine, sid, "issue", "bob") == "X-901"
    assert state["created"][0]["labels"] == ["archbot-insight"]
    s = await engine.events.suggestion(sid)
    assert s["status"] == "accepted" and s["outcome"] == "X-901"
    # A second click (or two at once) never files the issue again.
    again = await asyncio.gather(*(insights.accept(engine, sid, "issue", "bob") for _ in range(2)))
    assert again == ["already accepted: X-901"] * 2 and len(state["created"]) == 1
    sid2 = await engine.events.add_suggestion("insight", "risk", "Other")
    await insights.dismiss(engine, sid2, "bob")
    assert (await engine.events.suggestion(sid2))["status"] == "dismissed"


# ---------------- the Jira draft ----------------

DRAFT = {"title": "Align VAT handling", "description": "## Problem\nX-1 and X-2 disagree.\n\n- X-1\n- X-2"}


def test_clean_draft_ignores_malformed():
    assert analyst_findings.clean_draft(DRAFT) == DRAFT
    for bad in (None, "text", [], {"title": "t"}, {"title": " ", "description": "d"},
                {"title": "t", "description": 5}):
        assert analyst_findings.clean_draft(bad) is None
    assert len(analyst_findings.clean_draft({"title": "x" * 300, "description": "d"})["title"]) == 120


async def test_scan_stores_draft_and_malformed_is_ignored(tmp_path):
    engine, _ = await _engine(tmp_path)
    good = {"kind": "conflict", "title": "VAT both ways", "issues": ["X-1", "X-2"], "draft": DRAFT}
    bad = {"kind": "duplicate", "title": "Same work", "issues": ["X-1"], "draft": {"title": "only"}}
    engine.runner.analyst_outputs = {"scanner": [_findings(good, bad)]}
    assert len(await insights.scan(engine)) == 2
    by_kind = {s["kind"]: s for s in await engine.events.suggestions()}
    assert by_kind["conflict"]["evidence"]["draft"] == DRAFT
    assert "draft" not in by_kind["duplicate"]["evidence"]
    system = engine.runner.analyst_calls[0]["system"]
    assert f"free text of your answer in {engine.profile.language}: each item's title" in system


async def test_accept_files_the_draft(tmp_path):
    engine, state = await _engine(tmp_path, accept_project="X")
    sid = await engine.events.add_suggestion("scanner", "conflict", "raw title", summary="raw summary",
                                             evidence={"issues": ["X-1"], "draft": DRAFT})
    assert await insights.accept(engine, sid, "issue", "bob") == "X-901"
    c = state["created"][0]
    assert c["summary"] == DRAFT["title"] and c["description"] == DRAFT["description"]
    assert c["labels"] == ["archbot-insight"] and c["parent"] is None


async def test_accept_without_draft_keeps_the_old_text(tmp_path):
    engine, state = await _engine(tmp_path, accept_project="X")
    sid = await engine.events.add_suggestion("scanner", "risk", "Old title", summary="old summary",
                                             evidence={"issues": ["X-1"], "draft": {"title": "broken"}})
    await insights.accept(engine, sid, "issue", "bob")
    c = state["created"][0]
    assert c["summary"] == "Old title" and c["description"].startswith("old summary\n\nEvidence: ")


async def test_deep_dive_refines_the_draft(tmp_path):
    engine, _ = await _engine(tmp_path)
    sid = await engine.events.add_suggestion("scanner", "conflict", "VAT", evidence={"issues": ["X-1"], "draft": DRAFT})
    refined = {"title": "Refined", "description": "after reading the code"}
    engine.runner.analyst_outputs = {"deep_analyst": [
        "<report>## Finding\nreal</report><draft>" + json.dumps(refined) + "</draft>"]}
    assert await insights.deep_dive(engine, sid, "bob") == "reported"
    s = await engine.events.suggestion(sid)
    assert s["evidence"]["draft"] == refined and s["evidence"]["issues"] == ["X-1"]


# ---------------- the weekly rule review (rules to retire) ----------------

RULE = "rules/verify.md"
IN_REPO = [r for r in PROJECT_ROLES if ROLE_FACTS[r].in_repo]


def _rule(engine, cls: str, days: int = 0) -> int:
    """RULE preventing `cls`, as if applied `days` ago; its revision."""
    rev = engine.projects.current().write(RULE, f"Lint before the tests.\nprevents: {cls}\n",
                                          author="learning:1", reason="t")
    with closing(sqlite3.connect(engine.settings.db_path)) as db, db:
        db.execute("UPDATE harness_revisions SET ts = ? WHERE rev = ?",
                   ((utcnow() - timedelta(days=days)).isoformat(), rev))
    return rev


def _unload(engine) -> None:
    """Every role working in a checkout gets a rules list without RULE."""
    engine.projects.current().write(
        "agents.toml", "".join(f"[agents.{r}]\nrules = []\n\n" for r in IN_REPO),
        author="t", reason="no rules")


async def _finished(engine, days_ago: int, jobs: int, hits: int, review: bool = False) -> None:
    """`jobs` finished jobs of the project `days_ago`; the first `hits` of
    them failed verification (`review`: left a high security finding)."""
    for i in range(jobs):
        jid, hit = f"j{days_ago}-{i}", i < hits
        await engine.store.save(Job(
            id=jid, issue_id=jid, issue_identifier=jid, project=engine.project_key(),
            phase=Phase.DONE,
            review_findings="security | high | a.py:1 | injectable" if hit and review else None))
        failed = hit and not review
        await engine.events.record_outcome(
            jid, ts=utcnow() - timedelta(days=days_ago, minutes=i),
            outcome="failed" if failed else "pr_opened",
            reason="verification failed (3 attempts)" if failed else None)


async def test_rule_no_role_loads_is_flagged(tmp_path):
    engine, _ = await build_engine(tmp_path)
    _rule(engine, "verify_failed")
    _unload(engine)
    (row,) = await learned_rules.rule_telemetry(engine)
    assert row["flag"] == "unloaded" and row["roles"] == []           # no data needed for this one
    (sid,) = await learned_rules.retire_rules(engine)
    s = await engine.events.suggestion(sid)
    assert (s["source"], s["kind"], s["severity"]) == ("insight", "rule_retire", "low")
    assert s["title"] == "Retire rules/verify.md (prevents verify_failed)?"
    assert s["summary"].startswith("No agent role loads it")
    assert s["project"] == engine.project_key()
    engine.close()


async def test_rule_whose_class_got_rarer_is_kept(tmp_path):
    engine, _ = await build_engine(tmp_path)
    rev = _rule(engine, "review_security_high", days=40)
    await _finished(engine, 50, jobs=20, hits=8, review=True)
    await _finished(engine, 10, jobs=20, hits=1, review=True)
    (row,) = await learned_rules.rule_telemetry(engine)
    assert (row["rev"], row["days"], row["roles"]) == (rev, 40, IN_REPO)
    assert (row["before"], row["after"]) == ({"jobs": 20, "hits": 8}, {"jobs": 20, "hits": 1})
    assert row["flag"] is None
    assert await learned_rules.retire_rules(engine) == []
    engine.close()


async def test_rule_whose_class_did_not_get_rarer_is_flagged(tmp_path):
    engine, _ = await build_engine(tmp_path)
    _rule(engine, "verify_failed", days=40)
    await _finished(engine, 50, jobs=20, hits=2)      # 10 % before
    await _finished(engine, 10, jobs=25, hits=4)      # 16 % after
    (sid,) = await learned_rules.retire_rules(engine)
    s = await engine.events.suggestion(sid)
    assert s["severity"] == "medium" and s["evidence"]["flag"] == "ineffective"
    assert s["summary"].startswith("verify_failed did not get rarer: 2 of 20 finished jobs in the "
                                   "40 days before it, 4 of 25 since.")
    md = await retro(engine.events, engine.store, engine.instance)
    assert f"#{sid} Retire rules/verify.md (prevents verify_failed)?" in md
    engine.close()


@pytest.mark.parametrize("cls, days, jobs_after", [
    ("verify_failed", 40, learned_rules.RULE_MIN_JOBS - 1),   # too few jobs since
    ("verify_failed", learned_rules.RULE_MIN_DAYS - 10, 25),  # too young
    ("ci_red_unfixed", 40, 25),                          # its class seen in neither window
])
async def test_thin_data_is_not_judged(tmp_path, cls, days, jobs_after):
    engine, _ = await build_engine(tmp_path)
    _rule(engine, cls, days=days)
    await _finished(engine, days + 10, jobs=20, hits=1)
    await _finished(engine, days - 5, jobs=jobs_after, hits=5)
    (row,) = await learned_rules.rule_telemetry(engine)
    assert row["after"]["jobs"] == jobs_after and row["flag"] is None
    assert await learned_rules.retire_rules(engine) == []
    engine.close()


async def test_rule_retire_once_per_rule_and_revision(tmp_path):
    engine, _ = await build_engine(tmp_path)
    _rule(engine, "verify_failed")
    _unload(engine)
    (sid,) = await learned_rules.retire_rules(engine)
    assert await learned_rules.retire_rules(engine) == []         # the next week: still the one
    await insights.dismiss(engine, sid, "bob")
    assert await learned_rules.retire_rules(engine) == []         # dismissed stays dismissed
    engine.projects.current().delete(RULE, author="t", reason="gone")
    rev = _rule(engine, "verify_failed")                      # added again: a new revision
    (sid2,) = await learned_rules.retire_rules(engine)
    assert (await engine.events.suggestion(sid2))["evidence"]["rev"] == rev
    engine.close()


def test_inbox_api(tmp_path):
    import asyncio

    from test_github_webhook import FakeEngine as _Base

    from archbot.policy import Policy
    from archbot.server import create_app

    class FakeEngine(_Base):
        policy = Policy()

        async def paused(self):
            return False

        async def record(self, coro):
            await coro

    eng = FakeEngine(str(tmp_path / "e.db"))
    sid = asyncio.run(eng.events.add_suggestion("scanner", "risk", "Look here"))
    with TestClient(create_app(Settings(), engine=eng)) as c:
        c.headers["Content-Type"] = "application/json"   # as the dashboard sends
        rows = c.get("/api/factory/suggestions").json()
        assert rows[0]["title"] == "Look here"
        assert c.post(f"/api/factory/suggestions/{sid}/deep-dive").status_code == 409   # off
        assert c.post(f"/api/factory/suggestions/{sid}/dismiss").json() == {"dismissed": True}
        assert c.get(f"/api/factory/suggestions/{sid}").json()["status"] == "dismissed"


def test_findings_in_a_json_fence_are_read():
    # The model often answers with a fenced JSON array instead of the
    # <findings> block, or fences the array inside it: both are read.
    item = {"kind": "conflict", "severity": "high", "title": "Two issues collide",
            "issues": ["K-1", "K-2"], "repos": [], "why": "Both change the same table."}
    fenced = f"Looking at the issues:\n\n```json\n{json.dumps([item])}\n```"
    inside = f"<findings>\n```json\n{json.dumps([item])}\n```\n</findings>"
    for text in (fenced, inside):
        [f] = analyst_findings.parse_findings(text, {"K-1", "K-2"}, set())
        assert (f["kind"], f["title"], f["issues"]) == ("conflict", "Two issues collide", ["K-1", "K-2"])
    assert analyst_findings.parse_findings("No findings, and ```python\nprint(1)\n```", None, None) == []


async def test_the_weekly_critical_review_posts_only_what_a_second_check_confirms(tmp_path):
    """Every open finding goes to the review; of its (at most three) critical
    claims only the ones a fresh second run confirms are posted, once each,
    to `[slack] critical_channel`; nothing without the channel."""
    engine, _ = await _engine(tmp_path)
    key = engine.project_key()
    a = await engine.events.add_suggestion("scanner", "risk", "Payments double charge", project=key,
                                           summary="the retry posts twice", evidence={"issues": ["X-1"]})
    b = await engine.events.add_suggestion("overseer", "conflict", "Two screens disagree", project=key)
    review = (f'<critical id="{a}">## What\nDouble charge\n## Evidence\nX-1</critical>'
              f'<critical id="{b}">## What\nDisagreement</critical><critical id="999">x</critical>')
    engine.runner.analyst_outputs = {"deep_analyst": [
        review, "<verdict>confirmed</verdict><reason>still live</reason>",
        "<verdict>refuted</verdict><reason>cosmetic</reason>", review, "garbled"]}
    posts = []

    async def post(channel, text, thread_ts=None):
        posts.append((channel, text))
    engine.slack.client.post = post
    engine.slack.enabled = lambda: True
    assert await insights.critical_review(engine) == [] and not getattr(engine.runner, "analyst_calls", [])
    engine.profile.slack.critical_channel = "CMGMT"
    assert await insights.critical_review(engine) == [a]
    [(channel, text)] = posts
    assert channel == "CMGMT" and "Payments double charge" in text and "Double charge" in text
    first = engine.runner.analyst_calls[-3]
    assert "Payments double charge" in first["prompt"] and "Two screens disagree" in first["prompt"]
    # Next week the same claims: the posted one is known, the other's check fails — silence.
    assert await insights.critical_review(engine) == [] and len(posts) == 1
    events = [e for e in await engine.events.events() if e["kind"] == "archbot.critical_review"]
    assert len(events) == 2


async def test_the_weekly_review_reports_stale_findings_and_closes_none(tmp_path):
    engine, _ = await _engine(tmp_path)
    key = engine.project_key()
    a = await engine.events.add_suggestion("scanner", "risk", "Old export risk", project=key)
    engine.runner.analyst_outputs = {"deep_analyst": [
        f'<stale id="{a}">X-1 is Done since Monday</stale><stale id="999">unknown</stale>NONE']}
    posts = []

    async def post(channel, text, thread_ts=None):
        posts.append((channel, text))
    engine.slack.client.post = post
    engine.slack.enabled = lambda: True
    engine.profile.slack.critical_channel, engine.profile.slack.channel = "CMGMT", "CBOT"
    engine.profile.messages.stale_findings = "Stale:"
    assert await insights.critical_review(engine) == []
    assert posts == [("CBOT", f"Stale:\n• #{a} Old export risk: X-1 is Done since Monday")]
    assert (await engine.events.suggestion(a))["status"] == "new"
