"""The installation's configuration (`instance.toml`): display name, timezone,
`[origins]`, `[slack]` recording and masking, `[schedule]`, global `[limits]`,
`[accounts]` and `[replay]`; `parse_instance` reads the file's text.

What the whole installation shares is the reserved file set `instance`
(`ARCHBOT_INSTANCE_DIR` seeds it, else `archbot/default_instance/`), its three
files flat in the directory:

    <instance>/
      instance.toml           what this module models (InstanceConfig)
      guidance.md             the guidance of the installation's own roles
      agents.toml             those roles: [agents.assistant], [agents.slack]
                              (agent_roles.parse_agents)

`archbot/default_instance/` is the neutral file set the package ships with.
"""

from __future__ import annotations

import re
import tomllib
from datetime import tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .policy import Accounts, GlobalLimits
from .redact import BUILTIN, PrivacyRules

DEFAULT_INSTANCE_DIR = Path(__file__).parent / "default_instance"


class InstanceSlack(BaseModel):
    """The instance's `[slack]`: what the bot records (slack_socket.py) — the
    channels it never joins, records or summarises, the history it reads the
    first time in a channel, the text of shared files —, where the daily
    digest goes, and the masking of Slack texts (`mask`, `patterns`)."""

    model_config = ConfigDict(extra="forbid")

    ignore_channels: list[str] = Field(default_factory=list)   # names or ids
    backfill_days: int = Field(30, ge=0)  # history read the first time in a channel; 0 = none
    files: bool = True                    # read the text of shared files (slack_files.py)
    digest_channel: str = ""              # the daily digest's channel id; empty = no digest
    # Whether the Assistant answers a mention in a public channel (its tools
    # read Jira, its records private channels); false = private channels and
    # direct messages only, a public mention gets a one-line pointer.
    assistant_in_public: bool = True
    # Masked in every Slack text that reaches a model or a rendered file —
    # independent of a project's `[privacy]` (the issue texts). Same built-ins
    # (secret, email, phone, iban; all of them by default) and named
    # `patterns`; empty = nothing masked.
    mask: list[str] = Field(default_factory=lambda: list(BUILTIN))
    patterns: dict[str, str] = Field(default_factory=dict)

    def rules(self) -> list[tuple[str, re.Pattern[str]]]:
        return PrivacyRules(mask=self.mask, patterns=self.patterns).compiled()

    @model_validator(mode="after")
    def _check(self) -> InstanceSlack:
        self.rules()                      # an unknown class fails the load
        return self


class OriginsProfile(BaseModel):
    """The instance's `[origins]`: how a PR's origin is told apart (metrics
    are split agent / human / tool). The bot's own branch prefix
    (settings.branch_prefix) is always `agent`; these mark other AI tools
    (e.g. an editor agent)."""

    model_config = ConfigDict(extra="forbid")

    tool_branch_prefixes: list[str] = Field(default_factory=list)
    tool_authors: list[str] = Field(default_factory=list)

    def origin(self, head_ref: str | None, author: str | None, bot_prefix: str) -> str:
        ref = head_ref or ""
        if bot_prefix and ref.startswith(bot_prefix):
            return "agent"
        if any(ref.startswith(p) for p in self.tool_branch_prefixes):
            return "tool"
        if author and author.lower() in {a.lower() for a in self.tool_authors}:
            return "tool"
        return "human" if ref else "unknown"


# The nightly steps that run agents, by their `[schedule] agents` name
# ("repo-maps": the knowledge sync's repo maps).
AGENT_STEPS = ("draft-rules", "scan", "slack-notes", "oversee", "insights", "critical-review", "repo-maps")


class ScheduleConfig(BaseModel):
    """The instance's `[schedule]` (`archbot scheduler`): the nightly routine
    at `nightly_at` (HH:MM UTC; the command's `--at` overrides it) and, every
    `refresh_hours` between two nightly runs, a re-copy of the Confluence
    spaces (no repo maps); 0 = nightly only. `reminders_at` (HH:MM UTC):
    the reminder of approved, unmerged PRs runs daily at this time instead
    of in the nightly sweep; empty = in the sweep. `agents`: which of the
    AGENT_STEPS the routine runs — true every one, false none (the routine
    keeps its steps that run no agent), or a list of their names."""

    model_config = ConfigDict(extra="forbid")

    nightly_at: str = Field("00:15", pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    refresh_hours: int = Field(default=0, ge=0)
    reminders_at: str = Field("", pattern=r"^(([01]\d|2[0-3]):[0-5]\d)?$")
    agents: bool | list[str] = True

    @model_validator(mode="after")
    def _known_steps(self) -> ScheduleConfig:
        if isinstance(self.agents, list) and (unknown := set(self.agents) - set(AGENT_STEPS)):
            raise ValueError(f"schedule.agents: unknown step(s) {sorted(unknown)}; "
                             f"known: {', '.join(AGENT_STEPS)}")
        return self

    def runs(self, step: str) -> bool:
        """Whether the routine runs the agent step `step`."""
        return self.agents is True or (isinstance(self.agents, list) and step in self.agents)


class ReplayConfig(BaseModel):
    """The instance's `[replay]` (replay.py): the regression replay a learned
    rule must pass before it becomes a harness revision. The night observer
    keeps the newest `per_class` replayable failures of every failure class,
    at most `max_jobs` in all; applying a rule replays the newest
    `class_sample` of its class and `other_sample` others against the
    candidate revision. Every replayed job is a full agent run (plan,
    implement, fix turns, review); replays run only on an apply."""

    model_config = ConfigDict(extra="forbid")

    per_class: int = Field(10, ge=0)
    max_jobs: int = Field(50, ge=0)
    class_sample: int = Field(5, ge=0)
    other_sample: int = Field(3, ge=0)


class InstanceConfig(BaseModel):
    """`instance.toml`: what the whole installation shares, every project alike."""

    model_config = ConfigDict(extra="forbid")

    # The product's display name: the dashboard, the review / digest /
    # insight / worklog texts.
    name: str = Field("archbot", min_length=1)
    # IANA timezone of the calendar the daily / weekly work caps, the account
    # resets and the Slack notes count in.
    timezone: str = "UTC"
    origins: OriginsProfile = Field(default_factory=OriginsProfile)
    slack: InstanceSlack = Field(default_factory=InstanceSlack)
    schedule: ScheduleConfig = Field(default_factory=ScheduleConfig)
    limits: GlobalLimits = Field(default_factory=GlobalLimits)
    accounts: Accounts = Field(default_factory=Accounts)
    replay: ReplayConfig = Field(default_factory=ReplayConfig)

    @property
    def tz(self) -> tzinfo:
        return ZoneInfo(self.timezone)

    @model_validator(mode="after")
    def _check(self) -> InstanceConfig:
        try:
            ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"unknown timezone {self.timezone!r}") from exc
        return self


def parse_instance(text: str) -> InstanceConfig:
    """The instance's configuration from `instance.toml`'s text (empty = the
    defaults). Raises ValueError on a malformed file or an unknown key."""
    return InstanceConfig(**tomllib.loads(text))
