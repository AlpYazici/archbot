"""The reviewer's per-criterion verdict (the former separate judge, folded
into the fresh-session reviewer): parsed in code; a criterion not met is a
finding that triggers the review fix round (same caps); the table lands in
the PR body and the outcome; the mandatory review of a human PR carries it
when the linked issue has factory-compiled criteria."""

from test_pr_review import _event, _open_pr
from test_workpackage import _engine as _wp_engine

from archbot.models import TriggerEvent, TriggerKind

OK_MET = "<verdict>OK</verdict>\n<criteria>\nAC-1 | met | t1\nAC-2 | met | t2\n</criteria>"
NOT_MET = "<verdict>OK</verdict>\n<criteria>\nAC-1 | met | t1\nAC-2 | not_met | missing 403\n</criteria>"


async def _assign(engine, state):
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id))
    return (await engine.store.get_for_issue(state["issue"].id))[0]


async def test_not_met_criterion_triggers_fix_round_then_passes(tmp_path):
    engine, state = await _wp_engine(tmp_path)
    engine.runner.review_outputs = [NOT_MET, OK_MET]
    job = await _assign(engine, state)

    assert job.pr_url and job.criteria_verdict == "pass" and job.review_findings is None
    assert len(engine.runner.review_calls) == 2 and len(engine.runner.fix_calls) == 1
    assert "AC-2 | acceptance criterion not met: missing 403" in engine.runner.fix_calls[0]
    body = engine.github.calls[0]["body"]
    assert "review: **pass**" in body and "| AC-2 | ✅ met | t2 |" in body
    assert (await engine.events.outcomes())[0]["criteria_verdict"] == "pass"
    assert job.agent_session_id == "sess-stub"          # the build session is kept


async def test_unresolved_criterion_is_stamped_on_the_pr(tmp_path):
    engine, state = await _wp_engine(tmp_path)
    engine.runner.review_outputs = [NOT_MET, NOT_MET]     # rounds exhausted
    job = await _assign(engine, state)

    assert job.pr_url and job.criteria_verdict == "fail"  # never blocks the PR
    assert len(engine.runner.review_calls) == 2           # same cap as any finding
    body = engine.github.calls[0]["body"]
    assert "review: **fail**" in body and "| AC-2 | ❌ not_met | missing 403 |" in body
    assert "## 🔍 Self-review" in body and "acceptance criterion not met" in body
    assert any("HIGH" in c and "AC-2" in c for c in state["comments"])


async def test_without_criteria_there_is_no_verdict(tmp_path):
    engine, state = await _wp_engine(tmp_path, with_pages=False)
    engine.runner.review_outputs = ["<verdict>OK</verdict><criteria>AC-1 | not_met | x</criteria>"]
    job = await _assign(engine, state)

    assert job.pr_url and job.criteria_verdicts == {} and job.criteria_verdict is None
    assert engine.runner.fix_calls == []
    assert "Acceptance criteria (review" not in engine.github.calls[0]["body"]


async def test_human_pr_review_carries_the_linked_issues_criteria(tmp_path):
    engine, state = await _wp_engine(tmp_path)
    await _assign(engine, state)                          # compiles AC-1 / AC-2
    repo = engine.registry.repos[0]
    engine.repo_by_slug = lambda slug: repo if slug == "org/demo" else None
    await _open_pr(tmp_path)
    engine.github.prs = {7: {
        "title": f"{state['issue'].identifier}: follow-up", "body": "", "headRefName": "feature",
        "baseRefName": "test", "isDraft": False, "author": {"login": "alice"},
        "url": "https://github.com/org/demo/pull/7",
    }}
    engine.runner.review_outputs = [NOT_MET]
    await engine.handle_github(_event())

    body = engine.github.posted_reviews[0]["body"]
    assert "review: **fail**" in body and "| AC-2 | ❌ not_met | missing 403 |" in body
    assert engine.github.posted_reviews[0]["event"] == "COMMENT"     # not_met counts as high
    job = await engine.store.get("pr:org/demo#7")
    assert job.criteria_verdict == "fail" and "AC-2" in job.review_findings


async def test_not_met_is_never_refuted(tmp_path):
    # A criterion not met is a code-decided fact from the <criteria> block:
    # only the reviewer's own high finding is put to the refute check.
    own = "correctness | high | feature.txt:1 | flag file is empty"
    engine, state = await _wp_engine(tmp_path)
    engine.runner.review_outputs = [
        (f"<verdict>FIX</verdict>\n<findings>\n{own}\n</findings>\n"
        "<criteria>\nAC-1 | met | t1\nAC-2 | not_met | missing 403\n</criteria>"),
        OK_MET,
    ]
    engine.runner.refute_outputs = ["<verdict>refuted</verdict><reason>x</reason>"] * 3
    job = await _assign(engine, state)

    assert engine.runner.refute_calls == [own]
    assert len(engine.runner.fix_calls) == 1
    fed = engine.runner.fix_calls[0]
    assert "AC-2 | acceptance criterion not met: missing 403" in fed and own not in fed
    assert job.pr_url and job.criteria_verdict == "pass"


async def test_not_met_without_evidence_is_never_refuted(tmp_path):
    # An empty evidence column leaves the not_met line with a trailing
    # space; it is still the code-decided fact, never a refute check.
    own = "correctness | high | feature.txt:1 | flag file is empty"
    engine, state = await _wp_engine(tmp_path)
    engine.runner.review_outputs = [
        (f"<verdict>FIX</verdict>\n<findings>\n{own}\n</findings>\n"
        "<criteria>\nAC-1 | met | t1\nAC-2 | not_met |\n</criteria>"),
        OK_MET,
    ]
    engine.runner.refute_outputs = ["<verdict>refuted</verdict><reason>x</reason>"] * 3
    job = await _assign(engine, state)

    assert engine.runner.refute_calls == [own]
    assert len(engine.runner.fix_calls) == 1
    fed = engine.runner.fix_calls[0]
    assert "AC-2 | acceptance criterion not met:" in fed and own not in fed
    assert job.pr_url and job.criteria_verdict == "pass"
