"""The agents' answer contracts: the tagged blocks a run answers with (reply, blocked,
plan, questions, the reviewer's verdict / findings / criteria / security score, a second
check's verdict, the plan critic's gaps, the screenshotter's captions) and the pure
functions that parse them. Code decides from what these return, never from what an agent
claims.
"""

from __future__ import annotations

import re

from ..system_prompts import PLAN_GAPS_MAX

# The steering continuation asks for a short user-facing answer inside these
# literal tags; it is posted as a Jira comment and stripped from the result.
_REPLY_RE = re.compile(r"<reply>\s*(.*?)\s*</reply>\s*", re.DOTALL | re.IGNORECASE)


def split_reply(text: str) -> tuple[str | None, str]:
    """Extract the `<reply>...</reply>` block from a steering run's output.
    Returns (reply or None, text with the block removed). Missing tag is fine —
    the whole text is then the phase result."""
    m = _REPLY_RE.search(text)
    if not m:
        return None, text
    return m.group(1).strip(), (text[: m.start()] + text[m.end():]).strip()


# A write run's explicit exit (prompts._blocked_contract): the task, its
# criteria or its tests contradict each other, so the change is not forced.
_BLOCKED_RE = re.compile(r"<blocked>\s*(.*?)\s*</blocked>", re.DOTALL | re.IGNORECASE)


def blocked_reason(text: str | None) -> str | None:
    """The reason of a write run's `<blocked>` answer, or None — no block, an
    unclosed or an empty one leave the run's result as it is."""
    m = _BLOCKED_RE.search(text or "")
    return (m.group(1).strip() or None) if m else None


# A re-plan run (gate feedback) emits the updated plan inside these literal
# tags; their absence means the comment was only a question — nothing changes.
_PLAN_RE = re.compile(r"<plan>\s*(.*?)\s*</plan>", re.DOTALL | re.IGNORECASE)


def split_plan(text: str) -> tuple[str | None, str]:
    """Extract the `<plan>...</plan>` block from a re-plan run's output.
    Returns (plan or None, remaining text)."""
    m = _PLAN_RE.search(text)
    if not m:
        return None, text
    return m.group(1).strip(), (text[: m.start()] + text[m.end():]).strip()


# The planner's questions for a human (system_prompts._QUESTIONS_CONTRACT), one per
# line. A block runs to its closing tag or — left unclosed — to the end of
# the output, so a truncated block still holds the plan at the gate.
_QUESTIONS_RE = re.compile(r"<questions>(.*?)(?:</questions>|\Z)", re.DOTALL | re.IGNORECASE)
LIST_MARK_RE = re.compile(r"^(?:[-*•]|\d+[.)])(?:\s+|$)")


def split_questions(text: str) -> tuple[list[str], str]:
    """Extract the `<questions>` block(s) of a plan / re-plan run's output.
    Returns (questions, the text without the blocks). Blank lines and list
    markers are dropped; no block, or an empty one, means no questions."""
    questions = [
        q for m in _QUESTIONS_RE.finditer(text) for line in m.group(1).splitlines()
        if (q := LIST_MARK_RE.sub("", line.strip()).strip())
    ]
    return questions, _QUESTIONS_RE.sub("", text).strip()


# Reviewer output contract (system_prompts.system_review_diff): a strict verdict tag; when
# FIX, one `lens | severity | file:line | statement` line per finding; when
# the work package has acceptance criteria, one `id | verdict | evidence`
# line per criterion; and the security score (`security_score`).
_VERDICT_RE = re.compile(r"<verdict>\s*(OK|FIX)\s*</verdict>", re.IGNORECASE)
# A block whose closing tag the reviewer forgot ends at the next block or
# at the end of the answer.
_BLOCK_END = r"\s*(?:</{tag}>|(?=<(?:verdict|findings|criteria|security)>)|\Z)"
_FINDINGS_RE = re.compile(r"<findings>\s*(.*?)" + _BLOCK_END.format(tag="findings"), re.DOTALL | re.IGNORECASE)
_CRITERIA_RE = re.compile(r"<criteria>\s*(.*?)" + _BLOCK_END.format(tag="criteria"), re.DOTALL | re.IGNORECASE)
_CRITERION_VERDICTS = ("met", "not_met", "unclear")


def _parse_criteria(text: str, ids: list[str]) -> tuple[dict[str, list[str]], str]:
    """Per-criterion verdicts from the reviewer's `<criteria>` block. Only
    known ids and the three verdict words count; a criterion left out is
    `unclear`. Overall: pass (all met) / fail (any not_met) / incomplete."""
    m = _CRITERIA_RE.search(text)
    found: dict[str, list[str]] = {}
    for line in (m.group(1) if m else "").splitlines():
        parts = [p.strip() for p in line.split("|", 2)]
        if len(parts) == 3 and parts[0] in ids and parts[1].lower() in _CRITERION_VERDICTS:
            found[parts[0]] = [parts[1].lower(), parts[2]]
    out = {cid: found.get(cid, ["unclear", "no verdict given"]) for cid in ids}
    verdicts = {v for v, _ in out.values()}
    overall = "pass" if verdicts == {"met"} else ("fail" if "not_met" in verdicts else "incomplete")
    return out, overall


def parse_review(
    text: str, ids: list[str],
) -> tuple[str | None, str | None, dict[str, list[str]], str | None]:
    """Parse the reviewer's output contract in code. Returns (verdict,
    findings, per-criterion verdicts, overall criteria verdict). A criterion
    judged `not_met` is a finding (correctness, high) whatever the verdict
    tag says. Otherwise a missing/malformed verdict — or a FIX without a
    findings block — yields verdict None: the caller records it as not
    reviewed, like a failed or empty run; the reviewer is never
    retry-looped. Without `ids` there is no
    criteria verdict (empty, None)."""
    text = text or ""
    criteria, overall = _parse_criteria(text, ids) if ids else ({}, None)
    m = _VERDICT_RE.search(text)
    verdict = m.group(1).upper() if m else None
    f = _FINDINGS_RE.search(text) if verdict == "FIX" else None
    lines = [f.group(1).strip()] if f and f.group(1).strip() else []
    if verdict == "FIX" and not lines:
        verdict = None
    lines += not_met_lines(criteria)
    if lines:
        return "FIX", "\n".join(lines), criteria, overall
    return verdict, None, criteria, overall


# The reviewer's security score (system_prompts.system_review_diff): `N | reason`.
_SECURITY_RE = re.compile(r"<security>\s*(.*?)\s*</security>", re.DOTALL | re.IGNORECASE)
_SCORE_RE = re.compile(r"(\d{1,2})\s*(?:\|\s*(.*))?", re.DOTALL)


def security_score(text: str | None) -> tuple[int | None, str]:
    """The reviewer's security score (1-10) and its one-line reason from its
    one `<security>` block; (None, "") when there is none, more than one, or
    the score is no integer from 1 to 10 — the caller fails closed."""
    blocks = _SECURITY_RE.findall(text or "")
    m = _SCORE_RE.fullmatch(blocks[0]) if len(blocks) == 1 else None
    if not m or not 1 <= int(m.group(1)) <= 10:
        return None, ""
    return int(m.group(1)), " ".join((m.group(2) or "").split())[:300]


def not_met_lines(criteria: dict[str, list[str]]) -> list[str]:
    """The finding line of each criterion judged `not_met` — a code-decided
    fact from the `<criteria>` block, never put to the refute pass."""
    return [f"correctness | high | {cid} | acceptance criterion not met: {ev}"
            for cid, (v, ev) in criteria.items() if v == "not_met"]


# A second check's contract (system_prompts.SYSTEM_REFUTE, system_prompts.system_explanation):
# one verdict word and a reason.
_CHECK_RE = re.compile(r"<verdict>\s*([a-z_]+)\s*</verdict>", re.IGNORECASE)
_REASON_RE = re.compile(r"<reason>\s*(.*?)\s*</reason>", re.DOTALL | re.IGNORECASE)


def check_verdict(text: str | None, words: tuple[str, str]) -> tuple[str, str] | None:
    """(verdict, reason) of a second check's answer: exactly one of `words`
    among its verdicts and a non-empty reason; None for no verdict, both,
    no reason or a failed run (the finding stays as it is)."""
    text = text or ""
    verdicts = {v.lower() for v in _CHECK_RE.findall(text)} & set(words)
    reason = _REASON_RE.search(text)
    reason = reason.group(1).strip() if reason else ""
    return (verdicts.pop(), reason) if len(verdicts) == 1 and reason else None


def refuted_reason(text: str | None) -> str | None:
    """The reason of a refute check that refuted its finding, or None
    (`check_verdict`: confirmed, or no valid answer, keeps the finding)."""
    verdict = check_verdict(text, ("confirmed", "refuted"))
    return verdict[1] if verdict and verdict[0] == "refuted" else None


# The plan critic's contract (system_prompts.SYSTEM_PLAN_CRITIC).
_GAPS_RE = re.compile(r"<gaps>(.*?)</gaps>", re.DOTALL | re.IGNORECASE)


def plan_gaps(text: str | None) -> list[str]:
    """The gaps a plan critic raised: the `- ` lines of its <gaps> block, at
    most PLAN_GAPS_MAX. An `ok` verdict, no block or a failed run: none."""
    block = _GAPS_RE.search(text or "")
    lines = [ln.strip()[1:].strip() for ln in (block.group(1) if block else "").splitlines()
             if ln.strip().startswith(("-", "*"))]
    return [ln for ln in lines if ln][:PLAN_GAPS_MAX]


# The screenshotter's contract (system_prompts.system_screenshots): its answer's
# `file | caption` lines.
_SHOTS_RE = re.compile(r"<screenshots>(.*?)</screenshots>", re.DOTALL | re.IGNORECASE)


def screenshot_captions(text: str | None) -> dict[str, str]:
    """The captions of the screenshotter's last <screenshots> block by file
    name: its `file | caption` lines (a list marker, backticks around the
    name allowed), each caption on one line, at most 200 characters."""
    blocks = _SHOTS_RE.findall(text or "")
    out: dict[str, str] = {}
    for line in (blocks[-1] if blocks else "").splitlines():
        name, sep, caption = line.strip().lstrip("-* ").partition("|")
        name, caption = name.strip().strip("`"), " ".join(caption.split())[:200]
        if sep and name and caption:
            out.setdefault(name, caption)
    return out
