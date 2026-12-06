"""Plain-text display helpers of the CLI's client commands (client.py) and the
Assistant's live status (assistant.py). Standard library only: the client
commands import it.
"""

from __future__ import annotations

from datetime import UTC, datetime


def cut(text: str | None, n: int) -> str:
    """`text` on one line (whitespace collapsed), at most `n` characters: a
    longer one ends in an ellipsis."""
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[: n - 1] + "…"


def pct(window: dict) -> str:
    """An account window's utilization (0..1) as a percentage, "-" when unknown."""
    u = window.get("utilization")
    return "-" if u is None else f"{round(u * 100)}%"


def ago(iso: str | None) -> str:
    """How long ago an ISO timestamp was, in its largest whole unit: "3d ago",
    "5h ago", "2m ago" or "just now"; "-" for none."""
    if not iso:
        return "-"
    t = datetime.fromisoformat(iso)
    secs = (datetime.now(UTC) - (t if t.tzinfo else t.replace(tzinfo=UTC))).total_seconds()
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if secs >= size:
            return f"{int(secs // size)}{unit} ago"
    return "just now"


def elapsed(since: datetime, now: datetime) -> str:
    """The time from `since` to `now` in hours ("5 h"), from 48 hours on in
    days ("3 d")."""
    hours = (now - since).total_seconds() / 3600
    return f"{hours:.0f} h" if hours < 48 else f"{hours / 24:.0f} d"
