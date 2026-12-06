"""The findings answer of an analyst run (the scanner, the weekly insight,
the night overseer, the Slack channel notes): what the agent is asked to
write and how code reads it.

The agent answers with a <findings> block holding a JSON array; each item
names its `kind`, `severity` (low / medium / high), `title`, `why`, the
`issues` and `repos` it is about and a Jira-ready `draft` (`DRAFT_CONTRACT`:
title and markdown description). `parse_findings` reads that array — or,
when the tags are missing, the answer's last fenced JSON array — and cleans
every item in code: unknown issue keys and repos dropped, kind and severity
normalised, texts bounded, a malformed draft left out (`clean_draft`).
`evidence` is what a suggestion stores of a finding.
"""

from __future__ import annotations

import json
import re

_FINDINGS_RE = re.compile(r"<findings>\s*(.*?)\s*</findings>", re.DOTALL | re.IGNORECASE)
_FENCE_RE = re.compile(r"```(?:json)?\s*(\[.*?\])\s*```", re.DOTALL | re.IGNORECASE)
SEVERITIES = ("low", "medium", "high")

# Every suggestion carries a Jira-ready draft the one-click "Create issue" files.
DRAFT_CONTRACT = (
    ' "draft": {"title": "issue summary, at most 120 characters", "description": '
    '"markdown: the problem and its context; what to do; acceptance criteria as a short '
    'list; evidence as readable lines (issue keys, file paths, links), never raw JSON"}')


def clean_draft(raw) -> dict | None:
    """A Jira draft `{"title", "description"}` cleaned in code, or None when
    it is malformed (not an object, or no title / description)."""
    if not isinstance(raw, dict):
        return None
    title, desc = raw.get("title"), raw.get("description")
    if not isinstance(title, str) or not isinstance(desc, str) or not title.strip() or not desc.strip():
        return None
    return {"title": title.strip()[:120], "description": desc.strip()[:8000]}


def parse_findings(text: str, known_issues: set[str] | None = None,
                   known_repos: set[str] | None = None) -> list[dict]:
    """Findings from an agent's <findings> JSON, cleaned in code: unknown
    issue keys / repos dropped, severity and kind normalised, items without a
    title or (for the scanner) without any known issue discarded."""
    m = _FINDINGS_RE.search(text or "")
    # The block's array (fenced or not), else the answer's last fenced
    # array: models often skip the tags and answer with a ```json fence.
    body = m.group(1) if m else None
    fenced = _FENCE_RE.findall(body if body is not None else text or "")
    raw = fenced[-1] if fenced else body
    if raw is None:
        return []
    try:
        items = json.loads(raw)
    except json.JSONDecodeError:
        return []
    out = []
    for it in items if isinstance(items, list) else []:
        if not isinstance(it, dict) or not str(it.get("title", "")).strip():
            continue
        issues = [k for k in it.get("issues") or [] if isinstance(k, str)
                  and (known_issues is None or k in known_issues)]
        repos = [r for r in it.get("repos") or [] if isinstance(r, str)
                 and (known_repos is None or r in known_repos)]
        if known_issues is not None and not issues:
            continue
        sev = str(it.get("severity", "medium")).lower()
        out.append({
            "kind": re.sub(r"[^a-z_]", "", str(it.get("kind", "risk")).lower())[:30] or "risk",
            "severity": sev if sev in SEVERITIES else "medium",
            "title": str(it["title"]).strip()[:200],
            "why": str(it.get("why", "")).strip()[:1500],
            "issues": sorted(set(issues)), "repos": sorted(set(repos)),
            "draft": clean_draft(it.get("draft")),
        })
    return out


def evidence(f: dict) -> dict:
    """A finding's evidence: its issues, repos and (when it has one) its Jira draft."""
    return {"issues": f["issues"], "repos": f["repos"], **({"draft": f["draft"]} if f["draft"] else {})}
