"""ADF (Atlassian Document Format) conversion.

Jira Cloud comment and description bodies are ADF JSON, not markdown strings.
This module is the only place that crosses that boundary:

  - `markdown_to_adf`: the bot's own comments use a constrained markdown
    subset (paragraph, heading, bullet and numbered lists — nested by
    indentation —, code block, link, bold, inline code, and a collapsible
    `:::expand <title>` … `:::` block); this builds that subset
    into an ADF doc. A comment addressed to someone marks the spot with the
    `MENTION` placeholder; who is mentioned there is always the caller's
    `mention` argument, never the text.
  - `adf_to_text`: flattens an ADF doc (issue/comment bodies read back from
    Jira, written by humans or other tools) to plain text for prompts and
    mention/approval matching. Mentions render as "@<accountId>"; media
    (images) render as "[image:<attachment id>]" placeholders; an expand as
    its title, then its text; lists keep their numbers and nesting; a link
    keeps its address, a smart link is its address, an emoji its character.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

from .models import Person

# Where a comment's mention goes (see `markdown_to_adf`).
MENTION = "{mention}"

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
# A list item: its indent, then a bullet (`-` / `*`) or a number (`1.` / `1)`).
_LIST_RE = re.compile(r"^(\s*)(?:[-*]|(\d{1,9})[.)])\s+(.*)$")
_FENCE_RE = re.compile(r"^```(\S*)\s*$")
# A collapsible block: `:::expand <title>` and `:::`, each on its own line.
_EXPAND_RE = re.compile(r"^:::expand\s+(\S.*?)\s*$")
_EXPAND_END = ":::"
_INLINE_RE = re.compile(
    r"`(?P<code>[^`]+)`|\*\*(?P<bold>.+?)\*\*|\[(?P<ltext>[^\]]+)\]\((?P<lurl>\S+?)\)"
    r"|(?P<mention>" + re.escape(MENTION) + ")"
)


def _mention_node(person: Person) -> dict[str, Any]:
    """An ADF mention: Jira renders the current display name from the
    accountId; `text` is only the fallback."""
    attrs: dict[str, Any] = {"id": person.account_id}
    if person.name:
        attrs["text"] = f"@{person.name}"
    return {"type": "mention", "attrs": attrs}


def _inline_nodes(text: str, mention: Person | None = None) -> list[dict[str, Any]]:
    """Split one line into ADF text nodes, applying `code`/`strong`/`link`
    marks for `code` and **bold** spans and [text](url) links, and turning the `MENTION`
    placeholder into a mention of `mention` (plain text without one). Plain
    text in between (and the whole line, if no mark matches) becomes
    unmarked text nodes."""
    nodes: list[dict[str, Any]] = []
    pos = 0
    for m in _INLINE_RE.finditer(text):
        if m.start() > pos:
            nodes.append({"type": "text", "text": text[pos : m.start()]})
        if m.group("mention") is not None:
            nodes.append(_mention_node(mention) if mention else {"type": "text", "text": MENTION})
        elif m.group("code") is not None:
            nodes.append({"type": "text", "text": m.group("code"), "marks": [{"type": "code"}]})
        elif m.group("bold") is not None:
            nodes.append({"type": "text", "text": m.group("bold"), "marks": [{"type": "strong"}]})
        else:
            nodes.append(
                {
                    "type": "text",
                    "text": m.group("ltext"),
                    "marks": [{"type": "link", "attrs": {"href": m.group("lurl")}}],
                }
            )
        pos = m.end()
    if pos < len(text):
        nodes.append({"type": "text", "text": text[pos:]})
    if not nodes:
        nodes.append({"type": "text", "text": text})
    return nodes


def markdown_to_adf(markdown: str, mention: Person | None = None) -> dict[str, Any]:
    """Convert the bot's constrained markdown subset to an ADF document; the
    `MENTION` placeholder (outside code blocks) mentions `mention`."""
    return {"type": "doc", "version": 1, "content": _blocks(markdown.splitlines(), mention)}


def _expand_end(lines: list[str], i: int) -> int:
    """The index of the `:::` closing the expand block whose content starts
    at `i` (one inside a code block does not close it); unclosed: the end."""
    fenced = False
    while i < len(lines):
        if _FENCE_RE.match(lines[i]):
            fenced = not fenced
        elif not fenced and lines[i].strip() == _EXPAND_END:
            return i
        i += 1
    return i


def _blocks(lines: list[str], mention: Person | None, expand: bool = True) -> list[dict[str, Any]]:
    """The ADF block nodes of `lines`. A top-level `:::expand <title>` …
    `:::` becomes an expand node of the blocks inside it (`expand` False:
    inside one, where ADF allows no plain expand, the lines stay text)."""
    content: list[dict[str, Any]] = []
    paragraph: list[str] = []
    bullets: list[tuple[int, int | None, str]] = []   # the list lines: indent, number, text

    def flush_paragraph() -> None:
        if paragraph:
            content.append({"type": "paragraph", "content": _inline_nodes(" ".join(paragraph), mention)})
            paragraph.clear()

    def flush_bullets() -> None:
        if bullets:
            content.extend(_lists(bullets, mention))
            bullets.clear()

    i = 0
    while i < len(lines):
        line = lines[i]
        block = _EXPAND_RE.match(line) if expand else None
        if block:
            flush_paragraph()
            flush_bullets()
            end = _expand_end(lines, i + 1)
            content.append({"type": "expand", "attrs": {"title": block.group(1)},
                            "content": _blocks(lines[i + 1 : end], mention, expand=False)})
            i = end + 1  # skip the closing `:::`
            continue
        fence = _FENCE_RE.match(line)
        if fence:
            flush_paragraph()
            flush_bullets()
            lang = fence.group(1) or None
            code_lines: list[str] = []
            i += 1
            while i < len(lines) and not _FENCE_RE.match(lines[i]):
                code_lines.append(lines[i])
                i += 1
            node: dict[str, Any] = {
                "type": "codeBlock",
                "content": [{"type": "text", "text": "\n".join(code_lines)}],
            }
            if lang:
                node["attrs"] = {"language": lang}
            content.append(node)
            i += 1  # skip the closing fence
            continue
        heading = _HEADING_RE.match(line)
        if heading:
            flush_paragraph()
            flush_bullets()
            content.append(
                {
                    "type": "heading",
                    "attrs": {"level": len(heading.group(1))},
                    "content": _inline_nodes(heading.group(2), mention),
                }
            )
            i += 1
            continue
        item = _LIST_RE.match(line)
        if item:
            flush_paragraph()
            number = int(item.group(2)) if item.group(2) else None
            bullets.append((len(item.group(1).expandtabs(4)), number, item.group(3)))
            i += 1
            continue
        if not line.strip():
            flush_paragraph()
            flush_bullets()
            i += 1
            continue
        flush_bullets()
        paragraph.append(line)
        i += 1
    flush_paragraph()
    flush_bullets()
    if not content:
        content.append({"type": "paragraph", "content": [{"type": "text", "text": ""}]})
    return content


def _lists(items: list[tuple[int, int | None, str]], mention: Person | None) -> list[dict[str, Any]]:
    """The ADF lists of consecutive list lines (indent, number or None for a
    bullet, text): a deeper-indented line nests in the item before it, and a
    change between bullets and numbers starts a new list."""
    nodes: list[dict[str, Any]] = []
    i = 0
    while i < len(items):
        ordered = items[i][1] is not None
        node: dict[str, Any] = {"type": "orderedList" if ordered else "bulletList", "content": []}
        if ordered and items[i][1] != 1:
            node["attrs"] = {"order": items[i][1]}
        while i < len(items) and (items[i][1] is not None) == ordered:
            indent, _, text = items[i]
            end = i + 1
            while end < len(items) and items[end][0] > indent:
                end += 1
            node["content"].append({"type": "listItem", "content": [
                {"type": "paragraph", "content": _inline_nodes(text, mention)},
                *_lists(items[i + 1 : end], mention)]})
            i = end
        nodes.append(node)
    return nodes


def mention_text(markdown: str, mention: Person | None) -> str:
    """The bot's markdown with the `MENTION` placeholder as plain "@name"
    text — for copies that never reach Jira (the Slack mirror, the offline
    recorder)."""
    if mention is None:
        return markdown
    return markdown.replace(MENTION, f"@{mention.name or mention.account_id}")


def _media_text(node: dict[str, Any]) -> str:
    if node.get("type") == "mediaSingle":
        return "".join(_media_text(c) for c in node.get("content", []))
    return f"[image:{node.get('attrs', {}).get('id', '')}]"


def _inline_text(node: dict[str, Any]) -> str:
    t, attrs = node.get("type"), node.get("attrs") or {}
    if t == "text":
        text = node.get("text", "")
        marks = {m.get("type"): m.get("attrs") or {} for m in node.get("marks") or []}
        if "code" in marks:
            text = f"`{text}`"
        href = marks.get("link", {}).get("href")
        return f"{text} ({href})" if href and href != node.get("text") else text
    if t == "mention":
        return f"@{attrs.get('id', '')}"
    if t == "hardBreak":
        return "\n"
    if t in ("media", "mediaSingle"):
        return _media_text(node)
    if t in ("inlineCard", "blockCard", "embedCard"):
        return attrs.get("url", "")
    if t == "emoji":
        return attrs.get("text") or attrs.get("shortName", "")
    if t == "status":
        return f"[{attrs.get('text', '')}]"
    if t == "date":
        try:
            return datetime.fromtimestamp(int(attrs["timestamp"]) / 1000, UTC).date().isoformat()
        except (KeyError, ValueError, TypeError):
            return ""
    return "".join(_inline_text(c) for c in node.get("content", []))


def adf_to_text(adf: dict[str, Any] | None) -> str:
    """Flatten an ADF document to plain text: mentions become "@<accountId>",
    media/mediaSingle nodes become "[image:<attachment id>]" placeholders,
    everything else keeps its visible text. Used both for prompts (the agent
    reads plain text) and for approval/mention matching on text the bot did
    not write itself."""
    if not adf:
        return ""
    lines: list[str] = []
    for node in adf.get("content", []):
        _walk_block(node, lines)
    return "\n".join(lines)


def _walk_block(node: dict[str, Any], lines: list[str]) -> None:
    t = node.get("type")
    if t in ("paragraph", "heading"):
        lines.append("".join(_inline_text(c) for c in node.get("content", [])))
    elif t == "codeBlock":
        lines.append("".join(c.get("text", "") for c in node.get("content", [])))
    elif t in ("bulletList", "orderedList"):
        _walk_list(node, lines, "")
    elif t in ("blockCard", "embedCard"):
        lines.append(_inline_text(node))
    elif t in ("media", "mediaSingle"):
        lines.append(_media_text(node))
    elif t in ("expand", "nestedExpand"):
        lines.append(node.get("attrs", {}).get("title", ""))
        for child in node.get("content", []):
            _walk_block(child, lines)
    else:
        for child in node.get("content", []):
            _walk_block(child, lines)


def _walk_list(node: dict[str, Any], lines: list[str], indent: str) -> None:
    """One line per item — "- " or its number, nested lists indented under
    it; the item's other blocks (a code block) as their own lines."""
    number = (node.get("attrs") or {}).get("order") or 1
    for item in node.get("content", []):
        texts: list[str] = []
        rest: list[dict[str, Any]] = []
        for child in item.get("content", []):
            if child.get("type") in ("paragraph", "heading") and not rest:
                texts.append("".join(_inline_text(c) for c in child.get("content", [])))
            else:
                rest.append(child)
        marker = f"{number}." if node.get("type") == "orderedList" else "-"
        lines.append(f"{indent}{marker} {' '.join(texts)}")
        number += 1
        for child in rest:
            if child.get("type") in ("bulletList", "orderedList"):
                _walk_list(child, lines, indent + "  ")
            else:
                _walk_block(child, lines)
