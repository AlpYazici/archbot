"""Confluence storage-format conversion (stdlib only).

Confluence page bodies are "storage format": XHTML plus `ac:`/`ri:` macro
elements. This module is the only place that crosses that boundary:

  - `storage_to_sections`: splits a page on h1..h3 into sections with their
    plain text and their tables (cell TEXT only). Macros named in
    `_SKIPPED_MACROS` (the page-properties metadata table, "how to fill"
    guidance) are dropped entirely; a status macro renders as its title.
    `keep_expand=True` (the knowledge copy) keeps an expand macro's body
    under its title as a `#### title` line instead.
  - `storage_to_text`: the whole page as plain text for prompts.
  - `markdown_to_storage`: the bot's constrained markdown subset (headings,
    paragraphs, bullet/numbered lists, pipe tables, bold, inline code, links)
    to storage format, for pages the orchestrator publishes.
"""

from __future__ import annotations

import html
import re
from html.parser import HTMLParser
from typing import NamedTuple

_SKIPPED_MACROS = {"details", "expand"}
_HEADINGS = {"h1": 1, "h2": 2, "h3": 3}
# Elements that end a line of text (outside tables) / a chunk of cell text.
_BLOCKS = {"p", "div", "li", "br", "h4", "h5", "h6", "pre", "blockquote", "ul", "ol"}


class Section(NamedTuple):
    heading: str  # "" for content before the first heading
    level: int  # 1..3; 0 for content before the first heading
    text: str  # plain text; tables rendered inline as pipe rows
    tables: list[list[list[str]]]  # table -> row -> cell text


def _clean(text: str) -> str:
    return " ".join(text.replace("\xa0", " ").split())


class _StorageParser(HTMLParser):
    def __init__(self, keep_expand: bool = False) -> None:
        super().__init__(convert_charrefs=True)
        self._skipped = _SKIPPED_MACROS - {"expand"} if keep_expand else _SKIPPED_MACROS
        self._expand_title: list[str] = []
        self.sections: list[Section] = []
        self._heading, self._level = "", 0
        self._lines: list[str] = []  # finished text lines of the current section
        self._line: list[str] = []  # the line being built
        self._bullet = False  # an <li> opened: prefix its first text with "- "
        self._tables: list[list[list[str]]] = []
        self._in_heading: list[str] | None = None
        self._macros: list[str] = []  # names of the open ac:structured-macro elements
        self._skip = 0  # depth inside skipped macros
        self._param: str | None = None  # open ac:parameter name
        self._table_depth = 0
        self._rows: list[list[str]] = []
        self._cell: list[str] | None = None

    # ---- sinks ----

    def _emit(self, text: str) -> None:
        if self._cell is not None:
            self._cell.append(text)
        elif self._in_heading is not None:
            self._in_heading.append(text)
        else:
            if self._bullet and text.strip():
                self._line.append("- ")
                self._bullet = False
            self._line.append(text)

    def _break(self) -> None:
        if self._cell is not None:
            self._cell.append(" ")
            return
        line = _clean("".join(self._line))
        if line:
            self._lines.append(line)
        self._line = []

    def _close_section(self) -> None:
        self._break()
        if self._heading or self._lines or self._tables:
            self.sections.append(
                Section(self._heading, self._level, "\n".join(self._lines), self._tables)
            )
        self._lines, self._tables = [], []

    # ---- HTMLParser callbacks ----

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "ac:structured-macro":
            name = (dict(attrs).get("ac:name") or "").lower()
            self._macros.append(name)
            if self._skip or name in self._skipped:
                self._skip += 1
            return
        if self._skip:
            return
        if tag == "ac:parameter":
            self._param = (dict(attrs).get("ac:name") or "").lower()
        elif tag in _HEADINGS and self._table_depth == 0:
            self._close_section()
            self._in_heading, self._level = [], _HEADINGS[tag]
        elif tag == "table":
            self._table_depth += 1
            if self._table_depth == 1:
                self._break()
                self._rows = []
        elif self._table_depth == 1 and tag == "tr":
            self._rows.append([])
        elif self._table_depth == 1 and tag in ("th", "td"):
            self._cell = []
        elif tag in _BLOCKS:
            self._break()
            if tag == "li" and self._cell is None:
                self._bullet = True

    def handle_endtag(self, tag: str) -> None:
        if tag == "ac:structured-macro":
            if self._macros:
                self._macros.pop()
            if self._skip:
                self._skip -= 1
            return
        if self._skip:
            return
        if tag == "ac:parameter":
            if self._macros and self._macros[-1] == "expand" and self._param == "title":
                title = _clean("".join(self._expand_title))
                self._expand_title = []
                self._break()
                if title:
                    self._emit(f"#### {title}")
                    self._break()
            self._param = None
        elif tag in _HEADINGS and self._in_heading is not None:
            self._heading = _clean("".join(self._in_heading))
            self._in_heading = None
        elif tag == "table" and self._table_depth:
            self._table_depth -= 1
            if self._table_depth == 0:
                rows = [r for r in self._rows if any(r)]
                if rows:
                    self._tables.append(rows)
                    self._lines.extend("| " + " | ".join(r) + " |" for r in rows)
        elif self._table_depth == 1 and tag in ("th", "td") and self._cell is not None:
            if self._rows:
                self._rows[-1].append(_clean("".join(self._cell)))
            self._cell = None
        elif tag in _BLOCKS:
            self._break()

    def handle_data(self, data: str) -> None:
        if self._skip:
            return
        if self._param is not None:
            # Macro parameters are configuration, not content — except a
            # status lozenge, whose title IS the visible text.
            if self._macros and self._macros[-1] == "status" and self._param == "title":
                self._emit(data)
            elif self._macros and self._macros[-1] == "expand" and self._param == "title":
                self._expand_title.append(data)
            return
        self._emit(data)

    def unknown_decl(self, data: str) -> None:
        # Code macro bodies arrive as CDATA.
        if not self._skip and data.startswith("CDATA["):
            self._emit(data[len("CDATA["):])

    def close(self) -> None:
        super().close()
        self._close_section()


def storage_to_sections(storage: str, keep_expand: bool = False) -> list[Section]:
    """Split a storage-format page on h1..h3 headings."""
    parser = _StorageParser(keep_expand)
    parser.feed(storage or "")
    parser.close()
    return parser.sections


def storage_to_text(storage: str, keep_expand: bool = False) -> str:
    """Plain text of a storage-format page (markdown-style headings, tables as
    pipe rows) for prompts."""
    parts = []
    for s in storage_to_sections(storage, keep_expand):
        block = f"{'#' * s.level} {s.heading}\n{s.text}" if s.heading else s.text
        parts.append(block.strip())
    return "\n\n".join(p for p in parts if p)


# ---------------- markdown -> storage ----------------

_MD_HEADING = re.compile(r"^(#{1,3})\s+(.*)$")
_MD_BULLET = re.compile(r"^\s*[-*]\s+(.*)$")
_MD_NUMBERED = re.compile(r"^\s*\d+[.)]\s+(.*)$")
_MD_TABLE_SEP = re.compile(r"^\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?$")
_MD_INLINE = re.compile(
    r"`(?P<code>[^`]+)`|\*\*(?P<bold>.+?)\*\*|\[(?P<ltext>[^\]]+)\]\((?P<lurl>[^)\s]+)\)"
)


def _inline(text: str) -> str:
    out: list[str] = []
    pos = 0
    for m in _MD_INLINE.finditer(text):
        out.append(html.escape(text[pos:m.start()]))
        if m.group("code") is not None:
            out.append(f"<code>{html.escape(m.group('code'))}</code>")
        elif m.group("bold") is not None:
            out.append(f"<strong>{html.escape(m.group('bold'))}</strong>")
        elif m.group("lurl").startswith(("https://", "http://", "mailto:")):
            out.append(f'<a href="{html.escape(m.group("lurl"))}">'
                       f"{html.escape(m.group('ltext'))}</a>")
        else:
            out.append(html.escape(m.group(0)))
        pos = m.end()
    out.append(html.escape(text[pos:]))
    return "".join(out)


def _cells(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def markdown_to_storage(markdown: str) -> str:
    """Convert the constrained markdown subset to storage format. Checklist
    items (`[ ]` / `[x]`) stay plain text."""
    out: list[str] = []
    paragraph: list[str] = []
    list_tag: str | None = None
    items: list[str] = []
    table: list[list[str]] = []

    def flush() -> None:
        nonlocal list_tag
        if paragraph:
            out.append(f"<p>{_inline(' '.join(paragraph))}</p>")
            paragraph.clear()
        if list_tag:
            out.append(f"<{list_tag}>" + "".join(f"<li>{_inline(i)}</li>" for i in items)
                       + f"</{list_tag}>")
            items.clear()
            list_tag = None
        if table:
            rows = []
            for n, row in enumerate(table):
                tag = "th" if n == 0 else "td"
                rows.append("<tr>" + "".join(f"<{tag}><p>{_inline(c)}</p></{tag}>" for c in row)
                            + "</tr>")
            out.append("<table><tbody>" + "".join(rows) + "</tbody></table>")
            table.clear()

    for raw in markdown.splitlines():
        line = raw.strip()
        if not line:
            flush()
        elif line.startswith("|"):
            if not table:
                flush()
            if not _MD_TABLE_SEP.match(line):
                table.append(_cells(line))
        elif m := _MD_HEADING.match(line):
            flush()
            level = len(m.group(1))
            out.append(f"<h{level}>{_inline(m.group(2))}</h{level}>")
        elif (m := _MD_BULLET.match(raw)) or (m := _MD_NUMBERED.match(raw)):
            tag = "ul" if _MD_BULLET.match(raw) else "ol"
            if list_tag != tag:
                flush()
                list_tag = tag
            items.append(m.group(1))
        else:
            if list_tag or table:
                flush()
            paragraph.append(line)
    flush()
    return "\n".join(out)
