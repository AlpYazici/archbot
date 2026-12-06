"""Finding resolution at merge: the findings of a PR's last review (the
mandatory review of a human PR, the self-review findings a bot PR carries)
against what changed between the reviewed commit and the merged head — one
compare call, recorded once per PR, nothing on a GitHub failure — and the
metric over it."""

import json
import logging
from datetime import timedelta

import pytest
from test_pr_review import FIX, _engine, _event, _open_pr
from test_review import FIX_OUTPUT

from archbot import git_ops, metrics
from archbot.engine.findings import _changed_lines, resolve_findings
from archbot.eventstore import EventStore
from archbot.models import GitHubEvent, TriggerEvent, TriggerKind, utcnow
from archbot.simulation import build_engine

# feature.py line 1 rewritten; README untouched; a far hunk in big.py.
PATCH_1 = "@@ -1,2 +1,2 @@\n-eval(input())\n+print(input())\n x = 1"
PATCH_FAR = "@@ -40,3 +40,4 @@\n a\n b\n+c\n d"


def test_changed_lines_on_the_reviewed_side():
    assert _changed_lines(PATCH_1) == {1, 2}                   # line 1 removed, new text before 2
    assert _changed_lines(PATCH_FAR) == {42}                   # inserted before old line 42
    assert _changed_lines("@@ -5,0 +6,2 @@\n+a\n+b") == {5}    # pure insertion after line 5


def test_resolution_near_the_line_far_from_it_and_per_file():
    findings = "security | high | feature.py:1 | user input reaches eval\ncorrectness | medium | big.py:10 | off by one\ncorrectness | low | big.py:39-40 | wrong bound\nconsistency | low | README | duplicated helper\nconsistency | low | `big.py` | naming\ncorrectness | high | AC-1 | acceptance criterion not met: x\nfree text without columns"
    files = [{"filename": "feature.py", "patch": PATCH_1}, {"filename": "big.py", "patch": PATCH_FAR}]
    got = resolve_findings(findings, {"AC-1"}, files)
    assert [(f["path"], f["line"], f["severity"], f["resolved"]) for f in got] == [
        ("feature.py", 1, "high", True), ("big.py", 10, "medium", False),
        ("big.py", 39, "low", True), ("README", None, "low", False), ("big.py", None, "low", True),
    ]
    assert got[0]["lens"] == "security"


def test_renamed_or_patchless_files_count_by_their_reviewed_path():
    files = [{"filename": "new.py", "previous_filename": "old.py", "patch": PATCH_FAR},
             {"filename": "logo.png"}]                                 # binary: no patch
    got = resolve_findings("c | high | old.py:41 | x\nc | low | logo.png:3 | y", (), files)
    assert [f["resolved"] for f in got] == [True, True]


# ---------------- at merge ----------------

class FakeCompare:
    def __init__(self, result=None, error=None):
        self.calls: list[tuple] = []
        self.result, self.error = result, error

    async def __call__(self, repo, base, head):
        self.calls.append((repo, base, head))
        if self.error:
            raise self.error
        return self.result


def _merged(number=7, origin="human", head="h2", merged=True, delivery="m1", pr_url=None):
    return GitHubEvent(
        delivery_id=delivery, kind="pull_request.closed", repo="org/demo", origin=origin,
        pr_number=number, pr_url=pr_url or f"https://github.com/org/demo/pull/{number}",
        head_ref="feature", head_sha=head, merged=merged,
    )


async def _resolutions(engine):
    return [e for e in await engine.events.events() if e["kind"] == "archbot.finding_resolution"]


async def _reviewed_human_pr(tmp_path):
    engine, _state = await _engine(tmp_path)
    await _open_pr(tmp_path)
    engine.runner.review_outputs = [FIX]
    await engine.handle_github(_event())
    job = await engine.store.get("pr:org/demo#7")
    _, head, _ = await git_ops.run_git(["rev-parse", "refs/pull/7/head"], cwd=str(tmp_path / "origin.git"))
    assert job.review_sha == head                                   # the checked-out PR head
    return engine, job


async def test_human_pr_merge_records_each_finding_once(tmp_path):
    engine, job = await _reviewed_human_pr(tmp_path)
    engine.github.compare = FakeCompare({"status": "ahead",
                                         "files": [{"filename": "feature.py", "patch": PATCH_1}]})
    await engine.handle_github(_merged())
    await engine.handle_github(_merged(delivery="poller-id"))       # the same merge again
    assert engine.github.compare.calls == [("org/demo", job.review_sha, "h2")]
    [ev] = await _resolutions(engine)
    assert ev["origin"] == "human" and ev["pr"] == "https://github.com/org/demo/pull/7"
    p = json.loads(ev["payload"])
    assert p["reviewed"] == job.review_sha and p["head"] == "h2"
    assert [(f["path"], f["resolved"]) for f in p["findings"]] == [("feature.py", True), ("README", False)]


async def test_closed_unmerged_is_not_counted(tmp_path):
    engine, _ = await _reviewed_human_pr(tmp_path)
    engine.github.compare = FakeCompare({"status": "ahead", "files": []})
    await engine.handle_github(_merged(merged=False))
    assert engine.github.compare.calls == [] and await _resolutions(engine) == []


async def test_github_error_or_rebased_branch_records_nothing(tmp_path, caplog):
    engine, _ = await _reviewed_human_pr(tmp_path)
    engine.github.compare = FakeCompare(error=RuntimeError("gh api failed"))
    with caplog.at_level(logging.WARNING):
        await engine.handle_github(_merged())                       # never raises
    assert "not measured: gh api failed" in caplog.text
    engine.github.compare = FakeCompare({"status": "diverged", "files": []})
    await engine.handle_github(_merged(delivery="m2"))
    assert await _resolutions(engine) == []


async def test_bot_pr_measures_its_unresolved_self_review_findings(tmp_path):
    engine, state = await build_engine(tmp_path)
    engine.runner.review_outputs = [FIX_OUTPUT, FIX_OUTPUT]          # rounds exhausted: unresolved
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id))
    job = (await engine.store.get_for_issue(state["issue"].id))[0]
    _, pushed, _ = await git_ops.run_git(["rev-parse", job.branch], cwd=str(tmp_path / "origin.git"))
    assert job.pr_url and job.review_sha == pushed                  # the head the PR opened with

    engine.github.compare = FakeCompare({"status": "identical", "files": []})   # merged as opened
    await engine.handle_github(_merged(number=1, origin="agent", pr_url=job.pr_url))
    [ev] = await _resolutions(engine)
    assert ev["origin"] == "agent" and ev["job_id"] == job.id
    assert engine.github.compare.calls[0][1] == pushed


async def test_a_revision_without_a_commit_keeps_the_reviewed_head(tmp_path):
    engine, state = await build_engine(tmp_path)
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id))
    job = (await engine.store.get_for_issue(state["issue"].id))[0]
    engine.runner.make_change, engine.runner.fix_progress = False, False   # nothing to commit
    engine.runner.review_outputs = [FIX_OUTPUT]
    await engine.handle(TriggerEvent(kind=TriggerKind.COMMENT_MENTION, issue_id=state["issue"].id,
                                     comment_body="@arch-bot why this name?"))
    job = await engine.store.get(job.id)
    _, head, _ = await git_ops.run_git(["rev-parse", job.branch], cwd=str(tmp_path / "origin.git"))
    assert "flag file is empty" in job.review_findings and job.review_sha == head


async def test_a_reviewed_revision_that_is_not_pushed_has_no_reviewed_head(tmp_path):
    engine, state = await build_engine(tmp_path)
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id))
    job = (await engine.store.get_for_issue(state["issue"].id))[0]
    engine.runner.review_outputs = [FIX_OUTPUT, FIX_OUTPUT]

    async def refuse(*args, **kwargs):
        return "diff too large"
    engine._policy_gate = refuse
    await engine.handle(TriggerEvent(kind=TriggerKind.COMMENT_MENTION, issue_id=state["issue"].id,
                                     comment_body="@arch-bot change this"))
    job = await engine.store.get(job.id)
    assert job.review_findings and job.review_sha is None          # findings of unpushed work


# ---------------- the metric ----------------

async def test_resolution_rate_by_origin_and_severity(tmp_path):
    es = EventStore(str(tmp_path / "e.db"))
    now = utcnow()
    for origin, found, hours in (
        ("agent", [("high", True), ("low", False)], 2),
        ("human", [("high", True), ("medium", True), ("high", False)], 3),
        ("human", [("high", True)], 24 * 40),                          # outside the window
    ):
        await es.record_event("archbot", "archbot.finding_resolution", origin=origin,
                              ts=now - timedelta(hours=hours),
                              payload={"findings": [{"severity": s, "resolved": r} for s, r in found]})
    m = (await metrics.compute(es, days=30, now=now)).get("finding_resolution")
    assert m.value == pytest.approx(3 / 5) and m.sample == 5
    assert m.by_origin == {"agent": 0.5, "human": pytest.approx(2 / 3)}
    assert m.by_severity == {"high": pytest.approx(2 / 3), "low": 0.0, "medium": 1.0}
    assert "2 merged PRs" in m.note
    empty = (await metrics.compute(es, days=1, now=now + timedelta(days=60))).get("finding_resolution")
    assert empty.value is None and empty.sample == 0 and empty.note and not empty.by_severity
    es.close()
