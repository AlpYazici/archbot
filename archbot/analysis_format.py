"""The analysis format (`analysis-format.toml`): where the business and technical
analysis pages live and how they are laid out (headings, table columns, page
titles).
"""

from __future__ import annotations

import re

from pydantic import BaseModel, Field, model_validator


class BusinessFormat(BaseModel):
    """Business analysis page layout. Column lists are ordered by ROLE (the
    parser finds each column by its header name, wherever it sits)."""

    required_headings_full: list[str]
    required_headings_short: list[str]
    criteria_heading: str
    # id, scenario, given, when, then, evidence
    criteria_columns: list[str]
    criteria_id_pattern: str
    evidence_types: list[str]
    open_questions_heading: str
    # question, owner, status
    open_questions_columns: list[str]
    open_status_value: str
    decided_status_value: str
    # The single row's first cell when there are no questions.
    none_row_value: str

    @model_validator(mode="after")
    def _check(self) -> BusinessFormat:
        _require_len("business.criteria_columns", self.criteria_columns, 6)
        _require_len("business.open_questions_columns", self.open_questions_columns, 3)
        try:
            re.compile(self.criteria_id_pattern)
        except re.error as exc:
            raise ValueError(f"business.criteria_id_pattern: {exc}") from exc
        if not self.evidence_types:
            raise ValueError("business.evidence_types must not be empty")
        return self


class TechnicalFormat(BaseModel):
    required_headings_full: list[str]
    required_headings_short: list[str]
    test_map_heading: str
    # criterion id, test, kind, verification
    test_map_columns: list[str]
    subtasks_heading: str
    # title, criterion ids (comma/space separated), hours, PR slice
    subtasks_columns: list[str]
    subtask_max_hours: float

    @model_validator(mode="after")
    def _check(self) -> TechnicalFormat:
        _require_len("technical.test_map_columns", self.test_map_columns, 4)
        _require_len("technical.subtasks_columns", self.subtasks_columns, 4)
        return self


def _require_len(name: str, values: list[str], n: int) -> None:
    if len(values) != n or not all(v.strip() for v in values):
        raise ValueError(f"{name} needs exactly {n} non-empty column names")


class AnalysisFormat(BaseModel):
    """`analysis-format.toml`: where the analysis pages live and how they are
    laid out. Page titles are "<KEY> · <suffix>"."""

    space_key: str
    # Page under which "<KEY> · <summary>" work pages are created when the
    # issue has none yet (analysis agents). Empty = only update existing pages.
    root_page_id: str = ""
    # Issue types that get the full template; every other type the short one.
    full_template_issue_types: list[str] = Field(default_factory=lambda: ["Story", "Spike"])
    business_title_suffix: str
    technical_title_suffix: str
    business: BusinessFormat
    technical: TechnicalFormat

    def business_title(self, key: str) -> str:
        return f"{key} · {self.business_title_suffix}"

    def technical_title(self, key: str) -> str:
        return f"{key} · {self.technical_title_suffix}"
