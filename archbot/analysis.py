"""Business / technical analysis pages -> structured data, and their checks.

The page layout (section headings, table headers, id pattern, evidence types)
is instance data from the profile's `analysis-format.toml`
(`analysis_format.AnalysisFormat`). Tables are located by their section heading and
their columns by header NAME (case- and whitespace-insensitive), never by
position alone. Validation is code: the returned problem lists decide whether
a page is usable; nothing here asks an agent.
"""

from __future__ import annotations

import re
from collections.abc import Collection

from pydantic import BaseModel

from .analysis_format import AnalysisFormat
from .confluence_storage import Section, storage_to_sections


class Criterion(BaseModel):
    id: str
    scenario: str
    given: str
    when: str
    then: str
    evidence: str


class OpenQuestion(BaseModel):
    text: str
    owner: str
    status: str


class BusinessAnalysis(BaseModel):
    criteria: list[Criterion]
    open_questions: list[OpenQuestion]
    has_open_questions: bool
    headings: list[str]
    # The prose above the criteria table (the user story), "" when none.
    user_story: str = ""


class TestRef(BaseModel):
    test: str
    kind: str
    verification: str


class SubtaskProposal(BaseModel):
    title: str
    criteria: list[str]
    hours: float | None  # None when the cell is not a number
    slice: str


class TechnicalAnalysis(BaseModel):
    test_map: dict[str, list[TestRef]]
    subtasks: list[SubtaskProposal]
    headings: list[str]


def _norm(text: str) -> str:
    return " ".join(text.split()).casefold()


def _ids(cell: str, pattern: str) -> list[str]:
    """The criterion ids a table cell names ("AC-1, AC-2 (login)" → both);
    a cell naming none by the format's pattern: its words, each reported
    as an unknown id."""
    return ([m.group(0) for m in re.finditer(pattern, cell)]
            or [i for i in re.split(r"[,;\s]+", cell) if i])


def _table_rows(sections: list[Section], heading: str, columns: list[str]) -> list[list[str]]:
    """Rows of the first table under `heading` whose header row holds every
    one of `columns`, each row reordered to `columns` order ("" when short)."""
    wanted = [_norm(c) for c in columns]
    for section in sections:
        if _norm(section.heading) != _norm(heading):
            continue
        for table in section.tables:
            header = [_norm(c) for c in table[0]]
            if not all(w in header for w in wanted):
                continue
            idx = [header.index(w) for w in wanted]
            return [[row[i] if i < len(row) else "" for i in idx] for row in table[1:]]
    return []


def _intro(sections: list[Section], heading: str) -> str:
    """The prose of the section under `heading` before its first table."""
    for section in sections:
        if _norm(section.heading) == _norm(heading):
            lines: list[str] = []
            for ln in section.text.splitlines():
                if ln.strip().startswith("|"):
                    break
                if ln.strip():
                    lines.append(ln.strip())
            return " ".join(lines)
    return ""


def _headings(sections: list[Section]) -> list[str]:
    return [s.heading for s in sections if s.heading]


def parse_business(storage: str, fmt: AnalysisFormat) -> BusinessAnalysis:
    b = fmt.business
    sections = storage_to_sections(storage)
    criteria = [
        Criterion(id=r[0], scenario=r[1], given=r[2], when=r[3], then=r[4], evidence=r[5])
        for r in _table_rows(sections, b.criteria_heading, b.criteria_columns)
        if any(r)
    ]
    questions = [
        OpenQuestion(text=r[0], owner=r[1], status=r[2])
        for r in _table_rows(sections, b.open_questions_heading, b.open_questions_columns)
        if any(r) and _norm(r[0]) != _norm(b.none_row_value)
    ]
    return BusinessAnalysis(
        criteria=criteria,
        open_questions=questions,
        has_open_questions=bool(still_open(questions, fmt)),
        headings=_headings(sections),
        user_story=_intro(sections, b.criteria_heading),
    )


def still_open(questions: list[OpenQuestion], fmt: AnalysisFormat) -> list[OpenQuestion]:
    """The questions whose status is the format's open value (they block the
    work); the decided ones are left out."""
    return [q for q in questions if _norm(q.status) == _norm(fmt.business.open_status_value)]


def parse_technical(storage: str, fmt: AnalysisFormat) -> TechnicalAnalysis:
    t = fmt.technical
    sections = storage_to_sections(storage)
    test_map: dict[str, list[TestRef]] = {}
    for r in _table_rows(sections, t.test_map_heading, t.test_map_columns):
        for cid in _ids(r[0], fmt.business.criteria_id_pattern):
            test_map.setdefault(cid, []).append(TestRef(test=r[1], kind=r[2], verification=r[3]))
    subtasks = []
    for r in _table_rows(sections, t.subtasks_heading, t.subtasks_columns):
        if not any(r):
            continue
        try:
            hours: float | None = float(r[2].replace(",", "."))
        except ValueError:
            hours = None
        subtasks.append(SubtaskProposal(title=r[0], criteria=_ids(r[1], fmt.business.criteria_id_pattern),
                                        hours=hours, slice=r[3]))
    return TechnicalAnalysis(test_map=test_map, subtasks=subtasks, headings=_headings(sections))


def _missing_headings(headings: list[str], required: list[str]) -> list[str]:
    present = {_norm(h) for h in headings}
    return [f"missing section: {h}" for h in required if _norm(h) not in present]


def validate_business(ba: BusinessAnalysis, fmt: AnalysisFormat, short: bool) -> list[str]:
    """Problems that make the business analysis unusable; [] = valid."""
    b = fmt.business
    problems = _missing_headings(
        ba.headings, b.required_headings_short if short else b.required_headings_full
    )
    if not ba.criteria:
        problems.append(f"no acceptance criteria under '{b.criteria_heading}' "
                        f"(table columns: {', '.join(b.criteria_columns)})")
    id_re = re.compile(b.criteria_id_pattern)
    evidence = {_norm(e) for e in b.evidence_types}
    seen: set[str] = set()
    for n, c in enumerate(ba.criteria, 1):
        label = c.id or f"row {n}"
        values = (c.id, c.scenario, c.given, c.when, c.then, c.evidence)
        for column, value in zip(b.criteria_columns, values):
            if not value:
                problems.append(f"{label}: empty '{column}'")
        if c.id and not id_re.fullmatch(c.id):
            problems.append(f"{label}: id does not match {b.criteria_id_pattern}")
        elif c.id in seen:
            problems.append(f"{label}: duplicate id")
        elif (nums := re.findall(r"\d+", c.id)) and int(nums[-1]) != n:
            problems.append(f"{label}: ids must be sequential (expected number {n})")
        seen.add(c.id)
        if c.evidence and _norm(c.evidence) not in evidence:
            problems.append(f"{label}: evidence '{c.evidence}' is not one of "
                            f"{', '.join(b.evidence_types)}")
    allowed = {_norm(b.open_status_value), _norm(b.decided_status_value)}
    for q in ba.open_questions:
        if not q.text:
            problems.append(f"open question with empty '{b.open_questions_columns[0]}'")
        if _norm(q.status) not in allowed:
            problems.append(f"open question '{q.text}': status '{q.status}' is not "
                            f"{b.open_status_value} or {b.decided_status_value}")
    return problems


def validate_technical(
    ta: TechnicalAnalysis, ba: BusinessAnalysis, fmt: AnalysisFormat, short: bool,
    others: Collection[str] = (),
) -> list[str]:
    """Problems that make the technical analysis unusable against its business
    analysis; [] = valid. `others`: the ids of the business analysis's
    criteria a sibling sub-task delivers — tests for them are no problem."""
    t = fmt.technical
    problems = _missing_headings(
        ta.headings, t.required_headings_short if short else t.required_headings_full
    )
    known = [c.id for c in ba.criteria]
    for cid in known:
        if cid not in ta.test_map:
            problems.append(f"{cid}: no test in '{t.test_map_heading}'")
    for cid in ta.test_map:
        if cid not in known and cid not in others:
            problems.append(f"{cid}: in the test map but not in the business analysis")
    for s in ta.subtasks:
        label = s.title or "untitled sub-task"
        if not any(cid in known for cid in s.criteria):
            problems.append(f"sub-task '{label}': no known acceptance criterion")
        if s.hours is None:
            problems.append(f"sub-task '{label}': estimate is not a number")
        elif s.hours > t.subtask_max_hours:
            problems.append(f"sub-task '{label}': {s.hours:g} h exceeds "
                            f"{t.subtask_max_hours:g} h")
    return problems


def own_criteria(ba: BusinessAnalysis, text: str, fmt: AnalysisFormat) -> BusinessAnalysis:
    """The part of a parent's business analysis one sub-task delivers: the
    criteria whose ids `text` (the sub-task's title and description) names,
    e.g. when the sub-tasks are created with the criterion ids in their text. A text
    naming none of them gets every criterion."""
    named = set(re.findall(fmt.business.criteria_id_pattern, text))
    own = [c for c in ba.criteria if c.id in named]
    return ba.model_copy(update={"criteria": own}) if own else ba


def criteria_block(ba: BusinessAnalysis) -> str:
    """The acceptance criteria as a compact markdown table for prompts."""
    def cell(v: str) -> str:
        return v.replace("|", "\\|")

    lines = ["| ID | Scenario | Given | When | Then | Evidence |", "|---|---|---|---|---|---|"]
    for c in ba.criteria:
        values = (c.id, c.scenario, c.given, c.when, c.then, c.evidence)
        lines.append("| " + " | ".join(cell(v) for v in values) + " |")
    return "\n".join(lines)
