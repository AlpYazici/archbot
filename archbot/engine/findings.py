"""Review findings as text: severity, the high and the blocking ones, the file a finding
names, the findings and criteria tables, and finding resolution at merge (the lines a
diff changed against a finding's location).
"""

from __future__ import annotations

import re
from collections.abc import Collection


def criteria_table(verdicts: dict[str, list[str]], overall: str | None) -> str:
    """Markdown table of the reviewer's per-criterion verdicts (PR body and
    the mandatory review's comment)."""
    icon = {"met": "✅", "not_met": "❌", "unclear": "❔"}
    rows = "\n".join(
        f"| {cid} | {icon.get(v, '')} {v} | {ev.replace('|', '/')} |"
        for cid, (v, ev) in verdicts.items()
    )
    return (
        f"## ⚖️ Acceptance criteria (review: **{overall}**)\n\n"
        "| Criterion | Verdict | Evidence |\n|---|---|---|\n" + rows
    )


def nonempty_lines(text: str | None) -> list[str]:
    """The non-empty lines of a text: the counted findings of a findings
    text, the counted lines of a plan."""
    return [ln for ln in (text or "").splitlines() if ln.strip()]


def _severity(line: str) -> str:
    """A finding line's severity field (its 2nd `|` column), lowercase."""
    parts = line.split("|")
    return parts[1].strip().lower() if len(parts) >= 2 else ""


def high_findings(findings: str) -> list[str]:
    """Finding lines whose severity field says high."""
    return [ln.strip() for ln in findings.splitlines() if _severity(ln) == "high"]


def blocking_findings(findings: str | None, closed: list[list[str]] = ()) -> list[str]:
    """Finding lines of medium or high severity (a `not_met` criterion's
    is high) that no explanation `closed` ([finding, reason]): each keeps
    the factory review of a person's PR from approving it."""
    shut = {f for f, _ in closed}
    return [ln.strip() for ln in (findings or "").splitlines()
            if _severity(ln) in ("medium", "high") and ln.strip() not in shut]


def finding_path(line: str) -> str | None:
    """The file (or criterion id) a finding line's location names."""
    parts = line.split("|")
    loc = _LOCATION_RE.match(parts[2].strip("` ")) if len(parts) >= 4 else None
    return loc.group(1) if loc else None


def findings_table(lines: list[str]) -> str:
    """The findings of the factory review of a person's PR as a markdown table."""
    return ("| lens | severity | location | finding |\n|---|---|---|---|\n"
            + "\n".join("| " + " | ".join(p.strip() for p in ln.split("|", 3)) + " |" for ln in lines))


# Finding resolution at merge: a finding is resolved when the merged head
# changed its file within this many lines of its line (the reviewed
# version's numbering) — any change to the file for one without a line.
_RESOLUTION_WINDOW = 3
_LOCATION_RE = re.compile(r"([^\s:`]+)(?::(\d+)(?:-(\d+))?)?")
_HUNK_RE = re.compile(r"@@ -(\d+)")


def _changed_lines(patch: str) -> set[int]:
    """The old side's line numbers a unified-diff patch touches: each
    removed line and each insertion point."""
    out: set[int] = set()
    old = 0
    for line in patch.split("\n"):
        if m := _HUNK_RE.match(line):
            old = int(m.group(1))
        elif line.startswith("-"):
            out.add(old)
            old += 1
        elif line.startswith("+"):
            out.add(old)
        elif line.startswith(" "):
            old += 1
    return out


def resolve_findings(
    findings: str | None, criteria: Collection[str], files: list[dict],
) -> list[dict]:
    """Each `lens | severity | file[:line[-end]] | …` finding (a criterion
    verdict names no file and is skipped) with whether `files` — a compare
    between the reviewed commit and the merged head — changed it: its file
    within `_RESOLUTION_WINDOW` lines of its line, or at all for a finding
    without a line or a file without a patch (binary, too large)."""
    patches = {f.get("previous_filename") or f.get("filename"): f.get("patch") for f in files}
    out: list[dict] = []
    for ln in nonempty_lines(findings):
        parts = [p.strip() for p in ln.split("|")]
        loc = _LOCATION_RE.match(parts[2].strip("` ")) if len(parts) >= 4 else None
        if not loc or loc.group(1) in criteria:
            continue
        path, line = loc.group(1), int(loc.group(2)) if loc.group(2) else None
        end = int(loc.group(3) or line) if line else None
        if path not in patches:
            resolved = False
        elif line is None or not patches[path]:
            resolved = True
        else:
            resolved = any(line - _RESOLUTION_WINDOW <= n <= end + _RESOLUTION_WINDOW
                           for n in _changed_lines(patches[path]))
        out.append({"lens": parts[0].lower(), "severity": parts[1].lower(), "path": path,
                    "line": line, "resolved": resolved})
    return out
