"""Analysis pages: parsing by header name under the ACME and default formats,
validation problems, and the criteria block for prompts."""

import shutil
from pathlib import Path

import pytest
from test_confluence_storage import SAMPLE

from archbot.analysis import (
    criteria_block,
    parse_business,
    parse_technical,
    validate_business,
    validate_technical,
)
from archbot.config import Settings
from archbot.confluence_storage import markdown_to_storage
from archbot.projects import Projects
from tests.profile_dirs import load_profile

ROOT = Path(__file__).resolve().parents[1]
ACME = load_profile(ROOT / "examples" / "acme" / "projects" / "acme").analysis


def _h(text: str) -> str:
    return f"<h2>{text}</h2><p>x</p>"


# A full business page: details macro (metadata table), "how to fill" expand
# macros, a status macro inside a cell, colgroup, columns in a different order.
FULL_BA = (
    '<ac:structured-macro ac:name="details"><ac:rich-text-body><table><tbody>'
    "<tr><th>No</th><th>Scenario</th></tr><tr><td>AC-9</td><td>meta</td></tr>"
    "</tbody></table></ac:rich-text-body></ac:structured-macro>"
    + "".join(_h(h) for h in ("Problem and context", "Goal and success measure",
                              "Scope and out of scope", "Roles", "Main scenario",
                              "Exception scenarios"))
    + "<h2>Acceptance  criteria</h2>"
    '<ac:structured-macro ac:name="expand"><ac:rich-text-body><p>How to fill</p>'
    "<table><tbody><tr><th>No</th></tr><tr><td>AC-0</td></tr></tbody></table>"
    "</ac:rich-text-body></ac:structured-macro>"
    "<table><colgroup><col /><col /><col /><col /><col /><col /></colgroup><tbody>"
    "<tr><th><p>Evidence</p></th><th><p>no</p></th><th><p>Scenario</p></th>"
    "<th><p>Precondition  (Given)</p></th><th><p>Action (When)</p></th>"
    "<th><p>Result (Then)</p></th></tr>"
    '<tr><td><ac:structured-macro ac:name="status"><ac:parameter ac:name="title">unit'
    "</ac:parameter></ac:structured-macro></td><td><p>AC-1</p></td><td><p>Approve</p></td>"
    "<td><p>Pending expense</p></td><td><p>Approve</p></td><td><p>APPROVED</p></td></tr>"
    "</tbody></table>"
    "<h2>Open questions and decisions</h2>"
    "<table><tbody><tr><th>Question / decision</th><th>Owner (role)</th><th>Status</th></tr>"
    "<tr><td>None</td><td>—</td><td>Decided</td></tr></tbody></table>"
    + _h("Sources")
    + '<h2>Approval checklist</h2><ac:structured-macro ac:name="expand"><ac:rich-text-body>'
    "<h2>Hidden</h2></ac:rich-text-body></ac:structured-macro>"
)


def test_sample_parses_and_reports_open_question():
    ba = parse_business(SAMPLE, ACME)
    assert [c.id for c in ba.criteria] == ["AC-1", "AC-2"]
    assert ba.criteria[1].then == "403 is returned" and ba.criteria[1].evidence == "unit"
    assert ba.has_open_questions
    assert ba.open_questions[0].owner == "Product"
    problems = validate_business(ba, ACME, short=True)
    assert problems == [f"missing section: {h}" for h in ("Problem", "Scope", "Main scenario",
                                                           "Sources", "Approval checklist")]


def test_full_page_skips_macros_and_validates_clean():
    ba = parse_business(FULL_BA, ACME)
    assert [c.model_dump() for c in ba.criteria] == [{
        "id": "AC-1", "scenario": "Approve", "given": "Pending expense", "when": "Approve",
        "then": "APPROVED", "evidence": "unit",
    }]
    assert ba.open_questions == [] and not ba.has_open_questions
    assert "Hidden" not in ba.headings
    assert validate_business(ba, ACME, short=False) == []


def test_business_validation_problems():
    rows = [("AC-1", "a", "b", "c", "d", "unit"), ("AC-1", "a", "b", "c", "d", "unit"),
            ("AC-4", "a", "", "c", "d", "sometimes"), ("X-5", "a", "b", "c", "d", "manual")]
    md = ("## Acceptance criteria\n| No | Scenario | Precondition (Given) | Action (When) | Result (Then) "
          "| Evidence |\n|---|---|---|---|---|---|\n"
          + "".join("| " + " | ".join(r) + " |\n" for r in rows)
          + "\n## Open questions and decisions\n"
          "| Question / decision | Owner (role) | Status |\n|---|---|---|\n"
          "| When? | Product | maybe |\n")
    problems = validate_business(parse_business(markdown_to_storage(md), ACME), ACME, short=True)
    for expected in (
        "AC-1: duplicate id",
        "AC-4: empty 'Precondition (Given)'",
        "AC-4: ids must be sequential (expected number 3)",
        "AC-4: evidence 'sometimes' is not one of unit, integration, e2e, manual",
        "X-5: id does not match AC-\\d+",
        "open question 'When?': status 'maybe' is not Open or Decided",
    ):
        assert expected in problems, problems


def test_no_criteria_table_is_a_problem():
    ba = parse_business("<h2>Acceptance criteria</h2><p>none</p>", ACME)
    assert any(p.startswith("no acceptance criteria") for p in validate_business(ba, ACME, True))


TA = (
    "<h2>Tests and verification</h2><table><tbody>"
    "<tr><th>Acceptance criterion</th><th>Automated test</th><th>Type</th>"
    "<th>Verified in test environment</th></tr>"
    "<tr><td>AC-1</td><td>test_approve</td><td>integration</td><td>Approve</td></tr>"
    "</tbody></table>"
    "<h2>Sub-tasks and PR plan</h2><table><tbody>"
    "<tr><th>Sub-task</th><th>Acceptance criterion</th><th>Estimate (hours)</th><th>PR slice</th></tr>"
    "<tr><td>Service</td><td>AC-1, AC-2</td><td>4,5</td><td>1</td></tr>"
    "<tr><td>Screen</td><td>AC-7</td><td>12</td><td>2</td></tr>"
    "</tbody></table>"
)


def test_technical_parse_and_missing_criterion():
    ba = parse_business(SAMPLE, ACME)
    ta = parse_technical(TA, ACME)
    assert list(ta.test_map) == ["AC-1"]
    assert ta.test_map["AC-1"][0].test == "test_approve"
    assert ta.subtasks[0].criteria == ["AC-1", "AC-2"] and ta.subtasks[0].hours == 4.5
    problems = validate_technical(ta, ba, ACME, short=True)
    assert "AC-2: no test in 'Tests and verification'" in problems
    assert "sub-task 'Screen': no known acceptance criterion" in problems
    assert "sub-task 'Screen': 12 h exceeds 8 h" in problems
    assert "missing section: Rollback" in problems


def test_a_cell_names_its_criteria_by_the_id_pattern():
    """"AC-1 (approve)" is AC-1, not AC-1 and an unknown "(approve)" — the
    junk id once cost a paid correction turn of the technical analyst."""
    ta = parse_technical(TA.replace("<td>AC-1</td>", "<td>AC-1 (approve)</td>")
                         .replace("<td>AC-7</td>", "<td>see AC-7; AC-1</td>"), ACME)
    assert list(ta.test_map) == ["AC-1"] and ta.subtasks[1].criteria == ["AC-7", "AC-1"]
    assert parse_technical(TA.replace("<td>AC-7</td>", "<td>AC 7</td>"), ACME).subtasks[1].criteria == ["AC", "7"]


def test_tests_for_a_sibling_sub_tasks_criteria_are_no_problem():
    """The analyst reads the whole business analysis; a sub-task owning only
    some criteria may still map the others' tests."""
    ba = parse_business(SAMPLE, ACME)
    own = ba.model_copy(update={"criteria": [c for c in ba.criteria if c.id == "AC-2"]})
    ta = parse_technical(TA, ACME)
    assert "AC-1: in the test map but not in the business analysis" in validate_technical(ta, own, ACME, True)
    assert not any(p.startswith("AC-1:") for p in validate_technical(
        ta, own, ACME, True, others=[c.id for c in ba.criteria]))


def test_default_format_is_english():
    fmt = Projects.open(Settings()).profile.analysis
    assert fmt is not None and fmt.business.criteria_id_pattern == r"AC-\d+"
    assert fmt.business_title("X-1") == "X-1 · Business analysis"
    md = ("## Acceptance criteria\n| ID | Scenario | Given | When | Then | Evidence |\n"
          "|---|---|---|---|---|---|\n| AC-1 | Pay | an invoice | paid | closed | unit |\n")
    ba = parse_business(markdown_to_storage(md), fmt)
    assert [c.id for c in ba.criteria] == ["AC-1"]
    assert criteria_block(ba) == (
        "| ID | Scenario | Given | When | Then | Evidence |\n|---|---|---|---|---|---|\n"
        "| AC-1 | Pay | an invoice | paid | closed | unit |"
    )


def test_acme_title_and_space():
    assert ACME.space_key == "ENG"
    assert ACME.technical_title("X-1") == "X-1 · Technical analysis"


def test_bad_analysis_format_fails(tmp_path):
    prof = tmp_path / "prof"
    shutil.copytree(ROOT / "examples" / "acme" / "projects" / "acme", prof)
    toml = prof / "analysis-format.toml"
    toml.write_text(toml.read_text().replace('"Evidence"]', "]"))
    with pytest.raises(ValueError, match="criteria_columns"):
        load_profile(prof)


def test_the_user_story_above_the_criteria_table_is_read():
    md = ("## Acceptance criteria\n\nAs a user I want to see the flag, so that I know.\n\n"
          "| No | Scenario | Precondition (Given) | Action (When) | Result (Then) | Evidence |\n"
          "|---|---|---|---|---|---|\n| AC-1 | Visible | Beta user | Page opens | Flag is visible | unit |\n")
    ba = parse_business(markdown_to_storage(md), ACME)
    assert ba.user_story == "As a user I want to see the flag, so that I know." and len(ba.criteria) == 1
    assert parse_business(markdown_to_storage("## Acceptance criteria\n\n| No |\n|---|\n"), ACME).user_story == ""
