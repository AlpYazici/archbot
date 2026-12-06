"""markdown -> ADF -> plain-text round trip, plus the ADF shapes jira_client
reads back from Jira (mentions, media) that the bot never writes itself, and
the one mention it does write (a question to the reporter)."""

from archbot.adf import MENTION, adf_to_text, markdown_to_adf, mention_text
from archbot.models import Person


def test_paragraph():
    doc = markdown_to_adf("hello world")
    assert doc == {
        "type": "doc",
        "version": 1,
        "content": [{"type": "paragraph", "content": [{"type": "text", "text": "hello world"}]}],
    }


def test_paragraph_soft_wrapped_lines_join_with_space():
    doc = markdown_to_adf("line one\nline two")
    assert doc["content"] == [
        {"type": "paragraph", "content": [{"type": "text", "text": "line one line two"}]}
    ]


def test_blank_line_splits_paragraphs():
    doc = markdown_to_adf("first\n\nsecond")
    assert [n["type"] for n in doc["content"]] == ["paragraph", "paragraph"]


def test_heading_levels():
    doc = markdown_to_adf("# H1\n\n## H2")
    assert doc["content"][0] == {
        "type": "heading",
        "attrs": {"level": 1},
        "content": [{"type": "text", "text": "H1"}],
    }
    assert doc["content"][1]["attrs"]["level"] == 2


def test_bullet_list():
    doc = markdown_to_adf("- a\n- b")
    assert doc["content"] == [
        {
            "type": "bulletList",
            "content": [
                {"type": "listItem", "content": [{"type": "paragraph", "content": [{"type": "text", "text": "a"}]}]},
                {"type": "listItem", "content": [{"type": "paragraph", "content": [{"type": "text", "text": "b"}]}]},
            ],
        }
    ]


def test_code_block_with_language():
    doc = markdown_to_adf("```python\nx = 1\ny = 2\n```")
    assert doc["content"] == [
        {"type": "codeBlock", "content": [{"type": "text", "text": "x = 1\ny = 2"}], "attrs": {"language": "python"}}
    ]


def test_code_block_without_language():
    doc = markdown_to_adf("```\nraw\n```")
    assert "attrs" not in doc["content"][0]


def test_bold_and_link_inline():
    doc = markdown_to_adf("do **this** then see [docs](https://x.test/y)")
    nodes = doc["content"][0]["content"]
    assert {"type": "text", "text": "this", "marks": [{"type": "strong"}]} in nodes
    assert {
        "type": "text",
        "text": "docs",
        "marks": [{"type": "link", "attrs": {"href": "https://x.test/y"}}],
    } in nodes


def test_empty_markdown_produces_empty_paragraph():
    doc = markdown_to_adf("")
    assert doc["content"] == [{"type": "paragraph", "content": [{"type": "text", "text": ""}]}]
    assert adf_to_text(doc) == ""


# ---------------- collapsible blocks ----------------


def test_expand_block_holds_its_blocks():
    doc = markdown_to_adf("Short.\n\n:::expand Full plan\n#### Approach\nDo **it**.\n- a\n:::\nAfter.")
    assert [n["type"] for n in doc["content"]] == ["paragraph", "expand", "paragraph"]
    expand = doc["content"][1]
    assert expand["attrs"] == {"title": "Full plan"}
    assert expand["content"] == markdown_to_adf("#### Approach\nDo **it**.\n- a")["content"]
    assert adf_to_text(doc) == "Short.\nFull plan\nApproach\nDo it.\n- a\nAfter."


def test_expand_keeps_code_blocks_and_mentions_inside():
    rep = Person(account_id="acc-rep", name="Rep")
    doc = markdown_to_adf(f":::expand Details\n```\n:::\n```\n{MENTION} see\n:::", mention=rep)
    (expand,) = doc["content"]
    assert expand["content"][0] == {"type": "codeBlock", "content": [{"type": "text", "text": ":::"}]}
    assert expand["content"][1]["content"][0]["type"] == "mention"


def test_unclosed_expand_runs_to_the_end_and_never_nests():
    doc = markdown_to_adf(":::expand Outer\n:::expand Inner\ntext")
    (expand,) = doc["content"]
    assert expand["attrs"]["title"] == "Outer"
    assert expand["content"] == [
        {"type": "paragraph", "content": [{"type": "text", "text": ":::expand Inner text"}]}]


def test_expand_marker_needs_a_title_and_its_own_line():
    for text in (":::expand", "see :::expand X"):
        assert markdown_to_adf(text)["content"][0]["type"] == "paragraph", text


# ---------------- adf_to_text ----------------


def test_adf_to_text_none_or_empty():
    assert adf_to_text(None) == ""
    assert adf_to_text({"type": "doc", "version": 1, "content": []}) == ""


def test_adf_to_text_paragraph_and_heading():
    doc = {
        "type": "doc",
        "version": 1,
        "content": [
            {"type": "heading", "attrs": {"level": 2}, "content": [{"type": "text", "text": "Title"}]},
            {"type": "paragraph", "content": [{"type": "text", "text": "Body"}]},
        ],
    }
    assert adf_to_text(doc) == "Title\nBody"


def test_adf_to_text_bullet_list():
    doc = {
        "type": "doc",
        "version": 1,
        "content": [
            {
                "type": "bulletList",
                "content": [
                    {"type": "listItem", "content": [{"type": "paragraph", "content": [{"type": "text", "text": "a"}]}]},
                    {"type": "listItem", "content": [{"type": "paragraph", "content": [{"type": "text", "text": "b"}]}]},
                ],
            }
        ],
    }
    assert adf_to_text(doc) == "- a\n- b"


def test_adf_to_text_code_block():
    doc = {
        "type": "doc",
        "version": 1,
        "content": [{"type": "codeBlock", "content": [{"type": "text", "text": "x = 1\ny = 2"}]}],
    }
    assert adf_to_text(doc) == "x = 1\ny = 2"


def test_adf_to_text_mention():
    doc = {
        "type": "doc",
        "version": 1,
        "content": [
            {
                "type": "paragraph",
                "content": [
                    {"type": "text", "text": "hey "},
                    {"type": "mention", "attrs": {"id": "5f8a2", "text": "@arch-bot"}},
                    {"type": "text", "text": " go"},
                ],
            }
        ],
    }
    assert adf_to_text(doc) == "hey @5f8a2 go"


def test_adf_to_text_media_and_media_single():
    doc = {
        "type": "doc",
        "version": 1,
        "content": [
            {
                "type": "mediaSingle",
                "content": [{"type": "media", "attrs": {"id": "att-1", "type": "file"}}],
            }
        ],
    }
    assert adf_to_text(doc) == "[image:att-1]"


def test_adf_to_text_hard_break():
    doc = {
        "type": "doc",
        "version": 1,
        "content": [
            {
                "type": "paragraph",
                "content": [
                    {"type": "text", "text": "a"},
                    {"type": "hardBreak"},
                    {"type": "text", "text": "b"},
                ],
            }
        ],
    }
    assert adf_to_text(doc) == "a\nb"


# ---------------- the mention the bot writes ----------------

REPORTER = Person(account_id="acc-rep", name="Rep Orter")


def test_mention_placeholder_becomes_a_mention_node():
    doc = markdown_to_adf(f"{MENTION} please answer:\n- why?", REPORTER)
    para, bullets = doc["content"]
    assert para["content"] == [
        {"type": "mention", "attrs": {"id": "acc-rep", "text": "@Rep Orter"}},
        {"type": "text", "text": " please answer:"},
    ]
    assert bullets["type"] == "bulletList"
    assert adf_to_text(doc) == "@acc-rep please answer:\n- why?"


def test_mention_in_headings_and_bullets_without_display_name():
    doc = markdown_to_adf(f"## Hi {MENTION}\n\n- ask {MENTION}", Person(account_id="acc-x"))
    assert doc["content"][0]["content"][1] == {"type": "mention", "attrs": {"id": "acc-x"}}
    item = doc["content"][1]["content"][0]["content"][0]["content"]
    assert item[1] == {"type": "mention", "attrs": {"id": "acc-x"}}


def test_no_mention_without_a_person_or_inside_code():
    # Text only places a mention; who is mentioned is the caller's argument.
    doc = markdown_to_adf(f"{MENTION} hello")
    assert doc["content"][0]["content"] == [
        {"type": "text", "text": MENTION}, {"type": "text", "text": " hello"},
    ]
    code = markdown_to_adf(f"```\n{MENTION}\n```", REPORTER)
    assert code["content"][0]["content"] == [{"type": "text", "text": MENTION}]
    # Wiki-markup mention text (e.g. echoed from agent output) never mentions.
    wiki = markdown_to_adf("[~accountid:someone-else] hi", REPORTER)
    assert all(n["type"] == "text" for n in wiki["content"][0]["content"])


def test_mention_text_for_copies_outside_the_tracker():
    assert mention_text(f"{MENTION} hi", REPORTER) == "@Rep Orter hi"
    assert mention_text(f"{MENTION} hi", Person(account_id="acc-x")) == "@acc-x hi"
    assert mention_text("plain", None) == "plain"


# ---------------- lists, inline code, links, cards, emoji ----------------

def _p(*nodes):
    return {"type": "paragraph", "content": list(nodes)}


def _t(text, *marks):
    node = {"type": "text", "text": text}
    if marks:
        node["marks"] = list(marks)
    return node


def _item(text, *nested):
    return {"type": "listItem", "content": [_p(_t(text)), *nested]}


def test_numbered_and_nested_lists():
    """A plan's numbered steps with their details under them stay a list (they
    once became one run-on paragraph)."""
    doc = markdown_to_adf("1. Add the model.\n   - `models.py`\n2. Wire the route.\n\n3. Test it.")
    first, second = doc["content"]
    assert first == {"type": "orderedList", "content": [
        _item("Add the model.", {"type": "bulletList", "content": [
            {"type": "listItem", "content": [_p(_t("models.py", {"type": "code"}))]}]}),
        _item("Wire the route.")]}
    assert second == {"type": "orderedList", "attrs": {"order": 3}, "content": [_item("Test it.")]}


def test_bullets_then_numbers_are_two_lists():
    doc = markdown_to_adf("- a\n1) b")
    assert [n["type"] for n in doc["content"]] == ["bulletList", "orderedList"]


def test_inline_code_keeps_its_text_literal():
    doc = markdown_to_adf("run `**not bold**` then **bold**")
    assert doc["content"][0]["content"] == [
        _t("run "), _t("**not bold**", {"type": "code"}), _t(" then "), _t("bold", {"type": "strong"})]


def test_adf_to_text_keeps_numbers_and_nesting():
    doc = {"type": "doc", "content": [{"type": "orderedList", "attrs": {"order": 2}, "content": [
        _item("two", {"type": "bulletList", "content": [_item("detail")]}),
        _item("three")]}]}
    assert adf_to_text(doc) == "2. two\n  - detail\n3. three"


def test_adf_to_text_keeps_link_addresses_cards_emoji_status_and_dates():
    doc = {"type": "doc", "content": [
        _p(_t("see "), _t("the design", {"type": "link", "attrs": {"href": "https://x.test/d"}}),
           _t(" and "), {"type": "inlineCard", "attrs": {"url": "https://x.test/ACME-1"}},
           _t(" "), {"type": "emoji", "attrs": {"shortName": ":thumbsup:", "text": "👍"}},
           _t(" "), {"type": "status", "attrs": {"text": "DONE"}},
           _t(" by "), {"type": "date", "attrs": {"timestamp": "1760918400000"}},
           _t(" run "), _t("make test", {"type": "code"})),
        {"type": "blockCard", "attrs": {"url": "https://x.test/page"}},
    ]}
    assert adf_to_text(doc) == ("see the design (https://x.test/d) and https://x.test/ACME-1 👍 [DONE] "
                                "by 2025-10-20 run `make test`\nhttps://x.test/page")


def test_a_bare_link_is_not_repeated():
    url = "https://x.test/d"
    doc = {"type": "doc", "content": [_p(_t(url, {"type": "link", "attrs": {"href": url}}))]}
    assert adf_to_text(doc) == url
