"""The text of a file shared in Slack (slack_socket.py): plain text-like files,
Word `.docx` (zipfile + the document XML) and PDF (`pypdf`). Anything else —
images, archives — has no text; the caller keeps its metadata only. The file
is handled in memory and never written to disk."""

from __future__ import annotations

import io
import re
import zipfile
from pathlib import PurePath

from pypdf import PdfReader

MAX_BYTES = 10 * 1024 * 1024        # a larger file is not downloaded
MAX_CHARS = 200_000                 # stored text per file
_XML_MAX = 50 * 1024 * 1024         # unzipped document.xml, at most (zip bombs)

_TEXT_EXT = {
    ".txt", ".md", ".markdown", ".rst", ".csv", ".tsv", ".json", ".yaml", ".yml", ".toml",
    ".xml", ".html", ".htm", ".log", ".ini", ".cfg", ".conf", ".sql", ".sh", ".py", ".js",
    ".jsx", ".ts", ".tsx", ".java", ".kt", ".go", ".rs", ".rb", ".php", ".c", ".h", ".cpp",
    ".cs", ".swift", ".dart", ".css", ".scss", ".diff", ".patch"}
_TEXT_MIME = {"application/json", "application/xml", "application/x-yaml", "application/yaml",
              "application/toml", "application/sql", "application/x-sh"}
_DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def kind(name: str | None, mimetype: str | None) -> str | None:
    """'text', 'docx', 'pdf' — or None: no text to read."""
    ext, mime = PurePath(name or "").suffix.lower(), (mimetype or "").lower()
    if ext == ".docx" or mime == _DOCX_MIME:
        return "docx"
    if ext == ".pdf" or mime == "application/pdf":
        return "pdf"
    if ext in _TEXT_EXT or mime.startswith("text/") or mime in _TEXT_MIME:
        return "text"
    return None


def _docx(data: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        xml = z.open("word/document.xml").read(_XML_MAX).decode("utf-8", "replace")
    xml = re.sub(r"</w:p>|<w:br\s*/>", "\n", xml)
    xml = re.sub(r"</w:tc>|<w:tab\s*/>", "\t", xml)
    text = re.sub(r"<[^>]+>", "", xml)
    for ent, ch in (("&lt;", "<"), ("&gt;", ">"), ("&quot;", '"'), ("&apos;", "'"), ("&amp;", "&")):
        text = text.replace(ent, ch)
    return text


def _pdf(data: bytes) -> str:
    out, size = [], 0
    for page in PdfReader(io.BytesIO(data)).pages:
        out.append(page.extract_text() or "")
        size += len(out[-1])
        if size > MAX_CHARS:
            break
    return "\n\n".join(out)


def extract(name: str | None, mimetype: str | None, data: bytes) -> str:
    """The file's text, stripped and cut at `MAX_CHARS`; ValueError when the
    type has no text (or the content is binary), other errors from a broken
    file."""
    k = kind(name, mimetype)
    if k is None:
        raise ValueError("no text in this file type")
    if k == "text":
        if b"\0" in data[:4096]:
            raise ValueError("binary content")
        text = data.decode("utf-8", "replace")
    else:
        text = _docx(data) if k == "docx" else _pdf(data)
    return text.strip()[:MAX_CHARS]
