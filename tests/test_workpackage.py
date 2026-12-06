"""Work package (W): analysis pages of the parent are fetched and parsed with
the profile's format, the criteria table reaches every phase prompt (also
after the issue is re-read at approval), the manifest lands on every run row,
criterion coverage is measured from the test diff, and missing pages or APIs
never block a job."""

import json
from datetime import UTC, datetime
from pathlib import Path

from archbot.confluence_client import Page
from archbot.confluence_storage import markdown_to_storage
from archbot.models import IssueContext, TriggerEvent, TriggerKind
from archbot.simulation import build_engine
from archbot.workpackage import criteria_covered

ACME = str(Path(__file__).resolve().parents[1] / "examples" / "acme" / "projects" / "acme")

BA_MD = """## Acceptance criteria

As a user I want to see the flag.

| No | Scenario | Precondition (Given) | Action (When) | Result (Then) | Evidence |
|---|---|---|---|---|---|
| AC-1 | Visible | Beta user | Page opens | Flag is visible | unit |
| AC-2 | Hidden | Regular user | Page opens | Flag is hidden | unit |

## Open questions and decisions

| Question / decision | Owner (role) | Status |
|---|---|---|
| None | — | Decided |
"""


async def _engine(tmp_path, with_pages=True):
    engine, state = await build_engine(tmp_path, profile_dir=ACME)
    # The package itself is under test, not the analysis gates.
    engine.policy.flow.technical_analysis = "off"
    engine.policy.flow.require_business_analysis = with_pages
    parent = IssueContext(id="p1", identifier="ACME-1", title="Beta flag",
                          business_analysis_url="https://wiki.example/pages/1")
    state["issue"].parent = {"id": "p1", "identifier": "ACME-1", "title": "Beta flag",
                             "issue_type": "Story"}
    state["issues"] = {"p1": parent}
    if with_pages:
        state["pages"] = [Page(id="1", title="ACME-1 · Business analysis", version=3, space_id="s",
                               storage=markdown_to_storage(BA_MD))]
    return engine, state


async def test_criteria_reach_prompts_and_manifest(tmp_path):
    engine, state = await _engine(tmp_path)
    engine.github.merged = [{"title": "feat: x", "url": "https://github.com/o/r/pull/9"}]
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id))
    job = (await engine.store.get_for_issue(state["issue"].id))[0]

    assert job.criteria_ids == ["AC-1", "AC-2"]
    assert "AC-2" in engine.runner.implement_calls[0]["criteria"]
    assert job.context_manifest["pages"]["business"]["version"] == 3
    runs = await engine.events.runs(job_id=job.id)
    assert runs and all(json.loads(r["context"])["pages"]["business"]["criteria"] == 2 for r in runs)


async def test_a_subtask_naming_criteria_delivers_only_those(tmp_path):
    engine, state = await _engine(tmp_path)
    state["issue"].description = "Hide it.\n\nAcceptance criteria: AC-2"
    engine.runner.review_outputs = [
        ("<verdict>OK</verdict>\n<criteria>\nAC-1 | not_met | nothing shows it\n"
        "AC-2 | met | tests/test_flag.py:1\n</criteria>")]
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id))
    job = (await engine.store.get_for_issue(state["issue"].id))[0]

    assert job.criteria_ids == ["AC-2"]
    criteria = engine.runner.implement_calls[0]["criteria"]
    assert "| AC-2 | Hidden |" in criteria and "| AC-1 |" not in criteria
    assert "others (AC-1) belong to other work items" in criteria
    # A sibling's criterion is not this job's: the reviewer's verdict on it is ignored.
    assert job.criteria_verdicts == {"AC-2": ["met", "tests/test_flag.py:1"]} and job.pr_url
    assert job.context_manifest["pages"]["business"]["criteria"] == 1


async def test_a_subtask_naming_no_criterion_delivers_all(tmp_path):
    engine, state = await _engine(tmp_path)
    state["issue"].description = "Mentions AC-9, which the analysis does not have."
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id))
    job = (await engine.store.get_for_issue(state["issue"].id))[0]
    assert job.criteria_ids == ["AC-1", "AC-2"]
    assert "belong to other work items" not in engine.runner.implement_calls[0]["criteria"]


async def test_package_survives_reread_at_approval(tmp_path):
    engine, state = await _engine(tmp_path)
    engine.settings.require_approval = True
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id))
    # The tracker returns a fresh issue (no package) for the approval comment.
    await engine.handle(TriggerEvent(kind=TriggerKind.COMMENT_MENTION, issue_id=state["issue"].id,
                                     comment_body="go", mentioned=False))
    assert "AC-1" in engine.runner.implement_calls[0]["criteria"]


async def test_coverage_from_test_diff(tmp_path):
    engine, state = await _engine(tmp_path)
    # The implementer adds a focused test named after one criterion.
    engine.runner.implement_writes = {"tests/test_flag.py": "def test_ac1_visible(): assert True\n"}
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id))
    job = (await engine.store.get_for_issue(state["issue"].id))[0]
    assert job.criteria_covered == ["AC-1"] and job.test_files == ["tests/test_flag.py"]
    out = (await engine.events.outcomes())[0]
    assert (out["criteria_total"], out["criteria_tested"]) == (2, 1)


async def test_missing_pages_never_block(tmp_path):
    engine, state = await _engine(tmp_path, with_pages=False)
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id))
    job = (await engine.store.get_for_issue(state["issue"].id))[0]
    assert job.pr_url and job.criteria_ids == []


async def test_page_found_by_title_when_link_missing(tmp_path):
    engine, state = await _engine(tmp_path)
    state["issues"]["p1"].business_analysis_url = None
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id))
    job = (await engine.store.get_for_issue(state["issue"].id))[0]
    assert job.criteria_ids == ["AC-1", "AC-2"]


def test_criteria_covered_forms():
    text = "def test_ac1_x(): ...\nit('AC-3 shows', ...)\n# AC_12 edge\nac10"
    assert criteria_covered(["AC-1", "AC-2", "AC-3", "AC-12", "AC-10"], text) == ["AC-1", "AC-3", "AC-12", "AC-10"]
    assert criteria_covered(["AC-1"], "AC-10 only") == []


async def test_related_work_reaches_every_phase(tmp_path, monkeypatch):
    # The parent's other sub-tasks, the repository's open PRs with their
    # files, the open findings naming the family and the Slack messages naming
    # it (never a direct message) — picked in code, in the package text.
    monkeypatch.setattr("archbot.workpackage.repo_slug", lambda remote: "o/r")
    engine, state = await _engine(tmp_path)
    key = state["issue"].identifier
    state["issues"]["p1"].sub_issues = [
        {"identifier": key, "title": "This one", "state": "To Do"},
        {"identifier": "ACME-41", "title": "Export the report", "state": "In Progress"}]
    engine.github.open_prs = [{"number": 7, "title": "ACME-41: export", "user": {"login": "ada"},
                               "html_url": "https://github.com/o/r/pull/7"}]
    engine.github.pr_file_map = {7: ["src/report.py", "src/export.py"]}
    sid = await engine.events.add_suggestion("scanner", "conflict", "ACME-41 overlaps the flag work",
                                             summary="Both change src/report.py.",
                                             evidence={"issues": ["ACME-1"], "repos": []})
    await engine.events.add_suggestion("scanner", "risk", "Unrelated", evidence={"issues": ["X-9"]})
    now = datetime.now(UTC).timestamp()
    for channel, text in (("C1", f"{key} should reuse the export helper"), ("D1", f"secret about {key}")):
        await engine.events.record_slack_message({"channel": channel, "ts": f"{now:.6f}", "user": "U1",
                                                  "text": text})
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id))
    job = (await engine.store.get_for_issue(state["issue"].id))[0]

    text = job.work_package
    assert "### Related work" in text
    assert "- ACME-41 · In Progress — Export the report" in text and "This one" not in text
    assert "- #7 ACME-41: export (ada) — src/report.py, src/export.py" in text
    assert f"#{sid} conflict/medium: ACME-41 overlaps the flag work — Both change src/report.py." in text
    assert "Unrelated" not in text
    assert "should reuse the export helper" in text and "secret about" not in text
    related = job.context_manifest["related"]
    assert related["siblings"] == ["ACME-41"] and related["suggestions"] == [sid]
    assert related["open_prs"] == ["https://github.com/o/r/pull/7"] and len(related["slack"]) == 1


def test_a_long_technical_analysis_keeps_its_test_map_whole():
    """A head cut of a long page once dropped the test map at its end: the
    kept sections stay whole and the others share what is left."""
    from archbot.workpackage import _page_text

    storage = ("<h2>Design</h2><p>" + "d" * 20_000 + "</p><h2>Rollback</h2><p>" + "r" * 5_000 + "</p>"
               "<h2>Tests and verification</h2><table><tbody><tr><th>Acceptance criterion</th>"
               "<th>Automated test</th></tr><tr><td>AC-1</td><td>test_export_finishes</td></tr>"
               "</tbody></table>")
    text = _page_text(storage, ("Tests and verification",), limit=4_000)
    assert "## Tests and verification" in text and "test_export_finishes" in text
    assert len(text) < 4_500 and "## Rollback" in text and text.count("… (cut)") == 2
    assert _page_text("<h2>Short</h2><p>x</p>", ("Tests and verification",)) == "## Short\nx"
