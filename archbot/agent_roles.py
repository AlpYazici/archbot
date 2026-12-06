"""The agent roles (`agents.toml`): the role names of a project and of the
installation, what each role is (`ROLE_FACTS`), its default turn bound, and
`AgentProfile`, the model / effort / harness entries / limits a file sets for
one role.
"""

from __future__ import annotations

import tomllib
from typing import Literal, NamedTuple

from pydantic import BaseModel, ConfigDict, Field, ValidationError

# A project's agent roles (its agents.toml) and the installation's own (the
# instance's agents.toml).
PROJECT_ROLES = ("planner", "technical_analyst", "tester", "implementer", "reviewer",
                 "screenshotter", "scanner", "deep_analyst", "insight", "mapper")
INSTANCE_ROLES = ("assistant", "slack")
ROLES = PROJECT_ROLES + INSTANCE_ROLES

# A role's `--max-turns` per run unless its `[agents.<role>]` sets `max_turns`:
# room for a real task, a stop for a run that goes round in circles. The
# implementer's fix turns (40) and a job's ask runs (20) keep their own,
# tighter bound under it.
DEFAULT_MAX_TURNS = {
    "planner": 80, "technical_analyst": 100, "tester": 100, "implementer": 200, "reviewer": 30,
    "screenshotter": 60, "scanner": 60, "deep_analyst": 80, "insight": 40, "mapper": 40,
    "assistant": 40, "slack": 30,
}


class RoleFacts(NamedTuple):
    """What a role is, read off the runner and the engine (shown as is by
    `GET /api/factory/agents`). `memory`: new (opens the job's build
    session) | build (continues it) | fresh (a new session every run) |
    thread (one session per question thread); `access`: read (read-only
    tools) | write (edits code in the sandbox container); `sees`: guidance,
    rules, skills, repo_docs, work_package, knowledge, related_repos,
    factory (the Assistant's jobs / conversations / Slack folder), repo_pool
    (every repository clone); `in_repo`: works in a checkout of the
    repository, so the harness rules / skills are placed there."""

    summary: str
    memory: str
    access: str
    sees: tuple[str, ...]
    in_repo: bool


_JOB_SEES = ("guidance", "rules", "skills", "repo_docs", "work_package", "knowledge")
ROLE_FACTS: dict[str, RoleFacts] = {
    "planner": RoleFacts(
        "Reads the task and the code and writes the plan a person approves; also answers "
        "questions about the job.", "new", "read", _JOB_SEES, True),
    "technical_analyst": RoleFacts(
        "Writes the technical analysis of a task from its business analysis and the code of "
        "the repositories involved.", "new", "read",
        ("guidance", "rules", "skills", "repo_docs", "knowledge", "related_repos"), True),
    "tester": RoleFacts(
        "Writes the tests for the acceptance criteria before the implementer starts, from the "
        "criteria, the plan's interfaces and the code (high-risk work by default); part of its "
        "tests is held back from the implementer and run only by the checks.", "fresh", "write",
        _JOB_SEES, True),
    "implementer": RoleFacts(
        "Changes the code as the approved plan says, fixes what the checks and the review "
        "find, and applies feedback on the pull request.", "build", "write", _JOB_SEES, True),
    "reviewer": RoleFacts(
        "Reviews the finished change with fresh eyes: the acceptance criteria, fit with the "
        "repository, and security.", "fresh", "read", _JOB_SEES, True),
    "screenshotter": RoleFacts(
        "Takes the screenshots of a UI change: renders the changed screens with mock data in a "
        "scratch copy of the change (never the change itself); they go to the tracker issue.",
        "fresh", "write", _JOB_SEES, True),
    "scanner": RoleFacts(
        "Reads the open tasks every night for conflicts, duplicates and cross-repository "
        "risks.", "fresh", "read",
        ("guidance", "knowledge"), False),
    "deep_analyst": RoleFacts(
        "Investigates one flagged finding in depth, in the tasks and the code involved, and "
        "writes a report with recommendations.", "fresh", "read",
        ("guidance", "knowledge", "related_repos"), False),
    "insight": RoleFacts(
        "Looks for patterns in the factory's metrics and history every week, and each night "
        "drafts rules from what went wrong.", "fresh", "read", ("guidance", "knowledge"), False),
    "slack": RoleFacts(
        "Answers people who write to the bot in Slack and writes each channel's nightly "
        "notes.", "fresh", "read", ("guidance", "knowledge"), False),
    "mapper": RoleFacts(
        "Writes a one-page map of each repository from its code alone, again whenever the "
        "code moves on.", "fresh", "read", ("guidance", "related_repos"), False),
    "assistant": RoleFacts(
        "Answers people's questions about the work, the code and the documents, from the "
        "dashboard, the CLI and Slack; it may propose an action, which a person confirms.",
        "thread", "read", ("guidance", "knowledge", "factory", "repo_pool"), False),
}


class AgentProfile(BaseModel):
    """One agent role (`[agents.<role>]` in the harness's agents.toml): its
    model, an optional stronger model it may escalate to, a fixed effort, and
    the harness it sees. `skills` / `rules` name entries under skills/ and
    rules/; None = all of them."""

    model_config = ConfigDict(extra="forbid")

    model: str | None = None            # alias (haiku / sonnet / opus) or a full model id
    escalate_model: str | None = None   # used once when the engine escalates (see engine)
    effort: str | None = None           # None = the engine's choice for the phase
    skills: list[str] | None = None
    rules: list[str] | None = None
    # The knowledge folder in the agent's context: "index" = INDEX.md itself in
    # the system prompt, "pointer" = one line naming the folder, "off" = not
    # mounted, not mentioned.
    knowledge: Literal["index", "pointer", "off"] = "pointer"
    # Per-run limits: at most `max_turns` agentic turns (None = the role's
    # DEFAULT_MAX_TURNS) and `max_tokens` tokens (input + output + cache
    # creation, counted on the stream; past it the run stops as stuck; 0 = off).
    max_turns: int | None = Field(None, ge=1)
    max_tokens: int = Field(0, ge=0)

    def turns(self, role: str) -> int:
        """The role's `--max-turns`."""
        return self.max_turns or DEFAULT_MAX_TURNS[role]

    def sees(self, kind: str, name: str) -> bool:
        """Whether the role gets the harness entry `name` (a file or directory
        under harness/<kind>, kind = skills | rules)."""
        names = getattr(self, kind)
        return names is None or name.removesuffix(".md") in names or name in names


def parse_agents(text: str, roles: tuple[str, ...]) -> dict[str, AgentProfile]:
    """An `agents.toml` holding `roles` (PROJECT_ROLES in a project's,
    INSTANCE_ROLES in the instance's): only `[agents.<role>]` tables, those
    roles, known fields. Raises ValueError naming the problem — a role of the
    other file set named with its home."""
    data = tomllib.loads(text)
    extra = sorted(set(data) - {"agents"})
    if extra:
        raise ValueError(f"unknown top-level keys {extra}; only [agents.<role>] tables")
    tables = data.get("agents", {})
    unknown = sorted(set(tables) - set(ROLES))
    if unknown:
        raise ValueError(f"unknown agent roles: {unknown}; known: {', '.join(roles)}")
    misplaced = sorted(set(tables) - set(roles))
    if misplaced:
        role = misplaced[0]
        raise ValueError(f"[agents.{role}] belongs in the instance's agents.toml"
                         if role in INSTANCE_ROLES else
                         f"[agents.{role}] is a project role: it belongs in a project's agents.toml")
    agents = {}
    for role, values in tables.items():
        if not isinstance(values, dict):
            # A validation error of the file like the others here: callers catch ValueError.
            raise ValueError(f"agents.{role} must be a table")  # noqa: TRY004
        try:
            agents[role] = AgentProfile(**values)
        except ValidationError as exc:
            raise ValueError(f"[agents.{role}] " + "; ".join(
                f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors())) from exc
    return agents
