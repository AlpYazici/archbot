"""The account pool — several credentials of the installation's agent
runtime (runtimes.py, `settings.runtime`), one at a time; the pool holds
the active runtime's credentials only.

Credentials come from the environment. On the claude runtime an account is
a subscription OAuth token (`claude setup-token`, kind `oauth`) or an
Anthropic API key (kind `api-key`): account `a1` is `CLAUDE_CODE_OAUTH_TOKEN`
or `ANTHROPIC_API_KEY`, `a2` / `a3` the same names with `_2` / `_3`; a label
with both set uses its OAuth token. On the openai runtime it is an API key
(kind `openai`): `OPENAI_API_KEY`, `_2`, `_3`. Only labels with a credential
exist (none set = a single credential-less `a1`, the host login). A run gets
exactly its account's credential, under the variable the runtime's
executable reads for its kind (`Runtime.credentials`). Each agent run uses
the first account, in label order, that is not cooling down and not over an
`instance.toml [accounts]` switch point; the label is recorded on the run
(`runs.account`).

Reactive switch: a run that failed because its account hit the usage / rate
limit puts the account to rest — until the reset time the CLI message gives,
else for `cooldown_minutes` — and the runner repeats the run once on the next
account (agent_execution). Cool-downs are persisted (setting
`account:<label>:cooling`, on another runtime than claude
`account:<runtime>:<label>:cooling`: a runtime switch inherits nothing).
With no account left, `blocked()` is the
engine's brake: new work queues, an in-flight run fails with
`all_unavailable`.

Proactive switch (the claude runtime; archbot-agent reports no
utilization): every `claude` run reports the subscription's real
utilization (`rate_limit_event`: 5-hour and 7-day window, 0..1, with reset
times, and a status). The pool keeps each account's latest snapshot (setting
`account:<label>:limits`) and skips an account while its 5-hour / 7-day
utilization is at or over the `instance.toml [accounts]` `switch_at_5h` /
`switch_at_7d` fraction (until that window resets), or its status is
`rejected`. A window whose reset has passed
counts as 0; an account never observed is available. Selection stays on the
first available label until it crosses.
Credentials never appear in events, logs or the API — labels and kinds only.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta, tzinfo
from zoneinfo import ZoneInfo

from . import runtimes
from .event_bus import bus
from .instance import InstanceConfig
from .models import utcnow
from .policy import Accounts

log = logging.getLogger(__name__)

# The CLI's usage / rate-limit wording (result text or stderr): "Claude AI
# usage limit reached|<epoch>", "You've hit your limit · resets 3pm", "5-hour
# limit reached ∙ resets 2pm", "Weekly limit reached", API 429 /
# rate_limit_error, "exceeded your quota". Plain overload (529) is NOT here:
# another account would be overloaded just the same.
_LIMIT = re.compile(
    r"usage limit (?:reached|exceeded)"
    r"|hit your (?:\w+[- ])?limit"
    r"|(?:5-hour|weekly|session|opus|sonnet) limit reached"
    r"|rate[ _]limit"
    r"|\b429\b"
    r"|quota (?:exceeded|reached)|exceeded[^.\n]{0,40}quota",
    re.IGNORECASE,
)
# Real limit messages are one short line; a long failure text is the agent's
# own prose (it may well talk about rate limits) and never a reason to switch.
_MAX_LIMIT_TEXT = 400
_EPOCH = re.compile(r"\|\s*(\d{10})\b")
_RESETS = re.compile(
    r"resets?\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)(?:\s*\(([A-Za-z_]+/[A-Za-z_]+|UTC)\))?",
    re.IGNORECASE,
)
_MAX_COOLING = timedelta(days=8)
# A rejected account that names no reset time is looked at again after this long.
_RECHECK = timedelta(minutes=5)


def credential(label: str, runtime: runtimes.Runtime) -> tuple[str, str] | None:
    """(kind, secret) of the label's credential on `runtime` (callers pass
    the installation's, `settings.runtime`) — the first of its kinds that is
    set (claude: "oauth" before "api-key") — or None when none is."""
    for kind in runtime.credentials:
        if secret := os.environ.get(runtime.label_vars(kind)[label]):
            return kind, secret
    return None


def kind(label: str, runtime: runtimes.Runtime) -> str | None:
    """The label's credential kind (claude: oauth | api-key; openai:
    openai); None without one."""
    cred = credential(label, runtime)
    return cred[0] if cred else None


def configured(runtime: runtimes.Runtime) -> list[str]:
    """Labels with a credential, in order; none set = ["a1"]."""
    return [label for label in runtimes.LABELS if credential(label, runtime)] or ["a1"]


def all_unavailable(runtime: runtimes.Runtime) -> str:
    """The account brake's reason (a queued job's, a refused run's error)."""
    return f"all {runtime.title} accounts are at their limit"


def is_limit_error(*texts: str | None) -> bool:
    """Whether a failed run's result text / error is the account's usage or
    rate limit. The caller only asks about runs that already failed."""
    return any(t and len(t) <= _MAX_LIMIT_TEXT and _LIMIT.search(t) for t in texts)


def reset_time(text: str, now: datetime, tz: tzinfo) -> datetime | None:
    """When the limit resets according to the CLI message — an epoch after
    `|`, or "resets 3pm (Zone)" (next such local time, the instance zone when
    none is named) — or None; implausible values (past, over 8 days) too."""
    at = None
    if m := _EPOCH.search(text):
        at = datetime.fromtimestamp(int(m[1]), tz=now.tzinfo)
    elif m := _RESETS.search(text):
        zone = ZoneInfo(m[4]) if m[4] else tz
        hour = int(m[1]) % 12 + (12 if m[3].lower() == "pm" else 0)
        local = now.astimezone(zone).replace(hour=hour, minute=int(m[2] or 0), second=0, microsecond=0)
        at = (local if local > now else local + timedelta(days=1)).astimezone(now.tzinfo)
    return at if at and now < at <= now + _MAX_COOLING else None


def _num(v) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _epoch_iso(v) -> str | None:
    n = _num(v)
    try:
        return datetime.fromtimestamp(n, tz=UTC).isoformat() if n is not None else None
    except (OverflowError, OSError, ValueError):
        return None


def _when(iso: str | None) -> datetime | None:
    return datetime.fromisoformat(iso) if iso else None


def parse_rate_limit(info) -> dict:
    """The fields of the CLI's `rate_limit_event.rate_limit_info` we use —
    `status` (+ `status_resets`), and per window `h5` / `d7` utilization (0..1)
    with `h5_reset` / `d7_reset` (ISO) — only those present and well-typed;
    anything else (or a non-dict) is ignored, never an error."""
    if not isinstance(info, dict):
        return {}
    out: dict = {}
    if isinstance(info.get("status"), str):
        out["status"], out["status_resets"] = info["status"], _epoch_iso(info.get("resetsAt"))
    windows = info.get("unifiedWindows")
    for name, key in (("five_hour", "h5"), ("seven_day", "d7")):
        w = windows.get(name) if isinstance(windows, dict) else None
        if isinstance(w, dict) and (u := _num(w.get("utilization"))) is not None:
            out[key], out[key + "_reset"] = min(max(u, 0.0), 1.0), _epoch_iso(w.get("resetsAt"))
    return out


def _window(row: dict, key: str, now: datetime) -> tuple[float | None, datetime | None]:
    """A window's (utilization, reset) from a snapshot row; one whose reset has
    passed counts as 0."""
    util, reset = row.get(key), _when(row.get(key + "_reset"))
    if util is not None and reset and reset <= now:
        return 0.0, None
    return util, reset


class AccountPool:
    def __init__(self, instance: Callable[[], InstanceConfig], runtime: runtimes.Runtime,
                 store=None, events=None) -> None:
        """`instance` returns the installation's configuration (its
        `[accounts]` and timezone, read on every use: an edit applies without
        a restart); `runtime` is the installation's (`settings.runtime`):
        the pool holds its credentials only. `store` (JobStore) persists the
        cool-downs and utilization snapshots, `events` (EventStore) receives
        the account events; without them the pool is in-memory."""
        self._instance, self.runtime, self.store, self.events = instance, runtime, store, events
        self.labels = configured(runtime)
        self._cooling: dict[str, tuple[datetime, str | None]] | None = None
        self._cooling_lock = asyncio.Lock()
        self._seen: dict[str, dict] | None = None
        self._last: str | None = None
        # Called with every account event (the engine's Slack alert).
        self.on_event: Callable[[str, dict], Awaitable[None]] | None = None
        # Set on every state change: the engine's window timer wakes on it.
        self.changed = asyncio.Event()

    @property
    def rules(self) -> Accounts:
        return self._instance().accounts

    @property
    def tz(self) -> tzinfo:
        return self._instance().tz

    @property
    def _prefix(self) -> str:
        """The persisted state's key prefix: the runtime's own, so a switch
        never inherits the other runtime's cool-downs and utilization; the
        claude runtime's keys carry no runtime name (`account:<label>:…`)."""
        own = "" if self.runtime.name == runtimes.CLAUDE.name else f"{self.runtime.name}:"
        return f"account:{own}"

    async def _stored(self, kind: str) -> dict:
        """{label: value} of the persisted `<prefix><label>:<kind>` settings."""
        rows = await self.store.list_settings(self._prefix) if self.store else {}
        out = {}
        for name, value in rows.items():
            label, _, rest = name.removeprefix(self._prefix).partition(":")
            if rest == kind and label in runtimes.LABELS:
                out[label] = value
        return out

    async def _rest(self, now: datetime) -> dict[str, tuple[datetime, str | None]]:
        if self._cooling is None:
            self._cooling = {label: (datetime.fromisoformat(v["until"]), v["reason"])
                             for label, v in (await self._stored("cooling")).items()}
        return {k: v for k, v in self._cooling.items() if v[0] > now}

    async def _snapshots(self) -> dict[str, dict]:
        if self._seen is None:
            self._seen = await self._stored("limits")
        return self._seen

    def _over(self, row: dict, now: datetime) -> tuple[datetime, str, str] | None:
        """(until, reason, window) while the snapshot keeps the account out:
        rejected, or a window at / over its switch point; else None."""
        if row.get("status") == "rejected":
            until = _when(row.get("status_resets")) or _when(row["observed_at"]) + _RECHECK
            if until > now:
                return until, "subscription limit reached", "rejected"
        for key, name, cap in (("h5", "5-hour", self.rules.switch_at_5h), ("d7", "7-day", self.rules.switch_at_7d)):
            util, reset = _window(row, key, now)
            if cap and util is not None and util >= cap:
                return reset or now + _RECHECK, f"{name} utilization {util:.0%} reached the {cap:.0%} switch point", name
        return None

    async def observe(self, label: str, info) -> None:
        """Record the utilization a run's `rate_limit_info` reported for
        `label` (the latest wins; fields it lacks keep their last value)."""
        new = parse_rate_limit(info)
        if not new:
            return
        now = utcnow()
        seen = await self._snapshots()
        old = seen.get(label, {})
        row = {**old, **new, "observed_at": now.isoformat()}
        seen[label] = row
        if all(old.get(k) == v for k, v in new.items()):
            return
        if self.store:
            await self.store.set_setting(f"{self._prefix}{label}:limits", row)
        if (over := self._over(row, now)) and not (old and self._over(old, now)):
            log.warning("%s account %s crossed its %s switch point", self.runtime.name, label,
                        over[2])
            await self._event("archbot.account_threshold", {"account": label, "window": over[2], "until": over[0].isoformat()})
        self._changed()

    async def snapshot(self) -> list[dict]:
        """The `GET /api/accounts` rows: the credential kind (`kind`,
        None for the host login), state ok | cooling | over_threshold, until
        when, why, and the latest reported utilization per window."""
        now = utcnow()
        rest, seen = await self._rest(now), await self._snapshots()
        out = []
        for label in self.labels:
            row = seen.get(label, {})
            state, until, reason = "ok", None, None
            if label in rest:
                state, (until, reason) = "cooling", rest[label]
            elif over := (self._over(row, now) if row else None):
                state, until, reason = "over_threshold", over[0], over[1]
            windows = {}
            for name, key, cap in (("five_hour", "h5", self.rules.switch_at_5h), ("seven_day", "d7", self.rules.switch_at_7d)):
                util, reset = _window(row, key, now)
                windows[name] = {"utilization": util, "resets_at": reset.isoformat() if reset else None, "switch_at": cap}
            out.append({
                "label": label, "kind": kind(label, self.runtime), "active": False, "state": state,
                "until": until.isoformat() if until else None, "reason": reason,
                "status": row.get("status"), **windows, "observed_at": row.get("observed_at"),
            })
        first = next((a for a in out if a["state"] == "ok"), None)
        if first:
            first["active"] = True
        return out

    async def pick(self) -> str | None:
        """The account the next run uses, or None when none is available."""
        snap = await self.snapshot()
        label = next((a["label"] for a in snap if a["active"]), None)
        if label and label != self._last:
            if self._last:
                await self._event("archbot.account_switched", {"from": self._last, "to": label})
            self._last = label
            self._changed()
        return label

    async def blocked(self) -> str | None:
        """The brake: why no account can take work, or None."""
        return None if await self.pick() else all_unavailable(self.runtime) + "."

    async def next_change(self) -> datetime | None:
        """The earliest moment an unavailable account may come back."""
        return min((datetime.fromisoformat(a["until"]) for a in await self.snapshot() if a["until"]), default=None)

    async def cool(self, label: str, message: str | None) -> None:
        """Rest `label` after it hit its limit: until the message's reset
        time, else for the configured cool-down."""
        now = utcnow()
        until = reset_time(message or "", now, self.tz) or now + timedelta(minutes=self.rules.cooldown_minutes)
        reason = "usage limit reached"
        async with self._cooling_lock:   # concurrent runs hitting one limit: one rest, one alert
            resting = (await self._rest(now)).get(label)
            if resting and until <= resting[0]:
                return
            self._cooling[label] = (until, reason)
            if self.store:
                await self.store.set_setting(f"{self._prefix}{label}:cooling",
                                             {"until": until.isoformat(), "reason": reason})
        if not resting:
            log.warning("%s account %s hit its limit — resting until %s", self.runtime.name, label,
                        until.isoformat())
            await self._event("archbot.account_cooling", {"account": label, "until": until.isoformat()})
        self._changed()

    def _changed(self) -> None:
        self.changed.set()
        bus.publish({"type": "accounts"})

    async def _event(self, kind: str, payload: dict) -> None:
        if self.events:
            try:
                await self.events.record_event("archbot", kind, origin="agent", payload=payload)
            except Exception:
                log.exception("account event not recorded")
        if self.on_event:
            try:
                await self.on_event(kind, payload)
            except Exception:
                log.exception("account alert failed")
