"""Confluence storage format: section/table parsing (macros skipped, status
lozenges as text, colgroup), plain text, and markdown -> storage."""

from archbot.confluence_storage import markdown_to_storage, storage_to_sections, storage_to_text

# Exactly what the analysis writer emits.
SAMPLE = (
    "<h2>Acceptance criteria</h2>\n"
    "<p>As an accountant I want to approve the expense.</p>\n"
    "<table><tbody><tr><th><p>No</p></th><th><p>Scenario</p></th><th><p>Precondition (Given)</p></th>"
    "<th><p>Action (When)</p></th><th><p>Result (Then)</p></th><th><p>Evidence</p></th></tr>"
    "<tr><td><p>AC-1</p></td><td><p>Approve</p></td><td><p>A pending expense exists</p></td>"
    "<td><p>Approve is pressed</p></td><td><p>Status becomes APPROVED</p></td>"
    "<td><p>integration</p></td></tr>"
    "<tr><td><p>AC-2</p></td><td><p>Unauthorized</p></td><td><p>Expert role</p></td>"
    "<td><p>Approve is called</p></td><td><p>403 is returned</p></td><td><p>unit</p></td></tr>"
    "</tbody></table>\n"
    "<h2>Open questions and decisions</h2>\n"
    "<table><tbody><tr><th><p>Question / decision</p></th><th><p>Owner (role)</p></th>"
    "<th><p>Status</p></th></tr><tr><td><p>Who sets the limit?</p></td><td><p>Product</p></td>"
    "<td><p>Open</p></td></tr></tbody></table>\n"
)


def test_sample_sections_and_tables():
    sections = storage_to_sections(SAMPLE)
    assert [(s.heading, s.level) for s in sections] == [
        ("Acceptance criteria", 2), ("Open questions and decisions", 2),
    ]
    criteria = sections[0].tables[0]
    assert criteria[0] == ["No", "Scenario", "Precondition (Given)", "Action (When)",
                           "Result (Then)", "Evidence"]
    assert criteria[1] == ["AC-1", "Approve", "A pending expense exists", "Approve is pressed",
                           "Status becomes APPROVED", "integration"]
    assert len(criteria) == 3
    assert sections[0].text.startswith("As an accountant")
    assert sections[1].tables == [[["Question / decision", "Owner (role)", "Status"],
                                   ["Who sets the limit?", "Product", "Open"]]]


MACROS = (
    "<p>Intro &amp; context</p>"
    '<ac:structured-macro ac:name="details" ac:schema-version="1"><ac:rich-text-body>'
    "<table><tbody><tr><th>Owner</th><td>someone</td></tr></tbody></table>"
    "</ac:rich-text-body></ac:structured-macro>"
    "<h1>Title one</h1>"
    '<ac:structured-macro ac:name="expand"><ac:parameter ac:name="title">How to fill</ac:parameter>'
    "<ac:rich-text-body><h2>Hidden heading</h2><p>guidance text</p></ac:rich-text-body>"
    "</ac:structured-macro>"
    "<ul><li><p>first</p></li><li>second</li></ul>"
    "<h3>Table</h3>"
    '<table><colgroup><col style="width: 50%" /><col /></colgroup><tbody>'
    "<tr><th><p><strong>Key</strong></p></th><th>State</th></tr>"
    '<tr><td><p>a</p><p>b</p></td><td><ac:structured-macro ac:name="status">'
    '<ac:parameter ac:name="colour">Green</ac:parameter>'
    '<ac:parameter ac:name="title">DONE</ac:parameter></ac:structured-macro></td></tr>'
    "</tbody></table>"
    '<ac:structured-macro ac:name="code"><ac:plain-text-body><![CDATA[x = 1]]>'
    "</ac:plain-text-body></ac:structured-macro>"
)


def test_macros_skipped_status_as_text_colgroup():
    sections = storage_to_sections(MACROS)
    assert [(s.heading, s.level) for s in sections] == [("", 0), ("Title one", 1), ("Table", 3)]
    assert sections[0].text == "Intro & context" and sections[0].tables == []
    assert sections[1].text == "- first\n- second"
    assert sections[2].tables == [[["Key", "State"], ["a b", "DONE"]]]
    text = storage_to_text(MACROS)
    assert "Hidden heading" not in text and "guidance" not in text and "someone" not in text
    assert "Green" not in text and "x = 1" in text
    assert "# Title one" in text and "### Table" in text and "| a b | DONE |" in text


def test_keep_expand_renders_the_body_under_its_title():
    # The knowledge copy keeps it; analysis parsing (the default) still skips it.
    text = storage_to_text(MACROS, keep_expand=True)
    assert "#### How to fill" in text and "guidance text" in text and "someone" not in text
    assert "- first\n- second" in text
    only = '<p>a</p><ac:structured-macro ac:name="expand"><ac:parameter ac:name="title">More</ac:parameter>' \
           "<ac:rich-text-body><p>body</p></ac:rich-text-body></ac:structured-macro><p>z</p>"
    assert storage_to_text(only, keep_expand=True) == "a\n#### More\nbody\nz"
    assert storage_to_text(only) == "a\nz"


def test_markdown_to_storage_round_trip():
    md = (
        "## Acceptance criteria\n"
        "A **bold** line with `x<y` and [link](https://e.com/a?b=1&c=2).\n\n"
        "| ID | Scenario |\n|---|---|\n| AC-1 | a & b |\n| AC-2 | <script> |\n\n"
        "- [ ] unchecked\n- [x] checked\n\n1. one\n2. two\n"
    )
    storage = markdown_to_storage(md)
    assert "<strong>bold</strong>" in storage and "<code>x&lt;y</code>" in storage
    assert '<a href="https://e.com/a?b=1&amp;c=2">link</a>' in storage
    assert "<th><p>ID</p></th>" in storage and "&lt;script&gt;" in storage
    assert "<ul><li>[ ] unchecked</li><li>[x] checked</li></ul>" in storage
    assert "<ol><li>one</li><li>two</li></ol>" in storage
    (section,) = storage_to_sections(storage)
    assert section.heading == "Acceptance criteria" and section.level == 2
    assert section.tables == [[["ID", "Scenario"], ["AC-1", "a & b"], ["AC-2", "<script>"]]]


def test_markdown_unsafe_link_stays_text():
    assert "<a " not in markdown_to_storage("[x](javascript:alert(1))")
