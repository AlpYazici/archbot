"""File helpers of the folders the bot renders for its agents to read (the
knowledge folder, the Assistant's private folder): a safe file name and an
atomic write.
"""

from __future__ import annotations

import os
import re
from pathlib import Path


def safe_name(name: str) -> str:
    """`name` as one path segment: anything but letters, digits, `.`, `_`
    and `-` becomes `-`, no leading or trailing dot or dash."""
    return re.sub(r"[^A-Za-z0-9._-]", "-", name).strip(".-") or "_"


def write_if_changed(path: Path, text: str) -> int:
    """Write `text` unless the file holds it already; atomically (a temp file
    renamed over it, so a reader never sees half a file). 1 when written."""
    if path.is_file() and path.read_text() == text:
        return 0
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(text)
    os.replace(tmp, path)
    return 1
